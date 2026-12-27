#!/usr/bin/env python3
"""
P1 Energie Dashboard voor de HomeWizard P1 meter.

- Leest elke paar minuten de meterstanden uit (lokale API v1).
- Slaat ze op in p1_data.db (SQLite).
- Toont een dashboard op http://localhost:8080
- Oudere gegevens: een CSV-export van de HomeWizard app inlezen.

Starten:         python3 p1_dashboard.py
Demo (nep data): python3 p1_dashboard.py --demo

Alleen standaard Python nodig, geen extra pakketten.
"""
import bisect
import calendar
import csv
import glob
import io
import json
import math
import os
import random
import shutil
import socket
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
from datetime import date, datetime, timedelta
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import portefeuille
import voorspelling

MAP = os.path.dirname(os.path.abspath(__file__))
DEMO = "--demo" in sys.argv
DB_PAD = os.path.join(MAP, "demo_data.db" if DEMO else "p1_data.db")
VROEGSTE_TS = 946684800  # 1-1-2000: oudere tijden zijn onzin (bijvoorbeeld uit een beschadigde database)
MAX_AFSTAND = 30 * 60  # meer dan een half uur van een echte meting af = waarde is geschat

CONFIG_PAD = os.path.join(MAP, "config.json")
if not os.path.exists(CONFIG_PAD):
    shutil.copy(os.path.join(MAP, "config.voorbeeld.json"), CONFIG_PAD)
    print("config.json aangemaakt uit config.voorbeeld.json: vul je IP-adres en tarieven in en start opnieuw.")
with open(CONFIG_PAD, encoding="utf-8") as f:
    CFG = json.load(f)

def maak_tabellen(db):
    db.execute(
        """CREATE TABLE IF NOT EXISTS standen (
            ts INTEGER PRIMARY KEY,   -- unix tijd (seconden)
            import_kwh REAL,          -- totaal stroom afgenomen
            export_kwh REAL,          -- totaal stroom teruggeleverd
            gas_m3 REAL               -- totaal gas (leeg als er geen gasmeter is)
        )"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS tarieven (
            vanaf TEXT PRIMARY KEY,   -- datum JJJJ-MM-DD, geldt tot de volgende periode
            stroom REAL,              -- prijs per kWh
            gas REAL,                 -- prijs per m3
            vast REAL,                -- vaste kosten per maand (vastrecht + netbeheer - vermindering energiebelasting)
            termijn REAL              -- termijnbedrag per maand
        )"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS facturen (
            maand TEXT PRIMARY KEY,   -- JJJJ-MM
            stroom REAL,              -- kWh volgens de factuur
            gas REAL                  -- m3 volgens de factuur
        )"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS pi_historie (
            ts INTEGER PRIMARY KEY,   -- unix tijd, elke 5 minuten
            temp REAL,                -- temperatuur van de processor (°C)
            belasting INTEGER         -- processor bezig (%)
        )"""
    )
    if "afronden" not in [r[1] for r in db.execute("PRAGMA table_info(tarieven)")]:
        # 1 = rekenen met hele kWh/m³ per telwerk, zoals de meeste leveranciers op de factuur
        db.execute("ALTER TABLE tarieven ADD COLUMN afronden INTEGER DEFAULT 1")
    _kolommen = [r[1] for r in db.execute("PRAGMA table_info(standen)")]
    if "bron" not in _kolommen:
        db.execute("ALTER TABLE standen ADD COLUMN bron TEXT DEFAULT 'meter'")  # meter / handmatig / csv
    if "import_t1" not in _kolommen:
        # telwerken apart (T1 = dal/laag, T2 = normaal/hoog): nodig om af te ronden zoals de leverancier
        db.execute("ALTER TABLE standen ADD COLUMN import_t1 REAL")
        db.execute("ALTER TABLE standen ADD COLUMN import_t2 REAL")
    db.commit()
    voorspelling.maak_tabellen(db)  # weer per uur en bewaarde voorspellingen


# ---------------------------------------------------------------- database: controleren, herstellen, back-ups
db_lock = threading.Lock()
CONTROLE = {"moment": None, "ok": None}  # laatste controle van de database
HERSTEL = {}  # gevuld als de database bij het starten beschadigd bleek en is hersteld
HERSTEL_MARKER = DB_PAD + ".herstellen"  # bestaat dit bestand, dan wordt de database bij de start hersteld
BACKUP_PREFIX = DB_PAD[:-3] + ".backup-"
BACKUPS_BEWAREN = 7


def db_gezond(pad):
    try:
        c = sqlite3.connect(pad)
        try:
            return c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        finally:
            c.close()
    except sqlite3.DatabaseError:
        return False


def backups():
    """Alle back-ups, nieuwste eerst."""
    map_, naam = os.path.split(BACKUP_PREFIX)
    return sorted((os.path.join(map_, f) for f in os.listdir(map_) if f.startswith(naam) and f.endswith(".db")), reverse=True)


def red_rijen(bron, doel):
    """Kopieer alles wat nog leesbaar is uit database 'bron' naar 'doel' (bestaande rijen blijven staan).
    Geeft het aantal toegevoegde standen terug."""
    try:
        oud = sqlite3.connect(bron)
    except sqlite3.DatabaseError:
        return 0
    voor = doel.execute("SELECT COUNT(*) FROM standen").fetchone()[0]

    def kopieer(tabel, rijen, kolommen):
        if rijen:
            doel.executemany(f"INSERT OR IGNORE INTO {tabel} ({','.join(kolommen)}) VALUES ({','.join('?' * len(kolommen))})", rijen)

    pogingen = [0]

    def lees_bereik(kolommen, lo, hi):
        # standen in stukken lezen: een kapot stuk wordt steeds kleiner gemaakt, de rest blijft bruikbaar
        pogingen[0] += 1
        try:
            return oud.execute(f"SELECT {','.join(kolommen)} FROM standen WHERE ts BETWEEN ? AND ?", (lo, hi)).fetchall()
        except sqlite3.DatabaseError:
            if hi - lo < 3600 or pogingen[0] > 5000:
                return []
            m = (lo + hi) // 2
            return lees_bereik(kolommen, lo, m) + lees_bereik(kolommen, m + 1, hi)

    try:
        for tabel in ("tarieven", "facturen", "standen"):
            try:
                kolommen = [k[0] for k in oud.execute(f"SELECT * FROM {tabel} LIMIT 0").description]
                bekend = [r[1] for r in doel.execute(f"PRAGMA table_info({tabel})")]
                kolommen = [k for k in kolommen if k in bekend]
                if tabel == "standen":
                    kopieer(tabel, lees_bereik(kolommen, VROEGSTE_TS, int(time.time()) + 2 * 86400), kolommen)
                else:
                    kopieer(tabel, oud.execute(f"SELECT {','.join(kolommen)} FROM {tabel}").fetchall(), kolommen)
            except sqlite3.DatabaseError as e:
                print(f"  {tabel} uit {os.path.basename(bron)} niet leesbaar: {e}")
    finally:
        oud.close()
    doel.commit()
    return doel.execute("SELECT COUNT(*) FROM standen").fetchone()[0] - voor


def herstel_database():
    """Zet de beschadigde database opzij en bouw een nieuwe op uit wat nog leesbaar is, aangevuld met de nieuwste back-up."""
    kapot = DB_PAD[:-3] + f".kapot-{datetime.now():%Y%m%d-%H%M%S}.db"
    for ext in ("", "-journal", "-wal", "-shm"):
        if os.path.exists(DB_PAD + ext):
            os.replace(DB_PAD + ext, kapot + ext)
    print(f"Database beschadigd: opzij gezet als {os.path.basename(kapot)}, nu herstellen...", flush=True)
    nieuw = sqlite3.connect(DB_PAD)
    maak_tabellen(nieuw)
    gered = red_rijen(kapot, nieuw)
    if shutil.which("sqlite3"):
        # de sqlite3-tool (indien geïnstalleerd) kan vaak nog meer redden
        tijdelijk = kapot[:-3] + ".gered.db"
        try:
            r = subprocess.run(["sqlite3", kapot, ".recover"], capture_output=True, text=True, timeout=600)
            if r.returncode == 0 and r.stdout:
                c = sqlite3.connect(tijdelijk)
                c.executescript(r.stdout)
                c.close()
                gered += red_rijen(tijdelijk, nieuw)
        except Exception as e:
            print(f"  sqlite3 .recover lukte niet: {e}")
        finally:
            if os.path.exists(tijdelijk):
                os.remove(tijdelijk)
    uit_backup, backup = 0, None
    for b in backups():
        if db_gezond(b):
            backup = os.path.basename(b)
            uit_backup = red_rijen(b, nieuw)
            break
    totaal = nieuw.execute("SELECT COUNT(*) FROM standen").fetchone()[0]
    nieuw.close()
    HERSTEL.update({"moment": datetime.now().isoformat(timespec="minutes"), "kapot": os.path.basename(kapot),
                    "gered": gered, "backup": backup, "uit_backup": uit_backup, "totaal": totaal})
    print(f"Hersteld: {gered} standen gered, {uit_backup} aangevuld uit back-up {backup}, totaal {totaal}.", flush=True)


def maak_backup():
    """Controleert de database (elk uur) en maakt één back-up per dag; de laatste 7 blijven bewaard."""
    doel = BACKUP_PREFIX + f"{date.today().isoformat()}.db"
    with db_lock:
        ok = db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        CONTROLE.update(moment=time.time(), ok=ok)
        if not ok:
            print("Database beschadigd gevonden bij de controle: herstellen bij de herstart.", flush=True)
            herstart(herstellen=True)
            return
        if DEMO or os.path.exists(doel):
            return
        tijdelijk = doel + ".tmp"
        b = sqlite3.connect(tijdelijk)
        db.backup(b)
        b.close()
        os.replace(tijdelijk, doel)
    for oud in backups()[BACKUPS_BEWAREN:]:
        os.remove(oud)
    print(f"Back-up gemaakt: {os.path.basename(doel)}", flush=True)


def backup_lus():
    while True:
        try:
            maak_backup()
        except Exception as e:
            print(f"Back-up mislukt: {e}", flush=True)
        time.sleep(3600)


def herstart(herstellen=False):
    """Stop netjes over 1 seconde; systemd start het dashboard dan opnieuw."""
    if herstellen:
        open(HERSTEL_MARKER, "w").close()

    def stop():
        if db_lock.acquire(timeout=30):
            try:
                db.close()
            except Exception:
                pass
        os._exit(0)

    threading.Timer(1.0, stop).start()


def is_kapot(e):
    return isinstance(e, sqlite3.DatabaseError) and ("malformed" in str(e) or "not a database" in str(e))


if os.path.exists(DB_PAD) and (os.path.exists(HERSTEL_MARKER) or not db_gezond(DB_PAD)):
    herstel_database()
if os.path.exists(HERSTEL_MARKER):
    os.remove(HERSTEL_MARKER)
db = sqlite3.connect(DB_PAD, check_same_thread=False)
maak_tabellen(db)
_onzin = db.execute(
    """DELETE FROM standen WHERE ts < ? OR ts > ? OR import_kwh < 0 OR import_kwh > 1e7
       OR export_kwh < 0 OR export_kwh > 1e7 OR gas_m3 < 0 OR gas_m3 > 1e7""",
    (VROEGSTE_TS, time.time() + 2 * 86400)).rowcount
db.commit()
if _onzin:
    print(f"{_onzin} onmogelijke standen verwijderd (verkeerde datum of waarde)", flush=True)
CONTROLE.update(moment=time.time(), ok=True)


# ---------------------------------------------------------------- meter uitlezen
def lees_meter():
    url = f"http://{CFG['meter_ip']}/api/v1/data"
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.load(r)


def stand_uit_data(d):
    imp = d.get("total_power_import_kwh")
    if imp is None:
        imp = (d.get("total_power_import_t1_kwh") or 0) + (d.get("total_power_import_t2_kwh") or 0)
    exp = d.get("total_power_export_kwh")
    if exp is None:
        exp = (d.get("total_power_export_t1_kwh") or 0) + (d.get("total_power_export_t2_kwh") or 0)
    return imp, exp, d.get("total_gas_m3"), d.get("total_power_import_t1_kwh"), d.get("total_power_import_t2_kwh")


