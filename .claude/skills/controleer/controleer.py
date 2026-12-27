#!/usr/bin/env python3
"""Controle vóór een push: Python-syntax, privébestanden, en alle pagina's/API's in demo-modus."""
import glob
import json
import os
import py_compile
import subprocess
import sys
import time
import urllib.error
import urllib.request

MAP = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
os.chdir(MAP)
fouten = []


def ok(tekst):
    print(f"  OK    {tekst}")


def fout(tekst):
    print(f"  FOUT  {tekst}")
    fouten.append(tekst)


print("1. Python-bestanden")
for pad in sorted(glob.glob("*.py")):
    try:
        py_compile.compile(pad, doraise=True)
        ok(pad)
    except py_compile.PyCompileError as e:
        fout(f"{pad}: {e.msg}")

print("2. Privébestanden in git")
in_git = subprocess.run(["git", "ls-files"], capture_output=True, text=True).stdout.split()
prive = [p for p in in_git if os.path.basename(p) == "config.json" or p.endswith(".db")]
if prive:
    fout("deze horen niet in git: " + ", ".join(prive))
else:
    ok("geen config.json of .db in git")

print("3. Demo-modus: pagina's en API's")
poort = 8080
if os.path.exists("config.json"):
    with open("config.json", encoding="utf-8") as f:
        poort = json.load(f).get("poort", 8080)
basis = f"http://localhost:{poort}"
try:
    urllib.request.urlopen(basis + "/api/versie", timeout=2)
    fout(f"poort {poort} is al in gebruik: stop eerst het draaiende dashboard")
    proces = None
except OSError:
    proces = subprocess.Popen([sys.executable, "p1_dashboard.py", "--demo"],
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

if proces:
    for _ in range(60):  # wacht tot de server antwoordt (demo-data maken kost even)
        if proces.poll() is not None:
            break
        try:
            urllib.request.urlopen(basis + "/api/versie", timeout=2)
            break
        except OSError:
            time.sleep(1)

    if proces.poll() is not None:
        fout("demo start niet:\n" + proces.stdout.read()[-2000:])
    else:
        paginas = ["/", "/energie", "/pi", "/portefeuille", "/inzichten", "/stijl.css"]
        apis = ["/api/versie", "/api/live", "/api/samenvatting", "/api/maand", "/api/gezondheid",
                "/api/voorspelling", "/api/inzichten", "/api/weer", "/api/portefeuille/tegel",
                "/api/periode?soort=dag", "/api/periode?soort=week&stap=-1", "/api/periode?soort=maand", "/api/periode?soort=jaar"]
        for adres in paginas + apis:
            try:
                with urllib.request.urlopen(basis + adres, timeout=30) as r:
                    body = r.read()
                if adres.startswith("/api/"):
                    json.loads(body)
                ok(adres)
            except Exception as e:  # noqa: BLE001
                fout(f"{adres}: {e}")
        try:
            urllib.request.urlopen(basis + "/api/portefeuille", timeout=30)
            fout("/api/portefeuille is te openen zonder pincode")
        except urllib.error.HTTPError as e:
            ok("/api/portefeuille vraagt de pincode") if e.code == 401 else fout(f"/api/portefeuille: {e}")
        proces.terminate()
        proces.wait(timeout=10)

print()
if fouten:
    print(f"NIET PUSHEN: {len(fouten)} fout(en) gevonden.")
    sys.exit(1)
print("Alles werkt, klaar om te pushen.")
