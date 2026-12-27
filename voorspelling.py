"""
Voorspelling van stroom- en gasverbruik op basis van het weer en patronen in je eigen metingen.

Hoe het werkt (alleen standaard Python, licht genoeg voor een Raspberry Pi):
- Per uur wordt het verbruik gemeten (uit de meterstanden) en naast het weer van dat uur gelegd
  (temperatuur, zon, wind van Open-Meteo, KNMI-model).
- Een lineair model (kleinste kwadraten, recente weken tellen zwaarder) leert:
    * het vaste patroon per uur van de dag, apart voor doordeweeks en het weekend
      (douchen, koken, wasmachine, sluipverbruik);
    * het eigen ritme per weekdag (bijv. op zondag sporten en douchen), feestdagen tellen als zondag,
      en wat er anders is in de schoolvakanties (regio Noord);
    * hoeveel extra er gestookt wordt als het kouder is dan de "stookgrens", apart voor nacht,
      ochtend, dag en avond (thermostaatprogramma), met de wind erbij;
    * hoeveel meer licht er brandt als het donker is, en wat de zon doet.
  De stookgrens zelf wordt ook uit je gegevens gehaald.
- De onzekerheid (de band om de voorspelling) komt uit hoe vaak het model er in het verleden naast zat,
  plus hoe onzeker de weersverwachting is (hoe verder weg, hoe onzekerder).
- Elke voorspelling voor morgen wordt bewaard, zodat je later ziet wat er voorspeld was en wat het echt werd.
"""
import math
import time
from datetime import date, datetime, timedelta

UUR = 3600
DAG = 86400
Z80 = 1.2816            # 80% van de dagen valt binnen de band
HALFWAARDE_DAGEN = 45   # een meting van 45 dagen geleden telt half zo zwaar als een van vandaag
TRAIN_DAGEN = 365
MIN_UREN = 72           # minder dan 3 dagen aan uurmetingen: nog geen voorspelling
TERUG_DAGEN = 28        # zoveel dagen terug "voorspeld vs echt" (en om van eigen fouten te leren)
VOORUIT_DAGEN = 7
TRAAGHEID_UUR = 8       # het huis reageert vertraagd op de buitentemperatuur

# Normale etmaaltemperatuur per maand, KNMI De Kooy 1991-2020 (ongeveer), voor dagen zonder weersverwachting
NORMAAL_TEMP = [3.9, 3.9, 5.9, 8.7, 12.2, 14.9, 17.2, 17.5, 15.1, 11.5, 7.6, 4.8]

GROEPEN = [(0, 6), (6, 10), (10, 17), (17, 24)]  # nacht, ochtend, dag, avond
GROEP_NAMEN = ["nacht", "ochtend", "middag", "avond"]
DAGTYPE = 56      # 7 weekdagen x 4 dagdelen: het eigen ritme per dag (bijv. zondag sporten en douchen)
VAKANTIE = 84     # schoolvakantie x 4 dagdelen
N_KENMERKEN = 88
# Hoe voorzichtig het model is per soort kenmerk (hoger = pas een effect als het vaak terugkomt)
DEMPING = [0.02] * 56 + [0.5] * 28 + [0.3] * 4

# Schoolvakanties regio Noord (Alkmaar), adviesdata van de Rijksoverheid. Elk jaar aanvullen.
SCHOOLVAKANTIES = [
    ("2025-10-18", "2025-10-26"), ("2025-12-20", "2026-01-04"), ("2026-02-21", "2026-03-01"),
    ("2026-04-25", "2026-05-03"), ("2026-07-04", "2026-08-16"),
    ("2026-10-10", "2026-10-18"), ("2026-12-19", "2027-01-03"), ("2027-02-20", "2027-02-28"),
    ("2027-04-24", "2027-05-02"), ("2027-07-10", "2027-08-22"),
    ("2027-10-16", "2027-10-24"), ("2027-12-25", "2028-01-09"), ("2028-02-19", "2028-02-27"),
    ("2028-04-29", "2028-05-07"), ("2028-07-15", "2028-08-27"),
]


def pasen(jaar):
    """Paaszondag (rekenregel van Gauss/Meeus)."""
    a, b, c = jaar % 19, jaar // 100, jaar % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    maand = (h + l - 7 * m + 114) // 31
    return date(jaar, maand, (h + l - 7 * m + 114) % 31 + 1)


_FEESTDAGEN = {}


def feestdag(d):
    """Officiële vrije dag in Nederland? (telt in het model als een zondag)"""
    if d.year not in _FEESTDAGEN:
        p = pasen(d.year)
        koning = date(d.year, 4, 27)
        if koning.weekday() == 6:
            koning = date(d.year, 4, 26)
        dagen = {date(d.year, 1, 1), p, p + timedelta(days=1), koning, p + timedelta(days=39),
                 p + timedelta(days=49), p + timedelta(days=50), date(d.year, 12, 25), date(d.year, 12, 26)}
        if d.year % 5 == 0:
            dagen.add(date(d.year, 5, 5))  # Bevrijdingsdag: vrij in lustrumjaren
        _FEESTDAGEN[d.year] = dagen
    return d in _FEESTDAGEN[d.year]


_VAKANTIES = [(date.fromisoformat(a), date.fromisoformat(b)) for a, b in SCHOOLVAKANTIES]


def schoolvakantie(d):
    return any(a <= d <= b for a, b in _VAKANTIES)


WEEKDAG = ["maandag", "dinsdag", "woensdag", "donderdag", "vrijdag", "zaterdag", "zondag"]


def dagtype(d):
    """0 = maandag ... 6 = zondag; een feestdag telt als zondag."""
    return 6 if feestdag(d) else d.weekday()


def groep(uur):
    for i, (a, b) in enumerate(GROEPEN):
        if a <= uur < b:
            return i
    return 3


# ---------------------------------------------------------------- weer opslaan en ophalen
def maak_tabellen(db):
    db.execute("""CREATE TABLE IF NOT EXISTS weer_uur (
        ts INTEGER PRIMARY KEY,  -- begin van het uur (unix tijd)
        temp REAL,               -- graden C
        straling REAL,           -- zonnestraling W/m2
        wind REAL,               -- km/u
        verwacht INTEGER         -- 1 = verwachting, 0 = gemeten/analyse
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS voorspellingen (
        dag TEXT,                -- JJJJ-MM-DD waarvoor voorspeld
        soort TEXT,              -- stroom / gas
        waarde REAL, laag REAL, hoog REAL,
        gemaakt INTEGER,         -- wanneer (unix tijd), altijd vóór het begin van die dag
        PRIMARY KEY (dag, soort)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS voorspellingen_uur (
        ts INTEGER, soort TEXT, waarde REAL, laag REAL, hoog REAL, gemaakt INTEGER,
        PRIMARY KEY (ts, soort)
    )""")
    kolommen = [r[1] for r in db.execute("PRAGMA table_info(voorspellingen)")]
    for kolom in ("ruw", "sigma_ruw", "echt"):  # voor het leren van eigen fouten
        if kolom not in kolommen:
            db.execute(f"ALTER TABLE voorspellingen ADD COLUMN {kolom} REAL")
    db.execute("CREATE TABLE IF NOT EXISTS leer_status (sleutel TEXT PRIMARY KEY, waarde TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS leer_log (moment INTEGER PRIMARY KEY, waarde TEXT)")
    db.commit()


