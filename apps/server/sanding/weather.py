"""Zero-account read-only weather providers for Sanding (CAP-01).

Uses public HTTPS weather APIs that require no external account, login or API key:
- open-meteo: https://api.open-meteo.com/v1/forecast
- met-no:     https://api.met.no/weatherapi/locationforecast/2.0/compact

External responses are untrusted input: redirects are refused, body size and timeouts are bounded,
every field is validated and range-checked, and only providers allowlisted on the owner's grant are
ever contacted.
"""

import json
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

MAX_BODY_BYTES = 262_144  # 256 KiB cap on external JSON payloads
USER_AGENT = "sanding/0.2 (+https://thelabs.id)"
PROVIDERS = ("open-meteo", "met-no")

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


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse 3xx redirects so pinned HTTPS provider hostnames cannot redirect elsewhere."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ProviderError("redirect_refused")


_OPENER = urllib.request.build_opener(_NoRedirect())
Fetcher = Callable[[str, float, dict[str, str]], bytes]


def default_fetch(url: str, timeout: float, headers: dict[str, str]) -> bytes:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname not in ("api.open-meteo.com", "api.met.no"):
        raise ProviderError("host_not_allowed")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json", **headers})
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            if getattr(response, "status", 200) != 200:
                raise ProviderError("http_status")
            body = response.read(MAX_BODY_BYTES + 1)
    except ProviderError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise ProviderError(type(error).__name__) from error
    if len(body) > MAX_BODY_BYTES:
        raise ProviderError("response_too_large")
    return bytes(body)


def _temp(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProviderError("invalid_temperature")
    num = round(float(value), 1)
    if not -100.0 <= num <= 70.0:
        raise ProviderError("temperature_out_of_range")
    return num


def _pct(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProviderError("invalid_percentage")
    num = round(float(value))
    if not 0 <= num <= 100:
        raise ProviderError("percentage_out_of_range")
    return num


def _wind(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProviderError("invalid_wind")
    num = round(float(value), 1)
    if not 0.0 <= num <= 400.0:
        raise ProviderError("wind_out_of_range")
    return num


def _parse_json(body: bytes) -> dict[str, Any]:
    try:
        data = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as error:
        raise ProviderError("invalid_json") from error
    if not isinstance(data, dict):
        raise ProviderError("invalid_json_root")
    return data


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
    dates = daily.get("time") or []
    highs = daily.get("temperature_2m_max") or []
    lows = daily.get("temperature_2m_min") or []
    codes = daily.get("weather_code") or []
    rains = daily.get("precipitation_probability_max") or [None] * len(dates)
    if not (isinstance(dates, list) and len(dates) == len(highs) == len(lows) == len(codes) and dates):
        raise ProviderError("invalid_daily_arrays")
    forecast: list[DayForecast] = []
    for i in range(min(days, len(dates))):
        d_str = str(dates[i])[:10]
        d_code = codes[i]
        if isinstance(d_code, bool) or not isinstance(d_code, int):
            raise ProviderError("invalid_daily_code")
        rain = rains[i] if i < len(rains) else None
        forecast.append(DayForecast(
            date=d_str,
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
    data = entry.get("data") or {}
    for bucket in ("next_1_hours", "next_6_hours", "next_12_hours"):
        summary = (data.get(bucket) or {}).get("summary") or {}
        code = summary.get("symbol_code")
        if isinstance(code, str) and code:
            base = code.split("_", 1)[0]
            return MET_SYMBOLS.get(base, base.replace("_", " ").capitalize())
    return "Unknown"


def _fetch_met_no(location: str, latitude: float, longitude: float, timezone_name: str, days: int,
                  timeout: float, fetcher: Fetcher) -> WeatherReport:
    params = urllib.parse.urlencode({"lat": f"{latitude:.4f}", "lon": f"{longitude:.4f}"})
    data = _parse_json(fetcher(f"https://api.met.no/weatherapi/locationforecast/2.0/compact?{params}", timeout, {}))
    series = (data.get("properties") or {}).get("timeseries")
    if not isinstance(series, list) or not series or not isinstance(series[0], dict):
        raise ProviderError("missing_timeseries")
    first = series[0]
    details = ((first.get("data") or {}).get("instant") or {}).get("details")
    if not isinstance(details, dict):
        raise ProviderError("missing_instant")
    tz = ZoneInfo(timezone_name)
    by_day: dict[str, list[tuple[float, str]]] = defaultdict(list)
    for entry in series[:96]:
        if not isinstance(entry, dict) or not isinstance(entry.get("time"), str):
            continue
        inst = ((entry.get("data") or {}).get("instant") or {}).get("details") or {}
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
    wind_kmh = _wind(float(wind_ms) * 3.6) if isinstance(wind_ms, (int, float)) and not isinstance(wind_ms, bool) else None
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


def fetch_weather(*, location: str, latitude: float, longitude: float, timezone_name: str, days: int = 1,
                  allowed_providers: list[str] | tuple[str, ...] = ("open-meteo",),
                  timeout: float = 8.0, fetcher: Fetcher = default_fetch) -> WeatherReport:
    """Query only allowlisted weather providers in order; never fall back to an unlisted provider."""
    chosen = [p for p in allowed_providers if p in _HANDLERS]
    if not chosen:
        raise ProviderUnavailable("No approved weather provider is enabled for this workspace.", [])
    attempted: list[str] = []
    for name in chosen:
        attempted.append(name)
        try:
            return _HANDLERS[name](location, latitude, longitude, timezone_name, days, timeout, fetcher)
        except ProviderError:
            continue
    raise ProviderUnavailable("Approved weather providers are currently unavailable.", attempted)
