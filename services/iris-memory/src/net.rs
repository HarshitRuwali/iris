//! One JSON-over-HTTP call (`http.py`), with the same sentences for its failures.

use iris_pyjson::py::{loads, Py};
use std::time::Duration;

/// The `host:port` of a URL, the only part of it an error names.
fn host_of(url: &str) -> &str {
    let rest = url.split_once("//").map_or("", |(_, rest)| rest);
    rest.split(['/', '?', '#']).next().unwrap_or_default()
}

fn reason(e: &ureq::Error) -> String {
    match e {
        ureq::Error::Timeout(_) => "timed out".to_owned(),
        ureq::Error::Io(io) => {
            let text = io.to_string();
            match (io.raw_os_error(), text.split_once(" (os error")) {
                (Some(n), Some((what, _))) => format!("[Errno {n}] {what}"),
                _ => text,
            }
        }
        other => other.to_string(),
    }
}

/// Send `payload` as JSON and return the decoded reply (`Py::Null` for an empty one).
pub fn request_json(
    method: &str,
    url: &str,
    payload: Option<&Py>,
    headers: &[(&str, &str)],
    timeout: Duration,
) -> Result<Py, String> {
    let host = host_of(url);
    let seconds = timeout.as_secs_f64();
    let late = |why: String| format!("{host} did not answer within {seconds} s: {why}");
    let agent: ureq::Agent = ureq::Agent::config_builder()
        .timeout_global(Some(timeout))
        .http_status_as_error(false)
        .allow_non_standard_methods(true)
        .build()
        .into();
    let mut builder = ureq::http::Request::builder()
        .method(method)
        .uri(url)
        .header("Content-Type", "application/json")
        .header("Accept", "application/json");
    for (name, value) in headers {
        builder = builder.header(*name, *value);
    }
    let body = payload.map(|p| p.dumps(None)).unwrap_or_default();
    // The error of a bad URL or header value never carries the value itself.
    let request = builder
        .body(body.into_bytes())
        .map_err(|_| late("bad request".to_owned()))?;
    let mut reply = agent.run(request).map_err(|e| late(reason(&e)))?;
    let status = reply.status();
    if !status.is_success() {
        return Err(format!(
            "{host} answered HTTP {} {}",
            status.as_u16(),
            status.canonical_reason().unwrap_or_default()
        ));
    }
    let bytes = reply
        .body_mut()
        .read_to_vec()
        .map_err(|e| late(reason(&e)))?;
    if bytes.is_empty() {
        return Ok(Py::Null);
    }
    std::str::from_utf8(&bytes)
        .ok()
        .and_then(loads)
        .ok_or_else(|| format!("{host} sent a reply that is not JSON"))
}