def weer_url(lat, lon, verleden_dagen):
    return (f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
            "&hourly=temperature_2m,shortwave_radiation,wind_speed_10m"
            f"&past_days={verleden_dagen}&forecast_days=16&timeformat=unixtime&timezone=Europe%2FAmsterdam")


def archief_url(lat, lon, van, tot):
    return (f"https://archive-api.open-meteo.com/v1/archive?latitude={lat}&longitude={lon}"
            f"&start_date={van.isoformat()}&end_date={tot.isoformat()}"
            "&hourly=temperature_2m,shortwave_radiation,wind_speed_10m&timeformat=unixtime&timezone=Europe%2FAmsterdam")


def weer_rijen(antwoord, nu):
    """Open-Meteo antwoord -> [(ts, temp, straling, wind, verwacht)]"""
    u = antwoord.get("hourly", {})
    rijen = []
    for i, t in enumerate(u.get("time", [])):
        temp = u["temperature_2m"][i]
        if temp is None:
            continue
        rijen.append((int(t), temp, u.get("shortwave_radiation", [None] * (i + 1))[i],
                      u.get("wind_speed_10m", [None] * (i + 1))[i], 1 if t > nu else 0))
    return rijen


def bewaar_weer(db, lock, rijen):
    with lock:
        db.executemany("""INSERT INTO weer_uur (ts, temp, straling, wind, verwacht) VALUES (?,?,?,?,?)
            ON CONFLICT(ts) DO UPDATE SET temp=excluded.temp, straling=COALESCE(excluded.straling, straling),
              wind=COALESCE(excluded.wind, wind), verwacht=excluded.verwacht
            WHERE weer_uur.verwacht = 1 OR excluded.verwacht = 0""", rijen)
        db.commit()


def haal_weer(db, lock, haal_json, lat, lon, eerste_meting):
    """Weer ophalen: verleden (voor het leren) en de verwachting. Geeft de bron terug ("KNMI" of "Open-Meteo")."""
    nu = time.time()
    with lock:
        aantal = db.execute("SELECT COUNT(*) FROM weer_uur WHERE verwacht = 0").fetchone()[0]
    verleden = 92 if aantal < 24 * 60 else 3
    try:
        antwoord, bron = haal_json(weer_url(lat, lon, verleden) + "&models=knmi_seamless"), "KNMI"
        if not any(v is not None for v in antwoord.get("hourly", {}).get("shortwave_radiation", [])):
            raise ValueError("geen zonnestraling in KNMI-model")
    except Exception as e:
        print(f"KNMI-weer voor voorspelling niet op te halen ({e}), standaardmodel gebruikt", flush=True)
        antwoord, bron = haal_json(weer_url(lat, lon, verleden)), "Open-Meteo"
    bewaar_weer(db, lock, weer_rijen(antwoord, nu))
    # Metingen van langer geleden (bijv. uit een HomeWizard-export)? Dan eenmalig het weer van toen uit het archief.
    if eerste_meting:
        with lock:
            oudste = db.execute("SELECT MIN(ts) FROM weer_uur WHERE verwacht = 0").fetchone()[0]
        start = max(eerste_meting, nu - TRAIN_DAGEN * DAG)
        if oudste is None or start < oudste - DAG:
            van = date.fromtimestamp(start)
            tot = date.fromtimestamp(oudste) if oudste else date.today() - timedelta(days=6)
            try:
                bewaar_weer(db, lock, weer_rijen(haal_json(archief_url(lat, lon, van, tot)), nu))
            except Exception as e:
                print(f"Weerarchief niet op te halen ({e})", flush=True)
    return bron


def laad_weer(db, lock, van, tot):
    with lock:
        rijen = db.execute("SELECT ts, temp, straling, wind, verwacht FROM weer_uur WHERE ts >= ? AND ts <= ? ORDER BY ts",
                           (int(van), int(tot))).fetchall()
    return {r[0]: {"temp": r[1], "straling": r[2] or 0.0, "wind": r[3] or 0.0, "verwacht": r[4]} for r in rijen}


# ---------------------------------------------------------------- normaal weer (voor dagen verder dan de verwachting)
def normaal_temp(d):
    """Normale etmaaltemperatuur op dag d, vloeiend tussen de maanden in."""
    m = d.month - 1
    midden = date(d.year, d.month, 15)
    if d >= midden:
        a, b = NORMAAL_TEMP[m], NORMAAL_TEMP[(m + 1) % 12]
        f = (d - midden).days / 30.5
    else:
        a, b = NORMAAL_TEMP[m - 1], NORMAAL_TEMP[m]
        f = 1 - (midden - d).days / 30.5
    return a + (b - a) * f


def vul_weer_aan(weer, uren, nu):
    """Uren zonder weer (verder weg dan de verwachting) krijgen 'normaal' weer: normale temperatuur met het
    dagritme van de afgelopen twee weken, de gemiddelde zon en wind per uur van de afgelopen twee weken."""
    recent = [(t, w) for t, w in weer.items() if nu - 14 * DAG <= t <= nu]
    per_uur = {}
    for t, w in recent:
        per_uur.setdefault(datetime.fromtimestamp(t).hour, []).append(w)
    gem = lambda lst, k: sum(x[k] for x in lst) / len(lst) if lst else 0.0
    alle_temp = gem([w for _, w in recent], "temp") if recent else None
    aangevuld = 0
    for t in uren:
        if t in weer:
            continue
        dt = datetime.fromtimestamp(t)
        lst = per_uur.get(dt.hour, [])
        ritme = (gem(lst, "temp") - alle_temp) if lst and alle_temp is not None else 0.0
        weer[t] = {"temp": normaal_temp(dt.date()) + ritme, "straling": gem(lst, "straling"),
                   "wind": gem([w for _, w in recent], "wind") if recent else 15.0, "verwacht": 2}
        aangevuld += 1
    return aangevuld


def gevoelstemp(weer, uren, traagheid=TRAAGHEID_UUR):
    """Buitentemperatuur zoals het huis hem 'voelt': vertraagd (traagheid van muren en vloer)."""
    a = 1 - math.exp(-1 / traagheid)
    uit, vorige, vorige_t = {}, None, None
    for t in uren:
        w = weer.get(t)
        if w is None:
            vorige = None
            continue
        if vorige is None or t - vorige_t > 3 * UUR:
            vorige = w["temp"]
        vorige = vorige + a * (w["temp"] - vorige)
        vorige_t = t
        uit[t] = vorige
    return uit


# ---------------------------------------------------------------- het model
def kenmerken(t, w, teff, grens):
    """Kenmerken van één uur als [(index, waarde)] (meeste zijn 0, dus kort lijstje)."""
    dt = datetime.fromtimestamp(t)
    u = dt.hour
    d = dt.date()
    soort_dag = dagtype(d)
    weekend = soort_dag >= 5
    k = [(u + (24 if weekend else 0), 1.0), (DAGTYPE + soort_dag * 4 + groep(u), 1.0)]
    if schoolvakantie(d):
        k.append((VAKANTIE + groep(u), 1.0))
    if w is not None:
        kou = max(0.0, grens - teff)
        if kou:
            k.append((48 + groep(u), kou))
            k.append((52, kou * w["wind"] / 20))
        donker = max(0.0, 1 - w["straling"] / 150)
        if 16 <= u < 24 and donker:
            k.append((53, donker))
        if 6 <= u < 9 and donker:
            k.append((54, donker))
        if w["straling"]:
            k.append((55, w["straling"] / 500))
    return k


