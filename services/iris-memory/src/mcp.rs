//! The MCP server (`mcp.py`): JSON-RPC over stdio, one message per line.

use crate::memory::Memory;
use crate::scope::{PERSONAL, SCOPES, WORK};
use crate::store::Fact;
use crate::store::NewFact;
use crate::Error;
use iris_core::text::{py_repr, python_int, trim};
use iris_pyjson::py::{dict, loads, Py};
use rusqlite::types::Value as Sql;
use std::io::{BufRead, Write};

const PROTOCOLS: [&str; 3] = ["2025-06-18", "2025-03-26", "2024-11-05"];
const PARSE_ERROR: i64 = -32700;
const INVALID_REQUEST: i64 = -32600;
const NO_METHOD: i64 = -32601;
const INVALID_PARAMS: i64 = -32602;
const WRITE_FLAG: &str = "IRIS_MEMORY_MCP_WRITE";
const WRITE_TOOL: &str = "memory_remember";
const HANDLERS: [&str; 4] = [
    "memory_profile",
    "memory_recall",
    "memory_remember",
    "memory_episodes",
];
const TOOLS: &str = include_str!("mcp_tools.json");

/// Why a tool call has no answer: a sentence the caller reads.
struct Failed(String);

impl From<Error> for Failed {
    fn from(e: Error) -> Failed {
        match e {
            Error::Database(m) => Failed(format!("database error: {m}")),
            Error::Sensitive(_) | Error::Invalid(_) | Error::Scope => Failed(e.to_string()),
            other => Failed(format!("bad arguments: {other}")),
        }
    }
}

pub struct Server<'a> {
    memory: &'a Memory,
    writes: bool,
    tools: Vec<Py>,
}

fn scope_of(args: &Py) -> Result<&'static str, Failed> {
    let scope = match args.get("scope") {
        None => Some(PERSONAL),
        Some(value) => value.as_str(),
    };
    SCOPES
        .into_iter()
        .find(|s| Some(*s) == scope)
        .ok_or_else(|| Failed(format!("scope must be one of {}", SCOPES.join(", "))))
}

/// `int(args.get(key, default))`.
fn int_arg(args: &Py, key: &str, default: i64) -> Result<i64, Failed> {
    let fail = |m: String| Err(Failed(format!("bad arguments: {m}")));
    let kind = |name| {
        fail(format!(
            "int() argument must be a string, a bytes-like object or a real number, not '{name}'"
        ))
    };
    match args.get(key) {
        None => Ok(default),
        Some(Py::Int(n)) => Ok(i64::try_from(*n).unwrap_or(i64::MAX)),
        Some(Py::Float(f)) => Ok(*f as i64),
        Some(Py::Bool(b)) => Ok(i64::from(*b)),
        Some(Py::Str(s)) => python_int(s).map_or_else(
            || {
                fail(format!(
                    "invalid literal for int() with base 10: {}",
                    py_repr(s)
                ))
            },
            Ok,
        ),
        Some(Py::Null) => kind("NoneType"),
        Some(Py::List(_)) => kind("list"),
        Some(Py::Dict(_)) => kind("dict"),
    }
}

fn str_arg(args: &Py, key: &str) -> String {
    args.get(key).map_or_else(String::new, Py::to_str)
}

/// `since or ""` as sqlite3 would bind it.
fn since_arg(args: &Py) -> Result<Sql, Failed> {
    Ok(match args.get("since").filter(|v| v.truthy()) {
        None => Sql::Text(String::new()),
        Some(Py::Str(s)) => Sql::Text(s.clone()),
        Some(Py::Int(n)) => Sql::Integer(i64::try_from(*n).unwrap_or(i64::MAX)),
        Some(Py::Float(f)) => Sql::Real(*f),
        Some(Py::Bool(b)) => Sql::Integer(i64::from(*b)),
        Some(other) => {
            let kind = if matches!(other, Py::List(_)) {
                "list"
            } else {
                "dict"
            };
            return Err(Failed(format!(
                "database error: Error binding parameter 2: type '{kind}' is not supported"
            )));
        }
    })
}

fn format_fact(fact: &Fact) -> String {
    format!(
        "[{}] ({}) {}: {}\n{}",
        fact.id, fact.kind, fact.name, fact.description, fact.body
    )
}

fn reply(ident: Py, key: &str, value: Py) -> Py {
    dict([("jsonrpc", "2.0".into()), ("id", ident), (key, value)])
}

fn error(ident: Py, code: i64, message: &str) -> Py {
    let body = dict([("code", code.into()), ("message", message.into())]);
    reply(ident, "error", body)
}

