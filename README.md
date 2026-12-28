# Ukraine exit planner

Compares ways out of Ukraine to a destination (default: Amsterdam / Randstad).
Trains, buses, marshrutki/local buses, on-foot border crossings, car and flights
from foreign airports — ranked by cost, time and number of legs.

## Use

```bash
python3 routes.py --from Kyiv --to Amsterdam --date 2027-01-15 --window 3 --adults 2
python3 routes.py --from Kyiv --to randstad                 # all 5 Randstad cities
python3 routes.py --from Kyiv --to Amsterdam --offline      # no live flight fetch
python3 routes.py --from "Kyiv,Lviv" --to Amsterdam --html out.html --json out.json
python3 test_routes.py                                      # self-check
```

Flags: `--from` city or comma list; `--to` city, comma list or set name (`randstad`);
`--date` YYYY-MM-DD; `--window` ± days searched for flights; `--adults` N;
`--max-legs` (default 6); `--offline` skip flight fares; `--top` rows; `--json`, `--html`.

## How it works

- `data/graph.json` — curated graph. Each edge: `from`, `to`, `mode`
  (train/bus/foot/flight/…), `operator`, `hours`, `price` + `cur`, `link`, optional
  `time` (real departure/arrival where known), `buffer_h` (border-queue allowance),
  `est: true` if the price is a typical figure rather than a published fare.
  - `origins`: Kyiv, Lviv, Kharkiv, Dnipro, Odesa, Uzhhorod, Mukachevo, Chop, Chernivtsi
  - `destination_sets.randstad`: Amsterdam, Rotterdam, The Hague, Utrecht, Eindhoven
  - `fx`: NBU rates 28.12.2026 (EUR = 47.9354 UAH), everything is summed in EUR
- **Flights are live**: Ryanair fare-finder (all destinations per origin) + Wizz
  timetable (one route per POST), filtered to arrival airports AMS/EIN/BRU/CRL/DUS.
  Cheapest fare per (origin airport, arrival airport) in the date window; cached 12h
  in `data/fares_cache.json`. 13 departure airports: RZE, KRK, KTW, WAW, WMI, LUZ,
  BUD, KSC, BTS, IAS, SCV, OTP, RMO.
- **Ranking** = Pareto front on (€, total hours, legs): nothing that is worse on all
  three is shown; the ten cheapest and five fastest of that front are printed.

## Data sources (as of 2026-12-28)

- UZ timetables and prices: uz.gov.ua timetable pages, railukraine.com (checked
  22.12.2026), InTime fare summary; new schedule from 13.12.2026 (Lviv–Przemyśl every
  3h, Przemyśl–Kraków hourly, Przemyśl–Warsaw every 4h, Košice–Chop–Mukachevo doubled).
- Buses: Flixbus / Ecolines route pages, railukraine bus listings.
- Borders: dpsu.gov.ua checkpoint list, visitukraine.today 2026 status, EU/Slovak
  pages. As of late Dec 2026 only **Shehyni↔Medyka** takes pedestrians into Poland;
  Uzhhorod↔Vyšné Nemecké (SK) has taken pedestrians since 3 Jan 2026; Yahodyn takes no
  pedestrians. Check live queues before travelling.
- FX: NBU 28.12.2026.

## Known limits (deliberate shortcuts)

- **No clock times in the search.** Each edge has a duration; connections are flat
  (1h layover, 2h before a flight or after a foot/car crossing). Real timetables can
  force an overnight stop, and the chosen flight date/time (printed per leg) may not
  connect to the ground legs on the same day — check before booking.
- One flight block time for all routes (2.5h).
- `est: true` prices are typical figures, not quotes. `~` marks them in the output.
- No visa/entry rules, no Ukrainian men 18–60 exit rule, no live border queues,
  no return leg, no pets.

## Refresh

- Flights refresh themselves whenever the 12h cache expires (or delete
  `data/fares_cache.json`).
- Ground data: edit `data/graph.json` (bump `as_of`), run `python3 test_routes.py`.
  The test asserts every origin reaches every Randstad city, every flight airport is
  reachable from Kyiv, and the Pareto search behaves on a toy graph.