def opslaan(ts, imp, exp, gas, bron="meter", t1=None, t2=None):
    opslaan_veel([(ts, imp, exp, gas, t1, t2)], bron)


def opslaan_veel(rijen, bron):
    """Sla standen op in één keer: rijen = (ts, import, export, gas[, t1, t2]).
    Bestaat een tijdstip al, dan overschrijven nieuwe waarden de oude; lege velden laten de oude staan."""
    rijen = [tuple(r) + (None,) * (6 - len(r)) for r in rijen]
    with db_lock:
        db.executemany(
            """INSERT INTO standen (ts, import_kwh, export_kwh, gas_m3, bron, import_t1, import_t2) VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(ts) DO UPDATE SET
                 import_kwh = COALESCE(excluded.import_kwh, import_kwh),
                 export_kwh = COALESCE(excluded.export_kwh, export_kwh),
                 gas_m3     = COALESCE(excluded.gas_m3, gas_m3),
                 import_t1  = COALESCE(excluded.import_t1, import_t1),
                 import_t2  = COALESCE(excluded.import_t2, import_t2)""",
            [(int(t), i, e, g, bron, t1, t2) for t, i, e, g, t1, t2 in rijen],
        )
        db.commit()


def verzamel_lus():
    while True:
        try:
            d = lees_meter()
            imp, exp, gas, t1, t2 = stand_uit_data(d)
            opslaan(time.time(), imp, exp, gas, t1=t1, t2=t2)
            METER.update(laatst_ok=time.time(), wifi=d.get("wifi_strength"), fout=None, fout_sinds=None)
            print(f"{datetime.now():%H:%M} opgeslagen: {imp:.3f} kWh, gas {gas}")
        except Exception as e:
            METER.update(fout=str(e), fout_sinds=METER.get("fout_sinds") or time.time())
            print(f"{datetime.now():%H:%M} meter niet bereikbaar: {e}")
        time.sleep(CFG.get("meet_interval_seconden", 300))


# ---------------------------------------------------------------- CSV import
def lees_getal(s, komma_decimaal):
    s = (s or "").strip()
    if s == "" or s.lower() in ("null", "none", "-", "nan"):
        return None
    if komma_decimaal:
        s = s.replace(".", "").replace(",", ".")
    return float(s)


def lees_tijd(s, tweede_keer=False):
    """Tijd uit de CSV naar unix tijd. tweede_keer=True: dezelfde kloktijd komt voor de 2e keer voor
    (klok een uur terug bij de wintertijd), dan is het het tweede, latere uur."""
    s = s.strip().strip('"')
    if s.replace(".", "").isdigit():
        v = float(s)
        return v / 1000 if v > 1e11 else v  # unix tijd in ms of s
    dt = None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        for fmt in ("%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M", "%d-%m-%Y", "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y",
                    "%Y/%m/%d %H:%M", "%Y/%m/%d"):
            try:
                dt = datetime.strptime(s, fmt)
                break
            except ValueError:
                pass
    if dt is None:
        raise ValueError(f"onbekend datumformaat: {s}")
    if tweede_keer and dt.tzinfo is None:
        dt = dt.replace(fold=1)
    return dt.timestamp()


def importeer_csv(tekst):
    tekst = tekst.lstrip("﻿")
    eerste = tekst.splitlines()[0] if tekst.strip() else ""
    scheiding = max([";", ",", "\t"], key=eerste.count)
    rijen = list(csv.reader(io.StringIO(tekst), delimiter=scheiding))
    kop = [k.strip().lower() for k in rijen[0]]
    data = [r for r in rijen[1:] if any(c.strip() for c in r)]
    if not data:
        raise ValueError("geen regels gevonden in het bestand")

    if any("vanaf" in k for k in kop):
        komma = scheiding == ";" and any("," in c for r in data for c in r)
        return importeer_tarieven(data, kop, komma)
    if kop and kop[0].startswith("maand"):
        komma = scheiding == ";" and any("," in c for r in data for c in r)
        return importeer_facturen(data, kop, komma)

    tijd_kol = next((i for i, k in enumerate(kop) if any(w in k for w in ("time", "tijd", "date", "datum"))), 0)
    kolommen = {
        "import": [i for i, k in enumerate(kop) if "import" in k or "afname" in k or "verbruik" in k],
        "export": [i for i, k in enumerate(kop) if "export" in k or "terug" in k],
        "gas": [i for i, k in enumerate(kop) if "gas" in k],
    }
    imp_t1 = next((i for i in kolommen["import"] if "t1" in kop[i]), None)
    imp_t2 = next((i for i in kolommen["import"] if "t2" in kop[i]), None)
    if not any(kolommen.values()):
        raise ValueError("geen kolommen met import, export of gas gevonden. Kolommen: " + ", ".join(rijen[0]))
    komma = scheiding == ";" and any("," in c for r in data[:20] for i, c in enumerate(r) if i != tijd_kol)

    reeks = []  # (ts, {soort: waarde})
    overgeslagen, eerste_fout = 0, None
    gezien = set()
    for r in data:
        try:
            tijd_tekst = r[tijd_kol].strip()
            t = lees_tijd(tijd_tekst, tweede_keer=tijd_tekst in gezien)
            gezien.add(tijd_tekst)
            waarden = {}
            for soort, idx in kolommen.items():
                getallen = [lees_getal(r[i], komma) for i in idx if i < len(r)]
                getallen = [g for g in getallen if g is not None]
                waarden[soort] = sum(getallen) if getallen else None
            if imp_t1 is not None and imp_t2 is not None:
                waarden["t1"], waarden["t2"] = lees_getal(r[imp_t1], komma), lees_getal(r[imp_t2], komma)
        except (ValueError, IndexError) as e:
            overgeslagen += 1
            eerste_fout = eerste_fout or f"{e} (regel: {scheiding.join(r)[:80]})"
            continue
        reeks.append((t, waarden))
    if not reeks:
        raise ValueError("geen enkele regel kon gelezen worden. Eerste fout: " + str(eerste_fout))
    reeks.sort(key=lambda x: x[0])

    # Zijn het meterstanden (oplopende totalen) of verbruik per periode?
    standen = {s: [] for s in kolommen}  # soort -> [(ts, stand)]
    soort_info = {}
    for soort, idx in kolommen.items():
        if not idx:
            continue
        punten = [(t, w[soort]) for t, w in reeks if w[soort] is not None]
        if not punten:
            continue
        waarden = [v for _, v in punten]
        if all(v == 0 for v in waarden):
            continue  # kolom is leeg (bijv. geen teruglevering)
        dalingen = sum(b < a - 0.001 for a, b in zip(waarden, waarden[1:]))
        if dalingen <= len(waarden) * 0.01 and statistics.median(waarden) > 50:
            # meterstanden; enkele uitschieters naar beneden weglaten
            schoon, hoogste = [], -1.0
            for t, v in punten:
                if v >= hoogste - 0.001:
                    schoon.append((t, v))
                    hoogste = max(hoogste, v)
            standen[soort] = schoon
            soort_info[soort] = "meterstanden"
        else:
            # verbruik per periode -> zelf optellen tot standen
            stap = statistics.median([b[0] - a[0] for a, b in zip(punten, punten[1:])]) if len(punten) > 1 else 86400
            som, lijst = 0.0, []
            for t, v in punten:
                lijst.append((t, som))
                som += v
            lijst.append((punten[-1][0] + stap, som))
            # gelijk laten lopen met wat al in de database staat
            kol = {"import": "import_kwh", "export": "export_kwh", "gas": "gas_m3"}[soort]
            with db_lock:
                na = db.execute(f"SELECT {kol} FROM standen WHERE ts >= ? AND {kol} IS NOT NULL ORDER BY ts LIMIT 1", (lijst[-1][0],)).fetchone()
                voor = db.execute(f"SELECT {kol} FROM standen WHERE ts <= ? AND {kol} IS NOT NULL ORDER BY ts DESC LIMIT 1", (lijst[0][0],)).fetchone()
            with db_lock:
                na_ts = db.execute(f"SELECT MIN(ts) FROM standen WHERE ts >= ? AND {kol} IS NOT NULL", (lijst[-1][0],)).fetchone()[0]
            verschuiving = (na[0] - som) if na else (voor[0] if voor else 0.0)
            standen[soort] = [(t, round(v + verschuiving, 3)) for t, v in lijst]
            soort_info[soort] = "verbruik per periode"
            if not na or na_ts - lijst[-1][0] > 2 * stap:
                soort_info[soort] += " (let op: sluit niet aan op latere gegevens, lees ook de periode erna in)"

    # Niet over echte metingen van de P1 meter heen schrijven
    with db_lock:
        eerste_meter = db.execute("SELECT MIN(ts) FROM standen WHERE bron = 'meter' AND ts >= ?", (VROEGSTE_TS,)).fetchone()[0]
    grens = eerste_meter if eerste_meter else float("inf")

    per_ts = {}
    for soort, punten in standen.items():
        for t, v in punten:
            if t < grens:
                per_ts.setdefault(int(t), {})[soort] = v
    if soort_info.get("import") == "meterstanden" and imp_t1 is not None and imp_t2 is not None:
        for t, w in reeks:
            if int(t) in per_ts and w.get("t1") is not None and w.get("t2") is not None:
                per_ts[int(t)]["t1"], per_ts[int(t)]["t2"] = w["t1"], w["t2"]
    opslaan_veel([(t, w.get("import"), w.get("export"), w.get("gas"), w.get("t1"), w.get("t2"))
                  for t, w in per_ts.items()], bron="csv")
    if not per_ts:
        raise ValueError("geen nieuwe gegevens: alles in dit bestand valt na de start van de P1 metingen")
    van, tot = min(per_ts), max(per_ts)
    return {
        "aantal": len(per_ts),
        "van": datetime.fromtimestamp(van).strftime("%d-%m-%Y"),
        "tot": datetime.fromtimestamp(tot).strftime("%d-%m-%Y"),
        "soort": soort_info,
        "overgeslagen": overgeslagen,
        "eerste_fout": eerste_fout,
    }


MAANDNAMEN = ["jan", "feb", "maa", "apr", "mei", "jun", "jul", "aug", "sep", "okt", "nov", "dec"]


def lees_maand(tekst):
    """'2026-10', '10-2026', '10/2026', 'oktober 2026', 'okt 2026', 'Oct 2026' -> (2026, 10)"""
    t = str(tekst).strip().lower().replace("/", " ").replace("-", " ").replace(".", " ")
    delen = t.split()
    jaar = next((int(d) for d in delen if d.isdigit() and len(d) == 4), None)
    maand = next((int(d) for d in delen if d.isdigit() and len(d) <= 2), None)
    if maand is None:
        engels = {"mar": 3, "may": 5, "oct": 10}
        for d in delen:
            if d[:3] in MAANDNAMEN:
                maand = MAANDNAMEN.index(d[:3]) + 1
            elif d[:3] in engels:
                maand = engels[d[:3]]
    if not jaar or not maand or not 1 <= maand <= 12:
        raise ValueError(f"maand niet herkend: '{tekst}' (gebruik bijvoorbeeld 2026-10)")
    return jaar, maand


def facturen_lijst():
    with db_lock:
        return [{"maand": r[0], "stroom": r[1], "gas": r[2]}
                for r in db.execute("SELECT maand, stroom, gas FROM facturen ORDER BY maand DESC")]


def ja(v):
    return str(v).strip().lower() not in ("0", "nee", "no", "false", "n", "")


def tarief_opslaan(vanaf, stroom, gas, vast, termijn, afronden=True):
    with db_lock:
        db.execute("INSERT OR REPLACE INTO tarieven (vanaf, stroom, gas, vast, termijn, afronden) VALUES (?,?,?,?,?,?)",
                   (date.fromisoformat(vanaf).isoformat(), float(stroom), float(gas), float(vast), float(termijn),
                    1 if ja(afronden) else 0))
        db.commit()


