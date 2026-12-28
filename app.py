#!/usr/bin/env python3
"""Web UI for the Ukraine exit planner (stdlib only).

  python3 app.py                                        # desktop: serves 127.0.0.1:8080, opens the browser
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

MODES = [("train", "train"), ("bus", "bus"), ("marshrutka", "marshrutka"), ("foot", "on foot"), ("flight", "fly")]


def _mode_checks(q):
    rows = []
    for key, label in MODES:
        ck = " checked" if q.get("m_" + key, "1") == "1" else ""
        rows.append(f'<label><input type="hidden" name="m_{key}" value="0">'
                    f'<input type="checkbox" name="m_{key}" value="1"{ck}> {label}</label>')
    return "".join(rows)



def _page(q, body="", error=""):
    d = q.get("date") or (date.today() + timedelta(days=7)).isoformat()
    err = f"<div class='err'>{html.escape(error)}</div>" if error else ""
    live_ck = " checked" if q.get("live", "1") == "1" else ""
    mx_ck = " checked" if q.get("matrix", "0") == "1" else ""

    def inp(label, name, value, typ="text", extra=""):
        return (f'<div class="f"><label for="{name}">{label}</label>'
                f'<input id="{name}" type="{typ}" name="{name}" value="{html.escape(str(value))}"{extra}></div>')

    fields = "".join([
        inp("from", "origin", q.get("origin", "Kyiv")),
        inp("to", "to", q.get("to", "randstad")),
        inp("date", "date", d, "date"),
        inp("± days", "window", q.get("window", "3"), "number", ' min="0" max="14"'),
        inp("start", "start", q.get("start", "00:00"), "time"),
        inp("adults", "adults", q.get("adults", "1"), "number", ' min="1" max="9"'),
        inp("max legs", "maxlegs", q.get("maxlegs", "6"), "number", ' min="1" max="8"'),
        inp("max wait h", "maxwait", q.get("maxwait", "0"), "number", ' min="0" max="72"'),
    ])
    form_inner = (f'<form method="get" action="/run"><div class="fields">{fields}</div>'
                  f'<div class="modes"><span class="mlab">modes</span>{_mode_checks(q)}</div>'
                  f'<div class="rowbar"><div class="toggles">'
                  f'<label><input type="hidden" name="live" value="0">'
                  f'<input type="checkbox" name="live" value="1"{live_ck}> live fares</label>'
                  f'<label><input type="hidden" name="matrix" value="0">'
                  f'<input type="checkbox" name="matrix" value="1"{mx_ck}> day-by-day</label>'
                  f'</div><button type="submit">Compare »</button></div></form>')
    inner = R.window("SEARCH — ONE-WAY TICKET · пошук квитка", form_inner) + err + body
    return R.shell("GTFO: Ukraine", R.TRYZUB + "<span><b>GTFO</b>: UKRAINE"
                   "<span class=\"brand-ua\">УКРАЇНА</span><span class='beta'>beta</span></span>",
                   '<div class="stamp"><span class="flagdot"></span>ways out, to/from Ukraine<br>'
                   '<span class="on">● online</span></div>', inner)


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
    h = ['<section><h2><span class="num">01</span>Day by day</h2><table class="board"><thead><tr>'
         '<th>date</th><th colspan="2">cheapest</th><th>route</th><th colspan="2">fastest</th><th>route</th>'
         '</tr></thead><tbody>']
    for dd, rs in rows:
        if not rs:
            h.append(f'<tr><td>{dd.strftime("%d %b")}</td><td colspan="6">none</td></tr>')
            continue
        c = min(rs, key=lambda r: (r["cost"], r["hours"]))
        f = min(rs, key=lambda r: (r["hours"], r["cost"]))
        h.append(f'<tr><td>{dd.strftime("%d %b")}</td>'
                 f'<td class="price">€{c["cost"]:.0f}</td><td class="dur">{c["hours"]:.0f}<small>h</small></td>'
                 f'<td class="route">{R.route_html(c)}</td>'
                 f'<td class="price">€{f["cost"]:.0f}</td><td class="dur">{f["hours"]:.0f}<small>h</small></td>'
                 f'<td class="route">{R.route_html(f)}</td></tr>')
    h.append('</tbody></table></section>')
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
    modes = [k for k, _ in MODES if q.get("m_" + k, "1") == "1"]
    if not modes:
        raise ValueError("select at least one mode of transport")
    try:
        maxlegs = max(1, min(int(q.get("maxlegs", 6)), 8))
        maxwait = max(0, min(int(q.get("maxwait", 0)), 72))
    except ValueError:
        raise ValueError("max legs and max wait must be numbers")

    edges = list(g["edges"])
    if live and "flight" in modes:
        d1 = (d - timedelta(days=win)).isoformat()
        d2 = (d + timedelta(days=win)).isoformat()
        edges += R.live_flight_edges(g, d1, d2)
    edges = [e for e in edges if e["mode"] in modes]
    paths = R.find_paths(edges, origin, set(dests), maxlegs)
    args = argparse.Namespace(date=d.isoformat(), start=start, window=win, adults=adults,
                              top=10, offline=not live, matrix=matrix, max_legs=maxlegs)
    tz0 = ZoneInfo(tzs[origin])
    if matrix:
        rows = []
        for k in range(-win, win + 1):
            dd = d + timedelta(days=k)
            st = datetime.combine(dd, dtime(hh, mm), tzinfo=tz0)
            rows.append((dd, R.pareto(R.evaluate(paths, st, tzs))))
        return _matrix_html(rows)
    st = datetime.combine(d, dtime(hh, mm), tzinfo=tz0)
    routes = R.all_routes(paths, st, tzs, max_wait=maxwait)
    if not routes:
        return f"<p class='sub'>no route {html.escape(origin)} → {html.escape(to_label)} with those modes within {maxlegs} legs</p>"
    return R.render_body(origin, to_label, routes, args, g, live, len(R.load_ground_live()))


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
