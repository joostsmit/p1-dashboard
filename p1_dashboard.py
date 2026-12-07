#!/usr/bin/env python3
"""
P1 Energie Dashboard voor de HomeWizard P1 meter.

- Leest elke paar minuten de meterstanden uit (lokale API v1).
- Slaat ze op in p1_data.db (SQLite).
- Toont een dashboard op http://localhost:8080
- Oudere gegevens: meterstanden invullen of een CSV-export van de HomeWizard app inlezen.

Starten:         python3 p1_dashboard.py
Demo (nep data): python3 p1_dashboard.py --demo

Alleen standaard Python nodig, geen extra pakketten.
"""
import bisect
import calendar
import csv
import io
import json
import math
import os
import random
import shutil
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

MAP = os.path.dirname(os.path.abspath(__file__))
DEMO = "--demo" in sys.argv
DB_PAD = os.path.join(MAP, "demo_data.db" if DEMO else "p1_data.db")
GROTE_GAT = 3 * 3600  # langer dan 3 uur geen meting = waarde is geschat

CONFIG_PAD = os.path.join(MAP, "config.json")
if not os.path.exists(CONFIG_PAD):
    shutil.copy(os.path.join(MAP, "config.voorbeeld.json"), CONFIG_PAD)
    print("config.json aangemaakt uit config.voorbeeld.json: vul je IP-adres en tarieven in en start opnieuw.")
with open(CONFIG_PAD, encoding="utf-8") as f:
    CFG = json.load(f)

db_lock = threading.Lock()
db = sqlite3.connect(DB_PAD, check_same_thread=False)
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
if "bron" not in [r[1] for r in db.execute("PRAGMA table_info(standen)")]:
    db.execute("ALTER TABLE standen ADD COLUMN bron TEXT DEFAULT 'meter'")  # meter / handmatig / csv
db.commit()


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
    return imp, exp, d.get("total_gas_m3")


def opslaan(ts, imp, exp, gas, bron="meter"):
    opslaan_veel([(ts, imp, exp, gas)], bron)


def opslaan_veel(rijen, bron):
    """Sla standen op in één keer. Bestaat een tijdstip al, dan worden alleen lege velden aangevuld."""
    with db_lock:
        db.executemany(
            """INSERT INTO standen (ts, import_kwh, export_kwh, gas_m3, bron) VALUES (?,?,?,?,?)
               ON CONFLICT(ts) DO UPDATE SET
                 import_kwh = COALESCE(excluded.import_kwh, import_kwh),
                 export_kwh = COALESCE(excluded.export_kwh, export_kwh),
                 gas_m3     = COALESCE(excluded.gas_m3, gas_m3)""",
            [(int(t), i, e, g, bron) for t, i, e, g in rijen],
        )
        db.commit()


def verzamel_lus():
    while True:
        try:
            imp, exp, gas = stand_uit_data(lees_meter())
            opslaan(time.time(), imp, exp, gas)
            print(f"{datetime.now():%H:%M} opgeslagen: {imp:.3f} kWh, gas {gas}")
        except Exception as e:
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

    tijd_kol = next((i for i, k in enumerate(kop) if any(w in k for w in ("time", "tijd", "date", "datum"))), 0)
    kolommen = {
        "import": [i for i, k in enumerate(kop) if "import" in k or "afname" in k or "verbruik" in k],
        "export": [i for i, k in enumerate(kop) if "export" in k or "terug" in k],
        "gas": [i for i, k in enumerate(kop) if "gas" in k],
    }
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
        eerste_meter = db.execute("SELECT MIN(ts) FROM standen WHERE bron = 'meter'").fetchone()[0]
    grens = eerste_meter if eerste_meter else float("inf")

    per_ts = {}
    for soort, punten in standen.items():
        for t, v in punten:
            if t < grens:
                per_ts.setdefault(int(t), {})[soort] = v
    opslaan_veel([(t, w.get("import"), w.get("export"), w.get("gas")) for t, w in per_ts.items()], bron="csv")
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


def tarief_opslaan(vanaf, stroom, gas, vast, termijn):
    with db_lock:
        db.execute("INSERT OR REPLACE INTO tarieven VALUES (?,?,?,?,?)",
                   (date.fromisoformat(vanaf).isoformat(), float(stroom), float(gas), float(vast), float(termijn)))
        db.commit()


