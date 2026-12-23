import json, os, tempfile, threading, unittest, urllib.error, urllib.request
from datetime import date, datetime
from http.server import ThreadingHTTPServer
for name in ("TIME_ZONE", "LAT", "LON", "INVERTERS"): os.environ.pop(name, None)  # the tests use the standard settings
import dashboard as d, demo_data, panels, recorder as r

at = lambda *a: datetime(*a, tzinfo=d.LOCAL)


def unit(serial, watts, wh, night=False):
    return {"serial": serial, "ok": watts is not None and not night, "night": night, "watts": watts, "energy_wh": wh,
            **dict.fromkeys(("volts", "hertz", "temp_c", "dc_watts", "dc_volts", "dc_amps"))}


class Small(unittest.TestCase):
    """A few hand-made readings on 2026-12-22."""
    def setUp(self):
        d.DB = os.path.join(tempfile.mkdtemp(), "t.db"); d._finished.clear()
        self.db = r.open_db(d.DB); self.day = date(2026, 12, 22); self.start = d.midnight(self.day)
        d.now = lambda: self.start + 20 * 3600

    def put(self, minute, *units):
        r.store(self.db, self.start + minute * 60, {"energy_wh": 0}, [(i + 1, u) for i, u in enumerate(units)])

    def read(self):
        with d.closing(d.connect()) as db:
            return d.read_day(db, self.day), d.day_energy(db, self.day)

    def w(self, out, minute):
        return out["w"][minute - out["a0"]]

    def test_sun_times(self):  # Greenwich, in UTC
        rise, sunset = d.sun_times(self.day)
        self.assertAlmostEqual(rise, 8 * 60 + 4, delta=4); self.assertAlmostEqual(sunset, 15 * 60 + 54, delta=4)
        rise, sunset = d.sun_times(date(2027, 6, 21))
        self.assertAlmostEqual(rise, 3 * 60 + 43, delta=5); self.assertAlmostEqual(sunset, 20 * 60 + 21, delta=5)

    def test_short_miss_is_filled_long_miss_is_not(self):
        self.put(800, unit("A", 500, 10), unit("B", 100, 10))
        self.put(801, unit("A", None, 10), unit("B", 100, 10))
        self.put(802, unit("A", 520, 10), unit("B", 100, 10))
        for m in range(803, 830): self.put(m, unit("A", None, 10), unit("B", 100, 10))
        self.put(830, unit("A", 540, 10), unit("B", 100, 10))
        out, _ = self.read()
        self.assertEqual([self.w(out, m) for m in (800, 801, 802, 815, 830)], [600, 610, 620, 100, 640])
        self.assertIsNone(out["inverters"][0]["w"][815 - out["a0"]])
        self.assertEqual([out["heard"][m - out["a0"]] for m in (801, 812, 815, 830)], [2, 2, 1, 2])

    def test_nothing_recorded_is_a_gap_not_zero(self):
        self.put(800, unit("A", 500, 10)); self.put(860, unit("A", 500, 10))
        out, _ = self.read()
        self.assertIsNone(self.w(out, 790)); self.assertIsNone(self.w(out, 830)); self.assertEqual(self.w(out, 860), 500)

    def test_single_panels(self):
        out, _ = self.read()
        self.db.executescript(panels.SCHEMA)
        self.put(800, unit("A", 300, 10), unit("B", 100, 10))
        for m in (801, 802, 803): self.put(m, unit("A", 400 + m - 800, 10), unit("B", 100, 10))
        self.put(804, unit("A", 0, 10), unit("B", 100, 10))
        for m in range(805, 830): self.put(m, unit("A", 408, 10), unit("B", 100, 10))
        def panel(second, *tenths):
            self.db.execute("INSERT INTO panel(ts, inverter_id, p1, p2, p3, p4) VALUES(?,1,?,?,?,?)",
                            (self.start + 801 * 60 + second, *tenths)); self.db.commit()
        panel(3, 1004, 1006, 0, 2000)          # belongs to 801: the recorder reads the ECU a few seconds after the minute
        panel(70, None, None, None, None)      # first reading after an ECU restart
        panel(115, 1010, 1010, 10, 2010)       # belongs to 803
        out, _ = self.read(); a, b = out["inverters"]
        show = lambda m: [p[m - out["a0"]] for p in a["p"]]
        self.assertEqual(show(800), [None] * 4)            # before panels were recorded
        self.assertEqual(show(801), [100, 101, 0, 200])
        self.assertEqual(show(802), [100, 101, 0, 200])    # nothing new yet: the last reading stays
        self.assertEqual(show(803), [101, 101, 1, 201])
        self.assertEqual(show(804), [0] * 4)               # the inverter really makes nothing
        self.assertEqual(show(812), [101, 101, 1, 201])
        self.assertEqual(show(820), [None] * 4)            # too old to still be true
        self.assertEqual(len(a["p"][0]), len(a["w"])); self.assertNotIn("p", b)

    def test_panels_come_from_the_same_reading_as_their_inverter(self):
        self.db.executescript(panels.SCHEMA)
        for m, w in ((800, 400), (801, 200), (802, 200), (803, 300), (804, 120)): self.put(m, unit("A", w, 10))
        for second, each in ((-10, 1000), (75, 500), (140, 505), (400, 300)):  # 801 was read during the round that ended 15 s into it
            self.db.execute("INSERT INTO panel(ts, inverter_id, p1, p2, p3, p4) VALUES(?,1,?,?,?,?)", (self.start + 800 * 60 + second, *[each] * 4))
        self.db.commit()
        out, _ = self.read(); p = out["inverters"][0]["p"][0]; show = lambda m: p[m - out["a0"]]
        self.assertEqual([show(m) for m in (800, 801, 802)], [100, 50, 50])
        self.assertEqual(show(803), 50)   # nothing adds up: the newest known reading
        self.assertEqual(show(804), 50)   # the fitting message came far too late to belong to it

    def test_starts_and_ends_at_zero(self):
        for m in range(420, 485): self.put(m, unit("A", 0, 10, True))
        for m in range(485, 520): self.put(m, unit("A", None, 10))
        self.put(520, unit("A", 8, 10)); self.put(521, unit("A", 9, 11))
        self.put(935, unit("A", 7, 900))
        for m in range(936, 955): self.put(m, unit("A", None, 900))
        for m in range(955, 1005): self.put(m, unit("A", 0, 900, True))
        out, _ = self.read()
        self.assertEqual((out["w"][0], out["w"][-1]), (0, 0)); self.assertNotIn(None, out["w"][:520 - out["a0"]])
        self.assertNotIn(None, out["w"][935 - out["a0"]:])

    def test_energy_ignores_resets_and_jumps(self):
        self.put(-60, unit("A", 0, 1000, True))
        for m, wh in ((700, 1000), (701, 1010), (702, 0), (703, 1010), (704, 1020), (705, 900), (706, 912), (707, 9000), (708, 9005)):
            self.put(m, unit("A", 600, wh))
        out, energy = self.read()
        self.assertEqual(energy, 10 + 10 + 12 + 5); self.assertEqual(out["wh"][-1], energy)

    def test_energy_made_while_the_recorder_was_off_counts(self):
        self.put(-300, unit("A", 0, 1000, True)); self.put(720, unit("A", 600, 2500))
        out, energy = self.read()
        self.assertEqual((energy, out["wh"][-1]), (1500, 1500))

    def test_empty_day(self):
        out, energy = self.read()
        self.assertIsNone(out["last"]); self.assertIsNone(energy)