impl<'a> Server<'a> {
    pub fn new(memory: &'a Memory, writes: bool) -> Server<'a> {
        let tools = match loads(TOOLS) {
            Some(Py::List(tools)) => tools,
            _ => Vec::new(),
        };
        let tools = tools
            .into_iter()
            .filter(|t| writes || t.get("name").and_then(Py::as_str) != Some(WRITE_TOOL))
            .collect();
        Server {
            memory,
            writes,
            tools,
        }
    }

    /// The reply to one JSON-RPC message, or `None` for a notification.
    pub fn handle(&self, message: &Py) -> Option<Py> {
        if message.get("jsonrpc").and_then(Py::as_str) != Some("2.0") {
            return Some(error(
                Py::Null,
                INVALID_REQUEST,
                "not a JSON-RPC 2.0 message",
            ));
        }
        let ident = message.get("id")?.clone();
        let empty = Py::Dict(Vec::new());
        let params = message
            .get("params")
            .filter(|p| p.truthy())
            .unwrap_or(&empty);
        let method = message.get("method").and_then(Py::as_str);
        let Some(method) = method.filter(|_| matches!(params, Py::Dict(_))) else {
            return Some(error(ident, INVALID_REQUEST, "bad method or params"));
        };
        if method == "tools/call" {
            return Some(self.call(ident, params));
        }
        Some(match self.simple(method, params) {
            Some(result) => reply(ident, "result", result),
            None => error(ident, NO_METHOD, &format!("unknown method {method}")),
        })
    }

    fn simple(&self, method: &str, params: &Py) -> Option<Py> {
        match method {
            "initialize" => {
                let wanted = params.get("protocolVersion").and_then(Py::as_str);
                let version = wanted
                    .filter(|w| PROTOCOLS.contains(w))
                    .unwrap_or(PROTOCOLS[0]);
                let tools = dict([("listChanged", false.into())]);
                let server = dict([("name", "iris-memory".into()), ("version", "0".into())]);
                Some(dict([
                    ("protocolVersion", version.into()),
                    ("capabilities", dict([("tools", tools)])),
                    ("serverInfo", server),
                ]))
            }
            "ping" => Some(Py::Dict(Vec::new())),
            "tools/list" => Some(dict([("tools", Py::List(self.tools.clone()))])),
            _ => None,
        }
    }

    fn call(&self, ident: Py, params: &Py) -> Py {
        let name = params
            .get("name")
            .map_or_else(|| "None".to_owned(), Py::to_str);
        let empty = Py::Dict(Vec::new());
        let args = params
            .get("arguments")
            .filter(|a| a.truthy())
            .unwrap_or(&empty);
        if !HANDLERS.contains(&name.as_str()) || !matches!(args, Py::Dict(_)) {
            return error(ident, INVALID_PARAMS, "unknown tool or bad arguments");
        }
        let done = if name == WRITE_TOOL && !self.writes {
            Err(Failed(format!(
                "{name} is off: start the server with {WRITE_FLAG}=1 to allow writes"
            )))
        } else {
            self.tool(&name, args)
        };
        let (text, failed) = match done {
            Ok(text) => (text, false),
            Err(Failed(text)) => (text, true),
        };
        let content = dict([("type", "text".into()), ("text", text.into())]);
        let result = dict([
            ("content", Py::List(vec![content])),
            ("isError", failed.into()),
        ]);
        reply(ident, "result", result)
    }

    fn tool(&self, name: &str, args: &Py) -> Result<String, Failed> {
        match name {
            "memory_profile" => Ok(self.memory.profile(scope_of(args)?)?),
            "memory_recall" => self.recall(args),
            "memory_remember" => self.remember(args),
            _ => self.episodes(args),
        }
    }

    fn recall(&self, args: &Py) -> Result<String, Failed> {
        let query = str_arg(args, "query");
        let k = int_arg(args, "k", 5)?;
        let facts = self.memory.recall(&query, k, scope_of(args)?)?;
        let text: Vec<String> = facts.iter().map(format_fact).collect();
        Ok(if text.is_empty() {
            "nothing remembered about that".to_owned()
        } else {
            text.join("\n\n")
        })
    }

    fn remember(&self, args: &Py) -> Result<String, Failed> {
        let [kind, name, description, body] =
            ["type", "name", "description", "body"].map(|k| str_arg(args, k));
        let scope = scope_of(args)?;
        let fact = self.memory.remember(NewFact {
            kind: &kind,
            name: &name,
            description: &description,
            body: &body,
            source: "mcp",
            scope,
        })?;
        let work = if fact.scope == WORK {
            " (work scope)"
        } else {
            ""
        };
        Ok(format!("saved [{}] {}{work}", fact.id, fact.name))
    }

    fn episodes(&self, args: &Py) -> Result<String, Failed> {
        let n = int_arg(args, "n", 10)?.clamp(1, 50);
        let query = str_arg(args, "query");
        let query = trim(&query);
        let scope = scope_of(args)?;
        let found = if query.is_empty() {
            self.memory.recent(n, scope)?
        } else {
            self.memory
                .search_episodes(query, since_arg(args)?, n, scope)?
        };
        let lines: Vec<String> = found
            .iter()
            .map(|e| format!("{} {}: {} => {}", e.ts, e.origin, e.said, e.reply))
            .collect();
        Ok(if lines.is_empty() {
            "no episodes".to_owned()
        } else {
            lines.join("\n")
        })
    }

    /// Read one message per line until end of input.
    pub fn serve(&self, source: impl BufRead, mut sink: impl Write) -> std::io::Result<()> {
        for line in source.split(b'\n') {
            let line = line?;
            let line = String::from_utf8_lossy(&line);
            if trim(&line).is_empty() {
                continue;
            }
            let answer = match loads(&line) {
                Some(message) => self.handle(&message),
                None => Some(error(Py::Null, PARSE_ERROR, "parse error")),
            };
            if let Some(answer) = answer {
                writeln!(sink, "{}", answer.dumps(None))?;
                sink.flush()?;
            }
        }
        Ok(())
    }
}
