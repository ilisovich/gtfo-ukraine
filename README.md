# Ukraine exit planner

Schedule-aware comparison of ways out of Ukraine to a destination (default: Amsterdam / Randstad).
Trains, buses, marshrutki (shared minibuses), on-foot border crossings, car and flights from
foreign airports — ranked by cost, total time and number of legs.

## Use

```bash
python3 routes.py --from Kyiv --to Amsterdam --date 2027-01-15 --window 3 --adults 2
python3 routes.py --from Kyiv --to randstad                 # all 5 Randstad cities
python3 routes.py --from Kyiv --to Amsterdam --matrix       # day-by-day table over the window
python3 routes.py --from Kyiv --to Amsterdam --offline      # no live flight fetch
python3 routes.py --from Kyiv --to Amsterdam --refresh      # re-fetch Flixbus live fares first
python3 routes.py --from "Kyiv,Lviv" --to Amsterdam --html out.html --json out.json
python3 refresh_ground.py                                   # refresh Flixbus overlay only
python3 test_routes.py                                      # self-check
```

Flags: `--from` city or comma list; `--to` city, comma list or set name (`randstad`);
`--date` YYYY-MM-DD; `--start` earliest departure time on that day (HH:MM, default 00:00);
`--window` ± days searched for flights; `--adults` N; `--max-legs` (default 6);
`--offline` skip flight fares; `--matrix` day-by-day table; `--refresh` refresh Flixbus;
`--modes train,bus,marshrutka,foot,flight` restrict transport modes; `--max-wait H` drop routes
with a single wait over H hours; `--top` rows; `--json`, `--html`.

## How it works

- `data/graph.json` — curated graph, 134 edges, 61 nodes, with a timezone per node.
  Each edge: `from`, `to`, `mode` (train / bus / marshrutka / foot / flight),
  `operator`, `hours`, `price` + `cur`, `link`, optional `time` (label of real
  departures), `buffer_h` (border-queue allowance), `est: true` if the price is typical
  rather than a published fare, and either `dep` (list of local HH:MM departures) or
  `freq_min` (average minutes between services).
  - `origins`: Kyiv, Lviv, Kharkiv, Dnipro, Odesa, Uzhhorod, Mukachevo, Chop, Chernivtsi
  - `destination_sets.randstad`: Amsterdam, Rotterdam, The Hague, Utrecht, Eindhoven
  - `fx`: NBU rates 28.12.2026 (EUR = 47.9354 UAH); everything summed in EUR
- **Schedule-aware simulation.** For each path the tool walks the legs in order: next
  departure at or after arrival + connection (1h; 2h before a flight or after a foot/car
  crossing), fixed departures where the timetable is known, average wait `freq_min/2` on
  frequent services, flight departures from the live fare data (date+time). Waits over 8h
  are flagged as long waits (hotel/sleeper ~€25/night, not added to ticket cost).
  Total time is first departure → final arrival; all times shown in local time.
- **Ranking** = Pareto front on (€, total hours, legs), plus the best routes through a marshrutka
  leg (`all_routes()` = Pareto + top 5 with a marshrutka, shown as a "Via marshrutka" board).
  Clicking a row expands its legs inline and highlights it on the map; the day-by-day matrix is
  behind `--matrix`.
- **Flights are live**: Ryanair fare-finder (all destinations per origin) + Wizz
  timetable (one route per POST), filtered to arrival airports AMS/EIN/BRU/CRL/DUS/NRN.
  Cheapest fare per (origin airport, arrival airport, date) in the window; cached 12h in
  `data/fares_cache.json`. 17 departure airports: RZE, KRK, KTW, WAW, WMI, LUZ, POZ, WRO,
  GDA, PRG, BUD, KSC, BTS, IAS, SCV, OTP, RMO.
- **Buses are live-overlaid**: `refresh_ground.py` parses Flixbus route pages (min
  duration + from-price) for the 11 routes with a `flixbus` slug into
  `data/live_ground.json`; `routes.py` overlays them on the graph while the file is
  ≤7 days old and prints how many routes were overlaid. Failures keep the curated data.
- **Map**: every node has `coords` (lat, lon) in `graph.json`; the result page shows a Leaflet
  map (Leaflet JS/CSS from unpkg, OSM tiles — the browser needs internet) with every Pareto
  route drawn: the selected route in mode colours (flight legs as arcs), the rest thin grey.
  Click a table row to switch routes and the map re-fits; stop markers have popups.

## Data sources (as of 2026-12-28)

- UZ timetables and prices: uz.gov.ua timetable pages, railukraine.com (checked
  22.12.2026), InTime fare summary; schedule from 13.12.2026 (Lviv–Przemyśl every 3h,
  Przemyśl–Kraków hourly, Przemyśl–Warsaw every 4h, Przemyśl–Leipzig direct,
  Košice–Chop–Mukachevo doubled, Chop–Budapest 4 daytime trains).