def los_op(A, b):
    """Los A x = b op (A symmetrisch positief definiet) met Cholesky."""
    from operator import mul
    n = len(A)
    L = [[0.0] * n for _ in range(n)]
    for i in range(n):
        Li = L[i]
        for j in range(i + 1):
            Lj = L[j]
            s = A[i][j] - sum(map(mul, Li[:j], Lj[:j]))
            if i == j:
                Li[i] = math.sqrt(max(s, 1e-12))
            else:
                Li[j] = s / Lj[j]
    y = [0.0] * n
    for i in range(n):
        y[i] = (b[i] - sum(map(mul, L[i][:i], y[:i]))) / L[i][i]
    x = [0.0] * n
    for i in reversed(range(n)):
        x[i] = (y[i] - sum(L[k][i] * x[k] for k in range(i + 1, n))) / L[i][i]
    return x


class Sommen:
    """X'WX en X'Wy, bijgehouden met korte kenmerklijstjes (snel, ook op een Pi)."""

    def __init__(self):
        self.A = [[0.0] * N_KENMERKEN for _ in range(N_KENMERKEN)]
        self.b = [0.0] * N_KENMERKEN
        self.n = 0.0

    def voeg_toe(self, k, y, g=1.0):
        for i, xi in k:
            self.b[i] += g * xi * y
            rij = self.A[i]
            for j, xj in k:
                rij[j] += g * xi * xj
        self.n += g

    def min(self, ander):
        s = Sommen()
        s.A = [[a - c for a, c in zip(ra, rc)] for ra, rc in zip(self.A, ander.A)]
        s.b = [a - c for a, c in zip(self.b, ander.b)]
        s.n = self.n - ander.n
        return s

    def oplossen(self):
        # kleine 'ridge': voorkomt rare uitschieters bij kenmerken die (nog) weinig voorkomen
        # (per kenmerk naar verhouding, zodat grote en kleine getallen even zwaar meetellen)
        A = [[v + (DEMPING[i] * v + 1e-9 if i == j else 0.0) for j, v in enumerate(r)] for i, r in enumerate(self.A)]
        # kenmerken die nooit voorkomen: vastzetten op 0
        for i in range(N_KENMERKEN):
            if self.A[i][i] == 0:
                A[i] = [0.0] * N_KENMERKEN
                A[i][i] = 1.0
        return los_op(A, self.b)


def voorspel(c, k):
    return max(0.0, sum(c[i] * x for i, x in k))


def leer(rijen, grens, weer_aan):
    """rijen = [(t, y, w, teff, gewicht)] -> coëfficiënten, sommen"""
    s = Sommen()
    for t, y, w, teff, g in rijen:
        s.voeg_toe(kenmerken(t, w if weer_aan else None, teff, grens), y, g)
    return s.oplossen(), s


def fout(rijen, c, grens, weer_aan):
    tot = gew = 0.0
    for t, y, w, teff, g in rijen:
        tot += g * (y - voorspel(c, kenmerken(t, w if weer_aan else None, teff, grens))) ** 2
        gew += g
    return tot / gew if gew else 0.0


def kies_stookgrens(rijen, weer_aan):
    """De stookgrens (temperatuur waaronder de verwarming aanslaat) die het best bij je gas past.
    Geeft (grens, zeker) terug. Was het de hele tijd koud, dan valt de grens niet te bepalen: dan 16 graden."""
    standaard = 16.0
    if not weer_aan:
        return standaard, False
    fouten = {}
    for grens in [12, 13, 14, 15, 16, 17, 18, 19, 20]:
        c, _ = leer(rijen, grens, True)
        fouten[grens] = fout(rijen, c, grens, True)
    beste = min(fouten, key=fouten.get)
    for grens in [beste - 0.5, beste + 0.5]:
        c, _ = leer(rijen, grens, True)
        fouten[grens] = fout(rijen, c, grens, True)
    beste = min(fouten, key=fouten.get)
    # alleen afwijken van 16 graden als dat echt beter past, en alleen 'zeker' als er genoeg warme uren waren
    if fouten[beste] > 0.99 * fouten[standaard]:
        beste = standaard
    warm = sum(1 for r in rijen if r[3] > beste + 1) / len(rijen)
    return beste, warm >= 0.1


def per_graad(c):
    """Extra verbruik per dag als het een hele dag 1 graad kouder is (onder de stookgrens), bij gemiddelde wind."""
    return sum(c[48 + groep(u)] + c[52] * 0.75 for u in range(24))