def importeer_tarieven(rijen, kop, komma):
    """CSV met kolommen: vanaf, stroom, gas, vast, termijn en eventueel afronden (ja/nee).
    Kolomnamen mogen langer zijn, bijv. stroom_prijs_per_kwh."""
    def kol(woord):
        for i, k in enumerate(kop):
            if woord in k:
                return i
        raise ValueError(f"kolom '{woord}' ontbreekt in het tarievenbestand")
    i_vanaf, i_s, i_g, i_v, i_t = kol("vanaf"), kol("stroom"), kol("gas"), kol("vast"), kol("termijn")
    i_a = next((i for i, k in enumerate(kop) if "afrond" in k), None)
    n = 0
    for r in rijen:
        vanaf = date.fromtimestamp(lees_tijd(r[i_vanaf])).isoformat()
        tarief_opslaan(vanaf, *(lees_getal(r[i], komma) for i in (i_s, i_g, i_v, i_t)),
                       afronden=r[i_a] if i_a is not None else True)
        n += 1
    return {"aantal": n, "van": rijen[0][i_vanaf], "tot": rijen[-1][i_vanaf], "soort": {"tarieven": "tariefperiodes"},
            "overgeslagen": 0, "eerste_fout": None, "tarieven": True}


def importeer_facturen(rijen, kop, komma):
    """CSV met kolommen: maand, stroom (kWh volgens de factuur), gas (m³ volgens de factuur)."""
    i_s = next((i for i, k in enumerate(kop) if "stroom" in k or "kwh" in k), None)
    i_g = next((i for i, k in enumerate(kop) if "gas" in k or "m3" in k or "m³" in k), None)
    if i_s is None and i_g is None:
        raise ValueError("kolom 'stroom' of 'gas' ontbreekt in het facturenbestand")
    waarde = lambda r, i: lees_getal(r[i], komma) if i is not None and i < len(r) and r[i].strip() else None
    regels = []
    for r in rijen:
        jaar, maand = lees_maand(r[0])
        regels.append((f"{jaar}-{maand:02d}", waarde(r, i_s), waarde(r, i_g)))
    with db_lock:
        db.executemany("INSERT OR REPLACE INTO facturen VALUES (?,?,?)", regels)
        db.commit()
    return {"aantal": len(regels), "van": regels[0][0], "tot": regels[-1][0], "soort": {},
            "overgeslagen": 0, "eerste_fout": None, "facturen": True}


# ---------------------------------------------------------------- demo data
def maak_demo_data():
    with db_lock:
        if db.execute("SELECT COUNT(*) FROM standen").fetchone()[0] > 0:
            return
    print("Demo data aanmaken...")
    random.seed(1)
    start = datetime.combine(date.today() - timedelta(days=45), datetime.min.time())
    nu = datetime.now()
    imp, exp, gas = 12000.0, 0.0, 4500.0
    t, rijen = start, []
    while t <= nu:
        u = t.hour + t.minute / 60
        sec = t.timestamp()
        weekend = t.weekday() >= 5
        temp = voorspelling.demo_temp(sec - 4 * 3600)  # huis reageert vertraagd op de buitentemperatuur
        donker = max(0.0, 1 - voorspelling.demo_straling(sec) / 150)
        kw = 0.22 + 0.6 * math.exp(-((u - (9 if weekend else 7.5)) ** 2) / 2) + 1.0 * math.exp(-((u - 19) ** 2) / 4)
        kw += (0.25 * donker if 16 <= u < 23 else 0) + (0.3 if weekend and 11 <= u < 17 else 0)
        imp += kw * random.uniform(0.6, 1.4) / 12
        stook = max(0.0, 15.5 - temp) * (0.035 if 6 <= u < 23 else 0.012)
        warm_water = 0.25 if (7 <= u < 8 and not weekend) or (9 <= u < 10 and weekend) or 18 <= u < 19 else 0.01
        gas += (stook + warm_water) * random.uniform(0.5, 1.5) / 12
        rijen.append((int(t.timestamp()), round(imp, 3), round(exp, 3), round(gas, 3), "meter"))
        t += timedelta(minutes=5)
    # meterstanden op de 1e van eerdere maanden (alsof ze uit een CSV-export komen)
    b_imp, b_gas = 12000.0, 4500.0
    m = date.today().replace(day=1)
    for _ in range(4):
        m = (m - timedelta(days=1)).replace(day=1)
    maanden = []
    d = m
    while d < start.date():
        maanden.append(d)
        d = (d + timedelta(days=32)).replace(day=1)
    for d in reversed(maanden):
        dagen = (start.date() - d).days
        rijen.append((int(datetime(d.year, d.month, d.day).timestamp()),
                      round(b_imp - dagen * random.uniform(9, 11), 3), 0.0,
                      round(b_gas - dagen * random.uniform(1.6, 2.6), 3), "csv"))
    with db_lock:
        db.executemany("INSERT OR REPLACE INTO standen (ts, import_kwh, export_kwh, gas_m3, bron) VALUES (?,?,?,?,?)", rijen)
        db.commit()
    zet_demo_weer()


def zet_demo_weer():
    nu = time.time()
    voorspelling.bewaar_weer(db, db_lock, voorspelling.demo_weer_rijen(nu - 400 * 86400, nu + 16 * 86400, nu))


# ---------------------------------------------------------------- berekeningen
def laad_standen():
    with db_lock:
        rijen = db.execute("SELECT ts, import_kwh, export_kwh, gas_m3, import_t1, import_t2 FROM standen ORDER BY ts").fetchall()
    # per kolom een lijst met (tijd, stand), zonder lege waarden. 1=stroom 2=terug 3=gas 4=T1 5=T2
    return {k: ([r[0] for r in rijen if r[k] is not None], [r[k] for r in rijen if r[k] is not None]) for k in (1, 2, 3, 4, 5)}


def stand_op(data, tijd, kolom):
    """Meterstand op een moment. Tussen twee metingen in rechte lijn geschat.
    Geeft (stand, geschat) terug; stand is None als er geen gegevens zijn."""
    tijden, waarden = data[kolom]
    i = bisect.bisect_left(tijden, tijd)
    if i < len(tijden) and tijden[i] == tijd:
        return waarden[i], False
    if i == 0:
        return (waarden[0], False) if tijden and tijden[0] - tijd <= 900 else (None, False)
    if i == len(tijden):
        return (waarden[-1], False) if tijd - tijden[-1] <= 900 else (None, False)
    t0, t1, v0, v1 = tijden[i - 1], tijden[i], waarden[i - 1], waarden[i]
    return v0 + (v1 - v0) * (tijd - t0) / (t1 - t0), min(tijd - t0, t1 - tijd) > MAX_AFSTAND


def verschil(data, t0, t1, kolom):
    (a, ga), (b, gb) = stand_op(data, t0, kolom), stand_op(data, t1, kolom)
    if a is None and b is not None:
        # metingen begonnen halverwege deze periode: tel vanaf de eerste meting
        tijden, waarden = data[kolom]
        i = bisect.bisect_left(tijden, t0)
        if i < len(tijden) and tijden[i] < t1:
            a, ga = waarden[i], True
    if a is None or b is None:
        return None, False
    return round(max(0.0, b - a), 3), ga or gb


PERIODEN = []  # [(vanaf, tarief)], oplopend; wordt bij elke samenvatting vernieuwd


def laad_perioden():
    global PERIODEN
    with db_lock:
        rijen = db.execute("SELECT vanaf, stroom, gas, vast, termijn, afronden FROM tarieven ORDER BY vanaf").fetchall()
    PERIODEN = [(date.fromisoformat(r[0]), {"stroom": r[1], "gas": r[2], "vast": r[3], "termijn": r[4], "afronden": bool(r[5])})
                for r in rijen]


def tarief(d):
    """Tarieven die gelden op dag d: de laatste periode die op of voor d begint, anders config.json."""
    t = {"stroom": CFG["stroom_prijs_per_kwh"], "gas": CFG["gas_prijs_per_m3"],
         "vast": CFG["vaste_kosten_per_maand"], "termijn": CFG["termijnbedrag_per_maand"],
         "afronden": CFG.get("afronden_zoals_leverancier", True)}
    for vanaf, p in PERIODEN:
        if vanaf <= d:
            t = p
    return t


def vast_per_dag(d):
    # vaste kosten worden per dag berekend (zoals energieleveranciers doen): maandbedrag x 12 / 365
    return tarief(d)["vast"] * 12 / 365


def stroom_kosten(stroom, terug, d):
    s, t = stroom or 0, terug or 0
    prijs = tarief(d)["stroom"]
    if CFG.get("salderen", True):
        return (s - t) * prijs
    return s * prijs - t * CFG["teruglever_vergoeding_per_kwh"]


def gas_kosten(gas, d):
    return (gas or 0) * tarief(d)["gas"]


def ts(d, uur=0):
    return datetime(d.year, d.month, d.day, uur).timestamp()


def periode(data, t0, t1):
    s, gs = verschil(data, t0, t1, 1)
    t, _ = verschil(data, t0, t1, 2)
    g, gg = verschil(data, t0, t1, 3)
    return {"stroom": s, "terug": t, "gas": g, "geschat": gs or gg}


def maand_data(data, jaar, maand):
    vandaag = date.today()
    nu = time.time()
    lopend = (jaar, maand) == (vandaag.year, vandaag.month)
    dagen_in_maand = calendar.monthrange(jaar, maand)[1]
    vast_maand = sum(vast_per_dag(date(jaar, maand, n)) for n in range(1, dagen_in_maand + 1))
    dagen, opgeteld = [], 0.0
    k_stroom = k_gas = k_vast = var_totaal = 0.0
    dagen_met_data = dagen_geschat = 0
    for n in range(1, dagen_in_maand + 1):
        d = date(jaar, maand, n)
        rij = {"dag": n, "stroom": None, "terug": None, "gas": None, "kosten": None, "cumulatief": None, "geschat": False}
        if d <= vandaag:
            t0 = ts(d)
            rij.update(periode(data, t0, min(ts(d + timedelta(days=1)), nu)))
            vd = vast_per_dag(d)
            k_vast += vd
            if rij["stroom"] is not None or rij["gas"] is not None:
                ks = stroom_kosten(rij["stroom"], rij["terug"], d)
                kg = gas_kosten(rij["gas"], d)
                k_stroom += ks
                k_gas += kg
                rij["_kosten"] = ks + kg + vd   # onafgerond, voor het optellen
                rij["kosten"] = round(rij["_kosten"], 2)
                if d < vandaag:
                    var_totaal += ks + kg
                    dagen_met_data += 1
                    dagen_geschat += rij["geschat"]
            opgeteld += rij.pop("_kosten", vd)
            rij["cumulatief"] = round(opgeteld, 2)
        dagen.append(rij)

    gem_var = var_totaal / dagen_met_data if dagen_met_data else 0
    compleet = dagen_met_data == dagen_in_maand

    # Leveranciers rekenen met hele kWh en m³ per telwerk (naar beneden afgerond) op de 1e van de maand.
    # Het verschil met de exacte P1 cijfers boeken we op de laatste dag van de maand.
    afronding = {"stroom": 0.0, "gas": 0.0}
    volgende = date(jaar, maand, dagen_in_maand) + timedelta(days=1)
    with db_lock:
        factuur = db.execute("SELECT stroom, gas FROM facturen WHERE maand = ?", (f"{jaar}-{maand:02d}",)).fetchone()
    correctie = None
    if factuur and ts(volgende) <= nu:
        correctie = "factuur"
    elif compleet and tarief(date(jaar, maand, 1))["afronden"] and ts(volgende) <= nu:
        correctie = "afronding"
    if correctie:
        laatste_dag = dagen[-1]
        d_laatst = date(jaar, maand, dagen_in_maand)
        a, b = ts(date(jaar, maand, 1)), ts(volgende)
        hele = lambda kol: [stand_op(data, t, kol)[0] for t in (a, b)]
        if correctie == "factuur":
            stroom_factuur, gas_factuur = factuur
        else:
            t1, t2 = hele(4), hele(5)
            if None not in t1 + t2:
                stroom_factuur = (math.floor(t1[1]) - math.floor(t1[0])) + (math.floor(t2[1]) - math.floor(t2[0]))
            else:
                st = hele(1)
                stroom_factuur = math.floor(st[1]) - math.floor(st[0]) if None not in st else None
            gs = hele(3)
            gas_factuur = math.floor(gs[1]) - math.floor(gs[0]) if None not in gs else None
        som_stroom = sum(r["stroom"] or 0 for r in dagen)
        som_gas = sum(r["gas"] or 0 for r in dagen)
        if stroom_factuur is not None:
            afronding["stroom"] = stroom_factuur - som_stroom
        if gas_factuur is not None and (som_gas or correctie == "factuur"):
            afronding["gas"] = gas_factuur - som_gas
        extra_s = afronding["stroom"] * tarief(d_laatst)["stroom"]
        extra_g = afronding["gas"] * tarief(d_laatst)["gas"]
        k_stroom += extra_s
        k_gas += extra_g
        opgeteld += extra_s + extra_g
        laatste_dag["correctie"] = correctie
        laatste_dag["afronding_stroom"] = round(afronding["stroom"], 3)
        laatste_dag["afronding_gas"] = round(afronding["gas"], 3)
        laatste_dag["kosten"] = round((laatste_dag["kosten"] or 0) + extra_s + extra_g, 2)
        laatste_dag["cumulatief"] = round(opgeteld, 2)
    verwachting = opgeteld if compleet else gem_var * dagen_in_maand + vast_maand
    som = lambda k: round(sum(r[k] or 0 for r in dagen), 2)
    return {
        "jaar": jaar,
        "maand_nr": maand,
        "lopend": lopend,
        "compleet": compleet,
        "dagen_in_maand": dagen_in_maand,
        "vandaag": vandaag.day if lopend else dagen_in_maand,
        "stroom": round(som("stroom") + afronding["stroom"], 2),
        "terug": som("terug"),
        "gas": round(som("gas") + afronding["gas"], 2),
        "correctie": correctie,
        "afronding_stroom": round(afronding["stroom"], 3),
        "afronding_gas": round(afronding["gas"], 3),
        "kosten_stroom": round(k_stroom, 2),
        "kosten_gas": round(k_gas, 2),
        "kosten_vast": round(k_vast, 2),
        "tot_nu": round(opgeteld, 2),
        "verwachting": round(verwachting, 2),
        "termijnbedrag": tarief(date(jaar, maand, 1))["termijn"],
        "tarief": tarief(date(jaar, maand, 1)),
        "dagen_met_data": dagen_met_data,
        "dagen_geschat": dagen_geschat,
        "dagen": dagen,
    }