def importeer_tarieven(rijen, kop, komma):
    """CSV met kolommen: vanaf, stroom, gas, vast, termijn (kolomnamen mogen langer zijn, bijv. stroom_prijs_per_kwh)."""
    def kol(woord):
        for i, k in enumerate(kop):
            if woord in k:
                return i
        raise ValueError(f"kolom '{woord}' ontbreekt in het tarievenbestand")
    i_vanaf, i_s, i_g, i_v, i_t = kol("vanaf"), kol("stroom"), kol("gas"), kol("vast"), kol("termijn")
    n = 0
    for r in rijen:
        vanaf = date.fromtimestamp(lees_tijd(r[i_vanaf])).isoformat()
        tarief_opslaan(vanaf, *(lees_getal(r[i], komma) for i in (i_s, i_g, i_v, i_t)))
        n += 1
    return {"aantal": n, "van": rijen[0][i_vanaf], "tot": rijen[-1][i_vanaf], "soort": {"tarieven": "tariefperiodes"},
            "overgeslagen": 0, "eerste_fout": None, "tarieven": True}


# ---------------------------------------------------------------- demo data
def maak_demo_data():
    with db_lock:
        if db.execute("SELECT COUNT(*) FROM standen").fetchone()[0] > 0:
            return
    print("Demo data aanmaken...")
    random.seed(1)
    start = datetime.combine(date.today() - timedelta(days=12), datetime.min.time())
    nu = datetime.now()
    imp, exp, gas = 12000.0, 0.0, 4500.0
    t, rijen = start, []
    while t <= nu:
        u = t.hour + t.minute / 60
        kw = 0.25 + 0.6 * math.exp(-((u - 8) ** 2) / 2) + 1.2 * math.exp(-((u - 19) ** 2) / 4)
        imp += kw * random.uniform(0.7, 1.3) / 12
        gas += (0.12 if 6 <= u <= 22 else 0.04) * random.uniform(0.6, 1.4) / 12
        rijen.append((int(t.timestamp()), round(imp, 3), round(exp, 3), round(gas, 3), "meter"))
        t += timedelta(minutes=5)
    # handmatige meterstanden aan het begin van eerdere maanden (lijkt op wat de gebruiker invult)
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
                      round(b_gas - dagen * random.uniform(1.6, 2.6), 3), "handmatig"))
    with db_lock:
        db.executemany("INSERT OR REPLACE INTO standen VALUES (?,?,?,?,?)", rijen)
        db.commit()


# ---------------------------------------------------------------- berekeningen
def laad_standen():
    with db_lock:
        rijen = db.execute("SELECT ts, import_kwh, export_kwh, gas_m3 FROM standen ORDER BY ts").fetchall()
    # per kolom een lijst met (tijd, stand), zonder lege waarden
    return {k: ([r[0] for r in rijen if r[k] is not None], [r[k] for r in rijen if r[k] is not None]) for k in (1, 2, 3)}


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
    return v0 + (v1 - v0) * (tijd - t0) / (t1 - t0), (t1 - t0) > GROTE_GAT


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
        rijen = db.execute("SELECT vanaf, stroom, gas, vast, termijn FROM tarieven ORDER BY vanaf").fetchall()
    PERIODEN = [(date.fromisoformat(r[0]), {"stroom": r[1], "gas": r[2], "vast": r[3], "termijn": r[4]}) for r in rijen]


def tarief(d):
    """Tarieven die gelden op dag d: de laatste periode die op of voor d begint, anders config.json."""
    t = {"stroom": CFG["stroom_prijs_per_kwh"], "gas": CFG["gas_prijs_per_m3"],
         "vast": CFG["vaste_kosten_per_maand"], "termijn": CFG["termijnbedrag_per_maand"]}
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
            rij.update(periode(data, t0, min(t0 + 86400, nu)))
            vd = vast_per_dag(d)
            k_vast += vd
            if rij["stroom"] is not None or rij["gas"] is not None:
                ks = stroom_kosten(rij["stroom"], rij["terug"], d)
                kg = gas_kosten(rij["gas"], d)
                k_stroom += ks
                k_gas += kg
                rij["kosten"] = round(ks + kg + vd, 2)
                if d < vandaag:
                    var_totaal += ks + kg
                    dagen_met_data += 1
                    dagen_geschat += rij["geschat"]
            opgeteld += rij["kosten"] if rij["kosten"] is not None else vd
            rij["cumulatief"] = round(opgeteld, 2)
        dagen.append(rij)

    gem_var = var_totaal / dagen_met_data if dagen_met_data else 0
    compleet = dagen_met_data == dagen_in_maand
    verwachting = opgeteld if compleet else gem_var * dagen_in_maand + vast_maand
    som = lambda k: round(sum(r[k] or 0 for r in dagen), 2)
    return {
        "jaar": jaar,
        "maand_nr": maand,
        "lopend": lopend,
        "compleet": compleet,
        "dagen_in_maand": dagen_in_maand,
        "vandaag": vandaag.day if lopend else dagen_in_maand,
        "stroom": som("stroom"),
        "terug": som("terug"),
        "gas": som("gas"),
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
        eerste, laatste = db.execute("SELECT MIN(ts), MAX(ts) FROM standen WHERE bron = 'meter'").fetchone()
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
        "heeft_gas": bool(data[3][0]),
        "eerste_meting": datetime.fromtimestamp(eerste).isoformat() if eerste else None,
        "laatste_meting": datetime.fromtimestamp(laatste).isoformat() if laatste else None,
        "tarieven": {k: CFG[k] for k in ("stroom_prijs_per_kwh", "gas_prijs_per_m3", "vaste_kosten_per_maand", "termijnbedrag_per_maand", "salderen")},
        "perioden": [{"vanaf": v.isoformat(), **t} for v, t in PERIODEN],
        "gisteren": gis,
        "uren": uren,
        "maand": maand_data(data, jaar, maand),
        "maanden": maandoverzicht(data),
        "handmatig": [{"ts": r[0], "datum": date.fromtimestamp(r[0]).isoformat(), "stroom": r[1], "gas": r[2]} for r in handmatig],
        "csv": {"van": date.fromtimestamp(csv_info[0]).isoformat(), "tot": date.fromtimestamp(csv_info[1]).isoformat(),
                "aantal": csv_info[2]} if csv_info[2] else None,
    }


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
    # stop over 1 seconde; systemd start het dashboard dan opnieuw met de nieuwe code
    threading.Timer(1.0, lambda: os._exit(0)).start()
    return {"bijgewerkt": True, "wijzigingen": nieuw.splitlines()}


