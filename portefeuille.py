"""
Degiro-portefeuille: CSV-exports van Degiro inlezen, bewaren en doorrekenen.

- Drie exports worden vanzelf herkend: Transacties, Rekeningoverzicht en Portefeuille.
- Alles staat in een eigen database (portefeuille.db), los van de energiemetingen en nooit in git.
- Koersen komen automatisch van Yahoo Finance (gratis, zonder account). Alleen de codes van je fondsen gaan daarheen.
- De pagina zit achter een pincode. Vergeten? Op de Pi: python3 portefeuille.py --pincode-wissen
- Opnieuw uploaden mag altijd: regels die er al zijn, worden niet dubbel geteld.

Alleen standaard Python nodig.
"""
import csv
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from urllib.parse import quote

MAX_CSV = 10 * 1024 * 1024  # een export is normaal kleiner dan 1 MB
KOERS_OUD_DAGEN = 7         # daarna waarschuwt de pagina dat een koers oud is

STANDAARD = {
    "categorieen": {},      # isin -> naam van de categorie
    "doelen": {},           # naam van de categorie -> {"doel": procent, "max": true = niet meer dan dit}
    "geboortejaar": None,
    "doelleeftijd": 60,
    "rendement": 7.0,       # verwacht rendement per jaar (%) voor de prognose
    "scenarios": [100, 200, 250],  # inleg per maand
    "maandinleg": None,     # streefbedrag per maand
    "auto_koersen": True,   # koersen zelf ophalen
    "codes": {},            # isin -> Yahoo-code, alleen als het zoeken op ISIN niet lukt
}

_slot = threading.Lock()
_pad = None
_demo = False


# ---------------------------------------------------------------- opslag
def start(pad, demo=False):
    """Kies het databasebestand; in demo-modus wordt het gevuld met verzonnen gegevens."""
    global _pad, _demo
    _pad, _demo = pad, demo
    if demo:
        if os.path.exists(pad):
            os.remove(pad)
        _vul_demo()


@contextmanager
def _database():
    """Open de database, bewaar alles of niets. Fouten hier mogen de energiedatabase nooit laten herstellen."""
    with _slot:
        db = None
        try:
            db = sqlite3.connect(_pad)
            _maak_tabellen(db)
            yield db
            db.commit()
        except sqlite3.DatabaseError as e:
            if db:
                db.close()
                db = None
            if "malformed" in str(e) or "not a database" in str(e):
                os.replace(_pad, _pad[:-3] + f".kapot-{datetime.now():%Y%m%d-%H%M%S}.db")
                raise RuntimeError("Het bestand met je portefeuille was beschadigd en is opzij gezet. "
                                   "Upload je CSV's opnieuw en vul je instellingen opnieuw in.") from None
            raise RuntimeError(f"Opslag van de portefeuille: {e}") from None
        finally:
            if db:
                db.close()  # niet bewaarde wijzigingen vervallen


def _maak_tabellen(db):
    db.execute("""CREATE TABLE IF NOT EXISTS transacties (
        sleutel TEXT PRIMARY KEY, moment TEXT, product TEXT, isin TEXT,
        aantal REAL,             -- negatief = verkocht
        waarde REAL,             -- EUR zonder kosten, altijd positief
        totaal REAL              -- EUR met kosten, altijd positief
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS rekening (
        sleutel TEXT PRIMARY KEY, moment TEXT, plek INTEGER,  -- plek = regel in de export (0 = nieuwste)
        omschrijving TEXT, valuta TEXT, bedrag REAL, saldo_valuta TEXT, saldo REAL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS koersen (
        isin TEXT PRIMARY KEY, koers REAL, datum TEXT, bron TEXT,  -- bron: auto / csv / handmatig
        aantal REAL              -- aantal volgens de Portefeuille-export
    )""")
    if "aantal_datum" not in [r[1] for r in db.execute("PRAGMA table_info(koersen)")]:
        # dag van die export: de koers kan daarna nog veranderen, het aantal niet
        db.execute("ALTER TABLE koersen ADD COLUMN aantal_datum TEXT")
        db.execute("UPDATE koersen SET aantal_datum = datum WHERE aantal IS NOT NULL")
    db.execute("CREATE TABLE IF NOT EXISTS overig (naam TEXT PRIMARY KEY, waarde TEXT)")
    if "vorige" not in [r[1] for r in db.execute("PRAGMA table_info(koersen)")]:
        # alleen bij automatische koersen: het tijdstip van de koers en de slotkoers van de handelsdag ervoor
        db.execute("ALTER TABLE koersen ADD COLUMN moment TEXT")
        db.execute("ALTER TABLE koersen ADD COLUMN vorige REAL")
        db.execute("DELETE FROM overig WHERE naam = 'ophalen'")  # dan haalt koers_lus ze meteen op


def _lees(db, naam, standaard=None):
    r = db.execute("SELECT waarde FROM overig WHERE naam = ?", (naam,)).fetchone()
    return json.loads(r[0]) if r else standaard


def _bewaar(db, naam, waarde):
    db.execute("INSERT OR REPLACE INTO overig VALUES (?,?)", (naam, json.dumps(waarde)))


