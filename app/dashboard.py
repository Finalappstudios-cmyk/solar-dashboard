"""Serves the solar dashboard: one page and two read-only answers from the
recorder's database. Standard library only. It never writes to the database.

    /                        the page (index.html)
    /api/day?date=2026-12-22 one day, minute by minute (today when left out)
    /api/month?month=2026-12 kWh for each day of a month
    /health
"""
import gzip
import json
import math
import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from settings import DB, INVERTERS, LAT, LOCAL, LON, PANEL_WATTS

PAGE = os.environ.get("PAGE", "/app/index.html")
PORT = int(os.environ.get("PORT", "8000"))

SHORT_GAP = 10       # minutes: a miss this short is filled in from its neighbours
SLEEPY = 40          # watts: below this near sunrise or sunset an inverter is asleep, not missing
TWILIGHT = 90        # minutes after sunrise and before sunset
MAX_WATTS = 1300     # more energy than this could make is a counter jump, not production
GRACE = 6            # seconds the recorder may need to read the ECU after the full minute
ROUND = 90           # seconds: the panels of a reading taken during a round arrive at most this much later
LOOKBACK = 8 * 3600  # the evening before, so the first step of a day is counted


def now():
    return time.time()


def connect():
    db = sqlite3.connect("file:%s?mode=ro" % DB, uri=True, timeout=10)
    db.execute("PRAGMA query_only=1")
    return db


def midnight(day):
    return int(datetime(day.year, day.month, day.day, tzinfo=LOCAL).timestamp())


def sun_times(day):
    """Sunrise and sunset in minutes after local midnight (NOAA approximation)."""
    g = 2 * math.pi / 365 * (day.timetuple().tm_yday - 0.5)
    eqt = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                    - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    dec = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
           + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    lat = math.radians(LAT)
    half = math.degrees(math.acos(math.cos(math.radians(90.833)) / (math.cos(lat) * math.cos(dec))
                                  - math.tan(lat) * math.tan(dec))) * 4
    offset = datetime(day.year, day.month, day.day, 12, tzinfo=LOCAL).utcoffset()
    noon = 720 - 4 * LON - eqt + offset.total_seconds() / 60
    return round(noon - half), round(noon + half)


def fill(values, last, rise, sunset):
    """Fills short misses in one inverter's day; longer ones stay None."""
    known = [m for m, v in enumerate(values) if v is not None and m <= last]
    for a, b in zip(known, known[1:]):
        asleep = values[a] <= SLEEPY and values[b] <= SLEEPY and (b <= rise + TWILIGHT or a >= sunset - TWILIGHT)
        if 1 < b - a and (b - a <= SHORT_GAP or asleep):
            for m in range(a + 1, b):
                values[m] = round(values[a] + (values[b] - values[a]) * (m - a) / (b - a))
    if known and known[-1] < last:
        a = known[-1]
        asleep = values[a] <= SLEEPY and (last <= rise + TWILIGHT or a >= sunset - TWILIGHT)
        if last - a <= SHORT_GAP or asleep:
            for m in range(a + 1, last + 1):
                values[m] = 0 if last - a > SHORT_GAP else values[a]


def read_panels(db, ident, watts, start, a0, last):
    """Watts of the inverter's four panels for every minute, or None when none were recorded.
    The recorder can read an inverter in the middle of a round, but its panels are only sent when the round
    is over. So a minute takes the next message when that one adds up to the inverter's number."""
    rows = db.execute("SELECT ts, p1, p2, p3, p4 FROM panel WHERE inverter_id=? AND ts>? AND ts<=? AND p1 IS NOT NULL ORDER BY ts",
                      (ident, start + (a0 - SHORT_GAP) * 60, start + last * 60 + ROUND)).fetchall()
    if not rows:
        return None
    panels, i = [[], [], [], []], -1
    for m in range(a0, last + 1):
        t = start + m * 60 + GRACE
        while i + 1 < len(rows) and rows[i + 1][0] <= t:
            i += 1
        fits = lambda n: abs(sum(rows[n][1:]) / 10 - watts[m]) <= 2
        use = i if i >= 0 and t - rows[i][0] <= SHORT_GAP * 60 + GRACE else None
        if watts[m] and i + 1 < len(rows) and rows[i + 1][0] <= start + m * 60 + ROUND and fits(i + 1) and not (use is not None and fits(use)):
            use = i + 1
        for k in range(4):
            panels[k].append(None if watts[m] is None else 0 if not watts[m] else round(rows[use][k + 1] / 10) if use is not None else None)
    return panels


