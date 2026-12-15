#!/usr/bin/env python3
"""Claude Usage Tracker Daemon — Windows (Phase 2).

Reads the Claude OAuth token from the native-Windows credentials path and
polls the Anthropic API for rate-limit utilization data. BLE glue added in
later plans.
"""

import asyncio
import calendar
import datetime
import json
import logging
import logging.handlers
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import NamedTuple

import httpx
from bleak import BleakClient
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError

DEVICE_NAME = "Clawdmeter"
SERVICE_UUID = "4c41555a-4465-7669-6365-000000000001"
RX_CHAR_UUID = "4c41555a-4465-7669-6365-000000000002"
REQ_CHAR_UUID = "4c41555a-4465-7669-6365-000000000004"
# Standard BLE Battery Level (Battery Service 0x180F). The firmware already
# publishes it through NimBLEHIDDevice for the OS's own battery readout, so the
# daemon can read it with no firmware change.
BATTERY_LEVEL_UUID = "00002a19-0000-1000-8000-00805f9b34fb"

POLL_INTERVAL = 60
TICK = 5
CONNECT_RETRIES = 3        # D-01: attempts before giving up on a device
CONNECT_RETRY_DELAY = 2.0  # D-01: seconds between failed connect attempts
ZOMBIE_BREAK_LIMIT = 1     # D-03: consecutive write failures before abandoning a half-open link
                           # N=1: breaks at T=60s, leaves ~60s headroom for reconnect+poll inside 120s SLA
                           # N=2 would bust the 120s budget before reconnect even begins
RECONNECT_BACKOFF_CAP = 8  # D-05: fast-reconnect cap (seconds); keeps stacked retries inside 120s SLA
                           # ~5–10s band per CONTEXT.md Claude's Discretion; 8 chosen as middle ground

# Optional reset chime.
# Optional clock display. 
# Config lives under the same Clawdmeter dir as daemon.log.
CONFIG_FILE = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "Clawdmeter" / "config"


def _config_lines() -> list[str]:
    """The config file's lines, or [] when it is absent or unreadable.

    Read as UTF-8 explicitly. Path.read_text() with no encoding uses the
    Windows ANSI code page — cp950 on a Traditional-Chinese install — and
    config.example itself contains UTF-8 punctuation, so a copied config raised
    UnicodeDecodeError out of every setting reader and took the whole poll down
    with it. utf-8-sig also drops the BOM Notepad may write, which would
    otherwise glue itself to the first key and make it unrecognisable.
    """
    try:
        return CONFIG_FILE.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return []

API_URL = "https://api.anthropic.com/v1/messages"
API_HEADERS_TEMPLATE = {
    "anthropic-version": "2023-06-01",
    "anthropic-beta": "oauth-2025-04-20",
    "Content-Type": "application/json",
    "User-Agent": "claude-code/2.1.5",
}
API_BODY = {
    "model": "claude-haiku-4-5-20251001",
    "max_tokens": 1,
    "messages": [{"role": "user", "content": "hi"}],
}


def _build_file_logger() -> logging.Logger | None:
    """Create a rotating file logger for field diagnostics, or None.

    Autostart launches the tray under pythonw.exe, which has no console — stdout
    is discarded (and is in fact None, making print() unsafe). A rotating file is
    then the ONLY trail when the daemon stalls in the field. Windows-only: on the
    Linux dev box / CI the console print() suffices, and gating to win32 keeps the
    pure-helper unit tests from writing stray log files.
    """
    if sys.platform != "win32":
        return None
    logger = logging.getLogger("clawdmeter.daemon")
    if logger.handlers:
        return logger  # idempotent across re-import (tray imports this module)
    base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    path = base / "Clawdmeter" / "daemon.log"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            path, maxBytes=512 * 1024, backupCount=3, encoding="utf-8"
        )
    except OSError:
        return None  # best-effort — logging setup must never stop the daemon
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger


_FILE_LOGGER = _build_file_logger()


def log(msg: str) -> None:
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    # Under pythonw sys.stdout is None and print() would raise — guard it so a
    # missing console can never crash the daemon thread (the silent-freeze mode).
    try:
        print(line, flush=True)
    except (OSError, ValueError, AttributeError, RuntimeError):
        pass
    if _FILE_LOGGER is not None:
        _FILE_LOGGER.info(msg)


class AuthError(Exception):
    """Raised by poll_api on a genuine 401/403 — the token really is expired or
    invalid and the user must re-run `claude login`. Distinct from a None return,
    which means a TRANSIENT failure (network/DNS, timeout, rate-limit, 5xx) that
    must NOT be mislabeled as a token problem (SC#5: a boot-time `getaddrinfo
    failed` DNS blip wrongly fired the 'token expired' toast)."""

def read_chime_setting() -> str:
    """Read the `chime` option from the config file. One of: off|on.

    Defaults to "off" so the device stays silent until the user opts in.
    """
    try:
        if CONFIG_FILE.exists():
            for line in _config_lines():
                line = line.split("#", 1)[0].strip()
                if "=" not in line:
                    continue
                key, val = line.split("=", 1)
                if key.strip().lower() == "chime":
                    val = val.strip().lower()
                    if val in ("off", "on"):
                        return val
    except OSError:
        pass
    return "off"


def read_clock_setting() -> str:
    """Read the `clock` option from the config file. One of: off|auto|12|24.

    Defaults to "off" so existing setups keep showing "Usage" until opted in.
    """
    try:
        if CONFIG_FILE.exists():
            for line in _config_lines():
                line = line.split("#", 1)[0].strip()
                if "=" not in line:
                    continue
                key, val = line.split("=", 1)
                if key.strip().lower() == "clock":
                    val = val.strip().lower()
                    if val in ("off", "auto", "12", "24"):
                        return val
    except OSError:
        pass
    return "off"


def add_chime_field(payload: dict) -> None:
    """Add "c":1 to the payload when the config opts in, so the firmware may
    sound the session-reset chime. Omitted entirely when chime is off."""
    if read_chime_setting() == "on":
        payload["c"] = 1


