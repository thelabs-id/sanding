"""Zero-account read-only weather providers for Sanding (CAP-01).

Uses public HTTPS weather APIs that require no external account, login or API key:
- open-meteo: https://api.open-meteo.com/v1/forecast
- met-no:     https://api.met.no/weatherapi/locationforecast/2.0/compact

External responses are untrusted input: redirects are refused, body size and timeouts are bounded,
every container and field is validated and range-checked (rejecting NaN/Infinity and overflow), and
only providers allowlisted on the owner's grant are ever contacted.
"""

import contextlib
import http.client
import json
import math
import socket
import ssl
import threading
import time
import urllib.parse
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

MAX_BODY_BYTES = 262_144  # 256 KiB cap on external JSON payloads
READ_CHUNK_BYTES = 8192
MAX_IN_FLIGHT_FETCHES = 8  # bounds background worker threads if DNS stalls repeatedly
USER_AGENT = "sanding/0.2 (+https://thelabs.id)"
PROVIDERS = ("open-meteo", "met-no")
CUSTOM_LOCATION_VALUE = "__custom__"
_TLS_CONTEXT = ssl.create_default_context()
_FETCH_SLOTS = threading.BoundedSemaphore(MAX_IN_FLIGHT_FETCHES)


@dataclass(frozen=True)
class LocationPreset:
    name: str
    latitude: float
    longitude: float
    group: str


LOCATION_PRESETS: tuple[LocationPreset, ...] = (
    # Indonesia
    LocationPreset("Jakarta", -6.2088, 106.8456, "Indonesia"),
    LocationPreset("Bandung", -6.9175, 107.6191, "Indonesia"),
    LocationPreset("Surabaya", -7.2575, 112.7521, "Indonesia"),
    LocationPreset("Yogyakarta", -7.7956, 110.3695, "Indonesia"),
    LocationPreset("Denpasar", -8.6705, 115.2126, "Indonesia"),
    LocationPreset("Medan", 3.5952, 98.6722, "Indonesia"),
    LocationPreset("Makassar", -5.1477, 119.4327, "Indonesia"),
    LocationPreset("Semarang", -6.9667, 110.4167, "Indonesia"),
    LocationPreset("Bogor", -6.5971, 106.8060, "Indonesia"),
    LocationPreset("Tangerang", -6.1783, 106.6319, "Indonesia"),
    LocationPreset("Depok", -6.4025, 106.7942, "Indonesia"),
    LocationPreset("Bekasi", -6.2383, 106.9756, "Indonesia"),
    LocationPreset("Palembang", -2.9761, 104.7754, "Indonesia"),
    LocationPreset("Balikpapan", -1.2379, 116.8529, "Indonesia"),
    LocationPreset("Manado", 1.4748, 124.8421, "Indonesia"),
    # International
    LocationPreset("Singapore", 1.3521, 103.8198, "International"),
    LocationPreset("Kuala Lumpur", 3.1390, 101.6869, "International"),
    LocationPreset("Tokyo", 35.6762, 139.6503, "International"),
    LocationPreset("Sydney", -33.8688, 151.2093, "International"),
    LocationPreset("London", 51.5074, -0.1278, "International"),
    LocationPreset("New York", 40.7128, -74.0060, "International"),
)
PRESET_BY_NAME: dict[str, LocationPreset] = {p.name: p for p in LOCATION_PRESETS}
PRESET_GROUPS: tuple[tuple[str, tuple[LocationPreset, ...]], ...] = (
    ("Indonesia", tuple(p for p in LOCATION_PRESETS if p.group == "Indonesia")),
    ("International", tuple(p for p in LOCATION_PRESETS if p.group == "International")),
)


def match_preset(location: str, latitude: Any, longitude: Any) -> LocationPreset | None:
    preset = PRESET_BY_NAME.get(location.strip())
    if preset is None:
        return None
    try:
        lat = round(float(latitude), 4)
        lon = round(float(longitude), 4)
    except (TypeError, ValueError):
        return None
    if lat == preset.latitude and lon == preset.longitude:
        return preset
    return None


