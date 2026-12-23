"""Pretend recordings, for the tests and for trying the dashboard without an ECU.

    python demo_data.py 13 0 8000    a pretend day at 13:00, on http://127.0.0.1:8000
"""
import math
import random
from datetime import date, datetime, timedelta

import dashboard
import panels
import recorder
from settings import INVERTERS


def make(path, first, until, seed=5):
    """Fills a database from the date `first` up to the local time `until`."""
    dashboard.DB = path
    rnd, db = random.Random(seed), recorder.open_db(path)
    db.execute("PRAGMA synchronous=OFF")
    db.executescript(panels.SCHEMA)
    energy = [rnd.randrange(200, 1500) for _ in range(INVERTERS)]
    exact = [float(e) for e in energy]
    share = [0.95 + rnd.random() * 0.07 for _ in range(INVERTERS)]
    share[INVERTERS * 3 // 5] = 0.6  # one inverter in the shade
    end, day = int(until.timestamp()), first
    while dashboard.midnight(day) <= end:
        start, (rise, sunset) = dashboard.midnight(day), dashboard.sun_times(day)
        kind = rnd.choice("ssmmd")
        phase = [rnd.random() * 7 for _ in range(4)]
        for m in range(0, 1440):
            ts = start + m * 60
            if ts > end:
                break
            light = max(0.0, math.sin(math.pi * (m - rise) / (sunset - rise))) if rise < m < sunset else 0
            cloud = {"s": .97, "d": .16 + .04 * math.sin(m / 17 + phase[0]),
                     "m": min(1, max(.12, .6 + .4 * math.sin(m / 31 + phase[1]) + .3 * math.sin(m / 7 + phase[2])))}[kind]
            units = []
            for k in range(INVERTERS):
                serial = "80600000%04d" % (k + 1)
                w = 1190 * light ** 1.2 * cloud * share[k]
                exact[k] += w / 60
                blank = dict.fromkeys(("volts", "hertz", "temp_c", "dc_watts", "dc_volts", "dc_amps"))
                dark = not rise <= m <= sunset
                asleep = not dark and w < 6
                missed = asleep or (not dark and rnd.random() < .02) or (day.day == 9 and k == 4 and m > 800)
                units.append((k + 1, {"serial": serial, "ok": not dark and not missed, "night": dark,
                                      "watts": 0 if dark else None if missed else round(w),
                                      "energy_wh": int(exact[k]), **blank}))
            if day.day == 5 and 690 <= m < 760:
                recorder.store_offline(db, ts)
            else:
                recorder.store(db, ts, {"energy_wh": int(sum(exact))}, units)
                if day > first:  # the first day has no single panels, like the real recordings
                    with db:
                        for slot, unit in units:
                            if unit["watts"]:
                                part = [unit["watts"] * 2.5 * (1 + .03 * math.sin(slot * 5 + n * 2)) for n in range(4)]
                                if slot == 9:
                                    part[2] *= .35  # one weak panel
                                db.execute("INSERT INTO panel(ts, inverter_id, p1, p2, p3, p4) VALUES(?,?,?,?,?,?)",
                                           [ts + 2, slot] + [round(p) for p in part])
        day += timedelta(days=1)
    db.close()
    dashboard.now = lambda: end + 20


if __name__ == "__main__":
    import os
    import sys
    import tempfile
    from http.server import ThreadingHTTPServer
    path = os.path.join(tempfile.mkdtemp(), "demo.db")
    make(path, date(2027, 1, 19), datetime(2027, 1, 23, int(sys.argv[1]), int(sys.argv[2]), tzinfo=dashboard.LOCAL))
    dashboard.PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
    print("demo ready", flush=True)
    ThreadingHTTPServer(("127.0.0.1", int(sys.argv[3])), dashboard.Handler).serve_forever()
