"""Records the solar system once a minute, forever.

Reads the ESP32 ECU over Modbus/TCP (read-only, no password) and stores every
inverter in an SQLite file. Standard library only.

    python recorder.py           run the recorder
    python recorder.py status    show what has been recorded
    python recorder.py health    exit 0 when the recorder is working

Times are stored as UTC seconds. A missed reading is stored as a missed reading,
never as zero; night is stored as a real zero.
"""
import os
import signal
import socket
import sqlite3
import struct
import sys
import threading
import time
from datetime import datetime

from settings import DB, ECU_HOST as HOST, INVERTERS as SLOTS, LOCAL

PORT = int(os.environ.get("ECU_PORT", "502"))
INTERVAL = int(os.environ.get("INTERVAL_SECONDS", "60"))

# Offsets into the ECU's SunSpec register block (see SUNSPEC.md in the ECU project).
BASE, COUNT = 40000, 124
SERIAL, VOLTS, WATTS, HERTZ, ENERGY = 52, 80, 84, 86, 94
DC_AMPS, DC_VOLTS, DC_WATTS, TEMP, STATE = 97, 99, 101, 103, 108

SCHEMA = """
CREATE TABLE IF NOT EXISTS inverter (
  id INTEGER PRIMARY KEY, serial TEXT NOT NULL UNIQUE,
  slot INTEGER NOT NULL, first_seen INTEGER NOT NULL);
-- One row per look at the ECU. status: ok, night, or ecu_offline.
CREATE TABLE IF NOT EXISTS snapshot (
  ts INTEGER PRIMARY KEY, status TEXT NOT NULL,
  configured INTEGER, reporting INTEGER, producing INTEGER,
  watts INTEGER,        -- sum of the inverters that reported
  energy_wh INTEGER);   -- the ECU's running total for the whole system
-- One row per inverter per look. ok=0 means it missed; its values are NULL.
CREATE TABLE IF NOT EXISTS reading (
  ts INTEGER NOT NULL, inverter_id INTEGER NOT NULL REFERENCES inverter(id),
  ok INTEGER NOT NULL, watts INTEGER, volts INTEGER, hertz REAL, temp_c INTEGER,
  dc_watts INTEGER, dc_volts REAL, dc_amps REAL, energy_wh INTEGER,
  PRIMARY KEY (inverter_id, ts)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS reading_ts ON reading(ts);
"""


class EcuError(Exception):
    pass


def receive(sock, size):
    data = b""
    while len(data) < size:
        part = sock.recv(size - len(data))
        if not part:
            raise EcuError("ECU closed the connection")
        data += part
    return data


def read_unit(sock, unit, tx):
    """The register block of one unit, or None when that slot is empty."""
    sock.sendall(struct.pack(">HHHBBHH", tx, 0, 6, unit, 3, BASE, COUNT))
    got_tx, protocol, length = struct.unpack(">HHH", receive(sock, 6))
    if got_tx != tx or protocol or not 3 <= length <= 260:
        raise EcuError("unexpected reply")
    body = receive(sock, length)
    if body[1] & 0x80:
        return None
    if body[0] != unit or body[2] != COUNT * 2 or len(body) != 3 + COUNT * 2:
        raise EcuError("reply has the wrong size")
    regs = struct.unpack(">%dH" % COUNT, body[3:])
    if regs[0] != 0x5375 or regs[1] != 0x6E53:
        raise EcuError("reply is not a SunSpec block")
    return regs


def unsigned(value, scale=1):
    return None if value == 0xFFFF else value if scale == 1 else round(value * scale, 2)


def signed(value):
    return None if value == 0x8000 else value - 0x10000 if value & 0x8000 else value


def decode(regs):
    text = struct.pack(">16H", *regs[SERIAL:SERIAL + 16])
    watts, state = signed(regs[WATTS]), regs[STATE]
    return {
        "serial": text.split(b"\0")[0].decode("ascii", "replace").strip(),
        "ok": state in (4, 5, 8) and watts is not None,
        "night": state == 2 and watts == 0,
        "watts": watts, "volts": unsigned(regs[VOLTS]), "hertz": unsigned(regs[HERTZ], 0.01),
        "temp_c": signed(regs[TEMP]), "dc_watts": signed(regs[DC_WATTS]),
        "dc_volts": unsigned(regs[DC_VOLTS], 0.1), "dc_amps": unsigned(regs[DC_AMPS], 0.1),
        "energy_wh": regs[ENERGY] << 16 | regs[ENERGY + 1],
    }


def read_ecu(host=HOST, port=PORT):
    """(whole system, [(slot, inverter), ...])"""
    with socket.create_connection((host, port), timeout=8) as sock:
        sock.settimeout(8)
        total = read_unit(sock, 1, 1)
        if total is None:
            raise EcuError("the ECU has no system total")
        inverters = []
        for slot in range(1, SLOTS + 1):
            regs = read_unit(sock, slot + 1, slot + 1)
            if regs is not None:
                inverters.append((slot, decode(regs)))
        return decode(total), inverters


def open_db(path=DB):
    db = sqlite3.connect(path, timeout=30)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=FULL")
    db.executescript(SCHEMA)
    return db