def maandoverzicht(data):
    alle_ts = sorted(set(data[1][0]) | set(data[3][0]))
    if not alle_ts:
        return []
    eerste = date.fromtimestamp(alle_ts[0]).replace(day=1)
    m = date.today().replace(day=1)
    lijst = []
    while m >= eerste and len(lijst) < 24:
        md = maand_data(data, m.year, m.month)
        md.pop("dagen")
        if md["dagen_met_data"] or md["lopend"]:
            lijst.append(md)
        m = (m - timedelta(days=1)).replace(day=1)
    return list(reversed(lijst))


def samenvatting(maand_param=None):
    laad_perioden()
    data = laad_standen()
    vandaag = date.today()
    gisteren = vandaag - timedelta(days=1)
    jaar, maand = vandaag.year, vandaag.month
    if maand_param:
        try:
            jaar, maand = map(int, maand_param.split("-"))
        except ValueError:
            pass
    with db_lock:
        eerste, laatste = db.execute("SELECT MIN(ts), MAX(ts) FROM standen WHERE bron = 'meter' AND ts >= ?", (VROEGSTE_TS,)).fetchone()
        handmatig = db.execute("SELECT ts, import_kwh, gas_m3 FROM standen WHERE bron = 'handmatig' ORDER BY ts DESC").fetchall()
        csv_info = db.execute("SELECT MIN(ts), MAX(ts), COUNT(*) FROM standen WHERE bron = 'csv'").fetchone()

    uren = []
    for u in range(24):
        t0 = ts(gisteren, u)
        uren.append({"uur": u, **periode(data, t0, t0 + 3600)})
    gis = {"datum": gisteren.isoformat(), **periode(data, ts(gisteren), ts(vandaag))}
    gis["kosten_stroom"] = None if gis["stroom"] is None else round(stroom_kosten(gis["stroom"], gis["terug"], gisteren), 2)
    gis["kosten_gas"] = None if gis["gas"] is None else round(gas_kosten(gis["gas"], gisteren), 2)
    gis["kosten"] = None if gis["stroom"] is None else round((gis["kosten_stroom"] or 0) + (gis["kosten_gas"] or 0), 2)

    return {
        "demo": DEMO,
        "herstel": HERSTEL or None,
        "meter": {"ip": CFG.get("meter_ip"), "fout": METER["fout"],
                  "fout_sinds": datetime.fromtimestamp(METER["fout_sinds"]).isoformat() if METER["fout_sinds"] else None},
        "heeft_gas": bool(data[3][0]),
        "eerste_meting": datetime.fromtimestamp(eerste).isoformat() if eerste is not None else None,
        "laatste_meting": datetime.fromtimestamp(laatste).isoformat() if laatste is not None else None,
        "tarieven": {**{k: CFG[k] for k in ("stroom_prijs_per_kwh", "gas_prijs_per_m3", "vaste_kosten_per_maand", "termijnbedrag_per_maand", "salderen")},
                     "afronden": CFG.get("afronden_zoals_leverancier", True)},
        "perioden": [{"vanaf": v.isoformat(), **t} for v, t in PERIODEN],
        "facturen": facturen_lijst(),
        "gisteren": gis,
        "uren": uren,
        "maand": verrijk_maand(maand_data(data, jaar, maand)),
        "maanden": maandoverzicht(data),
        "handmatig": [{"ts": r[0], "datum": date.fromtimestamp(r[0]).isoformat(), "stroom": r[1], "gas": r[2]} for r in handmatig],
        "csv": {"van": date.fromtimestamp(csv_info[0]).isoformat(), "tot": date.fromtimestamp(csv_info[1]).isoformat(),
                "aantal": csv_info[2]} if csv_info[2] else None,
    }


def deze_maand():
    """Kort overzicht van de lopende maand voor de homepage (lichter dan de hele samenvatting)."""
    laad_perioden()
    data = laad_standen()
    vandaag = date.today()
    m = verrijk_maand(maand_data(data, vandaag.year, vandaag.month))
    m["dagen"] = [{"dag": r["dag"], "kosten": r["kosten"]} for r in m["dagen"]]
    m.pop("voorspelling", None)
    v = VOORSPELLING["waarde"]
    if v and not v.get("te_weinig"):
        morgen = next((d for d in v["dagen"] if d["vooruit"] == 1), None)
        if morgen:
            m["morgen"] = {k: morgen[k] for k in ("datum", "temp", *v["soorten"])}
            m["morgen"]["kosten"] = round(stroom_kosten(morgen["stroom"]["voorspeld"], 0, date.fromisoformat(morgen["datum"]))
                                          + (gas_kosten(morgen["gas"]["voorspeld"], date.fromisoformat(morgen["datum"])) if "gas" in morgen else 0), 2)
    with db_lock:
        laatste = db.execute("SELECT MAX(ts) FROM standen WHERE bron = 'meter' AND ts >= ?", (VROEGSTE_TS,)).fetchone()[0]
    return {"demo": DEMO, "heeft_gas": bool(data[3][0]), "maand": m,
            "laatste_meting": datetime.fromtimestamp(laatste).isoformat() if laatste is not None else None}


# ---------------------------------------------------------------- periodekiezer (homepage)
MAAND_KORT = ["jan", "feb", "mrt", "apr", "mei", "jun", "jul", "aug", "sep", "okt", "nov", "dec"]
MAAND_LANG = ["januari", "februari", "maart", "april", "mei", "juni", "juli", "augustus",
              "september", "oktober", "november", "december"]