# ---------------------------------------------------------------- pincode
SESSIE_DUUR = 30 * 60   # na een half uur niets doen moet de pincode opnieuw
POGINGEN = 5            # zo vaak fout, dan even wachten
WACHTTIJD = 5 * 60
_sessies = {}           # code in de cookie -> geldig tot; na een herstart moet iedereen opnieuw inloggen
_fout = {"aantal": 0, "wacht_tot": 0}
_pin_slot = threading.Lock()


def _hash(pin, zout):
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(zout), 200_000).hex()


def pincode_ingesteld():
    with _database() as db:
        return _lees(db, "pincode") is not None


def _controleer_pin(pin):
    """Geeft een fout bij een verkeerde pincode. Alleen aanroepen met _pin_slot vast, zodat pogingen niet tegelijk kunnen."""
    rest = _fout["wacht_tot"] - time.monotonic()
    if rest > 0:
        raise ValueError(f"Te vaak fout. Probeer het over {int(rest // 60) + 1} minuten opnieuw.")
    with _database() as db:
        bewaard = _lees(db, "pincode")
    if not bewaard or not hmac.compare_digest(_hash(str(pin), bewaard["zout"]), bewaard["hash"]):
        _fout["aantal"] += 1
        if _fout["aantal"] >= POGINGEN:
            _fout.update(aantal=0, wacht_tot=time.monotonic() + WACHTTIJD)
        raise ValueError("Verkeerde pincode.")
    _fout["aantal"] = 0


def _nieuwe_sessie():
    code = secrets.token_urlsafe(32)
    _sessies[code] = time.monotonic() + SESSIE_DUUR
    return code


def inloggen(pin):
    with _pin_slot:
        _controleer_pin(pin)
        return _nieuwe_sessie()


def zet_pincode(nieuw, oud=None):
    """Stel de pincode in, of wijzig hem (dan is de oude nodig). Alle andere apparaten worden uitgelogd."""
    nieuw = str(nieuw or "").strip()
    if not re.fullmatch(r"[0-9]{4,12}", nieuw):
        raise ValueError("Kies een pincode van 4 tot 12 cijfers.")
    with _pin_slot:
        if pincode_ingesteld():
            _controleer_pin(oud or "")
        zout = secrets.token_hex(16)
        with _database() as db:
            _bewaar(db, "pincode", {"zout": zout, "hash": _hash(nieuw, zout)})
        _sessies.clear()
        return _nieuwe_sessie()


def ontgrendeld(code):
    """Is deze sessie nog geldig? Elke aanroep verlengt hem."""
    with _pin_slot:
        nu = time.monotonic()
        for oud in [c for c, tot in _sessies.items() if tot < nu]:
            del _sessies[oud]
        if code not in _sessies:
            return False
        _sessies[code] = nu + SESSIE_DUUR
        return True


def vergrendel(code):
    with _pin_slot:
        _sessies.pop(code, None)


# ---------------------------------------------------------------- CSV lezen
def getal(s):
    """'1.234,56', '1234,56' en '1234.56' worden allemaal 1234.56; leeg wordt None."""
    s = re.sub(r"[^\d.,+-]", "", str(s if s is not None else ""))
    if not re.search(r"\d", s):
        return None
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".") if s.rfind(",") > s.rfind(".") else s.replace(",", "")
    else:
        s = s.replace(",", ".")
    return float(s)


def _moment(datum, tijd="00:00"):
    return datetime.strptime(f"{datum.strip()} {tijd.strip() or '00:00'}", "%d-%m-%Y %H:%M").isoformat(timespec="minutes")


def _tekst(ruw):
    try:
        return ruw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return ruw.decode("cp1252", errors="replace")


def _kolom(kop, *namen, verplicht=True):
    for naam in namen:
        for i, k in enumerate(kop):
            if k == naam or k.startswith(naam + " "):
                return i
    if verplicht:
        raise ValueError(f"De kolom '{namen[0]}' ontbreekt in dit bestand.")
    return None


def _uniek(delen, teller):
    """Sleutel van een regel. Twee gelijke regels in één bestand zijn echt twee regels, dus tel ze mee."""
    basis = "|".join(str(d) for d in delen)
    teller[basis] += 1
    return f"{basis}|{teller[basis]}"


def importeer(ruw, bestandsdatum=None):
    """Lees één Degiro-export (bytes). bestandsdatum = dag van de export, gebruikt als datum van de koersen."""
    if len(ruw) > MAX_CSV:
        raise ValueError("Dit bestand is te groot voor een Degiro-export.")
    tekst = _tekst(ruw)
    eerste = tekst.split("\n", 1)[0]
    rijen = list(csv.reader(io.StringIO(tekst), delimiter=";" if eerste.count(";") > eerste.count(",") else ","))
    rijen = [r for r in rijen if any(v.strip() for v in r)]
    if not rijen:
        raise ValueError("Dit bestand is leeg.")
    kop = [k.strip().lower() for k in rijen[0]]
    rijen = [r + [""] * (len(kop) - len(r)) for r in rijen[1:]]
    if "mutatie" in kop and "saldo" in kop:
        soort, lezer = "Rekeningoverzicht", _lees_rekening
    elif "slotkoers" in kop:
        soort, lezer = "Portefeuille", _lees_portefeuille
    elif "aantal" in kop and "koers" in kop and "isin" in kop:
        soort, lezer = "Transacties", _lees_transacties
    else:
        raise ValueError("Dit lijkt geen Degiro-export. Kies Transacties, Rekeningoverzicht of Portefeuille, als CSV in het Nederlands.")
    dag = (bestandsdatum or date.today()).isoformat()
    with _database() as db:
        r = lezer(db, kop, rijen, dag)
        uploads = _lees(db, "uploads", {})
        uploads[soort] = {"moment": datetime.now().isoformat(timespec="minutes"), "tot": r["tot"]}
        _bewaar(db, "uploads", uploads)
    return {"soort": soort, **r}


