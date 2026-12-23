# Solar recorder and dashboard for the ESP32-C6 APsystems ECU

Records an APsystems microinverter system on your own Linux server, without the
APsystems cloud, and shows it on a web page. It works with the
[ESP32-C6 APsystems ECU](https://github.com/leaberry/ESP32C6-APsystems-ECU).

![The dashboard: 88 panels in 22 groups of four, each showing its own watts, with the day's power graph and a calendar below](docs/dashboard.png)

- Every panel fills up as it makes more power.
- The graph shows the whole day, for the system or for one inverter.
- The calendar opens any recorded day, and "Play the day" plays it back.
- A missed reading is stored as missed, never as zero.

## What it has been tested with

One system: 22 QS1 inverters (88 panels) and an ECU running the
[`qs1-mesh-22` branch](https://github.com/Finalappstudios-cmyk/ESP32C6-APsystems-ECU/tree/qs1-mesh-22),
recorded on an Ubuntu server with Docker. It has only been running since
December 22, 2026.

It expects four panels per inverter, as the QS1 has. The YC600, DS3 and QT2 have
not been tried.

## How it works

Three small Python programs, each in its own container. They need no extra
Python packages.

| Program | What it does |
|---|---|
| `recorder.py` | Reads every inverter from the ECU once a minute over Modbus/TCP (read-only) |
| `panels.py` | Receives the numbers of every single panel, which the ECU sends over MQTT |
| `dashboard.py` | Serves the web page on port 8095 |

Everything is stored in one SQLite file, `data/solar.db`.

## Set it up

You need a Linux computer that is always on, with Docker and Docker Compose.

1. Download the files and make the folder for the recordings:

   ```sh
   git clone https://github.com/Finalappstudios-cmyk/solar-dashboard.git
   cd solar-dashboard
   mkdir data
   cp .env.example .env
   ```

2. Open `.env` and fill in your ECU's address, the number of inverters, your time
   zone and your rough location.
3. The containers run as user 1000, which is the first user on most Ubuntu
   systems. If `id -u` shows another number, change `user:` in `compose.yml`.
4. On the ECU, check that the Modbus server is on (**Menu > Polling and access**).
   It is on by default.
5. Start it:

   ```sh
   docker compose up -d
   ```

6. Open `http://<your server>:8095`. The first reading appears within a minute or two.

### Numbers for every single panel

Without this step, each panel shows its inverter's average. On the ECU, open
**Menu > MQTT** and set:

| Setting | Value |
|---|---|
| Broker address | your server's address |
| Port | 1883 |
| Username and password | empty |
| Home Assistant | off |
| Domoticz | on |
| Message format | 3 |
| Publish topic | anything, for example `solar/panels` |

- On ECU version 1.5.0 this connection kept dropping at the login. The
  `qs1-mesh-22` branch has a fix.
- `panels.py` takes port 1883. If you already run an MQTT broker on that server,
  the two will clash.
- It is not a real broker. It only listens to the ECU's address and never passes
  a message on.

### Check that it is recording

```sh
docker compose exec solar-recorder python /app/recorder.py status
docker compose exec solar-panels python /app/panels.py status
```

## Try it without an ECU

This shows a pretend system at 1 PM on <http://127.0.0.1:8000>. Tested with
Python 3.13.

```sh
cd app
python3 demo_data.py 13 0 8000
```

The tests run with `python3 -m unittest` in the same folder.

## Good to know

- **Keep it on your home network.** The page has no password. Don't open port
  8095 or 1883 to the internet.
- **Which panel is which is a guess.** The page draws an inverter's inputs 1 and 2
  on top and 3 and 4 below. Your wiring may differ.
- **There is no backup yet.** Before copying `data/`, stop the containers with
  `docker compose stop`, or the copy may be incomplete.
- On the two days a year when the clocks change, times on the page are an hour
  off after the change.
- The trees and snow follow the seasons of the northern hemisphere.

## License

[MIT](LICENSE). Claude wrote the code with me.
