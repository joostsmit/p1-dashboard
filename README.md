# Thuis-dashboard (P1 energie + Raspberry Pi)

Thuis-dashboard in app-stijl (donker thema). Bovenaan zie je je verbruik met grote getallen en grafieken voor stroom en gas; met de periodekiezer onderaan kies je Nu, Dag, Week, Maand of Jaar (pijltjes = vorige/volgende). Daaronder tegels voor het weer, de maandrekening, de agenda en de Pi. Klik op een tegel voor de details.
Het energie-overzicht (`/energie`) is voor de HomeWizard P1 meter: verbruik van gisteren (per uur), de opbouw van je maandrekening
en eerdere maanden. Draait op bijvoorbeeld een Raspberry Pi, alleen standaard Python nodig.

![voorbeeld](voorbeeld.png)

## Installeren op een Raspberry Pi

Zet eerst de **lokale API** aan in de HomeWizard Energy app (Instellingen → Meters → jouw P1 meter → Lokale API).

Op de Pi:
```
sudo apt-get install -y git
git clone https://github.com/joostsmit/p1-dashboard.git
cd p1-dashboard
cp config.voorbeeld.json config.json
nano config.json
bash installeer_pi.sh
```
Vul in `config.json` het IP-adres van de meter en je tarieven in (opslaan in nano: Ctrl+O, Enter, Ctrl+X).
Open daarna `http://<naam-van-de-pi>.local:8080`.

Heb je de map al zonder git (uit een zip)? Koppel hem dan eenmalig:
```
curl -sL https://raw.githubusercontent.com/joostsmit/p1-dashboard/main/koppel_aan_github.sh | bash
```

## Bijwerken

Klik onderaan de Pi-pagina op **Bijwerken**. De nieuwste versie wordt opgehaald en het dashboard herstart.
`config.json` en je metingen (`p1_data.db`) blijven staan; die staan niet op GitHub.

## Gegevens van vóór de start

De P1 meter bewaart zelf geen geschiedenis. Lees onderaan het dashboard (**Gegevens inlezen**) een CSV-export
uit de HomeWizard Energy app in (Energy+): Instellingen → Grafieken → P1 meter → Exporteer grafiekdata.
Doe het voor stroom én gas, bij voorkeur per kwartier.

## config.json