class Night(unittest.TestCase):
    def test_after_midnight_shows_zeros(self):
        demo_data.make(os.path.join(tempfile.mkdtemp(), "n.db"), date(2027, 1, 8), at(2027, 1, 9, 2, 0)); d._finished.clear()
        with d.closing(d.connect()) as db: day = d.read_day(db, date(2027, 1, 9))
        self.assertEqual((day["last"], day["a0"], day["ecu"], len(day["inverters"]), day["w"], day["wh"]), (120, 120, "night", 22, [0], [0]))


class Month(unittest.TestCase):
    """Three pretend weeks, read through the web server."""
    @classmethod
    def setUpClass(cls):
        demo_data.make(os.path.join(tempfile.mkdtemp(), "m.db"), date(2027, 1, 1), at(2027, 1, 10, 13, 0))
        d._finished.clear(); d.PAGE = __file__
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), d.Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown(); cls.server.server_close()

    def get(self, path):
        with urllib.request.urlopen("http://127.0.0.1:%d%s" % (self.server.server_port, path)) as reply:
            return json.load(reply)

    def test_full_day(self):
        day = self.get("/api/day?date=2027-01-02")
        self.assertEqual(len(day["inverters"]), 22); self.assertEqual((day["w"][0], day["w"][-1]), (0, 0))
        self.assertNotIn(None, day["w"]); self.assertEqual(len(day["w"]), day["a1"] - day["a0"] + 1)
        power = sum(day["w"]) / 60
        self.assertAlmostEqual(day["wh"][-1] / power, 1, delta=.03)
        self.assertGreater(day["heard"][300], 20)

    def test_month_matches_the_days(self):
        month = self.get("/api/month?month=2027-01")
        self.assertEqual((len(month["wh"]), month["weekday"], month["first"], month["wh"][10]), (31, 5, "2027-01-01", None))
        for n in (1, 5, 9, 10):
            self.assertEqual(self.get("/api/day?date=2027-01-%02d" % n)["wh"][-1], month["wh"][n - 1])

    def test_today_stops_at_now(self):
        day = self.get("/api/day")
        self.assertEqual((day["date"], day["last"], day["ecu"]), ("2027-01-10", 780, "ok")); self.assertLess(day["age"], 60)
        self.assertGreater(day["w"][-1], 0)

    def test_outage_is_a_gap(self):
        day = self.get("/api/day?date=2027-01-05")
        self.assertIsNone(day["w"][725 - day["a0"]]); self.assertIsNotNone(day["w"][770 - day["a0"]])

    def test_bad_requests(self):
        for path, code in (("/api/day?date=x", 400), ("/api/month?month=2027-13", 400), ("/api/day?date=0001-01-01", 400),
                           ("/dashboard.py", 404), ("/../data/solar.db", 404)):
            with self.assertRaises(urllib.error.HTTPError) as error: self.get(path)
            self.assertEqual(error.exception.code, code)

    def test_cannot_write(self):
        with d.closing(d.connect()) as db, self.assertRaises(Exception): db.execute("DELETE FROM reading")


if __name__ == "__main__":
    unittest.main()
