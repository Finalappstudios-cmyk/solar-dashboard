"""Records every single panel. Standard library only.

The ECU sends each inverter's four panels over MQTT after every round. This is
the receiving end: just enough of an MQTT 3.1.1 broker for that one sender. It
only listens. It never passes a message on, so nobody can use it to send the
ECU a command (the ECU would accept "limit the power" by MQTT).

    python panels.py           run the receiver
    python panels.py status    show what has been recorded
    python panels.py health    exit 0 when the receiver is listening

ECU settings (MQTT page): this server's address, port 1883, no user or
password, Home Assistant off, Domoticz on, message format 3.
"""
import json
import math
import os
import re
import signal
import socket
import socketserver
import sqlite3
import struct
import sys
import threading
import time
from datetime import datetime

from settings import DB, ECU_HOST as ALLOW, LOCAL  # ALLOW: the only address that is listened to

PORT = int(os.environ.get("PORT", "1883"))
LIMIT = 2048  # bytes; the ECU's own messages stay under 640

# Whole numbers in tenths: p = watts, v = volts, a = amps, e = the inverter's own
# watt-hour counter (it can start over). Panels are in the inverter's input order.
# p is NULL when the ECU could not know the power yet (its first reading after a restart).
SCHEMA = """
CREATE TABLE IF NOT EXISTS panel (
  ts INTEGER NOT NULL, inverter_id INTEGER NOT NULL,
  p1 INTEGER, p2 INTEGER, p3 INTEGER, p4 INTEGER,
  v1 INTEGER, v2 INTEGER, v3 INTEGER, v4 INTEGER,
  a1 INTEGER, a2 INTEGER, a3 INTEGER, a4 INTEGER,
  e1 INTEGER, e2 INTEGER, e3 INTEGER, e4 INTEGER,
  PRIMARY KEY (inverter_id, ts)) WITHOUT ROWID;
"""


def open_db(path):
    db = sqlite3.connect(path, timeout=30, check_same_thread=False)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.executescript(SCHEMA)
    return db


class BadMessage(Exception):
    pass


def four(message, name, highest):
    values = message.get(name)
    if not isinstance(values, list) or len(values) != 4:
        raise BadMessage("%s is not four numbers" % name)
    for v in values:
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 0 <= v <= highest:
            raise BadMessage("%s has an impossible value" % name)
    return values


def understand(payload):
    """(serial, sixteen numbers in tenths) from one message of the ECU."""
    text = re.sub(r"(?<=[:,\[])-?(?:nan|inf)(?=[,\]}])", "null", payload.decode("ascii", "replace"))
    try:
        message = json.loads(text)
    except ValueError:
        raise BadMessage("not JSON")
    if not isinstance(message, dict) or not isinstance(message.get("inv_serial"), str):
        raise BadMessage("no inverter serial")
    watts, volts = four(message, "pwr", 700), four(message, "dcv", 120)
    amps, energy = four(message, "dcc", 40), four(message, "en", 1e8)
    if not any(watts) and sum(v * a for v, a in zip(volts, amps)) > 40:
        watts = [None] * 4  # the ECU has no earlier reading to compare with, so its 0 W is not real
    return message["inv_serial"], [None if v is None else round(v * 10) for v in watts + volts + amps + energy]


class Store:
    def __init__(self, path):
        self.db, self.lock, self.last_problem = open_db(path), threading.Lock(), None

    def save(self, payload, ts):
        """True when the message was recorded. Problems are reported once, not every minute."""
        try:
            serial, values = understand(payload)
            with self.lock, self.db:
                row = self.db.execute("SELECT id FROM inverter WHERE serial=?", (serial,)).fetchone()
                if not row:
                    raise BadMessage("inverter ...%s is not in the recordings" % serial[-5:])
                self.db.execute("INSERT OR REPLACE INTO panel VALUES(%s)" % ",".join("?" * 18),
                                [ts, row[0]] + values)
            self.last_problem = None
            return True
        except (BadMessage, sqlite3.Error) as error:
            if str(error) != self.last_problem:
                self.last_problem = str(error)
                print(local(ts), "not recorded: %s" % error, flush=True)
            return False


