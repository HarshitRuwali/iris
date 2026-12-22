//! A JSON value as Python holds it: object keys in the order written, written back by
//! `json.dumps`, and turned into text by `str()`. [`serde_json::Value`] sorts its keys, so a
//! document that must keep its order is read into [`Py`] instead.

use iris_core::text::{push_json_escaped, py_repr};
use serde::de::{Deserialize, Deserializer, MapAccess, SeqAccess, Visitor};
use std::fmt;

/// A decoded JSON value.
#[derive(Debug, Clone, PartialEq)]
pub enum Py {
    Null,
    Bool(bool),
    Int(i128),
    Float(f64),
    Str(String),
    List(Vec<Py>),
    Dict(Vec<(String, Py)>),
}

impl From<&str> for Py {
    fn from(text: &str) -> Py {
        Py::Str(text.to_owned())
    }
}

impl From<String> for Py {
    fn from(text: String) -> Py {
        Py::Str(text)
    }
}

impl From<bool> for Py {
    fn from(value: bool) -> Py {
        Py::Bool(value)
    }
}

impl From<i64> for Py {
    fn from(value: i64) -> Py {
        Py::Int(value.into())
    }
}

impl From<f64> for Py {
    fn from(value: f64) -> Py {
        Py::Float(value)
    }
}

impl From<&serde_json::Value> for Py {
    fn from(value: &serde_json::Value) -> Py {
        use serde_json::Value;
        match value {
            Value::Null => Py::Null,
            Value::Bool(b) => Py::Bool(*b),
            Value::Number(n) => n
                .as_i64()
                .map(i128::from)
                .or_else(|| n.as_u64().map(i128::from))
                .map_or_else(|| Py::Float(n.as_f64().unwrap_or_default()), Py::Int),
            Value::String(s) => Py::Str(s.clone()),
            Value::Array(a) => Py::List(a.iter().map(Py::from).collect()),
            Value::Object(o) => Py::Dict(o.iter().map(|(k, v)| (k.clone(), Py::from(v))).collect()),
        }
    }
}

/// An object from `(key, value)` pairs, in that order.
pub fn dict<const N: usize>(pairs: [(&str, Py); N]) -> Py {
    Py::Dict(pairs.into_iter().map(|(k, v)| (k.to_owned(), v)).collect())
}

/// `repr()` of a float.
pub fn float_repr(value: f64) -> String {
    if value.is_nan() {
        return "nan".to_owned();
    }
    if value.is_infinite() {
        return if value > 0.0 { "inf" } else { "-inf" }.to_owned();
    }
    let size = value.abs();
    if size != 0.0 && !(1e-4..1e16).contains(&size) {
        let text = format!("{value:e}");
        let (digits, power) = text.split_once('e').unwrap_or((&text, "0"));
        let power: i32 = power.parse().unwrap_or_default();
        let sign = if power < 0 { '-' } else { '+' };
        return format!("{digits}e{sign}{:02}", power.abs());
    }
    format!("{value:?}")
}

impl Py {
    /// The value under `key` of an object.
    pub fn get(&self, key: &str) -> Option<&Py> {
        match self {
            Py::Dict(pairs) => pairs.iter().find(|p| p.0 == key).map(|p| &p.1),
            _ => None,
        }
    }

    pub fn as_str(&self) -> Option<&str> {
        match self {
            Py::Str(s) => Some(s),
            _ => None,
        }
    }

    /// `bool(value)`.
    pub fn truthy(&self) -> bool {
        match self {
            Py::Null => false,
            Py::Bool(b) => *b,
            Py::Int(n) => *n != 0,
            Py::Float(f) => *f != 0.0,
            Py::Str(s) => !s.is_empty(),
            Py::List(a) => !a.is_empty(),
            Py::Dict(o) => !o.is_empty(),
        }
    }

    /// `str(value)`.
    pub fn to_str(&self) -> String {
        match self {
            Py::Str(s) => s.clone(),
            other => other.repr(),
        }
    }

    /// `repr(value)`.
    pub fn repr(&self) -> String {
        match self {
            Py::Null => "None".to_owned(),
            Py::Bool(true) => "True".to_owned(),
            Py::Bool(false) => "False".to_owned(),
            Py::Int(n) => n.to_string(),
            Py::Float(f) => float_repr(*f),
            Py::Str(s) => py_repr(s),
            Py::List(a) => {
                let items: Vec<String> = a.iter().map(Py::repr).collect();
                format!("[{}]", items.join(", "))
            }
            Py::Dict(o) => {
                let items: Vec<String> = o
                    .iter()
                    .map(|(k, v)| format!("{}: {}", py_repr(k), v.repr()))
                    .collect();
                format!("{{{}}}", items.join(", "))
            }
        }
    }

    /// `json.dumps(value)`, or with `indent=` when one is given.
    pub fn dumps(&self, indent: Option<usize>) -> String {
        let mut out = String::new();
        self.write(&mut out, indent, 0);
        out
    }