# ---------------------------------------------------------------- alles samen
def bereken(uurverbruik, weer, nu, weer_bron=None, instellingen=None):
    """
    uurverbruik(t0, t1) -> {"stroom": kWh of None, "gas": m3 of None, "geschat": bool}
    weer = {ts: {"temp", "straling", "wind", "verwacht"}}
    Geeft alles terug wat het dashboard nodig heeft.
    """
    vandaag = date.fromtimestamp(nu)
    middernacht = datetime.combine(vandaag, datetime.min.time()).timestamp()
    nu_uur = int(nu // UUR * UUR)
    begin = middernacht - TRAIN_DAGEN * DAG
    eind = datetime.combine(vandaag + timedelta(days=VOORUIT_DAGEN + 1), datetime.min.time()).timestamp()
    maand_eind = datetime.combine((vandaag.replace(day=28) + timedelta(days=4)).replace(day=1), datetime.min.time()).timestamp()
    eind = max(eind, maand_eind)

    # alle uren (lokale tijd, zomer/wintertijd gaat goed omdat we in echte seconden stappen)
    uren, t = [], int(begin)
    while t < eind:
        uren.append(t)
        t += UUR

    # gemeten verbruik per uur
    gemeten = {}
    for t in uren:
        if t + UUR > nu:
            break
        v = uurverbruik(t, t + UUR)
        if not v["geschat"]:
            gemeten[t] = v
    if sum(1 for v in gemeten.values() if v["stroom"] is not None) < MIN_UREN:
        return {"te_weinig": True, "uren_gemeten": len(gemeten),
                "uitleg": "Er zijn nog te weinig metingen per uur (minimaal 3 dagen nodig)."}

    weer_aan = sum(1 for t in gemeten if t in weer) >= MIN_UREN
    aangevuld = vul_weer_aan(weer, [t for t in uren if t >= nu_uur], nu) if weer_aan else 0
    inst = {"halfwaarde": HALFWAARDE_DAGEN, "traagheid": TRAAGHEID_UUR, **(instellingen or {})}
    teff = gevoelstemp(weer, uren, inst["traagheid"]) if weer_aan else {}

    def gewicht(t):
        return 0.5 ** ((nu - t) / DAG / inst["halfwaarde"])

    uitkomst = {"weer": weer_aan, "weer_bron": weer_bron if weer_aan else None, "soorten": {}}
    heeft_gas = any(v["gas"] for v in gemeten.values())
    soorten = ["stroom"] + (["gas"] if heeft_gas else [])
    grens, grens_zeker = None, False
    bt_start = middernacht - TERUG_DAGEN * DAG

    for soort in (["gas", "stroom"] if heeft_gas else ["stroom"]):
        rijen = [(t, v[soort], weer.get(t), teff.get(t, 0.0), gewicht(t)) for t, v in gemeten.items()
                 if v[soort] is not None and (not weer_aan or (t in weer and t in teff))]
        if len(rijen) < MIN_UREN:
            continue
        if grens is None:
            # stookgrens bepalen op de laatste 120 dagen (scheelt rekentijd, en het huis/gedrag kan veranderen)
            grens, grens_zeker = kies_stookgrens([r for r in rijen if r[0] > nu - 120 * DAG] or rijen, weer_aan)  # bepaald op gas (of stroom als er geen gas is)
        c, sommen = leer(rijen, grens, weer_aan)

        # "Achteraf": elke dag van de laatste twee weken voorspellen met een model dat díe dag niet kende
        # (zo eerlijk mogelijk zonder de rekentijd van steeds opnieuw leren).
        per_dag_rijen = {}
        for r in rijen:
            if r[0] >= bt_start:
                d = date.fromtimestamp(r[0]).isoformat()
                per_dag_rijen.setdefault(d, []).append(r)
        achteraf = {}
        for d, dr in per_dag_rijen.items():
            s = Sommen()
            for t, y, w, te, g in dr:
                s.voeg_toe(kenmerken(t, w if weer_aan else None, te, grens), y, g)
            cd = sommen.min(s).oplossen() if sommen.n - s.n > MIN_UREN else c
            for t, y, w, te, g in dr:
                achteraf[t] = voorspel(cd, kenmerken(t, w if weer_aan else None, te, grens))

        # Onzekerheid: per uur (per dagdeel) en per dag, uit hoe ver het model ernaast zat
        res_uur = {i: [] for i in range(4)}
        res_dag = {}
        for t, y, w, te, g in rijen:
            if t < nu - 60 * DAG:
                continue
            p = achteraf.get(t)
            if p is None:
                p = voorspel(c, kenmerken(t, w if weer_aan else None, te, grens))
                ruis = 1.15  # binnen de leerdata zit het model er iets te dichtbij: wat ruimer nemen
            else:
                ruis = 1.0
            res_uur[groep(datetime.fromtimestamp(t).hour)].append((y - p) * ruis)
            d = date.fromtimestamp(t).isoformat()
            e = res_dag.setdefault(d, [0.0, 0, ruis])
            e[0] += y - p
            e[1] += 1
        rms = lambda lst: math.sqrt(sum(x * x for x in lst) / len(lst)) if lst else 0.0
        sigma_uur = [rms(res_uur[i]) for i in range(4)]
        volle_dagen = [e[0] * e[2] for e in res_dag.values() if e[1] >= 20]
        sigma_dag = rms(volle_dagen) if len(volle_dagen) >= 3 else math.sqrt(sum(sigma_uur[groep(u)] ** 2 for u in range(24)))

        uitkomst["soorten"][soort] = {
            "c": c, "achteraf": achteraf, "sigma_uur": sigma_uur, "sigma_dag": sigma_dag,
            "per_graad": per_graad(c) if weer_aan else 0.0,
        }

    if "stroom" not in uitkomst["soorten"]:
        return {"te_weinig": True, "uren_gemeten": len(gemeten), "uitleg": "Er zijn nog te weinig metingen per uur."}
    soorten = [s for s in soorten if s in uitkomst["soorten"]]

    # ------------------------------------------------ voorspelling per uur, vanaf het begin van de terugblik
    def sigma_weer_dagen(d):
        """Onzekerheid van de temperatuur (°C, daggemiddelde) d dagen vooruit."""
        if d <= 0:
            return 0.4
        return min(3.2, 0.8 + 0.3 * d)

    uur_rijen = []
    for t in uren:
        if t < bt_start:
            continue
        w = weer.get(t) if weer_aan else None
        rij = {"ts": t, "temp": round(w["temp"], 1) if w else None,
               "normaal_weer": bool(w and w.get("verwacht") == 2)}
        for soort in soorten:
            m = uitkomst["soorten"][soort]
            k = kenmerken(t, w, teff.get(t, 0.0), grens)
            p = voorspel(m["c"], k)
            echt = gemeten.get(t, {}).get(soort) if t + UUR <= nu else None
            sig = m["sigma_uur"][groep(datetime.fromtimestamp(t).hour)]
            rij[soort] = {"voorspeld": round(m["achteraf"].get(t, p), 4), "echt": None if echt is None else round(echt, 4),
                          "laag": round(max(0.0, m["achteraf"].get(t, p) - Z80 * sig), 4),
                          "hoog": round(m["achteraf"].get(t, p) + Z80 * sig, 4), "_p": p}
        uur_rijen.append(rij)

    # ------------------------------------------------ per dag
    dagen = []
    d = date.fromtimestamp(bt_start)
    laatste_dag = date.fromtimestamp(eind - 1)
    per_datum = {}
    for r in uur_rijen:
        per_datum.setdefault(date.fromtimestamp(r["ts"]).isoformat(), []).append(r)
    while d <= laatste_dag:
        key = d.isoformat()
        rs = per_datum.get(key, [])
        vooruit = (d - vandaag).days
        temps = [r["temp"] for r in rs if r["temp"] is not None]
        dag = {"datum": key, "vooruit": vooruit, "temp": round(sum(temps) / len(temps), 1) if temps else None,
               "feestdag": feestdag(d), "vakantie": schoolvakantie(d),
               "normaal_weer": any(r["normaal_weer"] for r in rs)}
        for soort in soorten:
            m = uitkomst["soorten"][soort]
            voorspeld = sum(r[soort]["voorspeld"] if r["ts"] < nu_uur else r[soort]["_p"] for r in rs)
            echt_lst = [r[soort]["echt"] for r in rs if r[soort]["echt"] is not None]
            sig_w = sigma_weer_dagen(vooruit) * m["per_graad"] if weer_aan else 0.0
            sig = math.sqrt(m["sigma_dag"] ** 2 + sig_w ** 2)
            dag[soort] = {"voorspeld": round(voorspeld, 3),
                          "laag": round(max(0.0, voorspeld - Z80 * sig), 3), "hoog": round(voorspeld + Z80 * sig, 3),
                          "echt": round(sum(echt_lst), 3) if rs and len(echt_lst) == len(rs) and vooruit < 0 else None,
                          "sigma": sig, "sigma_weer": sig_w}
        dagen.append(dag)
        d += timedelta(days=1)

    for r in uur_rijen:
        for soort in soorten:
            r[soort].pop("_p", None)

    # ------------------------------------------------ inzichten
    inzicht = {"stookgrens": grens if weer_aan and heeft_gas and grens_zeker else None}
    for soort in soorten:
        m = uitkomst["soorten"][soort]
        verleden = [x for x in dagen if x[soort]["echt"] is not None and x[soort]["voorspeld"] > 0]
        if verleden:
            afw = [abs(x[soort]["echt"] - x[soort]["voorspeld"]) / max(x[soort]["echt"], 1e-6) for x in verleden]
            binnen = sum(1 for x in verleden if x[soort]["laag"] <= x[soort]["echt"] <= x[soort]["hoog"])
            inzicht[soort] = {"gem_afwijking_pct": round(100 * sum(afw) / len(afw)), "_fout": sum(afw) / len(afw),
                              "binnen_band": binnen, "dagen": len(verleden)}
        else:
            inzicht[soort] = {}
        inzicht[soort]["per_graad"] = round(m["per_graad"], 3) if weer_aan else None

    # sluipverbruik: het laagste stroomverbruik dat elke nacht terugkomt (10% laagste uren van de laatste 30 dagen)
    laag = sorted(v["stroom"] for t, v in gemeten.items() if v["stroom"] is not None and t > nu - 30 * DAG)
    if laag:
        inzicht["sluip_w"] = round(laag[len(laag) // 10] * 1000)

    return {"te_weinig": False, "weer": weer_aan, "weer_bron": uitkomst["weer_bron"], "normaal_weer_uren": aangevuld,
            "gemaakt": int(nu), "soorten": soorten, "uren": uur_rijen, "dagen": dagen, "inzicht": inzicht,
            "uren_gemeten": len(gemeten), "instellingen": inst,
            "eerste_meting": min(gemeten) if gemeten else None,
            # wat het model geleerd heeft (voor de pagina met inzichten; niet nodig voor de grafieken)
            "_model": {"grens": grens, "grens_zeker": grens_zeker, "weer": weer_aan,
                       **{s: {"c": uitkomst["soorten"][s]["c"], "per_graad": uitkomst["soorten"][s]["per_graad"]} for s in soorten}}}


# ---------------------------------------------------------------- de maand: verwachting met band
def maand_verwachting(v, m, kosten_stroom, kosten_gas, vast_per_dag, nu):
    """Verwachting voor de rest van de lopende maand, in euro, met een band.
    m = maand uit maand_data (lopend), kosten_*(hoeveelheid, datum) -> euro (zonder vaste kosten)."""
    vandaag = date.fromtimestamp(nu)
    rest = [d for d in v["dagen"] if d["vooruit"] >= 0 and date.fromisoformat(d["datum"]).month == m["maand_nr"]
            and date.fromisoformat(d["datum"]).year == m["jaar"]]
    if not rest:
        return None
    nu_uur = int(nu // UUR * UUR)
    # van vandaag alleen de uren die nog komen (wat al gebruikt is zit in 'tot nu')
    uren_vandaag = [r for r in v["uren"] if date.fromtimestamp(r["ts"]) == vandaag and r["ts"] >= nu_uur]
    dag_cum = {x["dag"]: x["cumulatief"] for x in m["dagen"] if x["cumulatief"] is not None}
    basis = dag_cum.get(vandaag.day, m["tot_nu"])
    punten, cum = [], basis
    ruis_var, weer_sig = 0.0, []
    for d in rest:
        dd = date.fromisoformat(d["datum"])
        if d["vooruit"] == 0:
            s = sum(r["stroom"]["voorspeld"] for r in uren_vandaag)
            g = sum(r["gas"]["voorspeld"] for r in uren_vandaag) if "gas" in d else 0.0
            deel = len(uren_vandaag) / 24
            vast = 0.0  # vaste kosten van vandaag zitten al in 'tot nu'
        else:
            s, g, deel = d["stroom"]["voorspeld"], d["gas"]["voorspeld"] if "gas" in d else 0.0, 1.0
            vast = vast_per_dag(dd)
        ps = kosten_stroom(1.0, dd)
        pg = kosten_gas(1.0, dd)
        cum += kosten_stroom(s, dd) + kosten_gas(g, dd) + vast
        # ruis (niet-weer) is per dag onafhankelijk; weer hangt een paar dagen samen
        rs = math.sqrt(max(0.0, d["stroom"]["sigma"] ** 2 - d["stroom"]["sigma_weer"] ** 2)) * ps
        rg = math.sqrt(max(0.0, d["gas"]["sigma"] ** 2 - d["gas"]["sigma_weer"] ** 2)) * pg if "gas" in d else 0.0
        ruis_var += (rs ** 2 + rg ** 2) * deel
        weer_sig.append((d["stroom"]["sigma_weer"] * ps + (d["gas"]["sigma_weer"] * pg if "gas" in d else 0.0)) * deel)
        # weer: samenhang tussen dagen (een koude periode duurt meestal een paar dagen)
        wv = sum(weer_sig[i] * weer_sig[j] * 0.7 ** abs(i - j) for i in range(len(weer_sig)) for j in range(len(weer_sig)))
        sig = math.sqrt(ruis_var + wv)
        punten.append({"dag": dd.day, "verwacht": round(cum, 2), "laag": round(cum - Z80 * sig, 2), "hoog": round(cum + Z80 * sig, 2),
                       "normaal_weer": d["normaal_weer"]})
    return {"start": {"dag": vandaag.day, "waarde": round(basis, 2)}, "punten": punten,
            "verwachting": punten[-1]["verwacht"], "laag": punten[-1]["laag"], "hoog": punten[-1]["hoog"]}


# ---------------------------------------------------------------- voorspellingen bewaren ("wat was er voorspeld?")
def bewaar_voorspellingen(db, lock, v, nu):
    """Bewaar de voorspelling voor de komende dagen. Een dag wordt telkens overschreven tot hij begint:
    wat blijft staan is dus de voorspelling van de avond ervoor (zonder dat het model die dag al kende)."""
    vandaag = date.fromtimestamp(nu).isoformat()
    morgen_ts = datetime.combine(date.fromtimestamp(nu) + timedelta(days=1), datetime.min.time()).timestamp()
    dag_rijen, uur_rijen = [], []
    for d in v["dagen"]:
        if d["datum"] <= vandaag or d["vooruit"] > VOORUIT_DAGEN:
            continue
        for s in v["soorten"]:
            dag_rijen.append((d["datum"], s, d[s]["voorspeld"], d[s]["laag"], d[s]["hoog"], int(nu),
                              d[s].get("ruw", d[s]["voorspeld"]), d[s].get("sigma_ruw", d[s].get("sigma"))))
    for r in v["uren"]:
        if r["ts"] < morgen_ts or r["ts"] >= morgen_ts + 2 * DAG:
            continue
        for s in v["soorten"]:
            uur_rijen.append((r["ts"], s, r[s]["voorspeld"], r[s]["laag"], r[s]["hoog"], int(nu)))
    with lock:
        db.executemany("INSERT OR REPLACE INTO voorspellingen (dag, soort, waarde, laag, hoog, gemaakt, ruw, sigma_ruw) VALUES (?,?,?,?,?,?,?,?)", dag_rijen)
        db.executemany("INSERT OR REPLACE INTO voorspellingen_uur VALUES (?,?,?,?,?,?)", uur_rijen)
        db.execute("DELETE FROM voorspellingen_uur WHERE ts < ?", (int(nu - 60 * DAG),))
        db.commit()


def voeg_bewaarde_toe(db, lock, v):
    """Zet bij de dagen en uren van de terugblik de voorspelling die vooraf echt gedaan is (als die er is).
    Anders blijft de 'achteraf'-voorspelling staan (berekend met het echte weer, zonder die dag te kennen)."""
    if v.get("te_weinig"):
        return v
    with lock:
        dag = {(r[0], r[1]): r for r in db.execute("SELECT dag, soort, waarde, laag, hoog, gemaakt FROM voorspellingen WHERE dag >= ?",
                                                    (v["dagen"][0]["datum"],))}
        uur = {(r[0], r[1]): r for r in db.execute("SELECT ts, soort, waarde, laag, hoog, gemaakt FROM voorspellingen_uur WHERE ts >= ?",
                                                    (v["uren"][0]["ts"],))}
    for d in v["dagen"]:
        for s in v["soorten"]:
            d[s]["bron"] = "achteraf" if d["vooruit"] < 0 else "verwachting"
            r = dag.get((d["datum"], s))
            if d["vooruit"] <= 0 and r:
                d[s].update(voorspeld=r[2], laag=r[3], hoog=r[4], bron="vooraf", gemaakt=r[5])
            d[s].pop("sigma", None) if d["vooruit"] < 0 else None
    for u in v["uren"]:
        for s in v["soorten"]:
            r = uur.get((u["ts"], s))
            if r and u[s]["echt"] is not None:
                u[s].update(voorspeld=r[2], laag=r[3], hoog=r[4], bron="vooraf")
    # trefzekerheid opnieuw tellen, nu met de echte vooraf-voorspellingen waar die er zijn
    for s in v["soorten"]:
        verleden = [x for x in v["dagen"] if x[s]["echt"] is not None and x[s]["voorspeld"] > 0]
        if verleden:
            afw = [abs(x[s]["echt"] - x[s]["voorspeld"]) / max(x[s]["echt"], 1e-6) for x in verleden]
            v["inzicht"][s].update(gem_afwijking_pct=round(100 * sum(afw) / len(afw)), dagen=len(verleden),
                                   binnen_band=sum(1 for x in verleden if x[s]["laag"] <= x[s]["echt"] <= x[s]["hoog"]),
                                   vooraf=sum(1 for x in verleden if x[s].get("bron") == "vooraf"))
    return v


# ---------------------------------------------------------------- demo: verzonnen weer dat bij het demo-verbruik past
def demo_temp(t):
    """Verzonnen maar realistisch winterweer: dagritme plus weerfronten van een paar dagen."""
    dag = t / DAG
    u = datetime.fromtimestamp(t).hour
    fronten = 3.5 * math.sin(dag / 4.3) + 2.0 * math.sin(dag / 1.7 + 1) + 1.2 * math.sin(dag / 9.1 + 2)
    return 5.0 + fronten + 2.5 * math.sin((u - 9) / 24 * 2 * math.pi)


def demo_straling(t):
    u = datetime.fromtimestamp(t).hour
    if not 8 <= u <= 16:
        return 0.0
    bewolking = 0.5 + 0.5 * math.sin(t / DAG / 2.3)
    return max(0.0, 220 * math.sin((u - 8) / 8 * math.pi) * (0.3 + 0.7 * bewolking))


def demo_wind(t):
    return 15 + 10 * math.sin(t / DAG / 3.1)


def demo_weer_rijen(van, tot, nu):
    rijen, t = [], int(van // UUR * UUR)
    while t < tot:
        rijen.append((t, round(demo_temp(t), 1), round(demo_straling(t)), round(demo_wind(t)), 1 if t > nu else 0))
        t += UUR
    return rijen


# ---------------------------------------------------------------- zelflerend
# Drie manieren waarop de voorspelling steeds beter wordt:
# 1. Elk kwartier opnieuw leren met alle metingen tot nu (recente weken tellen zwaarder).
# 2. Leren van eigen fouten: de voorspelling van de avond ervoor wordt naast het echte verbruik gelegd.
#    Zit hij er structureel naast (bijv. steeds te laag), dan stuurt hij bij. Klopt de band niet
#    (te vaak of te weinig erbuiten), dan wordt de band breder of smaller.
# 3. Elke nacht zelf de beste instellingen zoeken: hoe snel reageert het huis op kou, en hoe zwaar tellen
#    recente weken? Hij probeert alles en houdt wat de laatste weken het best voorspeld had.
KANDIDATEN = [{"halfwaarde": h, "traagheid": t} for h in (21, 45, 90) for t in (4, 8, 16)]
LEER_DAGEN = 28        # fouten van de laatste 4 weken tellen mee
LEER_HALFWAARDE = 10   # een fout van 10 dagen geleden telt half zo zwaar
VOORZICHTIG = 7        # zoveel 'denkbeeldige' dagen zonder fout: bijsturen gaat geleidelijk


def lees_status(db, lock, sleutel, standaard=None):
    import json
    with lock:
        r = db.execute("SELECT waarde FROM leer_status WHERE sleutel = ?", (sleutel,)).fetchone()
    return json.loads(r[0]) if r else standaard


def zet_status(db, lock, sleutel, waarde):
    import json
    with lock:
        db.execute("INSERT OR REPLACE INTO leer_status VALUES (?,?)", (sleutel, json.dumps(waarde)))
        db.commit()


def afstemmen(uurverbruik, weer, nu, weer_bron=None):
    """Probeer alle instellingen en kies die met de kleinste fout op de laatste weken (zonder die dagen te kennen)."""
    uitslagen = []
    for inst in KANDIDATEN:
        v = bereken(uurverbruik, dict(weer), nu, weer_bron, inst)
        if v.get("te_weinig"):
            return None
        fouten = [v["inzicht"][s]["_fout"] for s in v["soorten"] if "_fout" in v["inzicht"][s]]
        if fouten:
            uitslagen.append((sum(fouten) / len(fouten), inst))
    if not uitslagen:
        return None
    uitslagen.sort(key=lambda x: x[0])
    return {"beste": uitslagen[0][1], "fout": uitslagen[0][0],
            "alle": [{"fout": round(f, 4), **i} for f, i in uitslagen]}


def kies_instellingen(huidig, uitslag):
    """Alleen wisselen als het nieuwe echt beter is (2% minder fout), anders blijven: rustig en stabiel."""
    if not uitslag:
        return huidig
    if not huidig:
        return uitslag["beste"]
    nu_fout = next((a["fout"] for a in uitslag["alle"]
                    if a["halfwaarde"] == huidig["halfwaarde"] and a["traagheid"] == huidig["traagheid"]), None)
    if nu_fout is None or uitslag["fout"] < 0.98 * nu_fout:
        return uitslag["beste"]
    return huidig


def leer_van_fouten(db, lock, v, nu):
    """Leg de bewaarde voorspellingen naast het echte verbruik en bepaal per soort:
    - factor: structureel te hoog of te laag? (1,05 = de voorspelling was gemiddeld 5% te laag)
    - band: klopt de onzekerheid? (>1 = band was te smal, <1 = te breed)"""
    # het echte verbruik bij de bewaarde voorspellingen zetten (blijft bewaard, ook na 4 weken)
    rijen = [(d[s]["echt"], d["datum"], s) for d in v["dagen"] for s in v["soorten"] if d[s]["echt"] is not None]
    van = (date.fromtimestamp(nu) - timedelta(days=LEER_DAGEN)).isoformat()
    with lock:
        db.executemany("UPDATE voorspellingen SET echt = ? WHERE dag = ? AND soort = ?", rijen)
        db.commit()
        bewaard = db.execute("""SELECT dag, soort, echt, ruw, sigma_ruw FROM voorspellingen
                                WHERE dag >= ? AND echt IS NOT NULL AND ruw > 0 AND sigma_ruw > 0""", (van,)).fetchall()
    vandaag = date.fromtimestamp(nu)
    gewicht = lambda dag: 0.5 ** ((vandaag - date.fromisoformat(dag)).days / LEER_HALFWAARDE)
    uit = {}
    for s in v["soorten"]:
        lst = [(r[0], r[2], r[3], r[4]) for r in bewaard if r[1] == s]
        bron = "vooraf"
        if len(lst) < 5:
            # nog weinig eigen voorspellingen bewaard: de band alvast afstellen op de 'achteraf'-voorspellingen
            al = {x[0] for x in lst}
            lst += [(d["datum"], d[s]["echt"], d[s]["voorspeld"], d[s].get("sigma"))
                    for d in v["dagen"] if d[s]["echt"] is not None and d["datum"] not in al and d[s].get("sigma")]
            bron = "achteraf"
        if not lst:
            uit[s] = {"factor": 1.0, "band": 1.0, "dagen": 0, "bron": None}
            continue
        n = len(lst)
        g_tot = sum(gewicht(x[0]) for x in lst)
        factor = 1.0
        if bron == "vooraf":
            # bijsturen alleen op echte vooraf-voorspellingen (achteraf kende het echte weer, dus andere fouten)
            log_gem = sum(gewicht(dag) * math.log(max(echt, 1e-3 * ruw) / ruw) for dag, echt, ruw, sig in lst) / g_tot
            factor = min(1.25, max(0.8, math.exp(log_gem * n / (n + VOORZICHTIG))))
        z2 = sum(gewicht(dag) * ((echt - factor * ruw) / (factor * sig)) ** 2 for dag, echt, ruw, sig in lst) / g_tot
        band = math.sqrt((n * z2 + VOORZICHTIG) / (n + VOORZICHTIG))
        uit[s] = {"factor": round(factor, 3), "band": round(min(2.5, max(0.6, band)), 3), "dagen": n, "bron": bron}
    return uit


def pas_correctie_toe(v, corr, nu):
    """Bijsturing toepassen op alles wat nog moet komen (de ruwe waarde blijft bewaard om later van te leren)."""
    nu_uur = int(nu // UUR * UUR)
    for d in v["dagen"]:
        if d["vooruit"] < 0:
            continue
        for s in v["soorten"]:
            c, q = corr.get(s), d[s]
            if not c:
                continue
            q["ruw"], q["sigma_ruw"] = q["voorspeld"], q["sigma"]
            q["voorspeld"] = round(q["voorspeld"] * c["factor"], 3)
            q["sigma"] *= c["factor"] * c["band"]
            q["sigma_weer"] *= c["factor"] * c["band"]
            q["laag"] = round(max(0.0, q["voorspeld"] - Z80 * q["sigma"]), 3)
            q["hoog"] = round(q["voorspeld"] + Z80 * q["sigma"], 3)
    for u in v["uren"]:
        if u["ts"] < nu_uur:
            continue
        for s in v["soorten"]:
            c, q = corr.get(s), u[s]
            if not c:
                continue
            half = (q["hoog"] - q["voorspeld"]) * c["factor"] * c["band"]
            q["voorspeld"] = round(q["voorspeld"] * c["factor"], 4)
            q["laag"] = round(max(0.0, q["voorspeld"] - half), 4)
            q["hoog"] = round(q["voorspeld"] + half, 4)
    v["bijsturing"] = corr
    return v


def geschiedenis(db, lock, v):
    """Afwijking per dag over de hele tijd: zo zie je of de voorspelling beter wordt.
    Vooraf (echt bewaard) waar dat kan, anders achteraf (berekend zonder die dag te kennen)."""
    with lock:
        rijen = db.execute("SELECT dag, soort, echt, waarde FROM voorspellingen WHERE echt IS NOT NULL AND waarde > 0 ORDER BY dag").fetchall()
    uit = {s: {} for s in v["soorten"]}
    for d in v["dagen"]:
        for s in v["soorten"]:
            if d[s]["echt"] is not None and d[s]["voorspeld"] > 0:
                uit[s][d["datum"]] = {"dag": d["datum"], "echt": d[s]["echt"], "voorspeld": d[s]["voorspeld"], "bron": "achteraf"}
    for dag, s, echt, waarde in rijen:
        if s in uit:
            uit[s][dag] = {"dag": dag, "echt": echt, "voorspeld": waarde, "bron": "vooraf"}
    res = {}
    for s, per in uit.items():
        lst = [per[k] for k in sorted(per)][-365:]
        for x in lst:
            x["afwijking_pct"] = round(100 * abs(x["echt"] - x["voorspeld"]) / max(x["echt"], 1e-6), 1)
        res[s] = lst
    return res


# ---------------------------------------------------------------- inzichten: wat heeft het model geleerd, in gewone taal
def _getal(x, dec=1):
    t = f"{x:,.{dec}f}".replace(",", " ").replace(".", ",").replace(" ", ".")
    return t


def _eur(x):
    return "€ " + _getal(x, 2)


def inzichten(v, prijs_stroom, prijs_gas):
    """Zet wat het model geleerd heeft om in zinnen en kleine tabellen, zodat je kunt nagaan hoe hij voorspelt."""
    m = v.get("_model")
    if not m:
        return None
    ins, inst = v["inzicht"], v.get("instellingen") or {}
    heeft_gas = "gas" in m
    uit = {"kop": [], "secties": []}

    def dagritme(c, d):
        """verbruik per uur op een gewone dag van type d (0 = maandag), zonder weer en zonder vakantie"""
        return [max(0.0, c[u + (24 if d >= 5 else 0)] + c[DAGTYPE + d * 4 + groep(u)]) for u in range(24)]

    def weekritme(c):
        return [sum(dagritme(c, d)) for d in range(7)]

    def uren_tekst(lijst):
        return ", ".join(f"{u}:00" for u in sorted(lijst))

    # ---- verwarmen
    if heeft_gas and m["weer"]:
        c, pg = m["gas"]["c"], m["gas"]["per_graad"]
        grens = m["grens"]
        punten = []
        if m["grens_zeker"]:
            punten.append(f"De verwarming slaat aan als het buiten kouder is dan ongeveer <b>{_getal(grens, 1)} °C</b> (de stookgrens).")
        else:
            punten.append(f"De stookgrens ligt voorlopig rond <b>{_getal(grens, 1)} °C</b>, maar dat is nog niet zeker: "
                          "het was in de meetperiode bijna steeds koud genoeg om te stoken. In het voorjaar wordt dit preciezer.")
        if pg > 0:
            punten.append(f"Elke graad kouder kost <b>{_getal(pg, 2)} m³ gas per dag</b> extra (≈ {_eur(pg * prijs_gas)}).")
            if grens > 10:
                verschil = pg * 10
                uit["kop"].append({"waarde": _eur(verschil * prijs_gas), "tekst": "meer aan gas op een dag van 0 °C dan op een dag van 10 °C"})
                punten.append(f"Een dag van 0 °C kost daardoor ongeveer <b>{_eur(verschil * prijs_gas)}</b> meer aan gas dan een dag van 10 °C "
                              f"({_getal(verschil, 1)} m³).")
        per_deel = [c[48 + g] for g in range(4)]
        if max(per_deel) > 0:
            hardst = [GROEP_NAMEN[g] for g in range(4) if per_deel[g] >= 0.9 * max(per_deel)]
            punten.append(f"Je stookt het hardst in de <b>{' en '.join(hardst)}</b>. "
                          + ("'s Nachts staat de verwarming duidelijk lager." if per_deel[0] < 0.5 * max(per_deel) else
                             "Ook 's nachts wordt flink gestookt: de thermostaat gaat 's nachts waarschijnlijk weinig omlaag."))
        punten.append(f"Je huis reageert met ongeveer <b>{inst.get('traagheid', TRAAGHEID_UUR)} uur vertraging</b> op de buitentemperatuur "
                      "(zo traag warmen muren en vloer op of koelen ze af).")
        if c[52] > 0:
            wind = c[52] * 5 * 2 * 24  # 5 graden onder de stookgrens, wind 40 km/u
            punten.append(f"Wind telt mee: bij harde wind (40 km/u) op een koude dag gebruik je ongeveer <b>{_getal(wind, 1)} m³</b> meer dan bij windstil weer.")
        if c[55] < 0:
            zon = -c[55] * (200 / 500) * 8
            punten.append(f"Zon helpt: een zonnige dag scheelt ongeveer <b>{_getal(zon, 1)} m³</b> gas.")
        tabel = {"kop": ["Dagdeel", "Extra gas per uur, per graad kouder"],
                 "rijen": [[f"{GROEP_NAMEN[g]} ({GROEPEN[g][0]}–{GROEPEN[g][1]} uur)", f"{_getal(max(0.0, per_deel[g]) * 1000, 0)} liter"] for g in range(4)]}
        uit["secties"].append({"titel": "Verwarmen", "punten": punten, "tabel": tabel})

    # ---- warm water en koken (gas zonder verwarmen)
    if heeft_gas:
        c = m["gas"]["c"]
        wr = weekritme(c)
        doordeweeks = sum(wr[:5]) / 5
        punten = [f"Zonder verwarmen gebruik je doordeweeks ongeveer <b>{_getal(doordeweeks, 2)} m³ gas per dag</b> voor douchen, koken en warm water "
                  f"(≈ {_eur(doordeweeks * prijs_gas)})."]
        hoog = max(range(7), key=lambda d: wr[d])
        if wr[hoog] > doordeweeks * 1.05:
            extra = wr[hoog] - doordeweeks
            punten.append(f"Op <b>{WEEKDAG[hoog]}</b> is dat het meest: {_getal(wr[hoog], 2)} m³, "
                          f"{_getal(100 * extra / doordeweeks, 0)}% meer dan een gewone doordeweekse dag (bijvoorbeeld meer douchen).")
            uit["kop"].append({"waarde": f"+{_getal(100 * extra / doordeweeks, 0)}%", "tekst": f"warm water op {WEEKDAG[hoog]}"})
        for weekend, naam in ((False, "doordeweeks"), (True, "in het weekend")):
            ritme = [sum(dagritme(c, d)[u] for d in (range(5, 7) if weekend else range(5))) for u in range(24)]
            piek = sorted(range(24), key=lambda u: -ritme[u])[:2]
            punten.append(f"Piek {naam}: rond <b>{uren_tekst(piek)}</b>.")
        vak = sum(c[VAKANTIE + groep(u)] for u in range(24))
        if abs(vak) >= 0.1:
            punten.append(f"In de schoolvakantie gebruik je {'meer' if vak > 0 else 'minder'} gas: {'+' if vak > 0 else '−'}{_getal(abs(vak), 2)} m³ per dag.")
        tabel = {"kop": ["Dag", "Gas zonder verwarmen"], "rijen": [[WEEKDAG[d], f"{_getal(wr[d], 2)} m³"] for d in range(7)]}
        uit["secties"].append({"titel": "Warm water en koken", "punten": punten, "tabel": tabel})

    # ---- stroom
    c = m["stroom"]["c"]
    wr = weekritme(c)
    doordeweeks = sum(wr[:5]) / 5
    punten = []
    if ins.get("sluip_w") is not None:
        jaar = ins["sluip_w"] * 8.76 * prijs_stroom
        punten.append(f"Je <b>sluipverbruik</b> (wat altijd aan staat: koelkast, router, apparaten op stand-by) is ongeveer "
                      f"<b>{ins['sluip_w']} W</b>. Dat is ≈ {_eur(jaar)} per jaar.")
        uit["kop"].append({"waarde": _eur(jaar), "tekst": f"per jaar aan sluipverbruik ({ins['sluip_w']} W)"})
    donker = max(0.0, c[53]) * 8 + max(0.0, c[54]) * 3
    if donker >= 0.1:
        punten.append(f"Op een donkere dag brandt er meer licht: ongeveer <b>{_getal(donker, 1)} kWh</b> extra (≈ {_eur(donker * prijs_stroom)}).")
    if m["weer"] and m["stroom"]["per_graad"] > 0.1:
        punten.append(f"Ook stroom hangt af van de kou: <b>{_getal(m['stroom']['per_graad'], 2)} kWh per graad kouder</b> per dag "
                      "(bijvoorbeeld elektrische kachels of de pomp van de cv).")
    if c[55] < -0.05:
        punten.append("Op zonnige dagen gebruik je minder stroom van het net.")
    hoog = max(range(7), key=lambda d: wr[d])
    if wr[hoog] > doordeweeks * 1.05:
        punten.append(f"Op <b>{WEEKDAG[hoog]}</b> gebruik je de meeste stroom: {_getal(wr[hoog], 1)} kWh, "
                      f"{_getal(100 * (wr[hoog] - doordeweeks) / doordeweeks, 0)}% meer dan doordeweeks.")
    for weekend, naam in ((False, "doordeweeks"), (True, "in het weekend")):
        ritme = [sum(dagritme(c, d)[u] for d in (range(5, 7) if weekend else range(5))) for u in range(24)]
        piek = sorted(range(24), key=lambda u: -ritme[u])[:2]
        punten.append(f"Piek {naam}: rond <b>{uren_tekst(piek)}</b>.")
    vak = sum(c[VAKANTIE + groep(u)] for u in range(24))
    if abs(vak) >= 0.3:
        punten.append(f"In de schoolvakantie: {'+' if vak > 0 else '−'}{_getal(abs(vak), 1)} kWh per dag.")
    tabel = {"kop": ["Dag", "Stroom (zonder kou en donker)"], "rijen": [[WEEKDAG[d], f"{_getal(wr[d], 1)} kWh"] for d in range(7)]}
    uit["secties"].append({"titel": "Stroom", "punten": punten, "tabel": tabel})

    # ---- hoe goed, en hoe hij leert
    punten = []
    for s in v["soorten"]:
        i = ins.get(s, {})
        if i.get("dagen"):
            punten.append(f"{'Gas' if s == 'gas' else 'Stroom'}: gemiddeld <b>{i['gem_afwijking_pct']}%</b> naast per dag, "
                          f"{i['binnen_band']} van de {i['dagen']} dagen binnen de band.")
    punten.append(f"Geleerd van <b>{_getal(v['uren_gemeten'], 0)} uur</b> aan metingen"
                  + (f", vanaf {date.fromtimestamp(v['eerste_meting']).strftime('%d-%m-%Y')}" if v.get("eerste_meting") else "") + ".")
    if inst:
        punten.append(f"Recente weken tellen het zwaarst: een meting van {inst.get('halfwaarde')} dagen geleden telt half zo zwaar. "
                      "Elke nacht kijkt hij opnieuw welke instelling het best voorspelt.")
    punten.append("Feestdagen rekent hij als een zondag, schoolvakanties (regio Noord) apart.")
    uit["secties"].append({"titel": "Hoe goed en hoe hij leert", "punten": punten})
    return uit
