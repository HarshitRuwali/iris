//! Reading the fields of the JSON a tool returns. A field that is absent is `None` or empty,
//! never an error: Google says an empty object stands for "no matching items", and the server
//! leaves out every field that is not set.

use crate::error::Error;
use crate::mcp::{Auth, McpClient};
use serde_json::{json, Value};

/// Read the pages of `tool`, following `nextPageToken`, for at most `max_pages` pages.
///
/// `step` is called first with `None` and then with each page as it arrives; each time it
/// returns the arguments of the next request (the page token is added here) or `None` to stop.
/// The loop also ends when a page has no next token or repeats the last one, so a server that
/// keeps handing out the same token cannot hold it.
pub(crate) fn each_page<A: Auth>(
    mcp: &mut McpClient<A>,
    tool: &str,
    max_pages: usize,
    mut step: impl FnMut(Option<&Value>) -> Option<Value>,
) -> Result<(), Error> {
    let mut token: Option<String> = None;
    let mut arguments = step(None);
    for _ in 0..max_pages {
        let Some(mut args) = arguments.take() else {
            break;
        };
        if let Some(token) = &token {
            args["pageToken"] = json!(token);
        }
        let page = mcp.call_tool(tool, args)?;
        let next = text(&page, "nextPageToken");
        arguments = step(Some(&page));
        if next.is_none() || next == token {
            break;
        }
        token = next;
    }
    Ok(())
}

/// The string at `key`, when there is a non-empty one.
pub(crate) fn text(value: &Value, key: &str) -> Option<String> {
    value
        .get(key)
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
}

/// The strings in the array at `key`.
pub(crate) fn texts(value: &Value, key: &str) -> Vec<String> {
    items(value, key)
        .iter()
        .filter_map(Value::as_str)
        .map(str::to_owned)
        .collect()
}

/// The elements of the array at `key`; empty when it is absent or not an array.
pub(crate) fn items<'a>(value: &'a Value, key: &str) -> &'a [Value] {
    value
        .get(key)
        .and_then(Value::as_array)
        .map_or(&[], Vec::as_slice)
}

/// The non-negative integer at `key`. Google sends 64-bit counts as strings, so both forms are
/// read.
pub(crate) fn count(value: &Value, key: &str) -> Option<u64> {
    let field = value.get(key)?;
    field
        .as_u64()
        .or_else(|| field.as_str().and_then(|s| s.parse().ok()))
}

#[cfg(test)]
mod tests {
    use super::{count, items, text, texts};
    use serde_json::json;

    #[test]
    fn absent_and_empty_fields_read_as_nothing() {
        let v = json!({"a": "x", "b": "", "c": ["p", 1, "q"], "n": 3, "s": "42"});
        assert_eq!(text(&v, "a").as_deref(), Some("x"));
        assert_eq!(text(&v, "b"), None);
        assert_eq!(text(&v, "missing"), None);
        assert_eq!(texts(&v, "c"), ["p", "q"]);
        assert!(items(&v, "missing").is_empty());
        assert!(items(&v, "a").is_empty());
        assert_eq!(count(&v, "n"), Some(3));
        assert_eq!(count(&v, "s"), Some(42));
        assert_eq!(count(&v, "a"), None);
    }
}