    fn write(&self, out: &mut String, indent: Option<usize>, depth: usize) {
        let string = |out: &mut String, s: &str| {
            out.push('"');
            push_json_escaped(out, s);
            out.push('"');
        };
        match self {
            Py::Null => out.push_str("null"),
            Py::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
            Py::Int(n) => out.push_str(&n.to_string()),
            Py::Float(f) if f.is_nan() => out.push_str("NaN"),
            Py::Float(f) if f.is_infinite() => {
                out.push_str(if *f > 0.0 { "Infinity" } else { "-Infinity" });
            }
            Py::Float(f) => out.push_str(&float_repr(*f)),
            Py::Str(s) => string(out, s),
            Py::List(a) => write_items(out, indent, depth, ['[', ']'], a.len(), |out, i| {
                a[i].write(out, indent, depth + 1);
            }),
            Py::Dict(o) => write_items(out, indent, depth, ['{', '}'], o.len(), |out, i| {
                string(out, &o[i].0);
                out.push_str(": ");
                o[i].1.write(out, indent, depth + 1);
            }),
        }
    }
}

fn write_items(
    out: &mut String,
    indent: Option<usize>,
    depth: usize,
    ends: [char; 2],
    count: usize,
    mut item: impl FnMut(&mut String, usize),
) {
    out.push(ends[0]);
    let newline = |out: &mut String, depth: usize| {
        if let Some(width) = indent {
            out.push('\n');
            out.extend(std::iter::repeat_n(' ', width * depth));
        }
    };
    for i in 0..count {
        if i > 0 {
            out.push_str(if indent.is_some() { "," } else { ", " });
        }
        newline(out, depth + 1);
        item(out, i);
    }
    if count > 0 {
        newline(out, depth);
    }
    out.push(ends[1]);
}

struct PyVisitor;

impl<'de> Visitor<'de> for PyVisitor {
    type Value = Py;

    fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("a JSON value")
    }

    fn visit_unit<E>(self) -> Result<Py, E> {
        Ok(Py::Null)
    }

    fn visit_bool<E>(self, v: bool) -> Result<Py, E> {
        Ok(Py::Bool(v))
    }

    fn visit_i64<E>(self, v: i64) -> Result<Py, E> {
        Ok(Py::Int(v.into()))
    }

    fn visit_u64<E>(self, v: u64) -> Result<Py, E> {
        Ok(Py::Int(v.into()))
    }

    fn visit_f64<E>(self, v: f64) -> Result<Py, E> {
        Ok(Py::Float(v))
    }

    fn visit_str<E>(self, v: &str) -> Result<Py, E> {
        Ok(Py::Str(v.to_owned()))
    }

    fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Py, A::Error> {
        let mut items = Vec::new();
        while let Some(item) = seq.next_element()? {
            items.push(item);
        }
        Ok(Py::List(items))
    }

    fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Py, A::Error> {
        let mut pairs: Vec<(String, Py)> = Vec::new();
        // A repeated key keeps its first place and its last value, as in a Python dict.
        let mut places = std::collections::HashMap::new();
        while let Some((key, value)) = map.next_entry::<String, Py>()? {
            match places.get(&key) {
                Some(&at) => {
                    let slot: &mut (String, Py) = &mut pairs[at];
                    slot.1 = value;
                }
                None => {
                    places.insert(key.clone(), pairs.len());
                    pairs.push((key, value));
                }
            }
        }
        Ok(Py::Dict(pairs))
    }
}

impl<'de> Deserialize<'de> for Py {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Py, D::Error> {
        deserializer.deserialize_any(PyVisitor)
    }
}

/// `json.loads(text)`; `None` where the text is not JSON.
pub fn loads(text: &str) -> Option<Py> {
    serde_json::from_str(text).ok()
}

#[cfg(test)]
mod tests {
    use super::{float_repr, loads};

    #[test]
    fn dumps_str_and_repr_are_pythons() {
        let v = loads(r#"{"b": [1, 2.0, true, null], "a": "é\n", "b2": {}, "c": 1e-07}"#).unwrap();
        assert_eq!(
            v.dumps(None),
            r#"{"b": [1, 2.0, true, null], "a": "\u00e9\n", "b2": {}, "c": 1e-07}"#
        );
        assert_eq!(
            v.to_str(),
            "{'b': [1, 2.0, True, None], 'a': 'é\\n', 'b2': {}, 'c': 1e-07}"
        );
        assert_eq!(
            loads(r#"{"x":[1,[]],"x":2,"y":[1]}"#)
                .unwrap()
                .dumps(Some(2)),
            "{\n  \"x\": 2,\n  \"y\": [\n    1\n  ]\n}"
        );
        for (n, want) in [
            (1e16, "1e+16"),
            (1.5e-5, "1.5e-05"),
            (100.0, "100.0"),
            (-0.0, "-0.0"),
        ] {
            assert_eq!(float_repr(n), want);
        }
    }
}
