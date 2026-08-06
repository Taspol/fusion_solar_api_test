"""Client for the Huawei FusionSolar (SmartPVMS) Northbound API.

Shared by the exploration notebooks. Handles the parts the raw API leaves to the
caller: token extraction from response headers, `failCode` checking, automatic
re-login on session expiry, and back-off on rate limiting.
"""

from __future__ import annotations

import json
import os
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

__all__ = [
    "FusionSolarClient",
    "FusionSolarError",
    "FAIL_CODES",
    "DEV_TYPES",
    "load_config",
    "find_env_file",
    "normalize_base_url",
    "to_ms",
    "day_collect_time",
    "date_range",
    "chunked",
]


# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------

FAIL_CODES = {
    0: "Success",
    305: "Not authenticated / token expired — log in again",
    401: "This API account lacks permission for the endpoint",
    407: "Called too frequently — rate limited",
    20007: "Station (plant) not found",
    20008: "Device not found",
    20400: "Wrong username/password, or the account is locked",
    20056: "Parameter error / account not authorized for Northbound access",
}

DEV_TYPES = {
    1: "String inverter",
    2: "SmartLogger",
    8: "STS",
    10: "EMI (weather station)",
    13: "Protocol converter",
    16: "General device",
    17: "Grid meter",
    22: "PID",
    37: "Pinnet data logger",
    38: "Residential inverter",
    39: "Battery (ESS)",
    40: "Backup box",
    41: "ESS",
    45: "PLC",
    46: "Optimizer",
    47: "Power sensor",
    62: "Dongle",
    63: "Distributed SmartLogger",
    70: "Safety box",
}


class FusionSolarError(RuntimeError):
    """Raised when the API reports a business-level failure (failCode != 0)."""

    def __init__(self, endpoint: str, fail_code: Any, message: str, payload: dict):
        self.endpoint = endpoint
        self.fail_code = fail_code
        self.payload = payload
        super().__init__(f"{endpoint} failed (failCode={fail_code}): {message}")


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

def find_env_file(start: Path | None = None) -> Path | None:
    """Locate a .env file starting at `start` (default: cwd), walking upwards."""
    here = start or Path.cwd()
    for directory in [here, *here.parents]:
        candidate = directory / ".env"
        if candidate.is_file():
            return candidate
    return None


def normalize_base_url(domain: str) -> str:
    """Accept 'intl.fusionsolar.huawei.com' or 'https://intl.../' -> clean base URL."""
    domain = domain.strip().rstrip("/")
    if not domain.startswith(("http://", "https://")):
        domain = "https://" + domain
    # Tolerate someone pasting the full endpoint path into .env.
    for suffix in ("/thirdData/login", "/thirdData"):
        if domain.endswith(suffix):
            domain = domain[: -len(suffix)]
    return domain


def load_config(env_path: Path | None = None) -> dict:
    """Read credentials from .env and return a validated config dict."""
    env_path = env_path or find_env_file()
    if env_path is None:
        raise FileNotFoundError(
            "No .env file found. Copy .env.example to .env and fill in your credentials."
        )
    load_dotenv(env_path, override=True)

    raw_domain = os.getenv("FUSIONSOLAR_DOMAIN", "")
    username = os.getenv("FUSIONSOLAR_USERNAME", "")
    password = os.getenv("FUSIONSOLAR_PASSWORD", "")

    missing = [
        name
        for name, value in [
            ("FUSIONSOLAR_DOMAIN", raw_domain),
            ("FUSIONSOLAR_USERNAME", username),
            ("FUSIONSOLAR_PASSWORD", password),
        ]
        if not value
    ]
    if missing:
        raise ValueError(f"Missing required variables in {env_path}: {', '.join(missing)}")

    verify = os.getenv("FUSIONSOLAR_VERIFY_SSL", "true").strip().lower()
    return {
        "env_path": env_path,
        "base_url": normalize_base_url(raw_domain),
        "username": username,
        "password": password,
        "verify_ssl": verify not in {"false", "0", "no"},
    }


# --------------------------------------------------------------------------
# Time helpers
# --------------------------------------------------------------------------