| Instelling | Wat |
|---|---|
| `meter_ip` | IP-adres van de P1 meter |
| `agenda_links` | Link(s) van je agenda: Apple/iCloud (webcal://) of Google (geheime iCal-link) voor de agendategel (kun je ook op de homepage plakken). Staat niet op GitHub |
| `woonplaats` | Plaats voor de weertegel (kun je ook op de homepage invullen). Weer komt van Open-Meteo, gratis en zonder account |
| `stroom_prijs_per_kwh` | Prijs per kWh inclusief energiebelasting en btw |
| `gas_prijs_per_m3` | Prijs per m³ inclusief belasting en btw |
| `teruglever_vergoeding_per_kwh` | Alleen gebruikt als `salderen` op `false` staat |
| `salderen` | `true` = teruglevering wordt van je verbruik afgetrokken |
| `vaste_kosten_per_maand` | Vastrecht + netbeheer − vermindering energiebelasting (stroom en gas samen); wordt per dag berekend (× 12 / 365) |
| `termijnbedrag_per_maand` | Je maandelijkse voorschot, ter vergelijking |
| `afronden_zoals_leverancier` | `true` = afgesloten maanden rekenen met hele kWh per telwerk en hele m³, zoals op de factuur (standaard aan) |

Na aanpassen: `sudo systemctl restart p1-dashboard`

## Tarieven die veranderen

Andere aanbieder of nieuwe prijzen? Voeg in het dashboard onder **Tarieven** een periode toe met de datum
vanaf wanneer hij geldt. Oudere maanden worden dan met de tarieven van dat moment berekend.
Vóór de eerste periode gelden de tarieven uit `config.json`.
Je kunt periodes ook als CSV inlezen (kolommen: `vanaf,stroom,gas,vast,termijn,afronden`).

## Precies zoals de factuur

Leveranciers rekenen met hele kWh per telwerk en hele m³ (zet **Afronden** aan bij de tariefperiode).
Bij gas rekenen sommige leveranciers ook nog om (bijvoorbeeld voor temperatuur), waardoor de factuur een paar procent
afwijkt van wat de P1-meter meet. Vul daarom onder **Verbruik volgens je facturen** per maand de kWh en m³ van je factuur in:
die maand rekent het dashboard dan precies zoals de factuur.
Meerdere maanden tegelijk kan ook als CSV (kolommen: `maand,stroom,gas`, bijvoorbeeld `2026-10,397,71`).

## Back-ups en herstel

Het dashboard maakt elke dag een back-up (`p1_data.backup-JJJJ-MM-DD.db`, de laatste 7 blijven staan).
Raakt de database beschadigd (bijvoorbeeld door een stroomstoring of een slechte SD-kaart), dan herstelt het
dashboard zichzelf bij de start: het redt wat nog leesbaar is en vult aan uit de nieuwste back-up.
Het beschadigde bestand blijft staan als `p1_data.kapot-....db`. Mist er daarna iets, lees dan de HomeWizard-exports opnieuw in.

## Voorspelling

Op de energiepagina staat een voorspelling van je stroom- en gasverbruik voor de komende dagen en de rest van de maand.
De Pi leert van je eigen metingen per uur, samen met het weer (temperatuur, zon en wind van het KNMI via Open-Meteo):
je vaste ritme (doordeweeks en weekend apart), hoeveel extra je stookt als het kouder wordt, wat wind en zon doen.
Recente weken tellen zwaarder. Daarna rekent hij met de weersverwachting (verder dan ruim 2 weken: normaal weer).

- De band om de voorspelling is 80% zeker: 8 van de 10 dagen valt het echte verbruik erbinnen.
- **Voorspeld en echt**: elke avond wordt de voorspelling voor morgen bewaard, zodat je later ziet hoe goed hij was.
- De verwachting van de maandrekening komt nu ook uit dit model (met band), in plaats van "gemiddelde × aantal dagen".
- Extra inzichten: hoeveel gas je per graad kouder gebruikt, je stookgrens (als die te bepalen is) en je sluipverbruik.

**Zelflerend.** De voorspelling wordt vanzelf steeds beter:
1. elk kwartier leert hij opnieuw met alle metingen tot nu (recente weken tellen zwaarder);
2. elke dag legt hij zijn voorspelling van de avond ervoor naast het echte verbruik. Zat hij er de laatste weken structureel naast,
   dan stuurt hij bij; viel het echte verbruik te vaak (of te weinig) buiten de band, dan past hij de band aan. Geleidelijk, zodat één rare dag niets omgooit;
3. elke nacht na 3 uur probeert hij 9 instellingen (hoe snel reageert het huis op kou, hoe zwaar tellen recente weken) en houdt hij de beste.

Onder **Zelflerend** op de energiepagina zie je de afwijking per dag over de tijd (wordt hij beter?) en wat hij geleerd heeft.

Het rekent elk kwartier opnieuw (een paar seconden op een Pi) en heeft geen extra pakketten nodig. Het weer is per uur opgeslagen
in de database (tabel `weer_uur`); voor oudere metingen (bijv. uit een HomeWizard-export) wordt eenmalig het weerarchief opgehaald.
Zonder woonplaats werkt de voorspelling ook, maar dan alleen op je patronen.

## Gezondheid van de Pi

Op de homepage zie je in één tegel hoe het met de Pi gaat; klik erop voor de details (`/pi`): temperatuur, voeding (te lage spanning),
foutmeldingen van de SD-kaart, vrije opslag, geheugen, database, back-up, of de P1-meter bereikbaar is en of er **updates** klaarstaan.
De updates worden elke 6 uur bekeken (er wordt niets automatisch geïnstalleerd). Installeren doe je op de Pi met
`sudo apt update && sudo apt full-upgrade`. Een nieuwe versie van het dashboard zelf installeer je met **Bijwerken** onderaan de Pi-pagina.

## Portefeuille (Degiro)

Op `/portefeuille` zie je je beleggingen: waarde, rendement, verdeling tegenover je doel en een prognose.
Bijwerken doe je met CSV-exports van Degiro, onderaan de pagina (sleep ze er samen in):

| Export | Waarvoor |
|---|---|
| Transacties | aantallen en aankoopprijs |
| Rekeningoverzicht | stortingen en vrij saldo |
| Portefeuille | koersen, alleen nodig als het automatisch ophalen niet lukt |

**Koersen** komen automatisch van Yahoo Finance: gratis, zonder account, elk uur op werkdagen. Alleen de codes van je fondsen gaan daarheen, geen aantallen of bedragen.
Het is geen officiële dienst, dus het kan een keer stoppen; dan blijft de laatste koers staan (met datum) en kun je hem zelf invullen of de Portefeuille-export uploaden.
Wordt een fonds niet gevonden, vul dan bij **Doelen en instellingen** de Yahoo-code in.

Kies bij Transacties en Rekeningoverzicht een periode vanaf je eerste storting. Dubbel uploaden kan geen kwaad: regels die er al zijn tellen niet nog eens mee.
Alles staat alleen op de Pi in `portefeuille.db`, niet op GitHub.

De pagina zit achter een pincode, die je bij het eerste bezoek kiest. Na een half uur niets doen gaat hij weer op slot; 5 keer fout is 5 minuten wachten.
De tegel op de homepage werkt zonder pincode en toont daarom alleen percentages. Pincode vergeten? Op de Pi:
```
cd p1-dashboard && python3 portefeuille.py --pincode-wissen
```
De pincode beschermt de pagina, niet het bestand: wie op de Pi zelf kan inloggen, kan `portefeuille.db` lezen.

## Een tegel toevoegen

Tegels staan in `index.html` in de lijst `TEGELS`. Een nieuwe tegel = een regel in die lijst plus een functie die de inhoud maakt
(zie `laadEnergie` en `laadPi` als voorbeeld). Een nieuwe pagina zet je in `PAGINAS` in `p1_dashboard.py`.

## Handige commando's op de Pi

- Kijken of het draait: `sudo systemctl status p1-dashboard`
- Meldingen bekijken: `journalctl -u p1-dashboard -f` (stoppen met Ctrl+C)
- Herstarten: `sudo systemctl restart p1-dashboard`

Zonder Pi (Windows/Mac): `python3 p1_dashboard.py` en open http://localhost:8080.
Demo met nepdata: `python3 p1_dashboard.py --demo`.