def _lees_transacties(db, kop, rijen, dag):
    k = {n: _kolom(kop, n) for n in ("datum", "tijd", "product", "isin", "aantal", "koers")}
    k_waarde, k_totaal = _kolom(kop, "waarde eur", "waarde"), _kolom(kop, "totaal eur", "totaal")
    teller, nieuw, tot = Counter(), 0, None
    for r in rijen:
        aantal, waarde = getal(r[k["aantal"]]), getal(r[k_waarde])
        if not aantal or waarde is None:
            continue
        totaal = getal(r[k_totaal])
        moment = _moment(r[k["datum"]], r[k["tijd"]])
        # de productnaam telt niet mee: die schrijft Degiro niet in elke export hetzelfde
        sleutel = _uniek((moment, r[k["isin"]], aantal, getal(r[k["koers"]])), teller)
        nieuw += not db.execute("SELECT 1 FROM transacties WHERE sleutel = ?", (sleutel,)).fetchone()
        db.execute("INSERT OR REPLACE INTO transacties VALUES (?,?,?,?,?,?,?)",
                   (sleutel, moment, r[k["product"]].strip(), r[k["isin"]].strip(), aantal, abs(waarde),
                    abs(totaal if totaal is not None else waarde)))
        tot = max(tot or moment, moment)
    if tot is None:
        raise ValueError("Er staan geen transacties in dit bestand.")
    return {"aantal": len(rijen), "nieuw": nieuw, "tot": tot[:10]}


def _lees_rekening(db, kop, rijen, dag):
    k = {n: _kolom(kop, n) for n in ("datum", "tijd", "valutadatum", "isin", "omschrijving", "mutatie", "saldo")}
    teller, nieuw, tot = Counter(), 0, None
    for plek, r in enumerate(rijen):
        if not r[k["datum"]].strip():
            continue  # vervolgregel van een lange omschrijving
        moment = _moment(r[k["datum"]], r[k["tijd"]])
        valuta, bedrag = r[k["mutatie"]].strip(), getal(r[k["mutatie"] + 1])
        sv, saldo = r[k["saldo"]].strip(), getal(r[k["saldo"] + 1])
        omschrijving = r[k["omschrijving"]].strip()
        sleutel = _uniek((moment, omschrijving, valuta, bedrag, sv, saldo), teller)
        nieuw += not db.execute("SELECT 1 FROM rekening WHERE sleutel = ?", (sleutel,)).fetchone()
        db.execute("INSERT OR REPLACE INTO rekening VALUES (?,?,?,?,?,?,?,?)",
                   (sleutel, moment, plek, omschrijving, valuta, bedrag, sv, saldo))
        tot = max(tot or moment, moment)
    if tot is None:
        raise ValueError("Er staan geen regels in dit rekeningoverzicht.")
    return {"aantal": len(rijen), "nieuw": nieuw, "tot": tot[:10]}


def _lees_portefeuille(db, kop, rijen, dag):
    k_product, k_isin, k_aantal = _kolom(kop, "product"), _kolom(kop, "symbool/isin", "isin"), _kolom(kop, "aantal")
    k_waarde = _kolom(kop, "waarde in eur", "waarde eur")
    n, geld = 0, None
    db.execute("UPDATE koersen SET aantal = NULL")
    for r in rijen:
        isin, aantal, waarde = r[k_isin].strip(), getal(r[k_aantal]), getal(r[k_waarde])
        if waarde is None:
            continue
        if not isin or not aantal:
            if "cash" in r[k_product].lower():
                geld = (geld or 0) + waarde
            continue
        db.execute("INSERT OR REPLACE INTO koersen (isin, koers, datum, bron, aantal, aantal_datum) VALUES (?,?,?,?,?,?)", (isin, waarde / aantal, dag, "csv", aantal, dag))
        n += 1
    if not n and geld is None:
        raise ValueError("Er staan geen posities in dit bestand.")
    _bewaar(db, "geld", {"bedrag": geld, "datum": dag} if geld is not None else None)
    return {"aantal": n, "nieuw": n, "tot": dag}


# ---------------------------------------------------------------- instellingen en koersen
def zet_koers(isin, koers, datum=None):
    koers = getal(koers)
    if not koers or koers <= 0:
        raise ValueError("Vul een koers in, bijvoorbeeld 123,45.")
    dag = date.fromisoformat(datum) if datum else date.today()
    with _database() as db:
        if not db.execute("SELECT 1 FROM transacties WHERE isin = ?", (isin,)).fetchone():
            raise ValueError("Deze positie is niet bekend.")
        db.execute("""INSERT INTO koersen (isin, koers, datum, bron) VALUES (?,?,?,'handmatig')
                      ON CONFLICT(isin) DO UPDATE SET koers = excluded.koers, datum = excluded.datum, bron = excluded.bron,
                                                      moment = NULL, vorige = NULL""",
                   (isin, koers, dag.isoformat()))