def resolve_location_config(location: str, custom_location: str, latitude: str, longitude: str) -> dict[str, object]:
    """Resolve preset city selection to its exact coordinates, or pass through custom inputs."""
    loc = location.strip()
    preset = PRESET_BY_NAME.get(loc)
    if preset is not None:
        return {"location": preset.name, "latitude": preset.latitude, "longitude": preset.longitude}
    if loc == CUSTOM_LOCATION_VALUE:
        return {"location": custom_location.strip() or "Custom", "latitude": latitude, "longitude": longitude}
    return {"location": loc, "latitude": latitude, "longitude": longitude}

# WMO Weather interpretation codes (Open-Meteo).
WMO_CODES: dict[int, str] = {
    0: "Clear sky",
    1: "Mainly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Depositing rime fog",
    51: "Light drizzle",
    53: "Moderate drizzle",
    55: "Dense drizzle",
    56: "Light freezing drizzle",
    57: "Dense freezing drizzle",
    61: "Slight rain",
    63: "Moderate rain",
    65: "Heavy rain",
    66: "Light freezing rain",
    67: "Heavy freezing rain",
    71: "Slight snow",
    73: "Moderate snow",
    75: "Heavy snow",
    77: "Snow grains",
    80: "Slight rain showers",
    81: "Moderate rain showers",
    82: "Violent rain showers",
    85: "Slight snow showers",
    86: "Heavy snow showers",
    95: "Thunderstorm",
    96: "Thunderstorm with slight hail",
    99: "Thunderstorm with heavy hail",
}

MET_SYMBOLS: dict[str, str] = {
    "clearsky": "Clear sky",
    "fair": "Mainly clear",
    "partlycloudy": "Partly cloudy",
    "cloudy": "Cloudy",
    "fog": "Fog",
    "lightrain": "Light rain",
    "rain": "Rain",
    "heavyrain": "Heavy rain",
    "lightrainshowers": "Light rain showers",
    "rainshowers": "Rain showers",
    "heavyrainshowers": "Heavy rain showers",
    "lightrainandthunder": "Light rain and thunder",
    "rainandthunder": "Rain and thunder",
    "heavyrainandthunder": "Heavy rain and thunder",
    "sleet": "Sleet",
    "snow": "Snow",
}


class ProviderError(RuntimeError):
    """A single external weather provider failed or returned invalid data."""


class ProviderUnavailable(RuntimeError):
    """Every allowed provider failed, or no allowed provider was configured."""

    def __init__(self, message: str, attempted: list[str]):
        super().__init__(message)
        self.attempted = attempted


@dataclass(frozen=True)
class DayForecast:
    date: str
    condition: str
    temp_min_c: float
    temp_max_c: float
    rain_chance_pct: int | None = None


@dataclass(frozen=True)
class WeatherReport:
    provider: str
    location: str
    timezone: str
    temperature_c: float
    feels_like_c: float | None
    humidity_pct: int | None
    wind_kmh: float | None
    condition: str
    days: tuple[DayForecast, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "location": self.location,
            "timezone": self.timezone,
            "current": {
                "temperature_c": self.temperature_c,
                "feels_like_c": self.feels_like_c,
                "humidity_pct": self.humidity_pct,
                "wind_kmh": self.wind_kmh,
                "condition": self.condition,
            },
            "forecast": [
                {
                    "date": d.date,
                    "condition": d.condition,
                    "temp_min_c": d.temp_min_c,
                    "temp_max_c": d.temp_max_c,
                    "rain_chance_pct": d.rain_chance_pct,
                }
                for d in self.days
            ],
        }


Fetcher = Callable[[str, float, dict[str, str]], bytes]
DispatchGuard = Callable[[float], contextlib.AbstractContextManager[bool]]


def _response_socket(conn: http.client.HTTPConnection,
                     response: http.client.HTTPResponse | None) -> socket.socket | None:
    """Return the active socket even when HTTPResponse detached it on Connection: close."""
    if response is not None:
        raw = getattr(getattr(response, "fp", None), "raw", None)
        sock = getattr(raw, "_sock", None)
        if isinstance(sock, socket.socket):
            return sock
    return conn.sock if isinstance(conn.sock, socket.socket) else None