def detect_hour_format() -> int:
    """Best-effort 12h/24h detection on Windows via the registry. Returns 12 or 24."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\International") as k:
            # iTime: "1" = 24-hour, "0" = 12-hour.
            val, _ = winreg.QueryValueEx(k, "iTime")
            return 24 if str(val).strip() == "1" else 12
    except (ImportError, OSError):
        return 24


def add_clock_fields(payload: dict) -> None:
    """Add "t" (local wall-clock epoch) + "tf" (12|24) when the config opts in."""
    clock = read_clock_setting()
    if clock == "off":
        return
    tf = 24 if clock == "24" else 12 if clock == "12" else detect_hour_format()
    payload["t"] = int(time.time()) + time.localtime().tm_gmtoff
    payload["tf"] = tf


_TICKER_RE = re.compile(r"^\d{4,6}$")
# Cap deliberately low. The whole payload has to fit one BLE write, and the
# usage fields already take about 130 bytes of it; four tickers is roughly
# 60 more. It is also about what a 480px screen can show at a readable size.
STOCKS_MAX = 4
STOCKS_TTL = 60          # TWSE quotes move continuously; the poll cycle is 60s


def read_stocks_setting() -> list[str]:
    """Read `stocks = 2330,0050,00878` — Taiwan tickers only, digits only.

    Returns [] when unset or unusable. These are the user's own holdings and
    they live in the user's own config file; nothing here writes them anywhere
    else, and config.example ships placeholders rather than anybody's actual
    positions.
    """
    try:
        if CONFIG_FILE.exists():
            for line in _config_lines():
                line = line.split("#", 1)[0].strip()
                if "=" not in line:
                    continue
                key, val = line.split("=", 1)
                if key.strip().lower() != "stocks":
                    continue
                val = val.strip()
                if val.lower() in ("", "off"):
                    return []
                out = [t for t in (p.strip() for p in val.split(",")) if _TICKER_RE.match(t)]
                return out[:STOCKS_MAX]
    except OSError:
        pass
    return []


def _tw_market_open(now: datetime.datetime) -> bool:
    """Taiwan equities: 09:00-13:30, Monday to Friday.

    Holidays are not modelled. On a closed holiday TWSE simply keeps returning
    the previous close, and the device marks anything outside these hours as
    closed anyway — so the failure mode is "correctly labelled as stale",
    which is the one that does not mislead.
    """
    if now.weekday() >= 5:
        return False
    minutes = now.hour * 60 + now.minute
    return 9 * 60 <= minutes < 13 * 60 + 30


_stocks_cache: dict = {"at": 0.0, "field": None, "open": 0}


async def add_stock_fields(payload: dict) -> None:
    """Add "k" — a compact quote string — when `stocks` is configured.

    Format, chosen to be short rather than pretty because it shares one BLE
    write with everything else:

        "k": "2330,2400.0,1.2|0050,106.45,-0.3"
        "ko": 1                       # market open right now

    ticker,last,percent-change, pipe separated. The device shows tickers rather
    than company names because every font on it is an ASCII subset — the same
    reason the degree sign is drawn rather than typed.

    Source is TWSE's own MIS endpoint: no key, no account. It is what their
    site calls rather than a documented API, so it is treated as best-effort —
    any failure adds nothing and the device shows no quotes rather than old
    ones.
    """
    tickers = read_stocks_setting()
    if not tickers:
        return

    now = time.time()
    if _stocks_cache["field"] and now - _stocks_cache["at"] < STOCKS_TTL:
        payload["k"] = _stocks_cache["field"]
        payload["ko"] = _stocks_cache["open"]
        return

    # tse_ covers listed stocks and ETFs; otc_ covers the OTC board. Which one
    # a ticker belongs to is not derivable from the number, so both are asked
    # for and whichever answers wins.
    channels = "|".join(f"tse_{t}.tw|otc_{t}.tw" for t in tickers)
    try:
        async with httpx.AsyncClient(timeout=8.0) as http:
            r = await http.get(
                "https://mis.twse.com.tw/stock/api/getStockInfo.jsp",
                params={"ex_ch": channels, "json": "1", "delay": "0"},
                headers={"User-Agent": "Mozilla/5.0"},
            )
            r.raise_for_status()
            data = r.json()
    except (httpx.HTTPError, ValueError, OSError) as e:
        log(f"stocks fetch failed: {e}")
        return

    by_ticker: dict[str, str] = {}
    # "open" has to mean "this number is live", not "the clock says so".
    any_live = False
    for row in data.get("msgArray") or []:
        code = row.get("c")
        if not code or code in by_ticker:
            continue
        # Finding the current price is not just reading "z".
        #
        # z is the price of the match happening right now and pz the one
        # before, and TWSE matches every five seconds — so between matches
        # BOTH are "-" even while the stock is trading heavily. Falling back to
        # y (yesterday's close) there is what the first version did, and it put
        # yesterday's number on screen under a line reading "market open". That
        # is the exact failure the "at last close" label exists to prevent,
        # arrived at from the other direction.
        #
        # The bid/ask ladder stays populated between matches, so its midpoint
        # is the live price to within a tick. Order: this match, last match,
        # mid, and only then yesterday.
        def num(v):
            try:
                f = float(v)
                return f if f > 0 else None
            except (TypeError, ValueError):
                return None

        last_f = num(row.get("z")) or num(row.get("pz"))
        if last_f is None:
            bid = num((row.get("b") or "").split("_")[0])
            ask = num((row.get("a") or "").split("_")[0])
            if bid and ask:
                last_f = (bid + ask) / 2.0
            elif bid or ask:
                last_f = bid or ask
        live = last_f is not None
        if not live:
            last_f = num(row.get("y"))       # nothing live: yesterday's close
        prev_f = num(row.get("y"))
        if last_f is None or prev_f is None:
            continue
        pct = ((last_f - prev_f) / prev_f * 100.0) if prev_f else 0.0
        any_live = any_live or live
        # Two decimals, trailing zeros stripped. A bid/ask midpoint lands on
        # half a tick (105.025), which is a precision the price does not have
        # and three decimals the screen cannot spare.
        by_ticker[code] = f"{code},{round(last_f, 2):g},{pct:+.1f}"

    if not by_ticker:
        return
    # Keep the user's configured order rather than whatever TWSE returned.
    field = "|".join(by_ticker[t] for t in tickers if t in by_ticker)
    if not field:
        return

    # Both conditions: the clock says trading hours AND at least one quote
    # came back live. Either alone has been wrong — the clock alone labelled
    # yesterday's closes as open.
    is_open = 1 if (_tw_market_open(datetime.datetime.now()) and any_live) else 0
    _stocks_cache["at"] = now
    _stocks_cache["field"] = field
    _stocks_cache["open"] = is_open
    payload["k"] = field
    payload["ko"] = is_open


_WEATHER_RE = re.compile(r"^-?\d{1,3}(\.\d+)?,-?\d{1,3}(\.\d+)?$")


def read_weather_setting() -> str:
    """Read the `weather` option. Returns "off", or "LAT,LON".

    A coordinate pair rather than a place name: Open-Meteo takes coordinates,
    and resolving a name would mean a second service, a second failure mode and
    a second thing to be wrong about. Anything that is not a plausible pair —
    including a typo — is "off", so a bad value never becomes a request with a
    junk query.
    """
    try:
        if CONFIG_FILE.exists():
            for line in _config_lines():
                line = line.split("#", 1)[0].strip()
                if "=" not in line:
                    continue
                key, val = line.split("=", 1)
                if key.strip().lower() == "weather":
                    val = val.strip().replace(" ", "")
                    if _WEATHER_RE.match(val):
                        return val
    except OSError:
        pass
    return "off"


# Open-Meteo publishes on a 15-minute cadence and asks for no API key. Polling
# it every cycle would be well over a thousand requests a day for at most 96
# distinct answers; the cache is the difference between using a free service
# and abusing one. In-process rather than on disk, because unlike the shell
# daemon this one is a long-lived process.
_weather_cache: dict = {"at": 0.0, "fields": {}}
WEATHER_TTL = 600


async def add_weather_fields(payload: dict) -> None:
    """Add wx/wt (+ mp/mu) when `weather = LAT,LON` is configured.

    Adds nothing at all when weather is off, the request fails, or the response
    does not parse — the payload is then exactly what it was, and the firmware's
    `doc["wx"] | -1` shows "no weather" rather than stale weather.

      wx  WMO weather code, sent raw so that what counts as "raining" stays a
          device decision
      wt  temperature, degrees C
      mp  moon phase 0..1 (0 new, .25 first quarter, .5 full)
      mu  1 when the moon is above the horizon *right now*

    mu is not "is it dark". The moon spends much of most nights below the
    horizon and plenty of days above it, so this compares the clock against
    moonrise/moonset rather than against sunset. Those two timestamps come back
    on the same request as the temperature, so getting it right is free.
    """
    loc = read_weather_setting()
    if loc == "off":
        return

    now = time.time()
    if _weather_cache["fields"] and now - _weather_cache["at"] < WEATHER_TTL:
        payload.update(_weather_cache["fields"])
        return

    lat, lon = loc.split(",", 1)
    try:
        async with httpx.AsyncClient(timeout=8.0) as http:
            r = await http.get(
                "https://api.open-meteo.com/v1/forecast",
                params={
                    "latitude": lat, "longitude": lon,
                    "current": "temperature_2m,weather_code",
                    "daily": "moon_phase,moonrise,moonset",
                    "timezone": "auto", "forecast_days": 1,
                },
            )
            r.raise_for_status()
            data = r.json()
    except (httpx.HTTPError, ValueError, OSError) as e:
        log(f"weather fetch failed: {e}")
        return

    try:
        cur = data["current"]
        # Both or neither: a temperature with no code would render as weather
        # the device cannot name, and a code with no temperature as a blank.
        fields = {"wx": int(cur["weather_code"]), "wt": float(cur["temperature_2m"])}
    except (KeyError, TypeError, ValueError):
        return

    try:
        daily = data["daily"]
        phase = float(daily["moon_phase"][0])
        rise = datetime.datetime.fromisoformat(daily["moonrise"][0])
        set_ = datetime.datetime.fromisoformat(daily["moonset"][0])
        # timezone=auto made these local to the coordinates, so compare against
        # local wall-clock time of day. Crossing midnight is the normal case:
        # when moonset falls earlier in the day than moonrise, the moon is up
        # from rise through midnight to set, and the test inverts.
        t = datetime.datetime.now().time()
        up = (rise.time() <= t < set_.time()) if rise.time() <= set_.time() \
            else (t >= rise.time() or t < set_.time())
        fields["mp"] = phase
        fields["mu"] = 1 if up else 0
    except (KeyError, TypeError, ValueError, IndexError):
        pass       # weather without the moon is still weather

    _weather_cache["at"] = now
    _weather_cache["fields"] = fields
    payload.update(fields)


def detect_hour_format() -> int:
    """Best-effort 12h/24h detection for the host. Returns 12 or 24 (default 24)."""
    # macOS: the explicit System Settings toggle lives in NSGlobalDomain.
    for key, result in (("AppleICUForce24HourTime", 24), ("AppleICUForce12HourTime", 12)):
        try:
            out = subprocess.run(["defaults", "read", "-g", key],
                                 capture_output=True, text=True, timeout=3)
            if out.stdout.strip() == "1":
                return result
        except (OSError, subprocess.SubprocessError):
            pass
    # Fallback to the C locale's time format (may be C/24h under launchd).
    try:
        import locale
        locale.setlocale(locale.LC_TIME, "")
        fmt = locale.nl_langinfo(locale.T_FMT)
        if "%p" in fmt or "%r" in fmt or "%I" in fmt:
            return 12
    except (ImportError, locale.Error, AttributeError):
        pass
    return 24


def add_clock_fields(payload: dict) -> None:
    """Add wall-clock fields to the payload when the config opts in.

    "t"  = local wall-clock epoch (UTC epoch shifted by the tz offset) so the
           device can show the time without an RTC.
    "tf" = 12 or 24, the hour format the device should render.
    """
    clock = read_clock_setting()
    if clock == "off":
        return
    tf = 24 if clock == "24" else 12 if clock == "12" else detect_hour_format()
    payload["t"] = int(time.time()) + time.localtime().tm_gmtoff
    payload["tf"] = tf


async def poll_api(token: str) -> dict | None:
    headers = dict(API_HEADERS_TEMPLATE)
    headers["Authorization"] = f"Bearer {token}"
    try:
        async with httpx.AsyncClient(timeout=20.0) as http:
            resp = await http.post(API_URL, headers=headers, json=API_BODY)
    except httpx.HTTPError as e:
        # Network/DNS/timeout — transient. Return None (no toast), retry next tick.
        log(f"API call failed: {e}")
        return None
    if resp.status_code in (401, 403):
        # Genuine auth rejection — the ONLY case that warrants the actionable
        # "run claude login" toast.
        log(f"API HTTP {resp.status_code}: {resp.text[:200]}")
        raise AuthError(resp.status_code)
    if resp.status_code >= 400:
        # Other 4xx/5xx (rate-limit, server error) — transient, not a token issue.
        log(f"API HTTP {resp.status_code}: {resp.text[:200]}")
        return None

    def hdr(name: str, default: str = "0") -> str:
        return resp.headers.get(name, default)

    now = time.time()

    def reset_minutes(reset_ts: str) -> int:
        try:
            r = float(reset_ts)
        except ValueError:
            return 0
        mins = (r - now) / 60.0
        return int(round(mins)) if mins > 0 else 0

    def pct(util: str) -> int:
        try:
            return int(round(float(util) * 100))
        except ValueError:
            return 0

    if resp.headers.get("anthropic-ratelimit-unified-5h-utilization"):
        payload = {
            "s": pct(hdr("anthropic-ratelimit-unified-5h-utilization")),
            "sr": reset_minutes(hdr("anthropic-ratelimit-unified-5h-reset")),
            "w": pct(hdr("anthropic-ratelimit-unified-7d-utilization")),
            "wr": reset_minutes(hdr("anthropic-ratelimit-unified-7d-reset")),
            "st": hdr("anthropic-ratelimit-unified-5h-status", "unknown"),
            "acct": "pro",
            "ok": True,
        }
    else:
        reset_ts = hdr("anthropic-ratelimit-unified-overage-reset")
        payload = {
            "s": pct(hdr("anthropic-ratelimit-unified-overage-utilization")),
            "sr": reset_minutes(reset_ts),
            "w": 0,
            "wr": 0,
            "st": hdr("anthropic-ratelimit-unified-status", "unknown"),
            "acct": "ent",
            **_billing_period_info(now, reset_ts),
            "ok": True,
        }
    add_chime_field(payload)   # adds "c":1 iff the config opts in
    add_clock_fields(payload)   # adds "t" + "tf" iff the config opts in
    await add_weather_fields(payload)   # adds wx/wt/mp/mu iff a location is set
    await add_stock_fields(payload)     # adds k/ko iff tickers are configured
    return payload


def _billing_period_info(now: float, reset_ts: str) -> dict:
    """Fraction of billing period elapsed (tp, 0-100) and period length in days (pd).

    Monthly window is assumed (headers expose only reset_ts, not period). Per the
    Claude Enterprise Admin API reference, spend-limit period's "only value today
    is monthly" — see the macOS daemon for the full note.
    """
    try:
        period_end = float(reset_ts)
    except ValueError:
        return {"tp": 0, "pd": 30, "rd": ""}
    if period_end <= 0:
        # reset_ts defaults to "0" whenever the overage-reset header is absent
        # (e.g. a 200 that simply carries no billing headers). fromtimestamp(0)
        # is 1970; stepping one month back lands in 1969, and datetime.timestamp()
        # raises OSError for pre-1970 dates on Windows — taking the whole poll
        # loop down. Bail out to the neutral default instead.
        return {"tp": 0, "pd": 30, "rd": ""}
    try:
        dt_end = datetime.datetime.fromtimestamp(period_end)
        prev_month = dt_end.month - 1 or 12
        prev_year = dt_end.year if dt_end.month > 1 else dt_end.year - 1
        prev_day = min(dt_end.day, calendar.monthrange(prev_year, prev_month)[1])
        dt_start = dt_end.replace(year=prev_year, month=prev_month, day=prev_day)
        period_start = dt_start.timestamp()
    except (OSError, OverflowError, ValueError):
        # Belt-and-braces beyond the <= 0 guard above (#104): Windows
        # datetime.timestamp()/fromtimestamp() also raise OSError(22)/
        # OverflowError/ValueError for out-of-range NON-zero values (e.g. a
        # far-future "99999999999999" header, which overflows fromtimestamp).
        # Garbage must never crash the daemon thread — degrade to the safe
        # default instead (field report: OSError(22) killed the poll loop).
        return {"tp": 0, "pd": 30, "rd": ""}
    period_len = period_end - period_start
    if period_len <= 0:
        return {"tp": 0, "pd": 30, "rd": ""}
    pct_val = (now - period_start) / period_len * 100
    return {
        "tp": max(0, min(100, int(round(pct_val)))),
        "pd": int(round(period_len / 86400)),
        "rd": f"{dt_end.strftime('%b')} {dt_end.day}",
    }


def _mac_from_pnp_instance_id(instance_id: str) -> str | None:
    """Recover a canonical BLE MAC ("AA:BB:CC:DD:EE:FF") from a PnP instance id.

    Windows encodes a paired BLE device's address in its PnP instance id as a
    12-hex run after a ``DEV_`` token, e.g.::

        BTHLE\\DEV_98A316A5D706\\7&B8081D1&0&98A316A5D706  ->  98:A3:16:A5:D7:06

    Returns None when no ``DEV_<12 hex>`` token is present. Pure — the
    subprocess that produces the instance id lives in discover_bonded_address().
    """
    m = re.search(r"DEV_([0-9A-Fa-f]{12})(?![0-9A-Fa-f])", instance_id)
    if not m:
        return None
    h = m.group(1).upper()
    return ":".join(h[i:i + 2] for i in range(0, 12, 2))


def discover_bonded_address() -> str | None:
    """Return the BLE address of the bonded Clawdmeter, or None.

    A device that is paired AND connected to Windows stops advertising, so
    BleakScanner can't see it (the steady state once paired — see
    README-windows.md). WinRT can still connect to it directly by address, so
    we recover that address from the OS:

    1. CLAWDMETER_BLE_ADDRESS env override (skips discovery — testing / pinning).
    2. Windows PnP table, filtered to the device's FriendlyName.

    Non-Windows or any failure returns None.
    """
    if override := os.environ.get("CLAWDMETER_BLE_ADDRESS"):
        return override.strip().upper()
    if sys.platform != "win32":
        return None
    command = (
        "Get-PnpDevice -Class Bluetooth -ErrorAction SilentlyContinue | "
        f"Where-Object {{ $_.FriendlyName -eq '{DEVICE_NAME}' }} | "
        "Select-Object -ExpandProperty InstanceId"
    )
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as e:
        log(f"Bonded-address lookup failed: {e}")
        return None
    for line in result.stdout.splitlines():
        if mac := _mac_from_pnp_instance_id(line):
            return mac
    return None


async def acquire_target():
    """Return a connectable handle for the Clawdmeter, or None.

    Targets only the device bonded to THIS machine (via the PnP table /
    CLAWDMETER_BLE_ADDRESS) — it never scans for a nearby device by name, so it
    can't grab a stranger's or the wrong nearby unit. The device must be paired
    with Windows once first (the documented setup). Returns a BLEDevice or None.
    """
    address = discover_bonded_address()
    if not address:
        return None
    log(f"Not advertising; connecting to bonded address {address}")
    # CRITICAL: hand BleakClient a BLEDevice, not the bare address string. WinRT's
    # connect() resolves a bare string via an advertisement scan (find_device_by_address)
    # — which always fails for a bonded device that has stopped advertising, the very
    # case we are handling. A BLEDevice sets _device_info directly, so WinRT connects
    # via from_bluetooth_address_with_bluetooth_address_type_async and skips the scan.
    return BLEDevice(address, DEVICE_NAME, None)


# ---------------------------------------------------------------------------
# Battery log — how long does one charge last?
#
# One CSV row per poll (time, percent) in %LOCALAPPDATA%\Clawdmeter\battery.csv,
# so a full discharge can be read back as a curve: unplug at 100 %, and the
# last row before the board drops off is the runtime. daemon.log gets a line
# only when the number changes, so it stays readable. The CSV rolls to
# battery.csv.old past ~1 MB (about a month of rows).
#
# The percentage is the AXP2101 fuel gauge's, as the board itself shows it. A
# board with no battery never updates the characteristic, which then reads a
# constant 100.

BATTERY_CSV_MAX_BYTES = 1_000_000


def _battery_csv_path() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    return base / "Clawdmeter" / "battery.csv"


def record_battery(pct: int, now: datetime.datetime | None = None) -> None:
    """Append one (local time, percent) row to battery.csv. Never raises.

    Windows-only, like daemon.log: on the Linux dev box / CI the daemon runs
    only under unit tests, which must not leave stray files in the home dir.
    """
    if sys.platform != "win32":
        return
    now = now or datetime.datetime.now()
    path = _battery_csv_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > BATTERY_CSV_MAX_BYTES:
            path.replace(path.with_name(path.name + ".old"))
        new = not path.exists()
        with path.open("a", encoding="utf-8", newline="") as f:
            if new:
                f.write("time,battery_pct\n")
            f.write(f"{now.strftime('%Y-%m-%d %H:%M:%S')},{pct}\n")
    except OSError as e:
        log(f"Battery log write failed: {e}")


class Session:
    def __init__(self, client: BleakClient) -> None:
        self.client = client
        self.refresh_requested = asyncio.Event()
        self.battery_readable = True   # cleared after the first failed read
        self.last_battery: int | None = None

    def _on_refresh(self, _char, _data: bytearray) -> None:
        log("Refresh requested by device")
        self.refresh_requested.set()

    async def setup_refresh_subscription(self) -> None:
        # The refresh subscription is optional — the 60s poll loop works without it.
        # WinRT's start_notify() CCCD write can raise a raw OSError/WinError (not
        # wrapped as BleakError) when the peer GATT server is transiently unavailable,
        # e.g. a just-power-cycled ESP32 whose server is not yet ready (G-03-01, SC#3).
        # Degrade gracefully instead of crashing the daemon so it stays single-process
        # across a power-cycle reconnect (SC#4, no restart).
        try:
            await self.client.start_notify(REQ_CHAR_UUID, self._on_refresh)
        except (BleakError, ValueError, OSError) as e:
            log(f"Refresh subscription unavailable: {e}")

    async def log_battery(self) -> int | None:
        """Read the board's battery percentage and record it. Returns it, or
        None. A failed read is logged once and not retried on this link — the
        log is a diagnostic and must never get in the way of the usage poll."""
        if not self.battery_readable:
            return None
        try:
            raw = await self.client.read_gatt_char(BATTERY_LEVEL_UUID)
        except (BleakError, OSError, ValueError, AssertionError) as e:
            self.battery_readable = False
            log(f"Battery level unavailable on this link: {e}")
            return None
        if not raw:
            return None
        pct = int(raw[0])
        record_battery(pct)
        if pct != self.last_battery:
            log(f"Battery: {pct}%")
            self.last_battery = pct
        return pct

    async def write_payload(self, payload: dict) -> bool:
        data = json.dumps(payload, separators=(",", ":")).encode()
        log(f"Sending: {data.decode()}")
        try:
            await self.client.write_gatt_char(RX_CHAR_UUID, data, response=False)
            return True
        except (BleakError, OSError) as e:
            # WinRT can raise a raw OSError/WinError (NOT wrapped as BleakError)
            # when the peer GATT server goes transiently unavailable mid-write —
            # the same failure class setup_refresh_subscription() guards against.
            # Returning False trips the zombie-link break -> clean reconnect,
            # rather than an uncaught exception killing the daemon thread (the
            # silent-freeze failure mode, SC#2 field report).
            log(f"Write failed: {e}")
            return False


def _extract_access_token(blob: str) -> str | None:
    """Pull the accessToken out of a credentials blob.

    Claude Code stores credentials as a JSON object; the blob may also be
    nested ({"claudeAiOauth": {"accessToken": "..."}}). Fall back to a
    regex match so unexpected shapes still work, and finally treat the
    blob as a raw token if nothing else matches.
    """
    blob = blob.strip()
    if not blob:
        return None
    try:
        data = json.loads(blob)
    except json.JSONDecodeError:
        data = None
    if isinstance(data, dict):
        # direct: {"accessToken": "..."}
        tok = data.get("accessToken")
        if isinstance(tok, str) and tok.strip():
            return tok
        # nested: {"claudeAiOauth": {"accessToken": "..."}}
        for v in data.values():
            if isinstance(v, dict):
                tok = v.get("accessToken")
                if isinstance(tok, str) and tok.strip():
                    return tok
    m = re.search(r'"accessToken"\s*:\s*"([^"]+)"', blob)
    if m:
        return m.group(1)
    # Raw token (no JSON wrapper) — must look plausible (sk-ant-... etc.)
    if re.fullmatch(r"[A-Za-z0-9_\-.~+/=]{20,}", blob):
        return blob
    return None


def _windows_credential_candidates() -> list[Path]:
    """Return the ordered list of credential file paths to probe (first hit wins).

    Priority:
    1. CLAUDE_CREDENTIALS_PATH env override (D-03, project-specific)
    2. CLAUDE_CONFIG_DIR env override (official Claude override)
    3. D-02 candidate list: home/.claude, LOCALAPPDATA/Claude, APPDATA/Claude
    """
    # Priority 1: project-specific env override (D-03)
    if override := os.environ.get("CLAUDE_CREDENTIALS_PATH"):
        return [Path(override)]
    # Priority 2: official CLAUDE_CONFIG_DIR env override
    if config_dir := os.environ.get("CLAUDE_CONFIG_DIR"):
        return [Path(config_dir) / ".credentials.json"]
    # Priority 3: D-02 candidate list — first hit wins
    home = Path.home()
    local_appdata = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
    appdata = Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
    return [
        home / ".claude" / ".credentials.json",          # primary (confirmed by docs)
        local_appdata / "Claude" / ".credentials.json",  # fallback 2
        appdata / "Claude" / ".credentials.json",        # fallback 3
    ]


def read_token() -> str | None:
    """Read the Claude OAuth access token from the first available credential file."""
    for path in _windows_credential_candidates():
        try:
            return _extract_access_token(path.read_text(encoding="utf-8"))
        except OSError:
            continue
    return None


def _read_expiry() -> str:
    """Return human-readable expiry from the first-hit credentials file.

    Reads claudeAiOauth.expiresAt (epoch milliseconds — JS convention).
    Divides by 1000 before passing to fromtimestamp (Python expects seconds).
    Returns 'expiry unknown' on any parse failure.
    """
    for path in _windows_credential_candidates():
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            continue
        try:
            data = json.loads(raw)
            oauth = data.get("claudeAiOauth", {})
            expires_ms = oauth.get("expiresAt")
            if expires_ms is None:
                return "expiry unknown"
            # CRITICAL: expiresAt is JS-convention epoch milliseconds; divide by 1000
            # before fromtimestamp (Python expects seconds). Raw value -> year ~57000.
            dt = datetime.datetime.fromtimestamp(
                expires_ms / 1000, tz=datetime.timezone.utc
            )
            return dt.strftime("%Y-%m-%d %H:%M UTC")
        except (TypeError, ValueError, OSError, AttributeError, json.JSONDecodeError):
            return "expiry unknown"
    return "expiry unknown"


# ---------------------------------------------------------------------------
# Token renewal — nudging the owner, not refreshing ourselves
#
# Port of the macOS daemon's TokenRenewer (see claude_usage_daemon.py for the
# full reasoning). The free-ride contract stands: this daemon never mints,
# rotates or writes a credential, and test_freeride.py still fails the build if
# that machinery comes back. What it does after a few 401s in a row is run a
# *Claude Code* command and let Claude Code refresh its own token, then re-read
# the credentials file and check whether the token actually changed.
#
# Windows differences from the macOS version:
#   - one credentials location (read_token), so no per-config-dir bookkeeping;
#   - the daemon runs under pythonw.exe with no console, and a console child
#     would flash a black window on the desktop — hence CREATE_NO_WINDOW;
#   - the native installer drops claude.exe in %USERPROFILE%\.local\bin and does
#     not always put it on PATH, so that path is checked explicitly.
#
# Cost note: the escalation step is a real (tiny, Haiku) Claude Code turn, so
# it nudges the usage number the device shows. That is why it runs second,
# behind a streak threshold and a cooldown, and never on the first failure.

RENEW_MODEL = API_BODY["model"]          # cheapest model on any plan
RENEW_TIMEOUT = 90.0                     # per command; a stuck CLI must not hang us


class RenewPolicy(NamedTuple):
    enabled: bool
    after: int        # consecutive 401s before the first nudge
    cooldown: float   # seconds between nudges, so a dead login isn't hammered


def read_renew_setting() -> RenewPolicy:
    """Read the `token_renew*` options from the config file.

    Defaults to on (after 3 consecutive 401s, at most one nudge per 15 min) —
    same defaults and keys as the macOS daemon. `token_renew = off` restores the
    strict do-nothing behavior.
    """
    enabled, after, cooldown = True, 3, 900.0
    try:
        if CONFIG_FILE.exists():
            for line in _config_lines():
                line = line.split("#", 1)[0].strip()
                if "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key, val = key.strip().lower(), val.strip().lower()
                if key == "token_renew" and val in ("off", "on"):
                    enabled = val == "on"
                elif key == "token_renew_after":
                    try:
                        after = max(1, int(val))
                    except ValueError:
                        pass
                elif key == "token_renew_cooldown":
                    try:
                        cooldown = max(0.0, float(val))
                    except ValueError:
                        pass
    except (OSError, UnicodeDecodeError):
        pass
    return RenewPolicy(enabled, after, cooldown)


def _renew_candidate_bins() -> list[Path]:
    home = Path.home()
    appdata = Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
    return [
        home / ".local" / "bin" / "claude.exe",   # native installer (install.ps1)
        appdata / "npm" / "claude.cmd",           # npm install -g
    ]


def _claude_binary() -> str | None:
    """Absolute path to the Claude Code CLI, or None."""
    found = shutil.which("claude")
    if found:
        return found
    for cand in _renew_candidate_bins():
        if cand.is_file():
            return str(cand)
    return None


def _renew_commands(binary: str) -> list[list[str]]:
    """Commands to try, cheapest first. Both are ordinary Claude Code entry
    points; neither is `auth login`, which wants a browser and a human."""
    return [
        [binary, "auth", "status"],
        [binary, "-p", "--model", RENEW_MODEL, "reply with exactly: ok"],
    ]


def _run_renew(cmd: list[str]) -> int:
    """Run one renewal command headlessly. Returns its exit code (-1 if it
    couldn't run at all).

    cwd is the temp dir, not a project: Claude Code started inside a repo can
    stop on a trust prompt, and a daemon has no one to answer it.
    """
    try:
        out = subprocess.run(
            cmd,
            cwd=tempfile.gettempdir(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=RENEW_TIMEOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        log(f"Token renewal: `{' '.join(cmd[1:])}` timed out after {RENEW_TIMEOUT:.0f}s")
        return -1
    except OSError as e:
        log(f"Token renewal: cannot run {cmd[0]}: {e}")
        return -1
    if out.returncode != 0:
        log(f"Token renewal: `{' '.join(cmd[1:])}` exited {out.returncode}: "
            f"{(out.stderr or '').strip()[:160]}")
    return out.returncode


class TokenRenewer:
    """The 401 streak, and the nudge that may clear it."""

    def __init__(self) -> None:
        self.streak = 0
        self.last_attempt: float | None = None

    def note_ok(self) -> None:
        self.streak = 0

    async def on_expired(self) -> str | None:
        """Count this 401 and, once it's worth it, nudge. Returns a *new* token
        when the stored one actually changed, else None."""
        self.streak += 1
        policy = read_renew_setting()
        if not policy.enabled or self.streak < policy.after:
            return None
        now = time.monotonic()
        if self.last_attempt is not None and now - self.last_attempt < policy.cooldown:
            return None
        self.last_attempt = now
        return await asyncio.to_thread(self._nudge, self.streak)

    def _nudge(self, streak: int) -> str | None:
        binary = _claude_binary()
        if binary is None:
            log("Token renewal: no `claude` CLI found; run `claude login` yourself")
            return None
        before = read_token()
        log(f"Token renewal: {streak} consecutive 401s; nudging {binary}")
        for cmd in _renew_commands(binary):
            _run_renew(cmd)
            after = read_token()
            if after and after != before:
                log(f"Token renewal: `{' '.join(cmd[1:])}` refreshed the token")
                return after
            log(f"Token renewal: `{' '.join(cmd[1:])}` left the token unchanged")
        log("Token renewal: nothing refreshed it — the login itself is likely "
            "dead; run `claude login`")
        return None


# Module-level so the streak and cooldown survive BLE reconnects.
_RENEWER = TokenRenewer()


async def _wait_first(*events: asyncio.Event, timeout: float) -> None:
    """Return when any of `events` is set, or after `timeout` seconds.

    Lets the poll loop's TICK wait wake immediately on a stop signal (clean,
    responsive Quit) without losing the refresh-request wakeup — instead of
    waiting only on refresh_requested and re-checking stop_event up to TICK
    later. Cancels and drains the loser tasks so they don't warn.
    """
    tasks = [asyncio.ensure_future(e.wait()) for e in events]
    try:
        await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def connect_and_run(device, stop_event: asyncio.Event, tray_state=None) -> bool:
    """Connect to device and poll until disconnected or stopped.

    Returns True if at least one successful write occurred.

    `device` is a BLEDevice — either from an advertisement scan or built from the
    bonded address by acquire_target(). The getattr keeps the log line robust if a
    bare address string is ever passed in.
    """
    log(f"Connecting to {getattr(device, 'address', device)}...")
    # D-01: retry wrapper — defeats WinRT post-wake failure modes
    # (Could not get GATT services: Unreachable, stale is_connected).
    # Rebuild a fresh BleakClient each attempt (locked D-05 recipe).
    client = None
    for attempt in range(CONNECT_RETRIES):
        # D-05: pass BLEDevice (not address string), address_type="random" (NimBLE
        # static-random), use_cached_services=False (DIY firmware — WinRT GATT cache
        # may be stale after firmware reflash).
        client = BleakClient(
            device,
            address_type="random",
            use_cached_services=False,
        )
        try:
            await client.connect()
        except (BleakError, OSError, asyncio.TimeoutError, AssertionError) as e:
            # WinRT service discovery inside connect() can surface a raw OSError
            # (WinError) or even a bare AssertionError from bleak's FutureLike
            # (assert self._result) when the peer drops the link mid-discovery —
            # neither is wrapped as BleakError. Treat them as a normal failed
            # attempt so the D-01 retry loop handles them, instead of letting an
            # uncaught exception kill the daemon thread (the "daemon crashed"
            # tray toast + silent polling stop, field report).
            log(f"Connection attempt {attempt + 1}/{CONNECT_RETRIES} failed: {type(e).__name__}: {e}")
            try:
                await client.disconnect()
            except BleakError:
                pass
            if attempt < CONNECT_RETRIES - 1:
                await asyncio.sleep(CONNECT_RETRY_DELAY)
            continue

        if not client.is_connected:
            log(f"Connection attempt {attempt + 1}/{CONNECT_RETRIES} failed (not connected)")
            try:
                await client.disconnect()
            except BleakError:
                pass
            if attempt < CONNECT_RETRIES - 1:
                await asyncio.sleep(CONNECT_RETRY_DELAY)
            continue

        # Connected successfully
        break
    else:
        log(f"Connection failed after {CONNECT_RETRIES} attempts")
        return False

    log("Connected")
    session = Session(client)
    await session.setup_refresh_subscription()

    last_poll = 0.0  # D-03: poll immediately on first connect
    used_successfully = False
    consecutive_failures = 0  # D-03: zombie-link break counter

    def note_write_failure() -> bool:
        """Count a failed device write toward the zombie-link breaker.

        Returns True when too many writes have failed in a row and the caller
        should abandon the (likely zombie) link so the outer loop reconnects.
        Applies to every device write — data payloads and no-data beats alike —
        so a dead link still trips the breaker even when the token is also dead.
        """
        nonlocal consecutive_failures
        consecutive_failures += 1
        if consecutive_failures >= ZOMBIE_BREAK_LIMIT:
            log(
                f"Zombie link detected ({consecutive_failures} consecutive"
                f" write failures); abandoning connection"
            )
            return True
        return False

    try:
        while client.is_connected and not stop_event.is_set():
            now = time.time()
            elapsed = now - last_poll
            if session.refresh_requested.is_set() or elapsed >= POLL_INTERVAL:
                session.refresh_requested.clear()
                await session.log_battery()
                # Pure free-ride: read whatever access token Claude Code currently
                # holds and NEVER refresh it ourselves. Claude Code (the token's owner)
                # does all refreshing; refreshing here would race its rotation and feed
                # the OAuth endpoint's rate limit (429). When the token is dead we just
                # show "No data" until the CLI re-seeds it.
                token = read_token()  # D-09: fresh each cycle
                if not token:
                    log("No token; signalling no-data to device")
                    if tray_state:
                        tray_state.set_error("token expired — run claude login")
                    if await session.write_payload({"ok": False}):
                        last_poll = time.time()
                        consecutive_failures = 0  # D-03: healthy link
                    elif note_write_failure():
                        break
                else:
                    payload = None
                    expired = False
                    try:
                        payload = await poll_api(token)
                    except AuthError:
                        # Pure free-ride: we never refresh. A 401/403 means Claude Code's
                        # token has expired and only Claude Code (its owner) can re-seed it.
                        # After a streak of them, ask Claude Code to (TokenRenewer) and
                        # retry once with whatever it left behind.
                        expired = True
                        renewed = await _RENEWER.on_expired()
                        if renewed is not None:
                            try:
                                payload = await poll_api(renewed)
                                expired = False
                            except AuthError:
                                log("Token still rejected after renewal")
                    if expired:
                        log("Token expired/invalid; signalling no-data — run `claude login` "
                            "or use the CLI to let Claude Code renew it")
                        if tray_state:
                            tray_state.set_error("token expired — run claude login")
                    if not expired:
                        _RENEWER.note_ok()
                    if payload is not None:
                        if await session.write_payload(payload):
                            last_poll = time.time()
                            used_successfully = True
                            consecutive_failures = 0  # D-03: reset on success
                            if tray_state:
                                tray_state.set_connected(time.time())
                        elif note_write_failure():
                            break
                    elif expired:
                        # Token genuinely dead -> show "No data" now instead of stale numbers.
                        # Transient poll failures (payload None without expiry) stay silent.
                        log("No data (token dead); signalling idle to device")
                        if await session.write_payload({"ok": False}):
                            last_poll = time.time()
                            consecutive_failures = 0  # D-03: healthy link
                        elif note_write_failure():
                            break
                    # else: payload is None from a TRANSIENT failure (network/DNS,
                    # timeout, rate-limit, 5xx). poll_api already logged it; do NOT
                    # toast "token expired" — that mislabeled a boot-time DNS blip
                    # as an auth problem (SC#5). Leave tray state unchanged; the next
                    # tick retries and set_connected() recovers it.

            # Wake on a refresh request OR a stop, whichever comes first. Waking
            # promptly on stop_event is what lets the finally below run
            # client.disconnect() before the process exits, so the peer gets a
            # clean GATT disconnect (returns to its waiting screen) instead of
            # being left frozen on stale data after Quit (SC#3 graceful shutdown).
            await _wait_first(session.refresh_requested, stop_event, timeout=TICK)
    finally:
        # Clean GATT disconnect on the way out — this is what tells the peripheral
        # the link is gone. WinRT can surface a raw OSError (not BleakError) here,
        # so swallow both; the link tears down regardless once we exit.
        try:
            await client.disconnect()
        except (BleakError, OSError, AssertionError):
            # bleak's WinRT disconnect() also has bare asserts (e.g. assert char
            # while tearing down notifications on an already-gone peer); swallow
            # it too — the link tears down regardless once we exit.
            pass

    log("Device disconnected" if not stop_event.is_set() else "Stopping")
    return used_successfully


def _next_backoff(current: int, cap: int) -> int:
    """D-05: double current backoff value, clamped to cap.

    Pure helper — unit-testable without driving the main loop.
    Used by both slow-search (cap=60) and fast-reconnect (cap=RECONNECT_BACKOFF_CAP) regimes.
    """
    return min(current * 2, cap)


async def main(tray_state=None) -> None:
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    # Populate the shared state object so the tray can route Quit through
    # loop.call_soon_threadsafe (RESEARCH Pitfall 2).  Additive — the existing
    # stop_event = asyncio.Event() line above is unchanged.
    if tray_state is not None:
        tray_state.loop = loop
        tray_state.stop_event = stop_event

    def _stop(*_args: object) -> None:
        log("Daemon stopping")
        stop_event.set()

    # OS signal handlers can only be installed from the main thread, and
    # loop.add_signal_handler is unsupported on Windows. When running under the
    # tray (04-03) the loop lives in a background thread and the tray owns clean
    # shutdown via stop_event (loop.call_soon_threadsafe), so skip silently there.
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, _stop)
            except NotImplementedError:
                # Windows: add_signal_handler not supported; fall back to signal.signal
                try:
                    signal.signal(sig, _stop)
                except ValueError:
                    # Not the main thread of the main interpreter — tray owns shutdown.
                    pass

    log("=== Claude Usage Tracker Daemon (BLE, Windows) ===")
    log(f"Poll interval: {POLL_INTERVAL}s")

    # D-05: two distinct backoff regimes — slow-search (device absent) vs fast-reconnect (link dropped)
    search_backoff = 1     # caps at 60s — gentle, for a device that is genuinely absent/off
    reconnect_backoff = 1  # caps at RECONNECT_BACKOFF_CAP — fast, to clear the 120s SLA after a drop
    while not stop_event.is_set():
        device = await acquire_target()
        if not device:
            # Slow-search regime: device was not found by scan — back off gently
            if tray_state:
                tray_state.set_scanning()
            log(f"Device not found, retrying in {search_backoff}s...")
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=search_backoff)
            except asyncio.TimeoutError:
                pass
            search_backoff = _next_backoff(search_backoff, 60)
            continue

        ok = await connect_and_run(device, stop_event, tray_state)
        if not ok:
            # Fast-reconnect regime: had/attempted a link that dropped — retry quickly
            if tray_state:
                tray_state.set_scanning()
            log(f"Connection lost, reconnecting in {reconnect_backoff}s...")
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=reconnect_backoff)
            except asyncio.TimeoutError:
                pass
            reconnect_backoff = _next_backoff(reconnect_backoff, RECONNECT_BACKOFF_CAP)
        else:
            # Successful session — reset reconnect counter to floor; search_backoff also reset
            reconnect_backoff = 1
            search_backoff = 1


if __name__ == "__main__":
    if sys.platform != "win32":
        print(
            "Warning: running under Linux/WSL — WinRT BLE will not be available.",
            file=sys.stderr,
        )
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)
