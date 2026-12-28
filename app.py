#!/usr/bin/env python3
"""Web UI for the Ukraine exit planner (stdlib only).

  python3 app.py                                   # desktop: serves 127.0.0.1:8080 and opens the browser
  python3 app.py --host 0.0.0.0 --port 8080 --no-open   # server / Docker / homelab
"""
import argparse
import html
import threading
import urllib.parse
import webbrowser
from datetime import date, datetime, time as dtime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

import routes as R

STYLE = R.CSS + """
form{margin:.6em 0 1.4em}
label{margin-right:1em;white-space:nowrap}
input[type=text],input[type=number],input[type=date],input[type=time]{background:#232830;color:#e6e6e6;
  border:1px solid #39404a;border-radius:4px;padding:.3em .5em;font:inherit}
button{background:#ffb454;color:#14161a;border:0;border-radius:4px;padding:.45em 1.1em;font-weight:600;cursor:pointer}
fieldset{border:1px solid #2a2f37;border-radius:6px;padding:.5em .8em;margin:.4em 0}
.err{background:#3a1f1f;border-left:3px solid #e05252;padding:.5em .8em;border-radius:4px;margin:.6em 0}
"""


def _page(q, body="", error=""):
    d = q.get("date") or (date.today() + timedelta(days=7)).isoformat()
    err = f"<div class='err'>{html.escape(error)}</div>" if error else ""
    live_ck = "checked" if q.get("live", "1") == "1" else ""
    mx_ck = "checked" if q.get("matrix", "0") == "1" else ""
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Ukraine exit planner</title><style>{STYLE}</style></head><body>
<h1>Ukraine exit planner</h1>
<form method="get" action="/run"><fieldset>
<label>from <input type="text" name="origin" value="{html.escape(q.get('origin','Kyiv'))}" size="11"></label>
<label>to <input type="text" name="to" value="{html.escape(q.get('to','randstad'))}" size="11"></label>
<label>date <input type="date" name="date" value="{html.escape(d)}"></label>
<label>± days <input type="number" name="window" value="{html.escape(q.get('window','3'))}" min="0" max="14" style="width:4em"></label>
<label>start <input type="time" name="start" value="{html.escape(q.get('start','00:00'))}"></label>
<label>adults <input type="number" name="adults" value="{html.escape(q.get('adults','1'))}" min="1" max="9" style="width:4em"></label>
<label><input type="hidden" name="live" value="0"><input type="checkbox" name="live" value="1" {live_ck}> live flight fares</label>
<label><input type="hidden" name="matrix" value="0"><input type="checkbox" name="matrix" value="1" {mx_ck}> day-by-day</label>
<button type="submit">Compare</button>
</fieldset></form>
{err}{body}</body></html>"""


def _resolve(g, q):
    nodes = ({e["from"] for e in g["edges"]} | {e["to"] for e in g["edges"]}
             | set(g["flights"]["origins"]) | set(g["flights"]["arrivals"]))
    lookup = {R._norm(n): n for n in nodes}
    raw_from = (q.get("origin") or "Kyiv").strip()
    origin = lookup.get(R._norm(raw_from))
    if not origin:
        raise ValueError(f"unknown origin: {raw_from}")
    raw_to = (q.get("to") or g["default_destination"]).strip()
    if raw_to in g["destination_sets"]:
        return origin, list(g["destination_sets"][raw_to]), raw_to
    dests = []
    for x in raw_to.split(","):
        x = x.strip()
        if not x:
            continue
        n = lookup.get(R._norm(x))
        if not n:
            raise ValueError(f"unknown destination: {x}")
        dests.append(n)
    if not dests:
        raise ValueError("no destination given")
    return origin, dests, ", ".join(dests)


def _matrix_html(rows):
    h = ["<h2>Day-by-day</h2><table><tr><th>date</th><th>cheapest €</th><th>time</th><th>route</th>"
         "<th>fastest €</th><th>time</th><th>route</th></tr>"]
    for dd, rs in rows:
        if not rs:
            h.append(f"<tr><td>{dd.isoformat()}</td><td colspan='6'>none</td></tr>")
            continue
        c = min(rs, key=lambda r: (r["cost"], r["hours"]))
        f = min(rs, key=lambda r: (r["hours"], r["cost"]))
        h.append(f"<tr><td>{dd.isoformat()}</td><td class='n'>€{c['cost']:.0f}</td><td class='n'>{c['hours']:.1f}h</td>"
                 f"<td class='route'>{html.escape(R.route_str(c))}</td><td class='n'>€{f['cost']:.0f}</td>"
                 f"<td class='n'>{f['hours']:.1f}h</td><td class='route'>{html.escape(R.route_str(f))}</td></tr>")
    h.append("</table>")
    return "\n".join(h)


def run_query(q):
    g = R.load_graph()
    tzs = g["tz"]
    origin, dests, to_label = _resolve(g, q)
    try:
        d = date.fromisoformat(q.get("date") or (date.today() + timedelta(days=7)).isoformat())
    except ValueError:
        raise ValueError("date must be YYYY-MM-DD")
    try:
        win = max(0, min(int(q.get("window", 3)), 14))
        adults = max(1, min(int(q.get("adults", 1)), 9))
    except ValueError:
        raise ValueError("window and adults must be numbers")
    start = q.get("start") or "00:00"
    try:
        hh, mm = map(int, start.split(":"))
    except ValueError:
        raise ValueError("start must be HH:MM")
    live = q.get("live", "1") == "1"
    matrix = q.get("matrix", "0") == "1"

    edges = list(g["edges"])
    if live:
        d1 = (d - timedelta(days=win)).isoformat()
        d2 = (d + timedelta(days=win)).isoformat()
        edges += R.live_flight_edges(g, d1, d2)
    paths = R.find_paths(edges, origin, set(dests), R.MAX_LEGS)
    args = argparse.Namespace(date=d.isoformat(), start=start, window=win, adults=adults,
                              top=10, offline=not live, matrix=matrix, max_legs=R.MAX_LEGS)
    tz0 = ZoneInfo(tzs[origin])
    if matrix:
        rows = []
        for k in range(-win, win + 1):
            dd = d + timedelta(days=k)
            st = datetime.combine(dd, dtime(hh, mm), tzinfo=tz0)
            rows.append((dd, R.pareto(R.evaluate(paths, st, tzs))))
        return _matrix_html(rows)
    st = datetime.combine(d, dtime(hh, mm), tzinfo=tz0)
    routes = R.pareto(R.evaluate(paths, st, tzs))
    if not routes:
        return f"<p>no route {html.escape(origin)} → {html.escape(to_label)} within {R.MAX_LEGS} legs</p>"
    return R.render_html(origin, to_label, routes, args, g, live, len(R.load_ground_live()))


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = {k: v[-1] for k, v in urllib.parse.parse_qs(u.query).items()}
        if u.path in ("/", "/index.html"):
            self._send(200, _page(q))
        elif u.path == "/run":
            try:
                self._send(200, _page(q, body=run_query(q)))
            except ValueError as e:
                self._send(400, _page(q, error=str(e)))
            except Exception as e:  # noqa: BLE001 - show the failure in the page instead of dying
                self._send(500, _page(q, error=f"{type(e).__name__}: {e}"))
        else:
            self._send(404, "not found")

    def _send(self, code, body):
        b = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--no-open", action="store_true")
    a = ap.parse_args()
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    url = f"http://{'127.0.0.1' if a.host == '0.0.0.0' else a.host}:{a.port}/"
    print(f"serving on {url}", flush=True)
    if not a.no_open:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    srv.serve_forever()


if __name__ == "__main__":
    main()
