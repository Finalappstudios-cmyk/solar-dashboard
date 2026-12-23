"""The panel receiver, tested with the same bytes the ECU's MQTT library sends."""
import contextlib
import io
import os
import socket
import sqlite3
import struct
import tempfile
import threading
import time
import unittest

import panels
import recorder

SERIAL = "806000000007"


def text(s):
    return struct.pack(">H", len(s)) + s.encode()


def packet(first, body):
    size, out = len(body), b""
    while True:
        out += bytes([size % 128 | (128 if size > 127 else 0)])
        size //= 128
        if not size:
            return bytes([first]) + out + body


def message(serial=SERIAL, pwr="109.9,108.0,0.0,112.4", dcc="3.3,3.2,0.0,3.4", freq="60.0"):
    # LEGACY_MQTT.ino, format 3, a four-panel inverter
    return ('{"inv_serial":"%s","freq":%s,"temp":-4.1,"acv":64.2,"signal":61.0,"polled":1,"dcv":[34.1,34.0,0.0,33.9],'
            '"dcc":[%s],"pwr":[%s],"pwr_total":330.30,"en":[120.25,119.04,0.00,121.90],"energy_total":361.19}'
            % (serial, freq, dcc, pwr)).encode()


CONNECT = packet(0x10, text("MQTT") + bytes([4, 0xC2]) + struct.pack(">H", 150) + text("ECU") + text("") + text(""))
SUBSCRIBE = packet(0x82, struct.pack(">H", 2) + text("ECU/in") + b"\0")


def publish(payload, first=0x31):
    return packet(first, text("solar/panels") + payload)


class PanelReceiver(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = os.path.join(self.folder.name, "t.db")
        db = recorder.open_db(self.path)
        with db:
            recorder.inverter_id(db, SERIAL, 7, 1)
        db.close()
        self.server = panels.Receiver(("127.0.0.1", 0), self.path, {"127.0.0.1"})
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .02}, daemon=True).start()
        self.out = io.StringIO()
        self.quiet = contextlib.redirect_stdout(self.out)
        self.quiet.__enter__()

    def tearDown(self):
        self.quiet.__exit__(None, None, None)
        self.server.shutdown()
        self.server.server_close()
        self.server.store.db.close()
        self.folder.cleanup()

    def open(self):
        s = socket.create_connection(self.server.server_address, timeout=5)
        self.addCleanup(s.close)
        return s

    def ecu(self):
        s = self.open()
        s.sendall(CONNECT)
        self.assertEqual(s.recv(10), b"\x20\2\0\0")
        s.sendall(SUBSCRIBE)
        self.assertEqual(s.recv(10), b"\x90\3\0\2\0")
        return s

    def settle(self, s):
        """A ping is answered only after everything before it was handled."""
        s.sendall(b"\xc0\0")
        self.assertEqual(s.recv(100), b"\xd0\0")  # and nothing else was sent to the ECU

    def rows(self):
        db = sqlite3.connect(self.path)
        try:
            return db.execute("SELECT * FROM panel ORDER BY ts, inverter_id").fetchall()
        finally:
            db.close()

    def test_records_the_four_panels(self):
        s = self.ecu()
        s.sendall(publish(message()))
        self.settle(s)
        (row,) = self.rows()
        self.assertLess(abs(row[0] - time.time()), 5)
        self.assertEqual(row[1:], (1, 1099, 1080, 0, 1124, 341, 340, 0, 339, 33, 32, 0, 34, 1202, 1190, 0, 1219))

    def test_message_arriving_in_pieces(self):
        s = self.ecu()
        for byte in publish(message()):
            s.sendall(bytes([byte]))
        self.settle(s)
        self.assertEqual(len(self.rows()), 1)

    def test_only_the_ecu_is_listened_to(self):
        self.server.allow = {"192.0.2.1"}
        s = self.open()
        try:
            s.sendall(CONNECT)
            self.assertEqual(s.recv(10), b"")
        except ConnectionError:
            pass
        self.assertIn("refused", self.out.getvalue())

    def test_commands_are_never_passed_on(self):
        ecu, other = self.ecu(), self.ecu()
        other.sendall(packet(0x31, text("ECU/in") + b'{"throttle":0,"val":20}'))
        self.settle(other)
        self.settle(ecu)
        self.assertEqual(self.rows(), [])

    def test_bad_messages_are_skipped_and_the_connection_stays(self):
        s = self.ecu()
        for bad in (b"", b"{", b"[]", b'{"test":"solar/panels"}', message(serial="999"), message(pwr="1,2,3"),
                    message(pwr="nan,1.0,1.0,1.0"), message(pwr="-5.0,1.0,1.0,1.0"), message(pwr="9999.0,1.0,1.0,1.0")):
            s.sendall(publish(bad))
        self.settle(s)
        self.assertEqual(self.rows(), [])
        s.sendall(publish(message(freq="inf")))  # an odd value we do not use must not cost the reading
        self.settle(s)
        self.assertEqual(len(self.rows()), 1)

    def test_first_reading_after_an_ecu_restart_has_unknown_power(self):
        s = self.ecu()
        s.sendall(publish(message(pwr="0.0,0.0,0.0,0.0")))
        self.settle(s)
        self.assertEqual(self.rows()[0][2:6], (None,) * 4)
        self.server.store.save(message(pwr="0.0,0.0,0.0,0.0", dcc="0.0,0.0,0.0,0.0"), 50)
        self.assertEqual(self.rows()[0][2:6], (0,) * 4)  # dark panels really make 0 W

    def test_wrong_protocols_are_turned_away(self):
        for first in (b"GET / HTTP/1.1\r\n\r\n", publish(message()), b"\x10\xff\xff\xff\xff\xff", packet(0x10, b"x" * 3000)):
            s = self.open()
            try:
                s.sendall(first)
                self.assertEqual(s.recv(10), b"")
            except ConnectionError:
                pass
        self.assertEqual(self.rows(), [])

    def test_a_locked_or_full_database_does_not_stop_the_receiver(self):
        s = self.ecu()
        self.server.store.db.execute("DROP TABLE panel")
        s.sendall(publish(message()))
        self.settle(s)
        self.server.store.db.executescript(panels.SCHEMA)
        s.sendall(publish(message()))
        self.settle(s)
        self.assertEqual(len(self.rows()), 1)


if __name__ == "__main__":
    unittest.main()