def periode_grenzen(soort, stap):
    """Begin, eind, titel en vakjes (begin, eind, label) van een periode. stap 0 = nu, -1 = de vorige, enz."""
    vandaag = date.today()
    if soort == "dag":
        d = vandaag + timedelta(days=stap)
        titel = {0: "Vandaag", -1: "Gisteren"}.get(stap, f"{d.day} {MAAND_KORT[d.month - 1]} {d.year}")
        begin = datetime.combine(d, datetime.min.time())
        vakjes = [(begin + timedelta(minutes=15 * i), begin + timedelta(minutes=15 * (i + 1))) for i in range(96)]
        return begin, begin + timedelta(days=1), titel, [(a, b, f"{a:%H:%M}") for a, b in vakjes]
    if soort == "week":
        maandag = vandaag - timedelta(days=vandaag.weekday()) + timedelta(weeks=stap)
        zondag = maandag + timedelta(days=6)
        titel = {0: "Deze week", -1: "Vorige week"}.get(
            stap, f"{maandag.day} {MAAND_KORT[maandag.month - 1]} – {zondag.day} {MAAND_KORT[zondag.month - 1]}")
        begin = datetime.combine(maandag, datetime.min.time())
        dagnamen = ["ma", "di", "wo", "do", "vr", "za", "zo"]
        vakjes = [(begin + timedelta(hours=i), begin + timedelta(hours=i + 1)) for i in range(7 * 24)]
        return begin, begin + timedelta(days=7), titel, [(a, b, f"{dagnamen[a.weekday()]} {a:%H:%M}") for a, b in vakjes]
    if soort == "maand":
        m = vandaag.year * 12 + vandaag.month - 1 + stap
        jaar, maand = divmod(m, 12)
        begin = datetime(jaar, maand + 1, 1)
        n = calendar.monthrange(jaar, maand + 1)[1]
        titel = {0: "Deze maand"}.get(stap, f"{MAAND_LANG[maand]} {jaar}".capitalize())
        vakjes = [(begin + timedelta(days=i), begin + timedelta(days=i + 1)) for i in range(n)]
        return begin, begin + timedelta(days=n), titel, [(a, b, f"{a.day} {MAAND_KORT[a.month - 1]}") for a, b in vakjes]
    if soort == "jaar":
        jaar = vandaag.year + stap
        titel = {0: "Dit jaar"}.get(stap, str(jaar))
        vakjes = [(datetime(jaar, m, 1), datetime(jaar + m // 12, m % 12 + 1, 1)) for m in range(1, 13)]
        return datetime(jaar, 1, 1), datetime(jaar + 1, 1, 1), titel, [(a, b, MAAND_KORT[a.month - 1]) for a, b in vakjes]
    raise ValueError("onbekende periode")


def periode_overzicht(soort, stap):
    """Verbruik en kosten van één periode, met een reeks vakjes voor de grafiek (homepage)."""
    stap = min(0, stap)
    laad_perioden()
    data = laad_standen()
    begin, eind, titel, vakjes = periode_grenzen(soort, stap)
    nu = time.time()
    reeks = []
    for a, b, label in vakjes:
        t0, t1 = a.timestamp(), b.timestamp()
        if t0 >= nu:
            reeks.append({"label": label, "stroom": None, "terug": None, "gas": None})
            continue
        reeks.append({"label": label, **{k: v for k, v in periode(data, t0, min(t1, nu)).items() if k != "geschat"}})
    # totalen en kosten per dag (tarieven kunnen per dag verschillen); zonder vaste kosten
    tot = {"stroom": 0.0, "terug": 0.0, "gas": 0.0, "kosten_stroom": 0.0, "kosten_gas": 0.0}
    heeft = False
    d = begin.date()
    while d < eind.date() and d <= date.today():
        p = periode(data, ts(d), min(ts(d + timedelta(days=1)), nu))
        if p["stroom"] is not None or p["gas"] is not None:
            heeft = True
            for k in ("stroom", "terug", "gas"):
                tot[k] += p[k] or 0
            tot["kosten_stroom"] += stroom_kosten(p["stroom"], p["terug"], d)
            tot["kosten_gas"] += gas_kosten(p["gas"], d)
        d += timedelta(days=1)
    tot = {k: round(v, 3 if k in ("stroom", "terug", "gas") else 2) for k, v in tot.items()} if heeft else {k: None for k in tot}
    tot["kosten"] = None if not heeft else round(tot["kosten_stroom"] + tot["kosten_gas"], 2)
    eerste = min([t[0] for t in (data[1][0], data[3][0]) if t] or [nu])
    return {"demo": DEMO, "soort": soort, "stap": stap, "titel": titel, "heeft_gas": bool(data[3][0]),
            "van": begin.isoformat(), "tot": eind.isoformat(), "vorige_kan": begin.timestamp() > eerste,
            "vakje_uren": (vakjes[0][1] - vakjes[0][0]).total_seconds() / 3600 if soort in ("dag", "week") else None,
            "totaal": tot, "reeks": reeks}


# ---------------------------------------------------------------- gezondheid van de Pi
START_TIJD = time.time()
METER = {"laatst_ok": None, "wifi": None, "fout": None, "fout_sinds": None}
HISTORIE = []  # (tijd, temperatuur, belasting) elke 5 minuten, de laatste 24 uur
_KERNEL = {"moment": 0, "waarde": None}


def lees_bestand(pad):
    try:
        with open(pad, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return None


def cpu_temp():
    t = lees_bestand("/sys/class/thermal/thermal_zone0/temp")
    try:
        return round(int(t) / 1000, 1)
    except (TypeError, ValueError):
        return None


def belasting():
    """Gemiddelde belasting van de processor in procent (1 = 1 minuut, 15 = kwartier)."""
    try:
        een, _, vijftien = os.getloadavg()
        kernen = os.cpu_count() or 1
        return round(een / kernen * 100), round(vijftien / kernen * 100)
    except OSError:
        return None, None


def throttled():
    """Spanning/temperatuur-vlaggen van de Pi (zie 'vcgencmd get_throttled')."""
    try:
        r = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=5)
        if r.returncode == 0 and "=" in r.stdout:
            return int(r.stdout.split("=")[1].strip(), 16)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    try:
        return int(lees_bestand("/sys/devices/platform/soc/soc:firmware/get_throttled"), 16)
    except (TypeError, ValueError):
        return None


def kernel_fouten():
    """Foutmeldingen over de SD-kaart/opslag sinds het opstarten (elke 10 minuten opnieuw bekeken)."""
    if time.time() - _KERNEL["moment"] < 600:
        return _KERNEL["waarde"]
    waarde = None
    try:
        r = subprocess.run(["journalctl", "-k", "-b", "-p", "err", "--no-pager", "-q", "-o", "short"],
                           capture_output=True, text=True, timeout=20)
        if r.returncode == 0 and "permission" not in r.stderr.lower() and "not seeing" not in r.stderr.lower():
            woorden = ("mmc", "i/o error", "ext4-fs error", "buffer i/o", "read-only")
            regels = [l for l in r.stdout.splitlines() if any(w in l.lower() for w in woorden)]
            waarde = {"aantal": len(regels), "laatste": regels[-1][:220] if regels else None}
    except (OSError, subprocess.SubprocessError):
        pass
    _KERNEL.update(moment=time.time(), waarde=waarde)
    return waarde


def alleen_lezen():
    for regel in (lees_bestand("/proc/mounts") or "").splitlines():
        delen = regel.split()
        if len(delen) > 3 and delen[1] == "/":
            return "ro" in delen[3].split(",")
    return False


def geheugen():
    info = {}
    for regel in (lees_bestand("/proc/meminfo") or "").splitlines():
        naam, _, rest = regel.partition(":")
        info[naam] = int(rest.split()[0]) if rest.split() else 0
    if "MemTotal" not in info:
        return None, None
    return info.get("MemAvailable", 0) // 1024, info["MemTotal"] // 1024


def wifi_pi():
    """Signaal van de wifi van de Pi in dBm (None = geen wifi, bijvoorbeeld een kabel)."""
    for regel in (lees_bestand("/proc/net/wireless") or "").splitlines()[2:]:
        delen = regel.split()
        try:
            return int(float(delen[3]))
        except (IndexError, ValueError):
            pass
    return None


def duur(sec):
    sec = int(sec)
    d, u, m = sec // 86400, sec % 86400 // 3600, sec % 3600 // 60
    if d:
        return f"{d} {'dag' if d == 1 else 'dagen'} {u} uur"
    if u:
        return f"{u} uur {m} min"
    return f"{m} min"


UPDATES = {"moment": 0, "waarde": None, "handtekening": None}
UPDATES_LOCK = threading.Lock()


def apt_handtekening():
    """Iets dat verandert zodra er pakketten geïnstalleerd worden (dpkg-status), de pakketlijst ververst is
    (apt update) of een herstart nodig wordt. Kost bijna niets: alleen bestandsdatums lezen."""
    def datum(pad):
        try:
            return os.path.getmtime(pad)
        except OSError:
            return None
    return (datum("/var/lib/dpkg/status"), datum("/var/lib/apt/lists"), os.path.exists("/var/run/reboot-required"))


def zoek_updates(met_dashboard=True):
    """Welke systeem-updates klaarstaan (apt, zonder iets te installeren) en of het dashboard zelf een nieuwe versie heeft.
    De pakketlijst wordt door Raspberry Pi OS zelf elke dag ververst (apt-daily); wij lezen alleen."""
    with UPDATES_LOCK:
        handtekening = apt_handtekening()
        vorige = UPDATES["waarde"] or {}
        w = {"aantal": None, "beveiliging": 0, "pakketten": [], "herstart_nodig": handtekening[2],
             "lijst_datum": None, "dashboard": vorige.get("dashboard")}
        try:
            r = subprocess.run(["apt-get", "-s", "-o", "Debug::NoLocking=1", "upgrade"],
                               capture_output=True, text=True, timeout=120, env={**os.environ, "LC_ALL": "C"})
            if r.returncode == 0:
                regels = [l for l in r.stdout.splitlines() if l.startswith("Inst ")]
                w["aantal"] = len(regels)
                w["beveiliging"] = sum("-security" in l for l in regels)
                w["pakketten"] = [l.split()[1] for l in regels]
            lijsten = glob.glob("/var/lib/apt/lists/*_Packages") + glob.glob("/var/lib/apt/lists/*_InRelease")
            if lijsten:
                w["lijst_datum"] = max(os.path.getmtime(f) for f in lijsten)
        except (OSError, subprocess.SubprocessError):
            pass
        if met_dashboard and os.path.isdir(os.path.join(MAP, ".git")):
            try:
                git("fetch", "-q", "origin", "main")
                w["dashboard"] = len(git("log", "--format=%h", "HEAD..origin/main").split())
            except Exception:
                pass
        UPDATES.update(moment=time.time(), waarde=w, handtekening=handtekening)
        return w


def updates_lus():
    """Elke 6 uur alles controleren, en meteen opnieuw zodra apt of dpkg iets verandert
    (bijv. na 'sudo apt full-upgrade'). We wachten tot het een halve minuut stil is, zodat
    we niet midden in een installatie tellen."""
    gezien, sinds = None, 0
    while True:
        try:
            nu = apt_handtekening()
            if nu != gezien:
                gezien, sinds = nu, time.time()
            if time.time() - UPDATES["moment"] > 6 * 3600:
                zoek_updates()
            elif UPDATES["handtekening"] is not None and nu != UPDATES["handtekening"] and time.time() - sinds >= 30:
                zoek_updates(met_dashboard=False)
        except Exception as e:
            print(f"Updates zoeken mislukt: {e}", flush=True)
        time.sleep(10)


def gezondheid_lus():
    while True:
        punt = (int(time.time()), cpu_temp(), belasting()[0])
        HISTORIE.append(punt)
        del HISTORIE[:-288]
        try:
            # ook in de database, zodat de grafiek een herstart (bijv. na Bijwerken) overleeft
            with db_lock:
                db.execute("INSERT OR REPLACE INTO pi_historie VALUES (?,?,?)", punt)
                db.execute("DELETE FROM pi_historie WHERE ts < ?", (punt[0] - 86400,))
                db.commit()
        except sqlite3.Error as e:
            print(f"Pi-historie opslaan mislukt: {e}", flush=True)
        time.sleep(300)


def laad_pi_historie():
    """Bij de start: de metingen van de afgelopen 24 uur terugzetten uit de database."""
    with db_lock:
        HISTORIE[:] = [tuple(r) for r in db.execute(
            "SELECT ts, temp, belasting FROM pi_historie WHERE ts >= ? ORDER BY ts", (int(time.time()) - 86400,))]


def gezondheid():
    controles = []

    def voeg(label, waarde, extra, status):
        controles.append({"label": label, "waarde": waarde, "extra": extra, "status": status})

    temp = cpu_temp()
    if temp is not None:
        hoogste = max([h[1] for h in HISTORIE if h[1] is not None] + [temp])
        voeg("Temperatuur", f"{temp:.0f} °C".replace(".", ","), f"hoogste afgelopen 24 uur: {hoogste:.0f} °C",
             "fout" if temp >= 80 else "let_op" if temp >= 70 else "ok")

    model = (lees_bestand("/proc/device-tree/model") or "").replace("\x00", "")

    t = throttled()
    if t is not None:
        if t & 0x1:
            voeg("Voeding", "Spanning te laag", "nu op dit moment: de voeding is te zwak", "fout")
        elif t & 0x10000:
            voeg("Voeding", "Spanning was te laag", "sinds het opstarten; gebruik een goede (officiële) voeding", "let_op")
        elif t & 0x6:
            voeg("Voeding", "Afgeremd", "de Pi werkt nu langzamer (te warm of te weinig stroom)", "let_op")
        elif t & 0xE0000:
            voeg("Voeding", "Is afgeremd geweest", "sinds het opstarten (te warm of te weinig stroom)", "let_op")
        else:
            voeg("Voeding", "Goed", "geen spanningsproblemen sinds het opstarten", "ok")

    k = kernel_fouten()
    if alleen_lezen():
        voeg("SD-kaart", "Alleen-lezen!", "de Pi kan niets meer opslaan: de SD-kaart is waarschijnlijk stuk", "fout")
    elif k is None:
        voeg("SD-kaart", "Onbekend", "foutmeldingen kunnen niet gelezen worden", "onbekend")
    elif k["aantal"]:
        voeg("SD-kaart", f"{k['aantal']} {'foutmelding' if k['aantal'] == 1 else 'foutmeldingen'}", k["laatste"], "let_op")
    else:
        voeg("SD-kaart", "Geen fouten", "sinds het opstarten", "ok")

    schijf = shutil.disk_usage(MAP)
    vrij = schijf.free / schijf.total * 100
    voeg("Opslag", f"{schijf.free / 1e9:.1f} GB vrij".replace(".", ","), f"{100 - vrij:.0f}% van {schijf.total / 1e9:.0f} GB gebruikt",
         "fout" if vrij < 5 else "let_op" if vrij < 10 else "ok")

    beschikbaar, totaal = geheugen()
    if totaal:
        voeg("Geheugen", f"{beschikbaar} MB vrij", f"van {totaal} MB", "let_op" if beschikbaar / totaal < 0.1 else "ok")

    nu, kwartier = belasting()
    if nu is not None:
        voeg("Processor", f"{nu}% bezig", f"gemiddeld afgelopen kwartier: {kwartier}%", "let_op" if kwartier > 100 else "ok")

    opgestart = lees_bestand("/proc/uptime")
    voeg("Aan sinds", duur(float(opgestart.split()[0])) if opgestart else "–", f"dashboard draait {duur(time.time() - START_TIJD)}", "ok")

    grootte = os.path.getsize(DB_PAD) / 1e6
    if CONTROLE["ok"] is False:
        voeg("Database", "Beschadigd", "wordt bij de herstart hersteld", "fout")
    elif HERSTEL:
        voeg("Database", "Hersteld", f"op {HERSTEL['moment'].replace('T', ' ')}; {grootte:.1f} MB".replace(".", ","), "let_op")
    else:
        gecontroleerd = datetime.fromtimestamp(CONTROLE["moment"]).strftime("%H:%M") if CONTROLE["moment"] else "–"
        voeg("Database", "Gezond", f"{grootte:.1f} MB · gecontroleerd om {gecontroleerd}".replace(".", ","), "ok")

    lijst = backups()
    if DEMO:
        pass
    elif not lijst:
        voeg("Back-up", "Nog geen", "de eerste wordt binnen een uur gemaakt", "let_op")
    else:
        dag = date.fromisoformat(os.path.basename(lijst[0])[len(os.path.basename(BACKUP_PREFIX)):-3])
        oud = (date.today() - dag).days
        voeg("Back-up", "Vandaag" if oud == 0 else "Gisteren" if oud == 1 else f"{oud} dagen oud",
             f"{len(lijst)} {'back-up' if len(lijst) == 1 else 'back-ups'} bewaard", "let_op" if oud > 1 else "ok")

    if not DEMO:
        wifi = f" · wifi meter {METER['wifi']:.0f}%" if METER.get("wifi") is not None else ""
        if METER["laatst_ok"] is None:
            voeg("P1-meter", "Nog geen meting", (METER["fout"] or "even geduld")[:120], "let_op" if METER["fout"] else "onbekend")
        else:
            geleden = time.time() - METER["laatst_ok"]
            status = "ok" if geleden < 15 * 60 else "let_op" if geleden < 3600 else "fout"
            voeg("P1-meter", "Bereikbaar" if status == "ok" else "Niet bereikbaar",
                 f"laatste meting {duur(geleden)} geleden{wifi}", status)

    u = UPDATES["waarde"]
    if u is None:
        voeg("Systeem-updates", "Wordt gecontroleerd", "even geduld", "onbekend")
    elif u["aantal"] is None:
        voeg("Systeem-updates", "Onbekend", "apt kan niet uitgelezen worden", "onbekend")
    else:
        bijgewerkt = f"lijst van {datetime.fromtimestamp(u['lijst_datum']):%d-%m %H:%M}" if u["lijst_datum"] else ""
        if u["aantal"] == 0:
            voeg("Systeem-updates", "Alles bijgewerkt", bijgewerkt, "ok")
        else:
            extra = (f"waarvan {u['beveiliging']} beveiliging · " if u["beveiliging"] else "") + \
                    "installeren: sudo apt full-upgrade" + (f" · {bijgewerkt}" if bijgewerkt else "")
            voeg("Systeem-updates", f"{u['aantal']} beschikbaar", extra, "let_op" if u["beveiliging"] else "ok")
    if u and u["herstart_nodig"]:
        voeg("Herstart", "Nodig", "na een update: sudo reboot", "let_op")
    if u and u["dashboard"]:
        voeg("Dashboard", "Nieuwe versie", "klik onderaan op Bijwerken", "let_op")

    signaal = wifi_pi()
    if signaal is not None:
        voeg("Wifi van de Pi", f"{signaal} dBm", "zwak" if signaal < -75 else "redelijk" if signaal < -65 else "goed",
             "let_op" if signaal < -75 else "ok")

    os_naam = next((r.split("=", 1)[1].strip('"') for r in (lees_bestand("/etc/os-release") or "").splitlines()
                    if r.startswith("PRETTY_NAME=")), "")
    # losse getallen voor de kleine tegel op de homepage
    kort = {"temperatuur": temp, "processor": nu,
            "updates": None if not u or u["aantal"] is None else u["aantal"],
            "geheugen_vrij": round(beschikbaar / totaal * 100) if totaal else None,
            "opslag_vrij_gb": round(schijf.free / 1e9, 1),
            "aan_sinds": duur(float(opgestart.split()[0])) if opgestart else None,
            "laatste_meting": None if DEMO or METER["laatst_ok"] is None else duur(time.time() - METER["laatst_ok"])}
    return {"naam": socket.gethostname(), "model": model, "os": os_naam, "python": sys.version.split()[0],
            "controles": controles, "historie": HISTORIE, "kort": kort,
            "pakketten": (u or {}).get("pakketten", [])}


# ---------------------------------------------------------------- bijwerken via GitHub
def git(*args):
    r = subprocess.run(["git", *args], cwd=MAP, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip() or "git fout")
    return r.stdout.strip()


def versie():
    try:
        return {"versie": git("log", "-1", "--format=%h · %cd", "--date=format:%d-%m-%Y %H:%M")}
    except Exception:
        return {"versie": None}


def bijwerken():
    if not os.path.isdir(os.path.join(MAP, ".git")):
        raise RuntimeError("deze map is niet gekoppeld aan GitHub (zie README)")
    git("fetch", "-q", "origin", "main")
    nieuw = git("log", "--format=%s", "HEAD..origin/main")
    if not nieuw:
        return {"bijgewerkt": False}
    git("reset", "-q", "--hard", "origin/main")  # config.json en de database staan niet in git en blijven staan
    print("Bijgewerkt naar nieuwe versie, herstarten...")
    herstart()  # systemd start het dashboard opnieuw met de nieuwe code
    return {"bijgewerkt": True, "wijzigingen": nieuw.splitlines()}


def live():
    if DEMO:
        return {"vermogen_w": int(random.uniform(250, 1800))}
    try:
        return {"vermogen_w": lees_meter().get("active_power_w")}
    except Exception as e:
        return {"fout": str(e)}


# ---------------------------------------------------------------- weer (Open-Meteo, gratis, geen account nodig)
_WEER = {"moment": 0, "waarde": None, "plaats": None}


def haal_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "thuis-dashboard"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def weer():
    """Weer van nu en de komende 7 dagen voor de woonplaats uit config.json (elk half uur opnieuw opgehaald)."""
    plaats = (CFG.get("woonplaats") or "").strip()
    if DEMO and not plaats:
        return demo_weer()
    if not plaats and CFG.get("latitude") is None:
        return {"geen_plaats": True}
    if _WEER["waarde"] and time.time() - _WEER["moment"] < 1800:
        return _WEER["waarde"]
    try:
        lat, lon, naam = locatie()
        if lat is None:
            return {"fout": f"Woonplaats '{plaats}' niet gevonden. Controleer de spelling in config.json."}
        url = (f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
               "&current=temperature_2m,weather_code,wind_speed_10m"
               "&daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,wind_speed_10m_max"
               "&hourly=precipitation&timezone=Europe%2FAmsterdam&forecast_days=7")
        # KNMI-model (HARMONIE) voor de eerste 2,5 dag, daarna vult Open-Meteo aan met ECMWF.
        # Lukt dat niet, dan het standaardmodel van Open-Meteo.
        try:
            d, bron = haal_json(url + "&models=knmi_seamless"), "KNMI"
        except Exception as e:
            print(f"KNMI-weer niet op te halen ({e}), standaardmodel gebruikt", flush=True)
            d, bron = haal_json(url), "Open-Meteo"
        dag = d["daily"]
        w = {"plaats": naam, "bron": bron,
             "nu": {"temp": d["current"]["temperature_2m"], "code": d["current"]["weather_code"], "wind": d["current"]["wind_speed_10m"]},
             "dagen": [{"datum": dag["time"][i], "code": dag["weather_code"][i], "max": dag["temperature_2m_max"][i],
                        "min": dag["temperature_2m_min"][i], "regen_mm": dag["precipitation_sum"][i],
                        "wind": dag["wind_speed_10m_max"][i]}
                       for i in range(len(dag["time"]))]}
        uren = d.get("hourly", {})
        voeg_regen_toe(w, list(zip(uren.get("time", []), uren.get("precipitation", []))))
        _WEER.update(moment=time.time(), waarde=w)
        return w
    except Exception as e:
        if _WEER["waarde"]:
            return {**_WEER["waarde"], "oud": True}  # liever het vorige weerbericht dan niets
        return {"fout": f"Weer niet op te halen: {e}"}


def locatie():
    """(breedte, lengte, naam) van de woonplaats; (None, None, None) als die er niet is of niet gevonden wordt."""
    plaats = (CFG.get("woonplaats") or "").strip()
    if CFG.get("latitude") is not None:
        return CFG["latitude"], CFG["longitude"], plaats or "Thuis"
    if not plaats:
        return None, None, None
    if not _WEER["plaats"]:
        from urllib.parse import quote
        g = haal_json(f"https://geocoding-api.open-meteo.com/v1/search?name={quote(plaats)}&count=1&language=nl")
        if not g.get("results"):
            return None, None, None
        r = g["results"][0]
        _WEER["plaats"] = (r["latitude"], r["longitude"], r["name"])
    return _WEER["plaats"]


def zet_woonplaats(plaats):
    """Woonplaats opslaan in config.json (vanaf de homepage), zonder herstart."""
    CFG["woonplaats"] = plaats.strip()
    CFG.pop("latitude", None), CFG.pop("longitude", None)
    with open(CONFIG_PAD, encoding="utf-8") as f:
        bestand = json.load(f)
    bestand["woonplaats"] = CFG["woonplaats"]
    with open(CONFIG_PAD + ".tmp", "w", encoding="utf-8") as f:
        json.dump(bestand, f, indent=2, ensure_ascii=False)
    os.replace(CONFIG_PAD + ".tmp", CONFIG_PAD)
    _WEER.update(moment=0, waarde=None, plaats=None)
    VOORSPELLING["weer_moment"] = 0  # nieuwe plek: weer voor de voorspelling opnieuw ophalen
    return weer()


REGEN_GRENS = 0.1  # mm per uur: minder telt als droog


def regen_perioden(uren):
    """[(tijd 'JJJJ-MM-DDTUU:MM', mm), ...] -> perioden met regen: {"van": "14:00", "tot": "17:00", "mm": 2.3}"""
    perioden, huidig = [], None
    for t, mm in uren:
        if mm is not None and mm >= REGEN_GRENS:
            if huidig is None:
                huidig = {"start": t, "van": t[11:16], "mm": 0.0}
            huidig["mm"] += mm
            huidig["tot"] = f"{(int(t[11:13]) + 1) % 24:02d}:00"  # tot het einde van dat uur
        elif huidig:
            perioden.append(huidig)
            huidig = None
    if huidig:
        perioden.append(huidig)
    for p in perioden:
        p["mm"] = round(p["mm"], 1)
    return perioden


def voeg_regen_toe(w, uren):
    """Zet per dag de regenperioden in het weerbericht. Het eerstvolgende regenmoment wordt in de browser bepaald
    (het weerbericht wordt een half uur bewaard, 'nu' schuift op)."""
    for dag in w["dagen"]:
        dag["regen"] = regen_perioden([(t, mm) for t, mm in uren if t.startswith(dag["datum"])])
    w["uren"] = [[t, mm] for t, mm in uren if mm is not None and mm >= REGEN_GRENS]


def demo_weer():
    random.seed(date.today().toordinal())
    vandaag = date.today()
    codes = [0, 2, 3, 61, 63, 45, 80, 71]
    w = {"plaats": "Voorbeeld", "demo": True, "bron": "KNMI", "nu": {"temp": 6.4, "code": 3, "wind": 14},
            "dagen": [{"datum": (vandaag + timedelta(days=i)).isoformat(), "code": random.choice(codes),
                       "max": round(random.uniform(4, 10), 1), "min": round(random.uniform(-2, 4), 1),
                       "regen_mm": round(random.choice([0, 0, 0.4, 2.1, 6.3]), 1),
                       "wind": random.randint(8, 40)} for i in range(7)]}
    middernacht = datetime.combine(vandaag, datetime.min.time())
    regen = {19: 0.6, 20: 1.4, 21: 0.4, 24 + 7: 0.3, 24 + 8: 0.8, 72 + 13: 1.1, 72 + 14: 2.0, 72 + 15: 0.5}
    uren = [((middernacht + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M"), regen.get(h, 0.0)) for h in range(7 * 24)]
    voeg_regen_toe(w, uren)
    return w


# ---------------------------------------------------------------- voorspelling (weer + patronen, zie voorspelling.py)
VOORSPELLING = {"waarde": None, "moment": 0, "weer_moment": 0, "weer_bron": None, "fout": None, "duur": None}


def uurverbruik_functie(data):
    def uurverbruik(t0, t1):
        s, gs = verschil(data, t0, t1, 1)
        g, gg = verschil(data, t0, t1, 3)
        return {"stroom": s, "gas": g, "geschat": gs or gg or s is None}
    return uurverbruik


def maak_voorspelling():
    nu = time.time()
    data = laad_standen()
    if DEMO:
        zet_demo_weer()
        VOORSPELLING["weer_bron"] = "KNMI"
    elif nu - VOORSPELLING["weer_moment"] > 3600:  # weer elk uur verversen
        try:
            lat, lon, _ = locatie()
            if lat is not None:
                eerste = min(data[1][0][:1] + data[3][0][:1], default=None)
                VOORSPELLING["weer_bron"] = voorspelling.haal_weer(db, db_lock, haal_json, lat, lon, eerste)
            VOORSPELLING["weer_moment"] = nu
        except Exception as e:
            print(f"Weer voor de voorspelling niet op te halen: {e}", flush=True)
    weer_data = voorspelling.laad_weer(db, db_lock, nu - (voorspelling.TRAIN_DAGEN + 1) * 86400, nu + 40 * 86400)
    uurverbruik = uurverbruik_functie(data)
    if nachtelijke_training_nodig(nu):
        nachtelijke_training(uurverbruik, weer_data, nu)
    instellingen = voorspelling.lees_status(db, db_lock, "instellingen")
    v = voorspelling.bereken(uurverbruik, weer_data, nu, VOORSPELLING["weer_bron"], instellingen)
    if not v.get("te_weinig"):
        # leren van eigen fouten: bijsturen als de voorspellingen van de afgelopen weken er structureel naast zaten
        bijsturing = voorspelling.leer_van_fouten(db, db_lock, v, nu)
        voorspelling.pas_correctie_toe(v, bijsturing, nu)
        voorspelling.bewaar_voorspellingen(db, db_lock, v, nu)
    return v


def nachtelijke_training_nodig(nu):
    laatste = voorspelling.lees_status(db, db_lock, "laatste_training")
    vandaag = date.fromtimestamp(nu).isoformat()
    return laatste is None or (laatste["datum"] != vandaag and datetime.fromtimestamp(nu).hour >= 3)


def nachtelijke_training(uurverbruik, weer_data, nu):
    """Elke nacht (na 3 uur): alle instellingen proberen en de beste houden. Duurt op een Pi hooguit een minuut."""
    start = time.time()
    uitslag = voorspelling.afstemmen(uurverbruik, weer_data, nu, VOORSPELLING["weer_bron"])
    huidig = voorspelling.lees_status(db, db_lock, "instellingen")
    gekozen = voorspelling.kies_instellingen(huidig, uitslag)
    if gekozen:
        voorspelling.zet_status(db, db_lock, "instellingen", gekozen)
    verslag = {"datum": date.fromtimestamp(nu).isoformat(), "moment": int(nu), "duur_s": round(time.time() - start, 1),
               "gekozen": gekozen, "gewisseld": bool(huidig and gekozen and gekozen != huidig),
               "fout": round(uitslag["fout"], 4) if uitslag else None, "geprobeerd": len(uitslag["alle"]) if uitslag else 0}
    voorspelling.zet_status(db, db_lock, "laatste_training", verslag)
    with db_lock:
        db.execute("INSERT OR REPLACE INTO leer_log VALUES (?,?)", (int(nu), json.dumps(verslag)))
        db.execute("DELETE FROM leer_log WHERE moment < ?", (int(nu - 400 * 86400),))
        db.commit()
    print(f"Nachtelijke training: {verslag}", flush=True)


def voorspel_lus():
    time.sleep(5)
    while True:
        start = time.time()
        try:
            v = maak_voorspelling()
            VOORSPELLING.update(waarde=v, moment=time.time(), fout=None, duur=round(time.time() - start, 1))
            print(f"{datetime.now():%H:%M} voorspelling bijgewerkt ({time.time() - start:.1f} s)", flush=True)
        except Exception as e:
            VOORSPELLING["fout"] = f"{type(e).__name__}: {e}"
            print(f"Voorspelling mislukt:\n{traceback.format_exc()}", flush=True)
        # elk kwartier opnieuw (nieuwe metingen); het weer zelf wordt maar elk uur opgehaald
        time.sleep(15 * 60)


def voorspelling_antwoord():
    v = VOORSPELLING["waarde"]
    if v is None:
        return {"bezig": True, "fout": VOORSPELLING["fout"]}
    import copy
    v = voorspelling.voeg_bewaarde_toe(db, db_lock, copy.deepcopy(v))
    nu = time.time()
    v["uren"] = [u for u in v["uren"] if nu - 8 * 86400 <= u["ts"] < nu + 8 * 86400]  # per uur: een week terug en vooruit
    with db_lock:
        log = [json.loads(r[0]) for r in db.execute("SELECT waarde FROM leer_log ORDER BY moment")]
    v["leren"] = {"geschiedenis": voorspelling.geschiedenis(db, db_lock, v), "bijsturing": v.pop("bijsturing", {}),
                  "instellingen": v.get("instellingen"), "training": log[-1] if log else None,
                  "trainingen": len(log), "gewisseld": sum(1 for x in log if x.get("gewisseld"))}
    return {**v, "berekend": datetime.fromtimestamp(VOORSPELLING["moment"]).isoformat(), "rekentijd_s": VOORSPELLING["duur"],
            "plaats": None if DEMO else (CFG.get("woonplaats") or None)}


def verrijk_maand(m):
    """Lopende maand: verwachting uit het voorspelmodel (met band) in plaats van 'gemiddelde × dagen'."""
    v = VOORSPELLING["waarde"]
    if not m["lopend"] or not v or v.get("te_weinig"):
        return m
    try:
        mv = voorspelling.maand_verwachting(v, m, lambda s, d: stroom_kosten(s, 0, d), gas_kosten, vast_per_dag, time.time())
    except Exception as e:
        print(f"Maandverwachting mislukt: {e}", flush=True)
        return m
    if mv:
        m["verwachting_simpel"] = m["verwachting"]
        m["verwachting"] = mv["verwachting"]
        m["voorspelling"] = mv
    return m


# ---------------------------------------------------------------- agenda (geheime iCal-link van Google Agenda)
_AGENDA = {"moment": 0, "waarde": None}
AGENDA_DAGEN = 7
WEEKDAGEN_ICAL = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]


def ical_regels(tekst):
    """iCal-tekst -> lijst van (naam, parameters, waarde); lange regels worden weer aan elkaar gezet."""
    regels = []
    for r in tekst.replace("\r\n", "\n").split("\n"):
        if r[:1] in (" ", "\t") and regels:
            regels[-1] += r[1:]
        elif r:
            regels.append(r)
    uit = []
    for r in regels:
        kop, _, waarde = r.partition(":")
        naam, *params = kop.split(";")
        uit.append((naam.upper(), dict(p.split("=", 1) for p in params if "=" in p), waarde))
    return uit


def ical_tijd(waarde, params):
    """-> (datetime in lokale tijd zonder tijdzone, hele_dag)"""
    from zoneinfo import ZoneInfo
    if params.get("VALUE") == "DATE" or len(waarde) == 8:
        return datetime.strptime(waarde[:8], "%Y%m%d"), True
    dt = datetime.strptime(waarde[:15], "%Y%m%dT%H%M%S")
    try:
        if waarde.endswith("Z"):
            dt = dt.replace(tzinfo=ZoneInfo("UTC"))
        elif "TZID" in params:
            dt = dt.replace(tzinfo=ZoneInfo(params["TZID"].strip('"')))
        if dt.tzinfo:
            dt = dt.astimezone().replace(tzinfo=None)  # naar de tijdzone van de Pi
    except Exception:
        pass  # onbekende tijdzone: tijd laten zoals hij is
    return dt, False


def ical_tekst(t):
    return t.replace("\\n", " ").replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\").strip()


def herhalingen(start, regel, van, tot, uitzonderingen):
    """Alle begintijden van een herhalende afspraak (RRULE) tussen van en tot. Ondersteunt de gangbare vormen:
    dagelijks/wekelijks/maandelijks/jaarlijks, INTERVAL, COUNT, UNTIL en BYDAY bij wekelijks."""
    r = dict(d.split("=", 1) for d in regel.split(";") if "=" in d)
    freq, stap = r.get("FREQ"), int(r.get("INTERVAL", 1))
    aantal = int(r["COUNT"]) if "COUNT" in r else None
    eind = ical_tijd(r["UNTIL"], {})[0] if "UNTIL" in r else None
    dagen = [WEEKDAGEN_ICAL.index(d[-2:]) for d in r.get("BYDAY", "").split(",") if d[-2:] in WEEKDAGEN_ICAL]
    uit, n, i = [], 0, 0
    while i < 5000:
        if freq == "DAILY":
            kandidaten = [start + timedelta(days=i * stap)]
        elif freq == "WEEKLY":
            week = start - timedelta(days=start.weekday()) + timedelta(weeks=i * stap)
            kandidaten = [week + timedelta(days=d) for d in sorted(dagen or [start.weekday()])]
            kandidaten = [k for k in kandidaten if k >= start]
        elif freq == "MONTHLY":
            m = start.month - 1 + i * stap
            j, m = start.year + m // 12, m % 12 + 1
            kandidaten = [start.replace(year=j, month=m)] if start.day <= calendar.monthrange(j, m)[1] else []
        elif freq == "YEARLY":
            try:
                kandidaten = [start.replace(year=start.year + i * stap)]
            except ValueError:  # 29 februari
                kandidaten = []
        else:
            return [start] if van <= start < tot else []
        for k in kandidaten:
            if (eind and k > eind) or k >= tot:
                return uit
            n += 1
            if aantal and n > aantal:
                return uit
            if k >= van and k not in uitzonderingen:
                uit.append(k)
        i += 1
    return uit


def lees_agenda(tekst, van, tot):
    """Afspraken uit een iCal-bestand die (deels) tussen van en tot vallen."""
    afspraken, ev, verplaatst = [], None, {}
    for naam, params, waarde in ical_regels(tekst):
        if naam == "BEGIN" and waarde == "VEVENT":
            ev = {"exdate": set()}
        elif naam == "END" and waarde == "VEVENT" and ev is not None:
            if "start" in ev and ev.get("status") != "CANCELLED":
                afspraken.append(ev)
            ev = None
        elif ev is not None:
            if naam == "DTSTART":
                ev["start"], ev["hele_dag"] = ical_tijd(waarde, params)
            elif naam == "DTEND":
                ev["eind"] = ical_tijd(waarde, params)[0]
            elif naam == "SUMMARY":
                ev["titel"] = ical_tekst(waarde)
            elif naam == "LOCATION":
                ev["plek"] = ical_tekst(waarde)
            elif naam == "RRULE":
                ev["rrule"] = waarde
            elif naam == "EXDATE":
                for w in waarde.split(","):
                    ev["exdate"].add(ical_tijd(w, params)[0])
            elif naam == "RECURRENCE-ID":
                ev["vervangt"] = ical_tijd(waarde, params)[0]
            elif naam == "UID":
                ev["uid"] = waarde
            elif naam == "STATUS":
                ev["status"] = waarde
    # losse wijzigingen van één keer uit een reeks (verplaatst of andere titel)
    for ev in afspraken:
        if "vervangt" in ev:
            verplaatst.setdefault(ev.get("uid"), set()).add(ev["vervangt"])
    uit = []
    for ev in afspraken:
        duur_ = (ev.get("eind") or ev["start"] + timedelta(days=1 if ev["hele_dag"] else 0)) - ev["start"]
        if ev.get("rrule") and "vervangt" not in ev:
            uitz = ev["exdate"] | verplaatst.get(ev.get("uid"), set())
            starts = herhalingen(ev["start"], ev["rrule"], van - duur_, tot, uitz)
        else:
            starts = [ev["start"]]
        for st in starts:
            eind = st + duur_
            if st < tot and (eind > van or st >= van):
                uit.append({"start": st.isoformat(), "eind": eind.isoformat(), "hele_dag": ev["hele_dag"],
                            "titel": ev.get("titel") or "(geen titel)", "plek": ev.get("plek")})
    return sorted(uit, key=lambda a: (a["start"], not a["hele_dag"]))


def demo_agenda():
    v = datetime.combine(date.today(), datetime.min.time())
    a = lambda d, u, m, titel, duur_=1, plek=None: {"start": (v + timedelta(days=d, hours=u, minutes=m)).isoformat(),
        "eind": (v + timedelta(days=d, hours=u + duur_, minutes=m)).isoformat(), "hele_dag": False, "titel": titel, "plek": plek}
    return {"demo": True, "afspraken": [
        a(0, 19, 30, "Ouderavond school", 2, "Basisschool"), a(1, 16, 0, "Zwemles"), a(2, 8, 30, "Tandarts"),
        {"start": (v + timedelta(days=3)).isoformat(), "eind": (v + timedelta(days=4)).isoformat(), "hele_dag": True,
         "titel": "Oma jarig", "plek": None},
        a(3, 18, 0, "Etentje bij de buren", 3), a(5, 10, 0, "Voetbal", 2, "Sportpark")]}


def agenda():
    links = CFG.get("agenda_links") or []
    if isinstance(links, str):
        links = [links]
    links = [l.strip() for l in links if l and l.strip()]
    if not links:
        return demo_agenda() if DEMO else {"geen_link": True}
    if _AGENDA["waarde"] and time.time() - _AGENDA["moment"] < 900:
        return _AGENDA["waarde"]
    van = datetime.combine(date.today(), datetime.min.time())
    tot = van + timedelta(days=AGENDA_DAGEN)
    afspraken, fouten = [], []
    for i, link in enumerate(links):
        try:
            req = urllib.request.Request(link.replace("webcal://", "https://", 1), headers={"User-Agent": "thuis-dashboard"})
            with urllib.request.urlopen(req, timeout=20) as r:
                afspraken += lees_agenda(r.read().decode("utf-8", errors="replace"), van, tot)
        except Exception as e:
            fouten.append(f"agenda {i + 1}: {type(e).__name__}")  # de link zelf niet tonen: die is geheim
    if fouten and not afspraken and _AGENDA["waarde"]:
        return {**_AGENDA["waarde"], "oud": True}
    w = {"afspraken": sorted(afspraken, key=lambda a: (a["start"], not a["hele_dag"])), "fouten": fouten}
    if not fouten:
        _AGENDA.update(moment=time.time(), waarde=w)
    return w


def zet_agenda_link(link):
    link = link.strip()
    if not link.startswith(("https://", "webcal://")):
        raise ValueError("dit lijkt geen agenda-link: hij moet beginnen met webcal:// of https://")
    CFG["agenda_links"] = [link]
    with open(CONFIG_PAD, encoding="utf-8") as f:
        bestand = json.load(f)
    bestand["agenda_links"] = CFG["agenda_links"]
    with open(CONFIG_PAD + ".tmp", "w", encoding="utf-8") as f:
        json.dump(bestand, f, indent=2, ensure_ascii=False)
    os.replace(CONFIG_PAD + ".tmp", CONFIG_PAD)
    _AGENDA.update(moment=0, waarde=None)
    return agenda()


# ---------------------------------------------------------------- webserver
HTML = "text/html; charset=utf-8"
MAX_UPLOAD = 100 * 1024 * 1024  # meer past niet goed in het geheugen van de Pi
PAGINAS = {  # adres -> (bestand, soort)
    "/": ("index.html", HTML), "/index.html": ("index.html", HTML),  # homepage met tegels
    "/energie": ("energie.html", HTML),                               # volledig energie-overzicht
    "/pi": ("pi.html", HTML),                                         # gezondheid van de Pi
    "/portefeuille": ("portefeuille.html", HTML),                     # beleggingen bij Degiro
    "/stijl.css": ("stijl.css", "text/css; charset=utf-8"),
}


class Handler(BaseHTTPRequestHandler):
    def stuur(self, code, type_, body, koppen=()):
        self.send_response(code)
        self.send_header("Content-Type", type_)
        self.send_header("Cache-Control", "no-store")
        for naam, waarde in koppen:
            self.send_header(naam, waarde)
        self.end_headers()
        self.wfile.write(body)

    def json(self, obj, code=200, koppen=()):
        self.stuur(code, "application/json", json.dumps(obj).encode(), koppen)

    # ---- pincode van de portefeuille: de browser bewaart een sessiecode in een cookie
    def sessiecode(self):
        try:
            c = SimpleCookie(self.headers.get("Cookie", "")).get("portefeuille")
        except CookieError:
            return None
        return c.value if c else None

    def sessie(self, code):
        """Antwoord met een nieuwe sessie (of code "" = uitgelogd). Andere sites en scripts kunnen niet bij de cookie."""
        self.json({"ok": True}, koppen=[("Set-Cookie", f"portefeuille={code}; Path=/api/portefeuille; HttpOnly; SameSite=Strict"
                                         + ("" if code else "; Max-Age=0"))])

    def geblokkeerd(self, pad):
        """Alles onder /api/portefeuille vraagt de pincode, behalve de tegel en het inloggen zelf."""
        if not pad.startswith("/api/portefeuille") or pad in ("/api/portefeuille/tegel", "/api/portefeuille/inloggen",
                                                              "/api/portefeuille/pincode", "/api/portefeuille/vergrendelen"):
            return False
        if portefeuille.ontgrendeld(self.sessiecode()):
            return False
        ingesteld = portefeuille.pincode_ingesteld()
        self.json({"ok": False, "pincode": "nodig" if ingesteld else "kiezen", "demo": DEMO,
                   "fout": "De pagina is vergrendeld. Vul je pincode in."}, 401)
        return True

    def do_GET(self):
        try:
            self.verwerk_get()
        except Exception as e:
            # fout niet laten wegvallen: in het logboek zetten en aan het dashboard laten zien
            details = traceback.format_exc()
            print(f"Fout bij {self.path}:\n{details}", flush=True)
            fout = f"{type(e).__name__}: {e}"
            if is_kapot(e):
                herstart(herstellen=True)
                fout = "De database is beschadigd. Het dashboard herstelt zichzelf en start opnieuw: ververs de pagina over een minuut."
            try:
                self.json({"fout": fout, "details": details}, 500)
            except Exception:
                pass

    def verwerk_get(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        if self.geblokkeerd(url.path):
            return
        if url.path in PAGINAS:
            naam, type_ = PAGINAS[url.path]
            with open(os.path.join(MAP, naam), "rb") as f:
                self.stuur(200, type_, f.read())
        elif url.path == "/api/agenda":
            self.json(agenda())
        elif url.path == "/api/weer":
            self.json(weer())
        elif url.path == "/api/voorspelling":
            self.json(voorspelling_antwoord())
        elif url.path == "/api/maand":
            self.json(deze_maand())
        elif url.path == "/api/samenvatting":
            start = time.time()
            antwoord = samenvatting(q.get("maand", [None])[0])
            duur = time.time() - start
            if duur > 5:
                print(f"Let op: samenvatting duurde {duur:.1f} s", flush=True)
            self.json(antwoord)
        elif url.path == "/api/periode":
            try:
                stap = int(q.get("stap", ["0"])[0])
                self.json(periode_overzicht(q.get("soort", ["dag"])[0], stap))
            except ValueError as e:
                self.json({"fout": str(e)}, 400)
        elif url.path == "/api/live":
            self.json(live())
        elif url.path == "/api/versie":
            self.json(versie())
        elif url.path == "/api/gezondheid":
            self.json(gezondheid())
        elif url.path == "/api/portefeuille":
            self.json(portefeuille.overzicht())
        elif url.path == "/api/portefeuille/tegel":
            self.json(portefeuille.tegel())
        else:
            self.stuur(404, "text/plain", b"Niet gevonden")

    def do_POST(self):
        url = urlparse(self.path)
        if int(self.headers.get("Content-Length", 0)) > MAX_UPLOAD:
            self.close_connection = True
            self.json({"ok": False, "fout": "Dit bestand is te groot."}, 413)
            return
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        try:
            if self.geblokkeerd(url.path):
                return
            if url.path == "/api/factuur":
                d = json.loads(body)
                jaar, maand = lees_maand(d["maand"])
                getal = lambda v: float(str(v).replace(",", ".")) if v not in (None, "") else None
                with db_lock:
                    db.execute("INSERT OR REPLACE INTO facturen VALUES (?,?,?)",
                               (f"{jaar}-{maand:02d}", getal(d.get("stroom")), getal(d.get("gas"))))
                    db.commit()
                self.json({"ok": True})
            elif url.path == "/api/tarief":
                d = json.loads(body)
                tarief_opslaan(d["vanaf"], d["stroom"], d["gas"], d["vast"], d["termijn"], d.get("afronden", "nee"))
                self.json({"ok": True})
            elif url.path == "/api/woonplaats":
                w = zet_woonplaats(json.loads(body)["woonplaats"])
                self.json({"ok": "fout" not in w, **w})
            elif url.path == "/api/agenda":
                self.json({"ok": True, **zet_agenda_link(json.loads(body)["link"])})
            elif url.path == "/api/bijwerken":
                self.json({"ok": True, **bijwerken()})
            elif url.path == "/api/updates":
                w = zoek_updates()
                self.json({"ok": w["aantal"] is not None, "aantal": w["aantal"], "dashboard": w["dashboard"]})
            elif url.path == "/api/import":
                start = time.time()
                r = importeer_csv(body.decode("utf-8", errors="replace"))
                print(f"CSV ingelezen: {r['aantal']} standen, {r['van']} t/m {r['tot']}, {r['soort']} ({time.time() - start:.1f} s)")
                self.json({"ok": True, **r})
            elif url.path == "/api/portefeuille/inloggen":
                self.sessie(portefeuille.inloggen(json.loads(body).get("pincode")))
            elif url.path == "/api/portefeuille/pincode":
                d = json.loads(body)
                self.sessie(portefeuille.zet_pincode(d.get("nieuw"), d.get("oud")))
            elif url.path == "/api/portefeuille/vergrendelen":
                portefeuille.vergrendel(self.sessiecode())
                self.sessie("")
            elif url.path == "/api/portefeuille/csv":
                # 'gewijzigd' = tijd van het bestand (ms): de dag waarop je de export maakte
                ms = parse_qs(url.query).get("gewijzigd", [None])[0]
                r = portefeuille.importeer(body, min(date.fromtimestamp(int(ms) / 1000), date.today()) if ms else None)
                print(f"Degiro-export ingelezen: {r['soort']}, {r['nieuw']} nieuwe regels", flush=True)
                self.json({"ok": True, **r})
            elif url.path == "/api/portefeuille/ophalen":
                self.json({"ok": True, **portefeuille.haal_koersen()})
            elif url.path == "/api/portefeuille/koers":
                d = json.loads(body)
                portefeuille.zet_koers(d["isin"], d["koers"], d.get("datum"))
                self.json({"ok": True})
            elif url.path == "/api/portefeuille/instellingen":
                portefeuille.zet_instellingen(json.loads(body))
                self.json({"ok": True})
            else:
                self.stuur(404, "text/plain", b"Niet gevonden")
        except Exception as e:
            print(f"Fout bij {url.path}: {e}")
            if is_kapot(e):
                herstart(herstellen=True)
            self.json({"ok": False, "fout": str(e)}, 400)

    def do_DELETE(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        if self.geblokkeerd(url.path):
            return
        if url.path == "/api/meterstand" and "ts" in q:
            with db_lock:
                db.execute("DELETE FROM standen WHERE ts = ? AND bron = 'handmatig'", (int(q["ts"][0]),))
                db.commit()
            self.json({"ok": True})
        elif url.path == "/api/factuur" and "maand" in q:
            with db_lock:
                db.execute("DELETE FROM facturen WHERE maand = ?", (q["maand"][0],))
                db.commit()
            self.json({"ok": True})
        elif url.path == "/api/tarief" and "vanaf" in q:
            with db_lock:
                db.execute("DELETE FROM tarieven WHERE vanaf = ?", (q["vanaf"][0],))
                db.commit()
            self.json({"ok": True})
        elif url.path == "/api/portefeuille":
            portefeuille.wis()
            print("Portefeuille gewist", flush=True)
            self.json({"ok": True})
        elif url.path == "/api/csv":
            with db_lock:
                n = db.execute("DELETE FROM standen WHERE bron = 'csv'").rowcount
                db.commit()
            print(f"CSV-gegevens gewist: {n} standen")
            self.json({"ok": True, "aantal": n})
        else:
            self.stuur(404, "text/plain", b"Niet gevonden")

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    portefeuille.start(os.path.join(MAP, "demo_portefeuille.db" if DEMO else "portefeuille.db"), DEMO)
    if DEMO:
        maak_demo_data()
    else:
        threading.Thread(target=verzamel_lus, daemon=True).start()
        threading.Thread(target=backup_lus, daemon=True).start()
    laad_pi_historie()
    threading.Thread(target=portefeuille.koers_lus, daemon=True).start()
    threading.Thread(target=gezondheid_lus, daemon=True).start()
    threading.Thread(target=updates_lus, daemon=True).start()
    threading.Thread(target=voorspel_lus, daemon=True).start()
    poort = CFG.get("poort", 8080)
    print(f"Dashboard draait op http://localhost:{poort}  (stoppen: Ctrl+C)")
    ThreadingHTTPServer(("0.0.0.0", poort), Handler).serve_forever()