def energy_step(step, seconds):
    return step if 0 < step <= MAX_WATTS * seconds / 3600 + 60 else 0


def read_day(db, day):
    start, today = midnight(day), datetime.fromtimestamp(now(), LOCAL).date()
    rise, sunset = sun_times(day)
    snaps = [((ts - start) // 60, status) for ts, status in db.execute(
        "SELECT ts, status FROM snapshot WHERE ts>=? AND ts<? ORDER BY ts", (start, start + 86400))]
    newest = db.execute("SELECT ts, status FROM snapshot ORDER BY ts DESC LIMIT 1").fetchone()
    a0, a1 = rise - 30, sunset + 30
    if day == today and snaps:
        a0 = min(a0, snaps[-1][0])  # after midnight, today is still only night
    result = {"date": day.isoformat(), "today": today.isoformat(), "rise": rise, "set": sunset, "a0": a0, "a1": a1,
              "now": int((now() - midnight(today)) // 60), "age": int(now() - newest[0]) if newest else None,
              "ecu": newest[1] if newest else None, "first": snaps[0][0] if snaps else None}
    last = a1 if day < today else min(a1, snaps[-1][0] if snaps else -1)
    result["last"] = last if snaps and last >= a0 else None
    if result["last"] is None:
        return result
    night = [m for m, status in snaps if status == "night"]
    inverters, heard = [], [0] * 1440
    has_panels = db.execute("SELECT 1 FROM sqlite_master WHERE name='panel'").fetchone()
    for ident, slot, serial in db.execute("SELECT id, slot, serial FROM inverter ORDER BY slot, id").fetchall():
        rows = db.execute("SELECT ts, ok, watts, energy_wh FROM reading WHERE inverter_id=? AND ts>=? AND ts<? ORDER BY ts",
                          (ident, start - LOOKBACK, start + 86400)).fetchall()
        if not rows or (rows[-1][0] < start and not night):
            continue
        watts, steps, before, seen = [None] * 1440, [0] * 1440, None, -99
        for m in night:
            watts[m] = 0
        for ts, ok, w, wh in rows:
            m = (ts - start) // 60
            if before and wh is not None and ts >= start:
                steps[m] += energy_step(wh - before[1], ts - before[0])
            if wh is not None:
                before = (ts, wh)
            if ok and ts >= start:
                watts[m] = w
                for k in range(max(m, seen + SHORT_GAP + 1), min(m + SHORT_GAP + 1, 1440)):
                    heard[k] += 1
                seen = m
        fill(watts, last, rise, sunset)
        total, energy = 0, []
        for m in range(last + 1):
            total += steps[m]
            energy.append(total)
        total += sum(steps[last + 1:])
        energy[-1] = total  # anything counted after the drawn part still belongs to the day
        inverters.append({"slot": slot, "serial": serial[-5:], "w": watts[a0:last + 1], "wh": energy[a0:]})
        panels = read_panels(db, ident, watts, start, a0, last) if has_panels else None
        if panels:
            inverters[-1]["p"] = panels
    result["inverters"] = inverters
    columns = list(zip(*(i["w"] for i in inverters))) or [()] * (last - a0 + 1)
    result["w"] = [sum(v for v in c if v is not None) if any(v is not None for v in c) else None for c in columns]
    result["wh"] = [sum(c) for c in zip(*(i["wh"] for i in inverters))] or [0] * (last - a0 + 1)
    result["heard"] = heard[a0:last + 1]
    best = max((w for w in result["w"] if w is not None), default=0)
    result["peak"] = {"w": best, "at": a0 + result["w"].index(best)} if best else None
    return result


_finished = {}


def day_energy(db, day):
    """Wh made on one day, or None when nothing was recorded."""
    if day in _finished:
        return _finished[day]
    start = midnight(day)
    made, rows = db.execute(
        "SELECT SUM(CASE WHEN ts>=? AND d>0 AND d<=?*dt/3600.0+60 THEN d ELSE 0 END), SUM(ts>=?) FROM ("
        " SELECT ts, energy_wh-LAG(energy_wh) OVER w AS d, ts-LAG(ts) OVER w AS dt FROM reading"
        " WHERE ts>=? AND ts<? WINDOW w AS (PARTITION BY inverter_id ORDER BY ts))",
        (start, MAX_WATTS, start, start - LOOKBACK, start + 86400)).fetchone()
    value = (made or 0) if rows else None
    if midnight(day) + 86400 + 900 < now():
        _finished[day] = value
    return value


def read_month(db, year, month):
    day, days = date(year, month, 1), []
    today = datetime.fromtimestamp(now(), LOCAL).date()
    while day.month == month:
        days.append(None if day > today else day_energy(db, day))
        day += timedelta(days=1)
    first = db.execute("SELECT MIN(ts) FROM snapshot").fetchone()[0]
    return {"month": "%04d-%02d" % (year, month), "today": today.isoformat(), "wh": days,
            "weekday": (date(year, month, 1).weekday() + 1) % 7,
            "first": datetime.fromtimestamp(first, LOCAL).date().isoformat() if first else None}


class BadRequest(Exception):
    pass


def answer(path, query):
    if path == "/api/day":
        text = query.get("date", [None])[0]
        try:
            day = date.fromisoformat(text) if text else datetime.fromtimestamp(now(), LOCAL).date()
        except ValueError:
            raise BadRequest("date must look like 2026-12-22")
        if not 2020 <= day.year <= 2100:
            raise BadRequest("date is out of range")
        with closing(connect()) as db:
            return read_day(db, day)
    text = query.get("month", [datetime.fromtimestamp(now(), LOCAL).strftime("%Y-%m")])[0]
    found = re.fullmatch(r"(20[2-9]\d)-(0[1-9]|1[0-2])", text)
    if not found:
        raise BadRequest("month must look like 2026-12")
    with closing(connect()) as db:
        return read_month(db, int(found[1]), int(found[2]))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30

    def reply(self, code, kind, body):
        packed = len(body) > 1000 and "gzip" in self.headers.get("Accept-Encoding", "")
        if packed:
            body = gzip.compress(body, 5)
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        if packed:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; img-src 'self' data:")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        url = urlsplit(self.path)
        try:
            if url.path == "/":
                with open(PAGE, "rb") as page:
                    settings = json.dumps({"inverters": INVERTERS, "panelWatts": PANEL_WATTS}).encode()
                    return self.reply(200, "text/html; charset=utf-8", page.read().replace(b'"__SETTINGS__"', settings))
            if url.path in ("/api/day", "/api/month"):
                return self.send_json(200, answer(url.path, parse_qs(url.query)))
            if url.path == "/health":
                with closing(connect()) as db:
                    db.execute("SELECT 1 FROM snapshot LIMIT 1").fetchone()
                return self.send_json(200, {"ok": True})
            self.send_json(404, {"error": "not found"})
        except BadRequest as error:
            self.send_json(400, {"error": str(error)})
        except sqlite3.Error as error:
            print("database problem:", error, flush=True)
            self.send_json(503, {"error": "the recordings cannot be read right now"})

    do_HEAD = do_GET

    def send_json(self, code, data):
        self.reply(code, "application/json", json.dumps(data, separators=(",", ":")).encode())

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    print("dashboard on port %d" % PORT, flush=True)
    ThreadingHTTPServer(("", PORT), Handler).serve_forever()