- Buses: Flixbus route pages (live), Ecolines, railukraine bus listings.
- Marshrutki: shared-minibus legs to/from the Shehyni, Vyšné Nemecké and Chop crossings,
  Lviv–Uzhhorod, Mukachevo–Košice, Chernivtsi–Suceava, Chișinău–Iași (typical times/prices).
- Borders: dpsu.gov.ua checkpoint list, visitukraine.today 2026 status. Late Dec 2026 only
  **Shehyni↔Medyka** takes pedestrians into Poland; Uzhhorod↔Vyšné Nemecké (SK) since
  3 Jan 2026; Yahodyn takes no pedestrians. Check live queues before travelling.
- FX: NBU 28.12.2026.

## Known limits (deliberate shortcuts)

- Frequent services use an average wait (`freq_min/2`) — no real departure times. Real
  departures are used where `dep` is set (Kyiv–Przemyśl, Kyiv–Warsaw, Kyiv–Bucharest,
  Kharkiv–Przemyśl, Chop–Budapest, Košice–Mukachevo, etc.) and for flights.
- The live fare fetch keeps the cheapest fare per airport pair per date; other dates may
  have other fares. A cheap flight days later shows up as a long wait, which is why the
  "no wait over 12h" list exists.
- One flight block time for all routes (2.5h).
- `est: true` / `~` prices are typical figures, not quotes.
- UZ booking API is Cloudflare-blocked to scripts, so train times/prices are curated, not
  live; only Flixbus + flight fares are live.
- No visa/entry rules, no Ukrainian men 18–60 exit rule, no live border queues, no
  return leg, no pets.

## Refresh

- Flights: 12h cache (`data/fares_cache.json`), delete to force.
- Flixbus: `python3 refresh_ground.py` or `routes.py --refresh`; 7-day freshness.
- Ground data: edit `data/graph.json` (bump `as_of`), run `python3 test_routes.py`.

## UI

The UI is a 2006–2009 Web 2.0 page (glossy gradients, rounded cards) with Ukrainian design
touches: a blue/yellow flag band and an SVG vyshyvanka (cross-stitch) border at the top and
bottom of the page, a blue-and-gold tryzub shield in the masthead, a `УКРАЇНА` tag, a
bilingual ticker, `найдешевше / найшвидше` section tags, Cyrillic names for cities on the
route, original UAH prices in the ticket, and `Слава Україні! · Героям слава!` in the footer.

## Web UI (desktop) and Docker (homelab)

`app.py` is a stdlib-only HTTP server around the same engine: a form (from, to, date,
± days, start, adults, max legs, max wait, mode checkboxes, live fares, day-by-day) and the
rendered result page.

Desktop:
```bash
python3 app.py                      # serves 127.0.0.1:8080 and opens the browser
```
On Windows run `pip install tzdata` once (zoneinfo has no system tz database there).

Homelab (borsch) — follows github.com/ilisovich/borsch: root is `/opt/homelab`, own services
live in `/opt/homelab/services/bubu/<app>/`, exposed through Traefik (`proxy` network) and
Tinyauth. The app code stays outside the homelab git repo:

```bash
git clone https://github.com/ilisovich/gtfo-ukraine.git ~/src/gtfo-ukraine
docker build -t gtfo-ukraine:latest ~/src/gtfo-ukraine

mkdir -p /opt/homelab/services/bubu/gtfo-ukraine
cp ~/src/gtfo-ukraine/deploy/borsch-docker-compose.yml /opt/homelab/services/bubu/gtfo-ukraine/docker-compose.yml
cd /opt/homelab/services/bubu/gtfo-ukraine && docker compose up -d
# -> https://gtfo.borsch.ital.systems (behind Tinyauth)

# update
cd ~/src/gtfo-ukraine && git pull && docker build -t gtfo-ukraine:latest .
cd /opt/homelab/services/bubu/gtfo-ukraine && docker compose down && docker compose up -d

# logs
docker logs -f gtfo-ukraine
```
Add `bubu/gtfo-ukraine` to `homelab_services` in `ansible/group_vars/all.yml` if Ansible should
start it too; commit from `/opt/homelab` as usual. Standalone fallback without Traefik:
`./deploy.sh` in the clone (binds the Tailscale IP, port 8080). Without Docker:
`python3 app.py --host 0.0.0.0 --port 8080 --no-open`.

The image is `python:3.12-slim` + `tzdata`, copies `app.py routes.py refresh_ground.py`
and `data/`. No auth — anyone who can reach the port can use it, which is why deploy.sh binds
it to the Tailscale address. Live fares need outbound HTTPS from the container, and the browser
needs internet for the map tiles (unpkg + OSM); the fare/ground caches live inside the
container (`data/fares_cache.json`, `data/live_ground.json`).