def inverter_id(db, serial, slot, ts):
    db.execute("INSERT INTO inverter(serial, slot, first_seen) VALUES(?,?,?) "
               "ON CONFLICT(serial) DO UPDATE SET slot=excluded.slot WHERE slot<>excluded.slot",
               (serial, slot, ts))
    return db.execute("SELECT id FROM inverter WHERE serial=?", (serial,)).fetchone()[0]


def store_zeros(db, ts, inverters):
    for slot, inv in inverters:
        db.execute("INSERT OR IGNORE INTO reading(ts, inverter_id, ok, watts, energy_wh) VALUES(?,?,1,0,?)",
                   (ts, inverter_id(db, inv["serial"], slot, ts), inv["energy_wh"]))


def store(db, ts, total, inverters):
    """Writes one look at the ECU, all of it or nothing."""
    inverters = [(slot, inv) for slot, inv in inverters if inv["serial"]]
    night = bool(inverters) and all(inv["night"] for _, inv in inverters)
    good = [inv for _, inv in inverters if inv["ok"]]
    before = db.execute("SELECT ts, status FROM snapshot ORDER BY ts DESC LIMIT 1").fetchone()
    with db:
        db.execute("INSERT OR REPLACE INTO snapshot VALUES(?,?,?,?,?,?,?)",
                   (ts, "night" if night else "ok", len(inverters), len(good),
                    sum(inv["watts"] > 0 for inv in good),
                    0 if night else sum(inv["watts"] for inv in good) if good else None,
                    total["energy_wh"]))
        if night:
            # One zero closes the day; the rest of the night is in snapshot.
            if not before or before[1] != "night":
                store_zeros(db, ts, inverters)
            return "night"
        if before and before[1] == "night":
            store_zeros(db, before[0], inverters)  # and one zero opens the next day
        for slot, inv in inverters:
            ident = inverter_id(db, inv["serial"], slot, ts)
            live = [inv[k] if inv["ok"] else None
                    for k in ("watts", "volts", "hertz", "temp_c", "dc_watts", "dc_volts", "dc_amps")]
            db.execute("INSERT OR REPLACE INTO reading VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (ts, ident, int(inv["ok"]), *live, inv["energy_wh"]))
    return "%d of %d reporting, %d W" % (len(good), len(inverters), sum(i["watts"] for i in good))


def store_offline(db, ts):
    with db:
        db.execute("INSERT OR IGNORE INTO snapshot(ts, status) VALUES(?, 'ecu_offline')", (ts,))


def look(db, ts, read=read_ecu, pause=time.sleep):
    for attempt in (1, 2):
        try:
            total, inverters = read()
            return store(db, ts, total, inverters)
        except (OSError, EcuError) as error:
            problem = error
            if attempt == 1:
                pause(5)
    store_offline(db, ts)
    return "ECU not reachable: %s" % problem


def local(ts):
    return datetime.fromtimestamp(ts, LOCAL).strftime("%Y-%m-%d %H:%M:%S")


def run():
    stop = threading.Event()
    for name in (signal.SIGTERM, signal.SIGINT):
        signal.signal(name, lambda *_: stop.set())
    db = open_db()
    print("recording %s every %d s into %s" % (HOST, INTERVAL, DB), flush=True)
    last = None
    while not stop.is_set():
        ts = int(time.time()) // INTERVAL * INTERVAL
        if ts != last:
            last = ts
            try:
                result = look(db, ts, pause=stop.wait)
            except sqlite3.Error as error:  # e.g. disk full: keep trying
                result = "DATABASE PROBLEM: %s" % error
            print(local(ts), result, flush=True)
        stop.wait(max(0.2, (int(time.time()) // INTERVAL + 1) * INTERVAL - time.time()))
    db.close()


def status():
    db = sqlite3.connect("file:%s?mode=ro" % DB, uri=True, timeout=30)
    looks, first, newest = db.execute("SELECT COUNT(*), MIN(ts), MAX(ts) FROM snapshot").fetchone()
    if not looks:
        print("nothing recorded yet")
        return
    print("recorded %d looks from %s to %s" % (looks, local(first), local(newest)))
    print("%d inverter readings, %d missed" % db.execute(
        "SELECT COALESCE(SUM(ok),0), COALESCE(SUM(ok=0),0) FROM reading").fetchone())
    for ts, state, configured, reporting, watts, wh in db.execute(
            "SELECT ts,status,configured,reporting,watts,energy_wh FROM snapshot ORDER BY ts DESC LIMIT 5"):
        print("%s  %-11s %s/%s  %s W  %s Wh" % (local(ts), state, reporting, configured, watts, wh))


def health():
    db = sqlite3.connect("file:%s?mode=ro" % DB, uri=True, timeout=10)
    newest = db.execute("SELECT MAX(ts) FROM snapshot").fetchone()[0]
    sys.exit(0 if newest and time.time() - newest < 5 * INTERVAL else 1)


if __name__ == "__main__":
    {"status": status, "health": health}.get(sys.argv[1] if len(sys.argv) > 1 else "", run)()