def live():
    if DEMO:
        return {"vermogen_w": int(random.uniform(250, 1800))}
    try:
        return {"vermogen_w": lees_meter().get("active_power_w")}
    except Exception as e:
        return {"fout": str(e)}


# ---------------------------------------------------------------- webserver
class Handler(BaseHTTPRequestHandler):
    def stuur(self, code, type_, body):
        self.send_response(code)
        self.send_header("Content-Type", type_)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def json(self, obj, code=200):
        self.stuur(code, "application/json", json.dumps(obj).encode())

    def do_GET(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        if url.path in ("/", "/index.html"):
            with open(os.path.join(MAP, "index.html"), "rb") as f:
                self.stuur(200, "text/html; charset=utf-8", f.read())
        elif url.path == "/api/samenvatting":
            self.json(samenvatting(q.get("maand", [None])[0]))
        elif url.path == "/api/live":
            self.json(live())
        elif url.path == "/api/versie":
            self.json(versie())
        else:
            self.stuur(404, "text/plain", b"Niet gevonden")

    def do_POST(self):
        url = urlparse(self.path)
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        try:
            if url.path == "/api/meterstand":
                d = json.loads(body)
                dag = date.fromisoformat(d["datum"])
                stroom = float(d["stroom"]) if d.get("stroom") not in (None, "") else None
                gas = float(d["gas"]) if d.get("gas") not in (None, "") else None
                if stroom is None and gas is None:
                    raise ValueError("vul een stroom- of gasstand in")
                opslaan(ts(dag), stroom, None, gas, bron="handmatig")
                self.json({"ok": True})
            elif url.path == "/api/tarief":
                d = json.loads(body)
                tarief_opslaan(d["vanaf"], d["stroom"], d["gas"], d["vast"], d["termijn"])
                self.json({"ok": True})
            elif url.path == "/api/bijwerken":
                self.json({"ok": True, **bijwerken()})
            elif url.path == "/api/import":
                start = time.time()
                r = importeer_csv(body.decode("utf-8", errors="replace"))
                print(f"CSV ingelezen: {r['aantal']} standen, {r['van']} t/m {r['tot']}, {r['soort']} ({time.time() - start:.1f} s)")
                self.json({"ok": True, **r})
            else:
                self.stuur(404, "text/plain", b"Niet gevonden")
        except Exception as e:
            print(f"Fout bij {url.path}: {e}")
            self.json({"ok": False, "fout": str(e)}, 400)

    def do_DELETE(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        if url.path == "/api/meterstand" and "ts" in q:
            with db_lock:
                db.execute("DELETE FROM standen WHERE ts = ? AND bron = 'handmatig'", (int(q["ts"][0]),))
                db.commit()
            self.json({"ok": True})
        elif url.path == "/api/tarief" and "vanaf" in q:
            with db_lock:
                db.execute("DELETE FROM tarieven WHERE vanaf = ?", (q["vanaf"][0],))
                db.commit()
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
    if DEMO:
        maak_demo_data()
    else:
        threading.Thread(target=verzamel_lus, daemon=True).start()
    poort = CFG.get("poort", 8080)
    print(f"Dashboard draait op http://localhost:{poort}  (stoppen: Ctrl+C)")
    ThreadingHTTPServer(("0.0.0.0", poort), Handler).serve_forever()
