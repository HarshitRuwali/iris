"""The weather at his place, from Open-Meteo (no key), for the relay's fast tier and the
morning brief. Installed next to the relay as iris_weather.py; both load it by path.

IRIS_WEATHER_LATLON ("latitude,longitude") names the place and IRIS_PLACE names it in
words; without the former there is no weather. forecast() fetches the sky and
temperature now, today and tomorrow; report() renders the one dense line the fast tier
puts in its prompt, spoken() the sentence the morning brief reads out.
"""

import json
import os
import urllib.parse
import urllib.request

WEATHER_URL = "https://api.open-meteo.com/v1/forecast"
WEATHER_S = 3.0  # the report must be in by then, or the question goes without it
WMO_WEATHER = (  # (highest code of the range, what it means) from the WMO code table
    (0, "clear"),
    (1, "mostly clear"),
    (2, "partly cloudy"),
    (3, "overcast"),
    (49, "fog"),
    (59, "drizzle"),
    (69, "rain"),
    (79, "snow"),
    (82, "showers"),
    (86, "snow showers"),
    (99, "thunderstorms"),
)


def latlon():
    """(latitude, longitude) from IRIS_WEATHER_LATLON, or None when unset or unreadable."""
    raw = os.environ.get("IRIS_WEATHER_LATLON", "")
    try:
        lat, lon = (float(x) for x in raw.split(","))
    except ValueError:
        return None
    return lat, lon


def place():
    """The name of the place, IRIS_PLACE, "his place" when unset."""
    return os.environ.get("IRIS_PLACE", "his place")


def desc(code):
    """Words for a WMO weather code."""
    return next((w for top, w in WMO_WEATHER if code <= top), "unknown")


def degrees(x):
    return f"{x:.0f}" if isinstance(x, (int, float)) else "unknown"


def forecast(fetch=urllib.request.urlopen, timeout=WEATHER_S, log=None):
    """Open-Meteo's answer for the place as a dict: "current" (temperature_2m,
    weather_code) and "daily" lists (weather_code, temperature_2m_max,
    temperature_2m_min, precipitation_probability_max) for today and tomorrow. None
    without a place or when the fetch fails (`log`, when given, is told why)."""
    at = latlon()
    if at is None:
        return None
    query = urllib.parse.urlencode(
        {
            "latitude": at[0],
            "longitude": at[1],
            "current": "temperature_2m,weather_code",
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
            "timezone": "auto",
            "forecast_days": 2,
        }
    )
    try:
        with fetch(f"{WEATHER_URL}?{query}", timeout=timeout) as r:
            data = json.load(r)
        if not isinstance(data.get("current"), dict) or not isinstance(
            data.get("daily"), dict
        ):
            raise KeyError("current/daily")
        return data
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
        if log is not None:
            log(f"weather unavailable: {type(e).__name__}")
        return None


def report(data):
    """One dense line for the fast tier's prompt: now, today and tomorrow (celsius).
    "" for no data."""
    if not data:
        return ""
    try:
        now, day = data["current"], data["daily"]
        parts = [
            f"now {degrees(now['temperature_2m'])} degrees, {desc(now['weather_code'])}"
        ]
        for i, name in enumerate(("today", "tomorrow")):
            parts.append(
                f"{name} {desc(day['weather_code'][i])}, "
                f"high {degrees(day['temperature_2m_max'][i])}, "
                f"low {degrees(day['temperature_2m_min'][i])}, "
                f"rain chance {degrees(day['precipitation_probability_max'][i])} percent"
            )
    except (KeyError, IndexError, TypeError):
        return ""
    return "; ".join(parts) + " (celsius)"


def article(n):
    """ "an" before a number whose spoken form starts with a vowel (8, 11, 18, 80 to 89),
    else "a"."""
    n = round(n)
    return "an" if n in (8, 11, 18) or 80 <= n <= 89 else "a"


def spoken(data, where=None):
    """One sentence for the morning brief: the sky and temperature now, today's high and
    the chance of rain, at the place. "" for no data."""
    if not data:
        return ""
    where = where or place()
    try:
        now, day = data["current"], data["daily"]
        text = (
            f"In {where} it is {degrees(now['temperature_2m'])} degrees and "
            f"{desc(now['weather_code'])} now, with a high of "
            f"{degrees(day['temperature_2m_max'][0])}"
        )
        rain = day["precipitation_probability_max"][0]
        if isinstance(rain, (int, float)) and rain >= 20:
            text += f" and {article(rain)} {degrees(rain)} percent chance of rain"
    except (KeyError, IndexError, TypeError):
        return ""
    return text + "."