class Connection(socketserver.BaseRequestHandler):
    def exactly(self, size):
        data = b""
        while len(data) < size:
            part = self.request.recv(size - len(data))
            if not part:
                raise ConnectionError("closed")
            data += part
        return data

    def packet(self, first=None):
        kind, size = self.exactly(1)[0], 0
        if first is not None and kind != first:
            raise BadMessage("not MQTT")
        for place in range(4):
            byte = self.exactly(1)[0]
            size |= (byte & 127) << 7 * place
            if not byte & 128:
                break
        else:
            raise BadMessage("bad length")
        if size > LIMIT:
            raise BadMessage("message too long")
        return kind >> 4, kind & 15, self.exactly(size)

    def handle(self):
        who = self.client_address[0]
        if who not in self.server.allow:
            if who not in self.server.quiet:
                print(local(time.time()), "refused a connection from", who, flush=True)
            return
        self.request.settimeout(10)
        try:
            body = self.packet(first=0x10)[2]  # CONNECT
            if body[:6] != b"\0\4MQTT" or len(body) < 10:
                raise BadMessage("not MQTT 3.1.1")
            if body[6] != 4:
                self.request.sendall(b"\x20\2\0\1")
                return
            alive = struct.unpack(">H", body[8:10])[0]
            self.request.settimeout(alive * 1.5 if alive else 600)
            self.request.sendall(b"\x20\2\0\0")
            print(local(time.time()), "connected:", who, flush=True)
            self.listen()
        except BadMessage as error:
            print(local(time.time()), "closed %s: %s" % (who, error), flush=True)
        except OSError as error:
            print(local(time.time()), "disconnected: %s (%s)" % (who, error), flush=True)

    def listen(self):
        while True:
            kind, flags, body = self.packet()
            if kind == 3:  # PUBLISH
                size, quality = struct.unpack(">H", body[:2])[0] if len(body) > 1 else 9999, flags >> 1 & 3
                start = 2 + size + (2 if quality else 0)
                if len(body) < start or quality > 1:
                    raise BadMessage("bad publish")
                self.server.store.save(body[start:], int(time.time()))
                if quality:
                    self.request.sendall(b"\x40\2" + body[start - 2:start])
            elif kind == 8 and len(body) >= 5:  # SUBSCRIBE: agreed to, but nothing is ever sent
                self.request.sendall(b"\x90\3" + body[:2] + b"\0")
            elif kind == 12:  # PINGREQ
                self.request.sendall(b"\xd0\0")
            elif kind == 14:  # DISCONNECT
                return
            else:
                raise BadMessage("unexpected packet %d" % kind)


class Receiver(socketserver.ThreadingTCPServer):
    allow_reuse_address = os.name != "nt"
    daemon_threads = True
    quiet = ()

    def __init__(self, address, path, allow):
        self.store, self.allow = Store(path), allow
        super().__init__(address, Connection)

    def handle_error(self, request, client_address):
        print(local(time.time()), "problem with %s: %r" % (client_address[0], sys.exc_info()[1]), flush=True)


def local(ts):
    return datetime.fromtimestamp(ts, LOCAL).strftime("%Y-%m-%d %H:%M:%S")


def run():
    server = Receiver(("", PORT), DB, {ALLOW})
    server.quiet = {"127.0.0.1"}  # the health check
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start())
    print("listening for %s on port %d" % (ALLOW, PORT), flush=True)
    server.serve_forever()
    server.server_close()


def status():
    db = sqlite3.connect("file:%s?mode=ro" % DB, uri=True, timeout=30)
    count, first, newest = db.execute("SELECT COUNT(*), MIN(ts), MAX(ts) FROM panel").fetchone()
    if not count:
        print("no panel readings yet")
        return
    print("%d readings from %s to %s" % (count, local(first), local(newest)))
    for row in db.execute("SELECT slot, MAX(p.ts), p1, p2, p3, p4 FROM panel p JOIN inverter i ON i.id=p.inverter_id "
                          "WHERE p.ts>? GROUP BY slot ORDER BY slot", (newest - 600,)):
        print("%02d  %s  %s W" % (row[0], local(row[1])[11:], "  ".join("%5s" % ("?" if w is None else w / 10) for w in row[2:])))


def health():
    with socket.create_connection(("127.0.0.1", PORT), timeout=5):
        pass


if __name__ == "__main__":
    {"status": status, "health": health}.get(sys.argv[1] if len(sys.argv) > 1 else "", run)()
