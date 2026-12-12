---
name: controleer
description: Test het dashboard vóór een push naar main. Controleert Python, start de demo, vraagt alle pagina's en API's op en maakt screenshots.
---

# Controleer het dashboard vóór een push

Push naar `main` gaat direct live op de Pi. Draai deze controle altijd vóór je een push voorstelt.

## Stappen

1. Draai het script vanuit de hoofdmap van de repo:
   ```
   python3 .claude/skills/controleer/controleer.py
   ```
   Het controleert:
   - of alle `.py`-bestanden geldige Python zijn;
   - of er geen privébestanden (`config.json`, `*.db`) in git staan;
   - of de demo (`--demo`) start en alle pagina's en API's antwoorden, met geldige JSON.

2. Maak screenshots als `google-chrome` of `chromium` beschikbaar is (de demo draait nog niet meer, start hem dus even opnieuw):
   ```
   python3 p1_dashboard.py --demo &
   google-chrome --headless --disable-gpu --hide-scrollbars --window-size=1280,1600 --screenshot=/tmp/thuis.png http://localhost:8080/
   ```
   Doe dit ook voor `/energie` en `/pi`, en één keer met `--window-size=400,900` (telefoon). Bekijk de screenshots en stop daarna de demo.

3. Meld het resultaat kort in het Nederlands:
   - alles goed: "Alles werkt, klaar om te pushen" plus de screenshots;
   - iets fout: wat er fout gaat en waar. Niet pushen.