def to_ms(dt: datetime) -> int:
    """Datetime -> Unix milliseconds. Naive datetimes are treated as UTC."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def day_collect_time(day: date, utc_offset_hours: float = 0.0) -> int:
    """`collectTime` that unambiguously identifies a calendar day.

    The backend resolves the day from collectTime in the **plant's** timezone, so
    a naive midnight-UTC timestamp can land on the neighbouring day. We aim at
    12:00 *local* time and convert back to UTC, which is safely mid-day for the
    plant regardless of offset.

    `utc_offset_hours` is the plants' timezone offset, e.g. 7 for Thailand.
    """
    local_noon = datetime(day.year, day.month, day.day, 12, 0, tzinfo=timezone.utc)
    return to_ms(local_noon - timedelta(hours=utc_offset_hours))


def date_range(start: date, end: date) -> list[date]:
    """Every calendar day from `start` to `end`, inclusive."""
    if end < start:
        raise ValueError(f"end ({end}) is before start ({start})")
    return [start + timedelta(days=offset) for offset in range((end - start).days + 1)]


# --------------------------------------------------------------------------
# Client
# --------------------------------------------------------------------------

class FusionSolarClient:
    """Minimal client for the FusionSolar / SmartPVMS Northbound API."""

    #: The API accepts at most this many plants per KPI call.
    MAX_STATIONS_PER_CALL = 100

    def __init__(self, base_url: str, username: str, password: str,
                 verify_ssl: bool = True, timeout: int = 60,
                 min_interval: float = 0.0):
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.timeout = timeout
        self.min_interval = min_interval  # seconds to space out consecutive calls
        self.token: str | None = None
        self._last_call_at = 0.0
        self.session = requests.Session()
        self.session.verify = verify_ssl
        self.session.headers.update({
            "Content-Type": "application/json",
            "Accept": "application/json",
        })
        self.call_log: list[dict] = []

    @classmethod
    def from_env(cls, env_path: Path | None = None, **kwargs) -> "FusionSolarClient":
        config = load_config(env_path)
        return cls(
            config["base_url"], config["username"], config["password"],
            verify_ssl=config["verify_ssl"], **kwargs,
        )

    # -- auth ------------------------------------------------------------
    def login(self) -> str:
        url = f"{self.base_url}/thirdData/login"
        body = {"userName": self.username, "systemCode": self.password}
        response = self.session.post(url, json=body, timeout=self.timeout)
        response.raise_for_status()

        data = response.json()
        if not data.get("success"):
            fail_code = data.get("failCode")
            raise FusionSolarError(
                "/thirdData/login", fail_code,
                FAIL_CODES.get(fail_code, data.get("message", "unknown error")), data,
            )

        # The token lives in the response headers, and occasionally only in a cookie.
        token = response.headers.get("XSRF-TOKEN") or self.session.cookies.get("XSRF-TOKEN")
        if not token:
            raise RuntimeError(
                "Login reported success but no XSRF-TOKEN was returned. "
                f"Headers seen: {list(response.headers.keys())}"
            )

        self.token = token
        self.session.headers["XSRF-TOKEN"] = token
        return token

    def ensure_login(self) -> None:
        if self.token is None:
            self.login()

    # -- generic call ----------------------------------------------------
    def post(self, endpoint: str, body: dict | None = None,
             max_retries: int = 3, retry_wait: int = 65) -> dict:
        """POST to a /thirdData endpoint and return the parsed response."""
        self.ensure_login()
        url = f"{self.base_url}/thirdData/{endpoint.lstrip('/')}"
        body = body or {}
        started = time.time()
        relogged = False

        for attempt in range(1, max_retries + 1):
            self._throttle()
            response = self.session.post(url, json=body, timeout=self.timeout)
            response.raise_for_status()
            data = response.json()
            fail_code = data.get("failCode", 0)

            if data.get("success") and fail_code == 0:
                self._log(endpoint, body, True, fail_code, time.time() - started)
                return data

            # Session expired — refresh the token once and retry immediately.
            if fail_code == 305 and not relogged:
                relogged = True
                self.login()
                continue

            # Rate limited — wait out the window, then retry.
            if fail_code == 407 and attempt < max_retries:
                print(f"  [407] rate limited on {endpoint}; waiting {retry_wait}s "
                      f"(attempt {attempt}/{max_retries})")
                time.sleep(retry_wait)
                continue

            self._log(endpoint, body, False, fail_code, time.time() - started)
            raise FusionSolarError(
                endpoint, fail_code,
                FAIL_CODES.get(fail_code, data.get("message", "unknown error")), data,
            )

        self._log(endpoint, body, False, 407, time.time() - started)
        raise FusionSolarError(endpoint, 407, FAIL_CODES[407], {})

    def _throttle(self) -> None:
        """Space out consecutive calls by `min_interval` seconds."""
        if self.min_interval <= 0:
            return
        wait = self.min_interval - (time.time() - self._last_call_at)
        if wait > 0:
            time.sleep(wait)
        self._last_call_at = time.time()

    def _log(self, endpoint: str, body: dict, ok: bool, fail_code: Any, elapsed: float) -> None:
        self.call_log.append({
            "endpoint": endpoint,
            "request": json.dumps(body),
            "ok": ok,
            "failCode": fail_code,
            "seconds": round(elapsed, 2),
        })

    # -- plants ----------------------------------------------------------
    def get_station_list(self) -> list[dict]:
        """Legacy plant list. Deprecated by Huawei in favour of `stations`."""
        return self.post("getStationList", {}).get("data") or []

    def get_stations(self, page_no: int = 1) -> dict:
        """Current, paginated plant list. Returns plantCode/plantName."""
        return self.post("stations", {"pageNo": page_no}).get("data") or {}

    def list_all_stations(self) -> list[dict]:
        """Every visible plant, using `stations` with fallback to `getStationList`.

        Normalizes both field namings to `stationCode` / `stationName`.
        """
        stations: list[dict] = []
        try:
            page_no = 1
            while True:
                page = self.get_stations(page_no=page_no)
                stations.extend(page.get("list") or [])
                page_count = page.get("pageCount") or 1
                if page_no >= page_count:
                    break
                page_no += 1
        except FusionSolarError:
            stations = self.get_station_list()

        for station in stations:
            station.setdefault("stationCode", station.get("plantCode"))
            station.setdefault("stationName", station.get("plantName"))
        return stations

    # -- KPIs ------------------------------------------------------------
    def get_station_real_kpi(self, station_codes: str) -> list[dict]:
        return self.post("getStationRealKpi", {"stationCodes": station_codes}).get("data") or []

    def get_kpi_station_hour(self, station_codes: str, collect_time_ms: int) -> list[dict]:
        """Hourly rows for the *day* containing `collect_time_ms` (plant timezone).

        One call covers a single day for up to 100 plants. Use `day_collect_time()`
        to build `collect_time_ms` so timezone edges don't select the wrong day.
        """
        return self.post(
            "getKpiStationHour",
            {"stationCodes": station_codes, "collectTime": collect_time_ms},
        ).get("data") or []

    # -- devices ---------------------------------------------------------
    def get_dev_list(self, station_codes: str) -> list[dict]:
        return self.post("getDevList", {"stationCodes": station_codes}).get("data") or []

    def get_dev_real_kpi(self, dev_ids: str, dev_type_id: int) -> list[dict]:
        return self.post(
            "getDevRealKpi",
            {"devIds": dev_ids, "devTypeId": dev_type_id},
        ).get("data") or []

    # -- alarms ----------------------------------------------------------
    def query_alarm_list(self, station_codes: str, begin_ms: int, end_ms: int,
                         language: str = "en_US") -> list[dict]:
        return self.post(
            "queryAlarmList",
            {
                "stationCodes": station_codes,
                "beginTime": begin_ms,
                "endTime": end_ms,
                "language": language,
            },
        ).get("data") or []


def chunked(items: list, size: int) -> list[list]:
    """Split `items` into lists of at most `size` elements."""
    return [items[i:i + size] for i in range(0, len(items), size)]
