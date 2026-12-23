"""Settings shared by the three programs. They come from the file .env."""
import os
from datetime import timezone
from zoneinfo import ZoneInfo

DB = os.environ.get("SOLAR_DB", "/data/solar.db")
ECU_HOST = os.environ.get("ECU_HOST", "")
INVERTERS = int(os.environ.get("INVERTERS", "22"))
PANEL_WATTS = int(os.environ.get("PANEL_WATTS", "320"))
LAT, LON = float(os.environ.get("LAT", "51.48")), float(os.environ.get("LON", "0"))
ZONE = os.environ.get("TIME_ZONE", "UTC")
LOCAL = timezone.utc if ZONE == "UTC" else ZoneInfo(ZONE)
