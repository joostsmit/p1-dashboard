# Thuis-dashboard (P1 energie + Raspberry Pi)

Dashboard voor de HomeWizard P1 meter, met tegels voor het weer, energie, de portefeuille en de Pi.
Draait als systemd-dienst op een Raspberry Pi 4 (2 GB).

## Belangrijk
- **Push naar `main` = live.** De knop "Bijwerken" op de Pi-pagina doet een `git reset` naar `origin/main`.
  Push alleen na akkoord van Joost, en draai eerst `/controleer`.
- **Alleen standaard Python 3.** Geen pip-pakketten, geen build-stap, geen frameworks. Front-end is gewone HTML/CSS/JS.
- **Nooit in git:** `config.json` (IP, tarieven, woonplaats) en `*.db` (meetdata). Zie `.gitignore`.
- **Taal:** teksten op het dashboard, namen in de code en commitberichten in het Nederlands.
- Houd het licht: de Pi heeft weinig geheugen.

## Structuur
- `p1_dashboard.py`: webserver, meten, opslag (SQLite), API's. Pagina's staan in `PAGINAS`.
- `voorspelling.py`: voorspelling van stroom en gas (regressie, alleen standaard Python).
- `portefeuille.py`: Degiro-exports (CSV) inlezen en doorrekenen, eigen database `portefeuille.db`.
  De repo is openbaar: nooit echte posities, bedragen of doelen in code, demo of commits.
- `index.html` (homepage met tegels, lijst `TEGELS`), `energie.html`, `pi.html`, `portefeuille.html`, `inzichten.html` (wat de voorspelling geleerd heeft), gedeelde stijl in `stijl.css`.
- `installeer_pi.sh`: installeert de dienst op de Pi.

## Testen
- `python3 p1_dashboard.py --demo` start met nep-data (`demo_data.db`) op de poort uit `config.json` (standaard 8080).
- `/controleer` draait alle controles: Python-syntax, alle pagina's en API's in demo-modus, en screenshots.
- Externe API's (Open-Meteo, Yahoo) zijn in de cloud vaak geblokkeerd; dan alleen demo-data testen.
