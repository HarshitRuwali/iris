//! Typed reads of a scenario's JSON, each failing with the name of the key it wanted.
//!
//! A scenario file is data written by hand, so a wrong type is reported as
//! "scenario key `steps`: expected an array" and never as a panic.

use serde_json::{Map, Value};

use crate::error::{Error, Result};

/// A JSON object.
pub type Obj = Map<String, Value>;

/// `value` as an object; `what` names it in the error.
pub fn as_obj<'a>(value: &'a Value, what: &str) -> Result<&'a Obj> {
    value
        .as_object()
        .ok_or_else(|| Error::new(format!("{what}: expected an object")))
}

/// The optional string under `key`.
pub fn opt_str(o: &Obj, key: &str) -> Result<Option<String>> {
    match o.get(key) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(s)) => Ok(Some(s.clone())),
        Some(_) => Err(Error::new(format!("key `{key}`: expected a string"))),
    }
}

/// The string under `key`, which must be there.
pub fn req_str(o: &Obj, key: &str) -> Result<String> {
    opt_str(o, key)?.ok_or_else(|| Error::new(format!("key `{key}` is missing")))
}

/// The optional non-negative whole number under `key`.
pub fn opt_u64(o: &Obj, key: &str) -> Result<Option<u64>> {
    match o.get(key) {
        None | Some(Value::Null) => Ok(None),
        Some(v) => v
            .as_u64()
            .map(Some)
            .ok_or_else(|| Error::new(format!("key `{key}`: expected a whole number"))),
    }
}

/// The optional integer under `key`.
pub fn opt_i64(o: &Obj, key: &str) -> Result<Option<i64>> {
    match o.get(key) {
        None | Some(Value::Null) => Ok(None),
        Some(v) => v
            .as_i64()
            .map(Some)
            .ok_or_else(|| Error::new(format!("key `{key}`: expected an integer"))),
    }
}

/// The optional boolean under `key`.
pub fn opt_bool(o: &Obj, key: &str) -> Result<Option<bool>> {
    match o.get(key) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::Bool(b)) => Ok(Some(*b)),
        Some(_) => Err(Error::new(format!("key `{key}`: expected true or false"))),
    }
}

/// The optional object under `key`.
pub fn opt_obj<'a>(o: &'a Obj, key: &str) -> Result<Option<&'a Obj>> {
    match o.get(key) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::Object(m)) => Ok(Some(m)),
        Some(_) => Err(Error::new(format!("key `{key}`: expected an object"))),
    }
}

/// The array under `key`; a missing key is an empty array.
pub fn arr<'a>(o: &'a Obj, key: &str) -> Result<&'a [Value]> {
    match o.get(key) {
        None | Some(Value::Null) => Ok(&[]),
        Some(Value::Array(a)) => Ok(a),
        Some(_) => Err(Error::new(format!("key `{key}`: expected an array"))),
    }
}

/// The strings of the array under `key`.
pub fn str_list(o: &Obj, key: &str) -> Result<Vec<String>> {
    arr(o, key)?
        .iter()
        .map(|v| {
            v.as_str()
                .map(str::to_string)
                .ok_or_else(|| Error::new(format!("key `{key}`: expected strings")))
        })
        .collect()
}

/// The keys of `o` that are not in `known`, so a typo in a scenario is an error.
pub fn unknown_keys(o: &Obj, known: &[&str], what: &str) -> Result<()> {
    for key in o.keys() {
        if !known.contains(&key.as_str()) {
            return Err(Error::new(format!(
                "{what}: unknown key `{key}` (known: {})",
                known.join(", ")
            )));
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn a_wrong_type_names_its_key() {
        let v = json!({"a": 1, "b": "x", "c": [1]});
        let o = as_obj(&v, "root").unwrap();
        assert_eq!(opt_u64(o, "a").unwrap(), Some(1));
        assert!(opt_str(o, "a").unwrap_err().message().contains("`a`"));
        assert_eq!(req_str(o, "b").unwrap(), "x");
        assert!(req_str(o, "zz").unwrap_err().message().contains("missing"));
        assert!(str_list(o, "c").is_err());
        assert!(unknown_keys(o, &["a", "b"], "root").is_err());
        assert!(unknown_keys(o, &["a", "b", "c"], "root").is_ok());
    }
}
