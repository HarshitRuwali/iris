"""The weather at his place, from the relay's iris_weather module (Open-Meteo, no key; the
place is IRIS_WEATHER_LATLON). With no module, no place or no answer the request goes to the
agent, which can search the web."""

from ..core import Decline, Result

NAME = "weather"
DESCRIPTION = "The weather at home: now, today (high and rain chance) or tomorrow."
ARGS = {
    "type": "object",
    "properties": {"when": {"type": "string", "enum": ["now", "today", "tomorrow"]}},
}


def tomorrow(mod, data):
    """One sentence about tomorrow from the forecast `data`, or None."""
    try:
        day = data["daily"]
        text = (
            f"Tomorrow in {mod.place()}: {mod.desc(day['weather_code'][1])}, "
            f"high {mod.degrees(day['temperature_2m_max'][1])}, "
            f"low {mod.degrees(day['temperature_2m_min'][1])}"
        )
        rain = day["precipitation_probability_max"][1]
    except (KeyError, IndexError, TypeError):
        return None
    if isinstance(rain, (int, float)) and rain >= 20:
        text += f", {mod.degrees(rain)} percent chance of rain"
    return text + "."


def run(args, ctx):
    mod = ctx.weather
    if mod is None:
        raise Decline()
    data = mod.forecast()
    when = args.get("when", "now")
    text = tomorrow(mod, data) if when == "tomorrow" and data else mod.spoken(data)
    if not text:
        raise Decline()
    return Result(text)