# ---------------------------------------------------------------- koersen ophalen bij Yahoo Finance
YAHOO = "https://query1.finance.yahoo.com"
HOOFDBEURZEN = (".AS", ".DE", ".PA", ".MI")  # grote beurzen in euro, op volgorde van voorkeur
_ophaal_slot = threading.Lock()


def _yahoo(pad):
    if _demo:
        return _demo_yahoo(pad)
    req = urllib.request.Request(YAHOO + pad, headers={"User-Agent": "Mozilla/5.0 (compatible; thuis-dashboard)"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def _yahoo_koers(code):
    """(koers, valuta, moment, vorige slotkoers) van één Yahoo-code. De vorige slotkoers is None als Yahoo hem niet geeft."""
    try:
        r = _yahoo(f"/v8/finance/chart/{quote(code, safe='')}?range=1mo&interval=1d")["chart"]["result"][0]
        m = r["meta"]
        koers, valuta = float(m["regularMarketPrice"]), m["currency"]
        moment = datetime.fromtimestamp(m["regularMarketTime"]).isoformat(timespec="minutes")
    except (KeyError, IndexError, TypeError, ValueError):
        raise ValueError(f"geen koers bij Yahoo voor {code}") from None
    if koers <= 0:
        raise ValueError(f"geen koers bij Yahoo voor {code}")
    try:
        slot = zip(r["timestamp"], r["indicators"]["quote"][0]["close"])
        vorige = [k for t, k in slot if k and date.fromtimestamp(t).isoformat() < moment[:10]][-1]
    except (KeyError, IndexError, TypeError):
        vorige = None
    if valuta in ("GBp", "GBX"):  # Londen rekent in pence
        koers, valuta, vorige = koers / 100, "GBP", vorige and vorige / 100
    return koers, valuta, moment, vorige


def _koers_in_euro(codes, wissel):
    """Eerste code met een verse koers in euro; anders de nieuwste koers, zo nodig omgerekend. Geeft (code, koers, moment, vorige)."""
    gevonden, fout = [], None
    for code in codes:
        try:
            koers, valuta, moment, vorige = _yahoo_koers(code)
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise  # te druk of storing: niet doorgaan met de volgende code
            fout = ValueError(f"Yahoo kent {code} niet")
            continue
        except ValueError as e:
            fout = e
            continue
        if valuta == "EUR" and moment >= (date.today() - timedelta(days=KOERS_OUD_DAGEN)).isoformat():
            return code, koers, moment, vorige
        gevonden.append((code, koers, valuta, moment, vorige))
    if not gevonden:
        raise fout or ValueError("niet gevonden bij Yahoo")
    code, koers, valuta, moment, vorige = max(gevonden, key=lambda g: g[3])
    if valuta == "EUR":
        return code, koers, moment, vorige
    if valuta not in wissel:
        wissel[valuta] = _yahoo_koers(f"EUR{valuta}=X")[0]
    # beide met de wisselkoers van nu: het verschil is dan alleen de beurskoers
    return code, koers / wissel[valuta], moment, vorige and vorige / wissel[valuta]


def _betere_beurs(code, koers, moment, vorige, isin):
    """Yahoo geeft bij een ISIN soms alleen Londen of een beurs waar weinig gebeurt. Dan blijft de koers staan zodra die beurs dicht is.
    Probeer daarom dezelfde code op de grote eurobeurzen. De koers moet erbij in de buurt liggen, anders is het een ander fonds."""
    basis, punt, einde = code.rpartition(".")
    werkdag = date.today() - timedelta(days=1)
    while werkdag.weekday() > 4:
        werkdag -= timedelta(days=1)
    hoofdbeurs = punt + einde in HOOFDBEURZEN
    if not punt or (hoofdbeurs and moment[:10] >= werkdag.isoformat()):
        return code, koers, moment, vorige
    beste = code, koers, moment, vorige
    for beurs in HOOFDBEURZEN:
        if basis + beurs == code:
            continue
        try:
            k, valuta, m, v = _yahoo_koers(basis + beurs)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue
            break  # te druk of storing: houd wat we hebben
        except (OSError, ValueError):
            continue
        if valuta != "EUR" or abs(k / koers - 1) > .1:
            continue
        # vanaf een kleine beurs is dezelfde dag al beter, daarna alleen een nieuwere dag
        nieuwer = m[:10] > beste[2][:10] or (beste[0] == code and not hoofdbeurs and m[:10] == moment[:10])
        if nieuwer:
            beste = basis + beurs, k, m, v
    if beste[0] != code:
        print(f"Koersen: {isin} komt voortaan van {beste[0]} in plaats van {code}", flush=True)
    return beste


def haal_koersen():
    """Haal van elke positie de nieuwste koers op. Lukt er één niet, dan blijft de oude koers staan."""
    with _ophaal_slot:
        with _database() as db:
            inst = {**STANDAARD, **_lees(db, "instellingen", {})}
            posities = [p["isin"] for p in _posities(db)]
            bekend = _lees(db, "yahoo_codes", {})
        nieuw, codes, fouten, wissel = {}, {}, {}, {}
        for isin in posities:
            eigen = inst["codes"].get(isin)
            try:
                try:
                    if not eigen and isin not in bekend:
                        raise ValueError
                    code, *koers = _koers_in_euro([eigen or bekend[isin]], wissel)
                except ValueError:
                    if eigen:
                        raise
                    # nog geen (goede) code: zoeken op ISIN
                    r = _yahoo(f"/v1/finance/search?q={quote(isin, safe='')}&quotesCount=8&newsCount=0")
                    gevonden = [q["symbol"] for q in r.get("quotes", []) if q.get("symbol")]
                    if not gevonden:
                        raise ValueError("niet gevonden bij Yahoo, vul zelf een Yahoo-code in") from None
                    code, *koers = _koers_in_euro(gevonden, wissel)
                if not eigen:
                    code, *koers = _betere_beurs(code, *koers, isin)
                nieuw[isin] = koers
                if not eigen:
                    codes[isin] = code
            except urllib.error.HTTPError as e:
                fouten[isin] = "Yahoo laat nu even geen verzoeken toe" if e.code in (401, 403, 429) else f"Yahoo geeft fout {e.code}"
            except OSError:
                fouten[isin] = "Yahoo is niet bereikbaar"
            except (ValueError, AttributeError, TypeError) as e:
                fouten[isin] = str(e) if type(e) is ValueError else "Yahoo gaf een onverwacht antwoord"
        with _database() as db:
            for isin, (koers, moment, vorige) in nieuw.items():
                # nieuwer wint; een koers die je dezelfde dag zelf invulde blijft staan
                db.execute("""INSERT INTO koersen (isin, koers, datum, bron, moment, vorige) VALUES (?,?,?,'auto',?,?)
                              ON CONFLICT(isin) DO UPDATE SET koers = excluded.koers, datum = excluded.datum, bron = 'auto',
                                                              moment = excluded.moment,
                              -- geeft Yahoo geen vorige slotkoers, neem dan onze eigen laatste koers van een eerdere dag
                              vorige = COALESCE(excluded.vorige, CASE WHEN koersen.datum = excluded.datum THEN koersen.vorige
                                  WHEN koersen.datum >= date(excluded.datum, '-7 days') THEN koersen.koers END)
                              WHERE excluded.datum > koersen.datum OR (excluded.datum = koersen.datum AND koersen.bron != 'handmatig')""",
                           (isin, koers, moment[:10], moment, vorige))
            _bewaar(db, "yahoo_codes", {**{i: c for i, c in bekend.items() if i in fouten}, **codes})
            vorige = _lees(db, "ophalen", {})
            _bewaar(db, "ophalen", {"moment": datetime.now().isoformat(timespec="minutes"), "fouten": fouten,
                                    "gelukt": datetime.now().isoformat(timespec="minutes") if nieuw else vorige.get("gelukt")})
        return {"aantal": len(nieuw), "fouten": fouten}


def koers_lus():
    """Elk half uur op werkdagen tussen 9 en 23 uur; daarbuiten alleen als er 12 uur niet is opgehaald (bijvoorbeeld na een stroomstoring)."""
    while True:
        try:
            with _database() as db:
                aan = {**STANDAARD, **_lees(db, "instellingen", {})}["auto_koersen"] and bool(_posities(db))
                moment = _lees(db, "ophalen", {}).get("moment")
            nu = datetime.now()
            uren = (nu - datetime.fromisoformat(moment)).total_seconds() / 3600 if moment else 999
            if aan and (uren >= 12 or (uren >= .45 and nu.weekday() < 5 and 9 <= nu.hour < 23)):
                r = haal_koersen()
                if r["fouten"]:
                    print(f"Koersen: {r['aantal']} opgehaald, {len(r['fouten'])} niet gelukt ({', '.join(sorted(set(r['fouten'].values())))})", flush=True)
        except Exception as e:
            print(f"Koersen ophalen mislukt: {e}", flush=True)
        time.sleep(600)


def zet_instellingen(d):
    def heel(v, laag, hoog, naam):
        v = getal(v)
        if v is None:
            return None
        if not laag <= v <= hoog:
            raise ValueError(f"{naam} moet tussen {laag} en {hoog} liggen.")
        return int(v)

    doelen = {}
    for naam, w in d.get("doelen", {}).items():
        doel = getal(w.get("doel"))
        if naam.strip() and doel is not None:
            if not 0 <= doel <= 100:
                raise ValueError(f"Het doel van {naam} moet tussen 0 en 100% liggen.")
            doelen[naam.strip()[:40]] = {"doel": doel, "max": bool(w.get("max"))}
    som = sum(w["doel"] for w in doelen.values())
    if som > 100.01:
        raise ValueError(f"Je doelen zijn samen {som:g}%. Dat kan niet meer dan 100% zijn.")
    rendement = getal(d.get("rendement"))
    if rendement is not None and not -20 <= rendement <= 30:
        raise ValueError("Het rendement moet tussen -20 en 30% liggen.")
    codes = {i: c.strip().upper() for i, c in d.get("codes", {}).items() if c.strip()}
    for c in codes.values():
        if not re.fullmatch(r"[A-Z0-9.=^-]{1,20}", c):
            raise ValueError(f"'{c}' is geen Yahoo-code. Een code ziet eruit als ABCD.AS.")
    nieuw = {
        "auto_koersen": bool(d.get("auto_koersen", True)), "codes": codes,
        "categorieen": {i: n.strip()[:40] for i, n in d.get("categorieen", {}).items() if n.strip()},
        "doelen": doelen,
        "geboortejaar": heel(d.get("geboortejaar"), 1920, date.today().year, "Je geboortejaar"),
        "doelleeftijd": heel(d.get("doelleeftijd"), 18, 100, "Je doelleeftijd") or STANDAARD["doelleeftijd"],
        "rendement": STANDAARD["rendement"] if rendement is None else rendement,
        "scenarios": sorted({heel(v, 1, 100000, "De inleg per maand") for v in d.get("scenarios", []) if getal(v)})[:3]
                     or STANDAARD["scenarios"],
        "maandinleg": heel(d.get("maandinleg"), 0, 100000, "Je streefbedrag"),
    }
    with _database() as db:
        _bewaar(db, "instellingen", nieuw)


def wis():
    """Wis alle ingelezen gegevens en koersen; de instellingen en de pincode blijven staan."""
    with _database() as db:
        for tabel in ("transacties", "rekening", "koersen"):
            db.execute(f"DELETE FROM {tabel}")
        db.execute("DELETE FROM overig WHERE naam NOT IN ('instellingen', 'pincode')")


# ---------------------------------------------------------------- rekenen
def _is_storting(omschrijving):
    """Geld van of naar je eigen bank. De overboekingen tussen Degiro en flatex tellen niet mee."""
    return bool(re.match(r"(ideal (deposit|storting)|(flatex )?(terug)?storting\b|(flatex )?deposit\b|"
                         r"(processed )?(flatex )?withdrawal\b|sofort (deposit|storting))", omschrijving.lower()))


def jaarrendement(stromen, einddatum, eindwaarde):
    """Gemiddeld rendement per jaar, rekening houdend met wanneer je geld inlegde (XIRR). None als het niet te bepalen is."""
    if not stromen or eindwaarde <= 0 or (einddatum - stromen[0][0]).days < 90:
        return None

    def rest(r):
        return eindwaarde - sum(b * (1 + r) ** ((einddatum - d).days / 365.25) for d, b in stromen)

    laag, hoog = -0.95, 5.0
    if rest(laag) < 0 or rest(hoog) > 0:
        return None
    for _ in range(80):
        midden = (laag + hoog) / 2
        laag, hoog = (midden, hoog) if rest(midden) > 0 else (laag, midden)
    return (laag + hoog) / 2


def _posities(db):
    """Aantallen en gemiddelde aankoopprijs (met kosten) uit de transacties."""
    p = {}
    for moment, product, isin, aantal, waarde, totaal in db.execute(
            "SELECT moment, product, isin, aantal, waarde, totaal FROM transacties ORDER BY moment, aantal DESC"):
        x = p.setdefault(isin, {"isin": isin, "aantal": 0, "kostprijs": 0})
        x["product"] = product
        if aantal > 0:
            x["kostprijs"] += totaal
        elif x["aantal"] > 0:
            x["kostprijs"] *= max(0, 1 + aantal / x["aantal"])  # verkocht: kostprijs daalt naar verhouding
        x["aantal"] = round(x["aantal"] + aantal, 6)
        x["laatste_koers"], x["laatste_datum"] = waarde / abs(aantal), moment[:10]
    return [x for x in p.values() if x["aantal"] > 0]


def _groei(begin, inleg, rendement, jaren):
    """Waarde aan het begin en na elk jaar, met maandelijkse inleg."""
    r, uit, w = rendement / 100 / 12, [round(begin)], begin
    for _ in range(jaren):
        for _ in range(12):
            w = w * (1 + r) + inleg
        uit.append(round(w))
    return uit


def overzicht():
    with _database() as db:
        inst = {**STANDAARD, **_lees(db, "instellingen", {})}
        uploads, geld = _lees(db, "uploads", {}), _lees(db, "geld")
        posities = _posities(db)
        koersen = {r[0]: r[1:] for r in db.execute("SELECT isin, koers, datum, bron, aantal, aantal_datum, moment, vorige FROM koersen")}
        laatste = dict(db.execute("SELECT isin, substr(MAX(moment), 1, 10) FROM transacties GROUP BY isin"))
        ophalen, codes = _lees(db, "ophalen", {}), _lees(db, "yahoo_codes", {})
        saldo = db.execute("""SELECT saldo, moment FROM rekening WHERE saldo_valuta = 'EUR' AND saldo IS NOT NULL
                              ORDER BY moment DESC, plek LIMIT 1""").fetchone()
        regels = db.execute("""SELECT moment, omschrijving, bedrag FROM rekening
                               WHERE valuta = 'EUR' AND bedrag IS NOT NULL ORDER BY moment""").fetchall()
    vandaag = date.today()
    basis = {"demo": _demo, "instellingen": inst, "uploads": uploads, "ophalen": ophalen}
    if not posities and not saldo:
        return {**basis, "leeg": True}

    let_op = []
    for p in posities:
        k = koersen.get(p["isin"])
        # de nieuwste koers telt; zonder koers is de laatste aankoop het beste wat we weten
        if k and k[1] >= p["laatste_datum"]:
            p["koers"], p["koers_datum"], p["koers_bron"], p["koers_moment"], p["vorige_koers"] = *k[:3], *k[5:]
        else:
            p["koers"], p["koers_datum"], p["koers_bron"] = p["laatste_koers"], p["laatste_datum"], "transactie"
            p["koers_moment"] = p["vorige_koers"] = None
        if k and k[3] is not None and abs(k[3] - p["aantal"]) > 1e-4 and k[4] >= p["laatste_datum"]:
            let_op.append(f"{p['product']}: {p['aantal']:g} stuks volgens je transacties, maar {k[3]:g} volgens de "
                          "Portefeuille-export. Upload een nieuwe Transacties-export vanaf je eerste aankoop.")
        p["waarde"] = p["aantal"] * p["koers"]
        p["gem_aankoop"] = p["kostprijs"] / p["aantal"]
        p["winst"] = p["waarde"] - p["kostprijs"]
        p["winst_pct"] = p["winst"] / p["kostprijs"] * 100 if p["kostprijs"] else None
        p["oud"] = (vandaag - date.fromisoformat(p["koers_datum"])).days > KOERS_OUD_DAGEN
        p["categorie"] = inst["categorieen"].get(p["isin"]) or p["product"].title()[:40]
        p["code"] = inst["codes"].get(p["isin"]) or codes.get(p["isin"])
        p["ophaalfout"] = ophalen.get("fouten", {}).get(p["isin"]) if inst["auto_koersen"] else None
        del p["laatste_koers"], p["laatste_datum"]
    posities.sort(key=lambda p: -p["waarde"])
    missend = set(koersen) - {p["isin"] for p in posities}
    if any(koersen[i][3] and koersen[i][4] > laatste.get(i, "") for i in missend):
        let_op.append("In je Portefeuille-export staan posities die niet in je transacties staan. "
                      "Upload een nieuwe Transacties-export vanaf je eerste aankoop.")

    cash = saldo[0] if saldo else 0
    if geld and (not saldo or geld["datum"] >= saldo[1][:10]):
        cash = geld["bedrag"]
    belegd = sum(p["waarde"] for p in posities)
    totaal = belegd + cash

    # een iDEAL-reservering staat er dubbel in (plus en min); wat overblijft is geld dat onderweg is en wel al in het saldo zit
    stromen = [(date.fromisoformat(m[:10]), b) for m, o, b in regels if _is_storting(o)]
    onderweg = [(date.fromisoformat(m[:10]), b) for m, o, b in regels if o.lower().startswith("reservation ideal")]
    rest = round(sum(b for _, b in onderweg), 2)
    if rest:
        stromen.append((onderweg[-1][0], rest))
    stromen.sort()
    ingelegd = sum(b for _, b in stromen)
    peil = max([p["koers_datum"] for p in posities] + ([saldo[1][:10]] if saldo else []))
    irr = jaarrendement(stromen, max(date.fromisoformat(peil), stromen[-1][0]), totaal) if stromen else None
    halfjaar = [b for d, b in stromen if d > vandaag - timedelta(days=183)]
    if posities and not saldo:
        let_op.append("Upload ook je Rekeningoverzicht: daarin staan je stortingen en je vrije saldo.")
    if saldo and not posities:
        let_op.append("Upload ook je Transacties: daarin staan je aankopen.")

    # verdeling per categorie, ten opzichte van wat er belegd is
    groepen = {}
    for p in posities:
        g = groepen.setdefault(p["categorie"], {"naam": p["categorie"], "waarde": 0, "koers": p["koers"]})
        g["waarde"] += p["waarde"]
        g["koers"] = min(g["koers"], p["koers"])
    for naam in inst["doelen"]:
        groepen.setdefault(naam, {"naam": naam, "waarde": 0, "koers": None})
    for g in groepen.values():
        d = inst["doelen"].get(g["naam"], {})
        g["pct"] = g["waarde"] / belegd * 100 if belegd else 0
        g["doel"], g["max"] = d.get("doel"), d.get("max", False)
        # tekort als ook het vrije saldo belegd zou zijn
        g["tekort"] = max(0, g["doel"] / 100 * totaal - g["waarde"]) if g["doel"] is not None and not g["max"] else 0
    verdeling = sorted(groepen.values(), key=lambda g: (-(g["doel"] or 0), -g["waarde"]))

    leeftijd = vandaag.year - inst["geboortejaar"] if inst["geboortejaar"] else None
    jaren = max(1, inst["doelleeftijd"] - leeftijd) if leeftijd is not None and leeftijd < inst["doelleeftijd"] else 15
    return {
        **basis, "leeg": False, "let_op": let_op, "peildatum": peil,
        "totaal": totaal, "belegd": belegd, "cash": cash,
        "ingelegd": ingelegd if stromen else None,
        "rendement": totaal - ingelegd if stromen else None,
        "rendement_pct": (totaal - ingelegd) / ingelegd * 100 if ingelegd > 0 else None,
        "jaarrendement": irr * 100 if irr is not None else None,
        "inleg_per_maand": sum(halfjaar) / 6 if stromen else None,
        "posities": posities, "verdeling": verdeling,
        "prognose": {
            "start": leeftijd if leeftijd is not None else vandaag.year, "leeftijd": leeftijd is not None, "jaren": jaren,
            "lijnen": [{"inleg": i, "waarden": _groei(totaal, i, inst["rendement"], jaren)} for i in [0] + inst["scenarios"]],
        },
    }


def tegel():
    """Voor de homepage, zonder pincode: alleen namen en percentages, nooit bedragen of aantallen."""
    o = overzicht()
    if o["leeg"]:
        return {"leeg": True, "demo": o["demo"]}
    # koers = verandering van alle posities samen op hun laatste handelsdag, tegenover de slotkoers van de dag ervoor.
    # Beurzen zijn niet altijd op dezelfde dagen open: een fonds met een oudere koers telt mee, met zijn datum erbij.
    pos = o["posities"]
    peildatum = max((p["koers_datum"] for p in pos), default=o["peildatum"])
    mee = [p for p in pos if p["vorige_koers"]]
    vorige = sum(p["aantal"] * p["vorige_koers"] for p in mee)
    return {**{k: o[k] for k in ("leeg", "demo", "rendement_pct", "jaarrendement")},
            "koers_pct": (sum(p["waarde"] for p in mee) / vorige - 1) * 100 if vorige else None,
            # per fonds, hoogste eerst; None = nog geen vorige koers bekend
            "fondsen": sorted(({"naam": p["product"], "pct": (p["koers"] / p["vorige_koers"] - 1) * 100 if p in mee else None,
                                "datum": p["koers_datum"] if p["koers_datum"] < peildatum else None} for p in pos),
                              key=lambda f: (f["pct"] is None, -(f["pct"] or 0))),
            "koers_deels": 0 < len(mee) < len(pos),
            "peildatum": peildatum, "peilmoment": max((p["koers_moment"] for p in mee), default=None)}


# ---------------------------------------------------------------- demo
def _demo_yahoo(pad):
    """Nagebootste antwoorden, in dezelfde vorm als Yahoo."""
    if "search" in pad:
        return {"quotes": [{"symbol": "DEMO1.AS" if "XX0000000001" in pad else "DEMO2.DE"}]}
    koers, vorige = (88.40, 87.65) if "DEMO1" in pad else (46.10, 46.15)
    nu = int(time.time())
    return {"chart": {"result": [{"meta": {"currency": "EUR", "regularMarketTime": nu, "regularMarketPrice": koers},
                                  "timestamp": [nu - 86400, nu],
                                  "indicators": {"quote": [{"close": [vorige, koers]}]}}]}}


def _vul_demo():
    """Verzonnen portefeuille, via dezelfde CSV-weg als een echte export."""
    nl = lambda v: f"{v:.2f}".replace(".", ",")
    vandaag = date.today()
    trans, rek, saldo = [], [], 0.0
    fondsen = {"XX0000000001": ("DEMO WERELD AANDELEN ETF", 60), "XX0000000002": ("DEMO OBLIGATIE ETF", 45)}
    for maand in range(36, 0, -1):
        dag = vandaag - timedelta(days=maand * 30)
        d = f"{dag:%d-%m-%Y}"
        saldo += 200
        rek.append([d, "09:00", d, "", "", "iDEAL Deposit", "", "EUR", nl(200), "EUR", nl(saldo), ""])
        isin = "XX0000000002" if maand % 6 == 0 else "XX0000000001"
        naam, prijs = fondsen[isin]
        prijs *= 1 + (36 - maand) * (0.012 if isin.endswith("1") else 0.001)
        n = int((saldo - 1) // prijs) if maand > 2 else 0
        if n:
            saldo -= n * prijs + 1
            trans.append([d, "10:00", naam, isin, "EAM", "XAMS", n, nl(prijs), "EUR", nl(-n * prijs), "EUR", nl(-n * prijs), "", "", "-1,00", nl(-n * prijs - 1), ""])
            rek.append([d, "10:00", d, naam, isin, f"Koop {n} @ {nl(prijs)} EUR", "", "EUR", nl(-n * prijs - 1), "EUR", nl(saldo), ""])

    def bestand(kop, rijen):
        uit = io.StringIO()
        csv.writer(uit).writerows([kop] + rijen[::-1])
        return uit.getvalue().encode()

    importeer(bestand("Datum,Tijd,Product,ISIN,Beurs,Uitvoeringsplaats,Aantal,Koers,,Lokale waarde,,Waarde EUR,Wisselkoers,"
                      "AutoFX Kosten,Transactiekosten en/of kosten van derden EUR,Totaal EUR,Order ID".split(","), trans))
    importeer(bestand("Datum,Tijd,Valutadatum,Product,ISIN,Omschrijving,FX,Mutatie,,Saldo,,Order Id".split(","), rek))
    haal_koersen()
    zet_instellingen({"categorieen": {"XX0000000001": "Aandelen", "XX0000000002": "Obligaties"},
                      "doelen": {"Aandelen": {"doel": 75}, "Obligaties": {"doel": 20}, "Vastgoed": {"doel": 5}},
                      "geboortejaar": vandaag.year - 40, "maandinleg": 200})
    zet_pincode("1234")


if __name__ == "__main__":
    if sys.argv[1:] != ["--pincode-wissen"]:
        sys.exit("Pincode vergeten? python3 portefeuille.py --pincode-wissen")
    start(os.path.join(os.path.dirname(os.path.abspath(__file__)), "portefeuille.db"))
    with _database() as _db:
        _db.execute("DELETE FROM overig WHERE naam = 'pincode'")
    print("Pincode gewist. Open de pagina Portefeuille en kies meteen een nieuwe.")