def _fetch_with_deadline(conn: http.client.HTTPConnection, target: str, headers: dict[str, str],
                         timeout: float, dispatch_guard: DispatchGuard | None = None) -> bytes:
    """Execute one HTTP GET with an enforceable wall-clock deadline across DNS, connect, auth, headers and body.

    Runs blocking I/O in a bounded daemon worker joined for `timeout`. Connects explicitly, then
    optionally enters `dispatch_guard(remaining)` strictly around `conn.request(...)` so final
    authorization and coordinate transmission are serialized with grant revocation and sign-out
    while keeping DNS, TLS handshake and response reads outside database locks.
    """
    if timeout <= 0:
        raise ProviderError("deadline_exceeded")
    deadline = time.monotonic() + timeout
    if not _FETCH_SLOTS.acquire(timeout=min(timeout, 0.25)):
        raise ProviderError("too_many_in_flight")
    remaining_after_slot = deadline - time.monotonic()
    if remaining_after_slot <= 0:
        _FETCH_SLOTS.release()
        raise ProviderError("deadline_exceeded")
    aborted = threading.Event()
    state_lock = threading.Lock()
    active_response: list[http.client.HTTPResponse | None] = [None]
    result_box: list[bytes] = []
    error_box: list[ProviderError] = []

    def close_active_sockets() -> None:
        with state_lock:
            resp = active_response[0]
        seen: set[int] = set()
        for sock in (conn.sock, _response_socket(conn, resp)):
            if sock is not None and id(sock) not in seen:
                seen.add(id(sock))
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)
                with contextlib.suppress(OSError):
                    sock.close()

    def worker() -> None:
        chunks: list[bytes] = []
        total = 0
        try:
            if aborted.is_set() or time.monotonic() >= deadline:
                raise ProviderError("deadline_exceeded")
            # Resolve DNS and complete TCP/TLS handshake OUTSIDE any database lock.
            conn.connect()
            remaining = deadline - time.monotonic()
            if aborted.is_set() or remaining <= 0:
                raise ProviderError("deadline_exceeded")
            req_headers = {"User-Agent": USER_AGENT, "Accept": "application/json", **headers}
            if dispatch_guard is not None:
                with dispatch_guard(remaining) as allowed:
                    if not allowed:
                        raise ProviderError("revoked_in_flight")
                    remaining = deadline - time.monotonic()
                    if aborted.is_set() or remaining <= 0:
                        raise ProviderError("deadline_exceeded")
                    if conn.sock is not None:
                        conn.sock.settimeout(min(remaining, 0.5))
                    conn.request("GET", target, headers=req_headers)
            else:
                if conn.sock is not None:
                    conn.sock.settimeout(remaining)
                conn.request("GET", target, headers=req_headers)
            # Database lock (if any) is already released before waiting on remote server response.
            remaining = deadline - time.monotonic()
            if aborted.is_set() or remaining <= 0:
                raise ProviderError("deadline_exceeded")
            if conn.sock is not None:
                conn.sock.settimeout(remaining)
            response = conn.getresponse()
            with state_lock:
                active_response[0] = response
            if aborted.is_set() or time.monotonic() >= deadline:
                raise ProviderError("deadline_exceeded")
            # http.client never follows 3xx redirects; any non-200 status (including 3xx) is refused.
            if response.status != 200:
                raise ProviderError("redirect_refused" if 300 <= response.status < 400 else "http_status")
            while True:
                remaining = deadline - time.monotonic()
                if aborted.is_set() or remaining <= 0:
                    raise ProviderError("deadline_exceeded")
                sock = _response_socket(conn, response)
                if sock is not None:
                    sock.settimeout(remaining)
                chunk = response.read1(READ_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_BODY_BYTES:
                    raise ProviderError("response_too_large")
                chunks.append(bytes(chunk))
            if aborted.is_set() or time.monotonic() >= deadline:
                raise ProviderError("deadline_exceeded")
            result_box.append(b"".join(chunks))
        except ProviderError as error:
            error_box.append(error)
        except (http.client.HTTPException, TimeoutError, OSError) as error:
            if aborted.is_set() or isinstance(error, TimeoutError) or time.monotonic() >= deadline:
                error_box.append(ProviderError("deadline_exceeded"))
            else:
                error_box.append(ProviderError(type(error).__name__))
        finally:
            with contextlib.suppress(OSError):
                conn.close()
            _FETCH_SLOTS.release()

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(timeout=remaining_after_slot)
    if thread.is_alive():
        aborted.set()
        close_active_sockets()
        thread.join(timeout=0.05)
        raise ProviderError("deadline_exceeded")
    if error_box:
        raise error_box[0]
    if not result_box:
        raise ProviderError("deadline_exceeded")
    return result_box[0]


def _default_fetch_guarded(url: str, timeout: float, headers: dict[str, str],
                           dispatch_guard: DispatchGuard | None = None) -> bytes:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname not in ("api.open-meteo.com", "api.met.no"):
        raise ProviderError("host_not_allowed")
    if timeout <= 0:
        raise ProviderError("deadline_exceeded")
    target = parsed.path + (f"?{parsed.query}" if parsed.query else "")
    conn = http.client.HTTPSConnection(parsed.hostname, parsed.port or 443, timeout=timeout, context=_TLS_CONTEXT)
    return _fetch_with_deadline(conn, target, headers, timeout, dispatch_guard=dispatch_guard)


def default_fetch(url: str, timeout: float, headers: dict[str, str]) -> bytes:
    return _default_fetch_guarded(url, timeout, headers)


def _finite_float(value: Any, error_code: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProviderError(error_code)
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError) as error:
        raise ProviderError(error_code) from error
    if not math.isfinite(num):
        raise ProviderError(error_code)
    return num


def _temp(value: Any) -> float:
    num = round(_finite_float(value, "invalid_temperature"), 1)
    if not -100.0 <= num <= 70.0:
        raise ProviderError("temperature_out_of_range")
    return num


def _pct(value: Any) -> int | None:
    if value is None:
        return None
    num = round(_finite_float(value, "invalid_percentage"))
    if not 0 <= num <= 100:
        raise ProviderError("percentage_out_of_range")
    return num


def _wind(value: Any) -> float | None:
    if value is None:
        return None
    num = round(_finite_float(value, "invalid_wind"), 1)
    if not 0.0 <= num <= 400.0:
        raise ProviderError("wind_out_of_range")
    return num


def _reject_constant(_token: str) -> Any:
    raise ProviderError("non_finite_json")


def _parse_json(body: bytes) -> dict[str, Any]:
    try:
        data = json.loads(body.decode("utf-8"), parse_constant=_reject_constant)
    except ProviderError:
        raise
    except (ValueError, UnicodeDecodeError, RecursionError) as error:
        raise ProviderError("invalid_json") from error
    if not isinstance(data, dict):
        raise ProviderError("invalid_json_root")
    return data


def _dict_get(obj: Any, key: str) -> dict[str, Any]:
    if not isinstance(obj, dict):
        return {}
    value = obj.get(key)
    return value if isinstance(value, dict) else {}


def _fetch_open_meteo(location: str, latitude: float, longitude: float, timezone_name: str, days: int,
                      timeout: float, fetcher: Fetcher) -> WeatherReport:
    params = urllib.parse.urlencode({
        "latitude": f"{latitude:.4f}",
        "longitude": f"{longitude:.4f}",
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
        "forecast_days": str(days),
        "timezone": timezone_name,
    })
    data = _parse_json(fetcher(f"https://api.open-meteo.com/v1/forecast?{params}", timeout, {}))
    current = data.get("current")
    daily = data.get("daily")
    if not isinstance(current, dict) or not isinstance(daily, dict):
        raise ProviderError("missing_sections")
    code = current.get("weather_code")
    if isinstance(code, bool) or not isinstance(code, int):
        raise ProviderError("invalid_weather_code")
    dates = daily.get("time")
    highs = daily.get("temperature_2m_max")
    lows = daily.get("temperature_2m_min")
    codes = daily.get("weather_code")
    rains_raw = daily.get("precipitation_probability_max")
    if not (isinstance(dates, list) and isinstance(highs, list) and isinstance(lows, list)
            and isinstance(codes, list) and dates and len(dates) == len(highs) == len(lows) == len(codes)):
        raise ProviderError("invalid_daily_arrays")
    if rains_raw is not None and not isinstance(rains_raw, list):
        raise ProviderError("invalid_rain_array")
    rains = rains_raw if isinstance(rains_raw, list) else [None] * len(dates)
    forecast: list[DayForecast] = []
    for i in range(min(days, len(dates))):
        d_raw = dates[i]
        if not isinstance(d_raw, str) or len(d_raw) != 10:
            raise ProviderError("invalid_daily_date")
        try:
            d_iso = date.fromisoformat(d_raw).isoformat()
        except ValueError as error:
            raise ProviderError("invalid_daily_date") from error
        d_code = codes[i]
        if isinstance(d_code, bool) or not isinstance(d_code, int):
            raise ProviderError("invalid_daily_code")
        rain = rains[i] if i < len(rains) else None
        forecast.append(DayForecast(
            date=d_iso,
            condition=WMO_CODES.get(d_code, "Unknown"),
            temp_min_c=_temp(lows[i]),
            temp_max_c=_temp(highs[i]),
            rain_chance_pct=_pct(rain),
        ))
    feels = current.get("apparent_temperature")
    return WeatherReport(
        provider="open-meteo",
        location=location,
        timezone=timezone_name,
        temperature_c=_temp(current.get("temperature_2m")),
        feels_like_c=_temp(feels) if feels is not None else None,
        humidity_pct=_pct(current.get("relative_humidity_2m")),
        wind_kmh=_wind(current.get("wind_speed_10m")),
        condition=WMO_CODES.get(code, "Unknown"),
        days=tuple(forecast),
    )


def _met_condition(entry: dict[str, Any]) -> str:
    data = _dict_get(entry, "data")
    for bucket in ("next_1_hours", "next_6_hours", "next_12_hours"):
        summary = _dict_get(_dict_get(data, bucket), "summary")
        code = summary.get("symbol_code")
        if isinstance(code, str) and code:
            base = code.split("_", 1)[0]
            return MET_SYMBOLS.get(base, "Unknown")
    return "Unknown"


def _fetch_met_no(location: str, latitude: float, longitude: float, timezone_name: str, days: int,
                  timeout: float, fetcher: Fetcher) -> WeatherReport:
    params = urllib.parse.urlencode({"lat": f"{latitude:.4f}", "lon": f"{longitude:.4f}"})
    data = _parse_json(fetcher(f"https://api.met.no/weatherapi/locationforecast/2.0/compact?{params}", timeout, {}))
    props = data.get("properties")
    if not isinstance(props, dict):
        raise ProviderError("missing_properties")
    series = props.get("timeseries")
    if not isinstance(series, list) or not series or not isinstance(series[0], dict):
        raise ProviderError("missing_timeseries")
    first = series[0]
    details = _dict_get(_dict_get(_dict_get(first, "data"), "instant"), "details")
    if not details:
        raise ProviderError("missing_instant")
    tz = ZoneInfo(timezone_name)
    by_day: dict[str, list[tuple[float, str]]] = defaultdict(list)
    for entry in series[:96]:
        if not isinstance(entry, dict) or not isinstance(entry.get("time"), str):
            continue
        inst = _dict_get(_dict_get(_dict_get(entry, "data"), "instant"), "details")
        if "air_temperature" not in inst:
            continue
        try:
            ts = datetime.fromisoformat(entry["time"].replace("Z", "+00:00")).astimezone(tz)
        except ValueError:
            continue
        by_day[ts.date().isoformat()].append((_temp(inst["air_temperature"]), _met_condition(entry)))
    forecast = []
    for day_key in sorted(by_day)[:days]:
        samples = by_day[day_key]
        temps = [t for t, _ in samples]
        condition = samples[len(samples) // 2][1]
        forecast.append(DayForecast(
            date=day_key,
            condition=condition,
            temp_min_c=min(temps),
            temp_max_c=max(temps),
            rain_chance_pct=None,
        ))
    wind_ms = details.get("wind_speed")
    wind_kmh = _wind(_finite_float(wind_ms, "invalid_wind") * 3.6) if wind_ms is not None else None
    return WeatherReport(
        provider="met-no",
        location=location,
        timezone=timezone_name,
        temperature_c=_temp(details.get("air_temperature")),
        feels_like_c=None,
        humidity_pct=_pct(details.get("relative_humidity")),
        wind_kmh=wind_kmh,
        condition=_met_condition(first),
        days=tuple(forecast),
    )


_HANDLERS = {
    "open-meteo": _fetch_open_meteo,
    "met-no": _fetch_met_no,
}


def fetch_provider(provider: str, *, location: str, latitude: float, longitude: float, timezone_name: str,
                   days: int = 1, timeout: float = 8.0, fetcher: Fetcher = default_fetch) -> WeatherReport:
    """Fetch from a single named provider within `timeout`; raises ProviderError on any failure."""
    handler = _HANDLERS.get(provider)
    if handler is None:
        raise ProviderError("unknown_provider")
    if timeout <= 0:
        raise ProviderError("deadline_exceeded")
    try:
        return handler(location, latitude, longitude, timezone_name, days, timeout, fetcher)
    except ProviderError:
        raise
    except Exception as error:
        raise ProviderError(type(error).__name__) from error


def _authorize_bounded(authorize: Callable[[str, float], bool], provider: str, timeout: float) -> bool:
    """Run an authorization callback within the remaining wall-clock budget, failing closed on error/timeout."""
    if timeout <= 0:
        return False
    if not _FETCH_SLOTS.acquire(timeout=min(timeout, 0.25)):
        return False
    outcome: list[bool] = []

    def worker() -> None:
        try:
            outcome.append(bool(authorize(provider, timeout)))
        except Exception:
            outcome.append(False)
        finally:
            _FETCH_SLOTS.release()

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(timeout=timeout)
    return bool(outcome and outcome[0])


def fetch_weather(*, location: str, latitude: float, longitude: float, timezone_name: str, days: int = 1,
                  allowed_providers: list[str] | tuple[str, ...] = ("open-meteo",),
                  timeout: float = 8.0, fetcher: Fetcher = default_fetch,
                  authorize_provider: Callable[[str, float], bool] | None = None,
                  dispatch_guard_for: Callable[[str], DispatchGuard] | None = None) -> WeatherReport:
    """Query only allowlisted weather providers within one shared wall-clock deadline.

    If authorize_provider is supplied, it is called (bounded by the remaining deadline) before
    connecting. When using default_fetch with dispatch_guard_for, the guard serializes final
    authorization and `conn.request(...)` after TLS connect so revocation cannot slip in before send.
    """
    chosen = [p for p in allowed_providers if p in _HANDLERS]
    if not chosen:
        raise ProviderUnavailable("No approved weather provider is enabled for this workspace.", [])
    deadline = time.monotonic() + max(0.0, timeout)
    attempted: list[str] = []
    for name in chosen:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if authorize_provider is not None and not _authorize_bounded(authorize_provider, name, remaining):
            continue
        # Recompute remaining time AFTER authorization so DB latency is deducted from the HTTP budget.
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        provider_fetcher = fetcher
        if fetcher is default_fetch and dispatch_guard_for is not None:
            guard = dispatch_guard_for(name)

            def guarded(url: str, req_timeout: float, headers: dict[str, str],
                        _guard: DispatchGuard = guard) -> bytes:
                return _default_fetch_guarded(url, req_timeout, headers, dispatch_guard=_guard)

            provider_fetcher = guarded
        attempted.append(name)
        try:
            return fetch_provider(name, location=location, latitude=latitude, longitude=longitude,
                                  timezone_name=timezone_name, days=days, timeout=remaining,
                                  fetcher=provider_fetcher)
        except ProviderError:
            continue
    raise ProviderUnavailable("Approved weather providers are currently unavailable.", attempted)
