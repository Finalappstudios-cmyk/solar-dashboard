import os, socket, struct, tempfile, threading, unittest
import recorder as r


def block(serial, watts, state, wh, missing=False):
    regs = [0] * r.COUNT
    regs[0], regs[1] = 0x5375, 0x6E53
    regs[r.SERIAL:r.SERIAL + 16] = struct.unpack(">16H", serial.encode().ljust(32, b"\0"))
    regs[r.WATTS] = regs[r.DC_WATTS] = 0x8000 if watts is None else watts & 0xFFFF
    regs[r.ENERGY], regs[r.ENERGY + 1] = wh >> 16, wh & 0xFFFF
    regs[r.STATE] = state
    regs[r.VOLTS], regs[r.HERTZ], regs[r.TEMP], regs[r.DC_VOLTS], regs[r.DC_AMPS] = (
        (0xFFFF, 0xFFFF, 0x8000, 0xFFFF, 0xFFFF) if missing else (241, 5998, 0xFFFB, 352, 123))
    return regs


day = lambda s, w, wh=70000: block(s, w, 4 if w else 8, wh)
missed = lambda s, wh=70000: block(s, None, 2, wh, True)
night = lambda s, wh=70000: block(s, 0, 2, wh, True)


class FakeEcu:
    def __init__(self, units, cut=False):
        self.units, self.cut = units, cut
        self.server = socket.create_server(("127.0.0.1", 0))
        self.port = self.server.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                client, _ = self.server.accept()
            except OSError:
                return
            with client:
                while True:
                    q = client.recv(12)
                    if len(q) < 12:
                        break
                    tx, unit = struct.unpack(">H", q[:2])[0], q[6]
                    if self.cut and unit == 3:
                        break
                    if unit not in self.units:
                        client.sendall(struct.pack(">HHHBBB", tx, 0, 3, unit, 0x83, 2)); continue
                    data = struct.pack(">%dH" % r.COUNT, *self.units[unit])
                    reply = struct.pack(">HHHBBB", tx, 0, 3 + len(data), unit, 3, len(data)) + data
                    client.sendall(reply[:40]); client.sendall(reply[40:])


def snap(*units):
    return r.decode(day("ECU", 0, 140000)), [(i + 1, r.decode(u)) for i, u in enumerate(units)]


class Tests(unittest.TestCase):
    def setUp(self):
        self.db = r.open_db(os.path.join(tempfile.mkdtemp(), "t.db"))

    def rows(self, sql):
        return self.db.execute(sql).fetchall()

    def test_reads_over_the_network(self):
        ecu = FakeEcu({1: day("ECU", 900, 140001), 2: day("A1", 655), 4: missed("C3")})
        total, inv = r.read_ecu("127.0.0.1", ecu.port)
        self.assertEqual(total["energy_wh"], 140001)
        self.assertEqual([s for s, _ in inv], [1, 3])
        a = inv[0][1]
        self.assertEqual((a["serial"], a["watts"], a["volts"], a["hertz"], a["temp_c"], a["dc_volts"], a["dc_amps"]),
                         ("A1", 655, 241, 59.98, -5, 35.2, 12.3))
        self.assertTrue(a["ok"]); self.assertFalse(inv[1][1]["ok"]); self.assertFalse(inv[1][1]["night"])

    def test_missed_is_not_zero(self):
        r.store(self.db, 60, *snap(day("A", 500), missed("B")))
        self.assertEqual(self.rows("SELECT status,configured,reporting,producing,watts,energy_wh FROM snapshot"),
                         [("ok", 2, 1, 1, 500, 140000)])
        self.assertEqual(self.rows("SELECT ok,watts,volts FROM reading ORDER BY inverter_id"), [(1, 500, 241), (0, None, None)])

    def test_nobody_reporting_by_day_has_no_total(self):
        r.store(self.db, 60, *snap(missed("A"), missed("B")))
        self.assertEqual(self.rows("SELECT status,reporting,watts FROM snapshot"), [("ok", 0, None)])

    def test_day_starts_and_ends_at_zero(self):
        dark, light = snap(night("A"), night("B")), snap(day("A", 7), day("B", 9))
        for ts, s in ((60, dark), (120, dark), (180, light), (240, light), (300, dark), (360, dark)):
            r.store(self.db, ts, *s)
        self.assertEqual(self.rows("SELECT ts,watts FROM snapshot ORDER BY ts"),
                         [(60, 0), (120, 0), (180, 16), (240, 16), (300, 0), (360, 0)])
        self.assertEqual(self.rows("SELECT ts,watts FROM reading WHERE inverter_id=1 ORDER BY ts"),
                         [(60, 0), (120, 0), (180, 7), (240, 7), (300, 0)])

    def test_first_inverter_awake_is_not_night(self):
        self.assertIn("1 of 2", r.store(self.db, 60, *snap(day("A", 5), night("B"))))

    def test_offline_is_recorded_and_recovers(self):
        def broken(): raise OSError("no route")
        self.assertIn("not reachable", r.look(self.db, 60, broken, lambda s: None))
        self.assertIn("1 of 1", r.look(self.db, 120, lambda: snap(day("A", 5)), lambda s: None))
        self.assertEqual(self.rows("SELECT ts,status,watts FROM snapshot ORDER BY ts"), [(60, "ecu_offline", None), (120, "ok", 5)])

    def test_half_an_answer_stores_no_readings(self):
        ecu = FakeEcu({1: day("ECU", 1), 2: day("A", 5), 3: day("B", 6)}, cut=True)
        r.look(self.db, 60, lambda: r.read_ecu("127.0.0.1", ecu.port), lambda s: None)
        self.assertEqual(self.rows("SELECT status FROM snapshot"), [("ecu_offline",)])
        self.assertEqual(self.rows("SELECT * FROM reading"), [])

    def test_history_follows_the_serial_when_a_slot_moves(self):
        r.store(self.db, 60, *snap(day("A", 1), day("B", 2)))
        r.store(self.db, 120, *snap(day("B", 3), day("A", 4)))
        self.assertEqual(self.rows("SELECT serial,slot FROM inverter ORDER BY serial"), [("A", 2), ("B", 1)])
        self.assertEqual(self.rows("SELECT watts FROM reading JOIN inverter ON id=inverter_id WHERE serial='A' ORDER BY ts"), [(1,), (4,)])


if __name__ == "__main__":
    unittest.main()
