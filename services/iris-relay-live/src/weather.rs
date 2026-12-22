//! The weather at his place for the fast tier's prompt, from Open-Meteo (`iris_weather.py`).

use std::time::Duration;

use serde_json::Value;

use crate::clock::log;

/// The report is in by then, or the question goes without it.
const WAIT: Duration = Duration::from_secs(3);

/// Words for a WMO weather code.
fn words(code: Option<&Value>) -> Option<&'static str> {
    Some(match code?.as_i64()? {
        ..=0 => "clear",
        1 => "mostly clear",
        2 => "partly cloudy",
        3 => "overcast",
        4..=49 => "fog",
        50..=59 => "drizzle",
        60..=69 => "rain",
        70..=79 => "snow",
        80..=82 => "showers",
        83..=86 => "snow showers",
        87..=99 => "thunderstorms",
        _ => "unknown",
    })
}

/// A number without decimals, half to even as Python rounds it.
fn whole(value: Option<&Value>) -> Option<String> {
    let value = value?;
    Some(value.as_f64().map_or("unknown".to_string(), |v| {
        format!("{:.0}", v.round_ties_even())
    }))
}

/// One line on the weather now, today and tomorrow; `None` when `data` lacks a part.
fn report(data: &Value) -> Option<String> {
    let (now, day) = (data.get("current")?, data.get("daily")?);
    let mut parts = vec![format!(
        "now {} degrees, {}",
        whole(now.get("temperature_2m"))?,
        words(now.get("weather_code"))?
    )];
    for (i, name) in ["today", "tomorrow"].iter().enumerate() {
        let of = |key: &str| day.get(key).and_then(|v| v.get(i));
        parts.push(format!(
            "{name} {}, high {}, low {}, rain chance {} percent",
            words(of("weather_code"))?,
            whole(of("temperature_2m_max"))?,
            whole(of("temperature_2m_min"))?,
            whole(of("precipitation_probability_max"))?
        ));
    }
    Some(parts.join("; ") + " (celsius)")
}

fn fetch(lat: f64, lon: f64) -> Result<Value, ureq::Error> {
    let config = ureq::Agent::config_builder()
        .timeout_global(Some(WAIT))
        .build();
    let url = format!(
        "https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}\
         &current=temperature_2m%2Cweather_code\
         &daily=weather_code%2Ctemperature_2m_max%2Ctemperature_2m_min%2Cprecipitation_probability_max\
         &timezone=auto&forecast_days=2"
    );
    let text = config
        .new_agent()
        .get(&url)
        .call()?
        .body_mut()
        .read_to_string()?;
    Ok(serde_json::from_str(&text).unwrap_or_default())
}

/// The report for `place`, `""` without one or when it cannot be had.
pub fn at(place: Option<(f64, f64)>) -> String {
    let Some((lat, lon)) = place else {
        return String::new();
    };
    match fetch(lat, lon) {
        Ok(data) => report(&data).unwrap_or_default(),
        Err(_) => {
            log("weather unavailable: URLError");
            String::new()
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_report_is_one_line_and_a_missing_part_is_none() {
        let mut data = serde_json::json!({
            "current": {"temperature_2m": 21.5, "weather_code": 2},
            "daily": {"weather_code": [61, 0], "temperature_2m_max": [24.5, 30],
                "temperature_2m_min": [12.1, null], "precipitation_probability_max": [80, 5]},
        });
        assert_eq!(
            report(&data).as_deref(),
            Some(
                "now 22 degrees, partly cloudy; today rain, high 24, low 12, rain chance 80 \
                 percent; tomorrow clear, high 30, low unknown, rain chance 5 percent (celsius)"
            )
        );
        data["daily"]["weather_code"] = serde_json::json!([61]);
        assert_eq!(report(&data), None);
        assert_eq!(at(None), "");
    }
}
