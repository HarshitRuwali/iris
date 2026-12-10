//! A small MCP client over Streamable HTTP, for the few things this crate needs: `initialize`
//! (protocol version negotiation, `Mcp-Session-Id`), `notifications/initialized`, `tools/list`
//! and `tools/call`.
//!
//! What it promises:
//!
//! - **A tool allowlist, checked before anything is sent.** A read token may call [`READ_TOOLS`]
//!   and nothing else; a write token may call [`WRITE_TOOLS`] and nothing else. Any other name is
//!   refused with [`Error::Refused`] even when the server lists it (the Gmail server still lists
//!   its write tools on `/mcp/v1self`, the Calendar server lists `delete_event`, and the Tasks
//!   server lists `update_task` and `undelete_task`).
//! - **No approvals.** The client declares no elicitation capability. A server that asks for one
//!   (the `-32021` `MissingRequiredClientCapability` error, a result of type `input_required`,
//!   an `elicitation/create` request on the stream) gets [`Error::NeedsApproval`]. Nothing is
//!   ever approved, replayed or answered on a human's behalf.
//! - **One refresh, no loop.** HTTP 401 triggers one token refresh and one retry; a second 401
//!   is [`Error::Unauthorized`].
//! - **Bounded.** Connect, response and body timeouts, and a cap on the size of an answer
//!   ([`crate::config::Config`]).
//!
//! Replies may be `application/json` or `text/event-stream`; both carry the JSON-RPC response
//! to the request, which is picked out by its id.

use crate::config::{check_url, Config};
use crate::error::Error;
use crate::http::{http_error, read_all, read_error, Http, Response};
use crate::scope::{scopes_for_tool, split, TokenKind};
use crate::secret::{clean, scrub, Secret};
use serde_json::{json, Value};
use std::fmt;
use std::io::{BufRead, BufReader, Read};

/// The MCP protocol versions this client speaks, newest first. The first is proposed; a server
/// that answers with another of them is accepted, one that answers with anything else is not.
pub const PROTOCOL_VERSIONS: [&str; 3] = ["2025-11-25", "2025-06-18", "2025-03-26"];

/// The tools a read token may call.
pub const READ_TOOLS: [&str; 11] = [
    "search_threads",
    "get_thread",
    "get_message",
    "list_labels",
    "list_calendars",
    "list_events",
    "get_event",
    "search_events",
    "list_task_lists",
    "list_tasks",
    "get_task",
];

/// The tools a write token may call: the writes (`create_event`, `create_task`, `complete_task`,
/// `uncomplete_task`), and the searches that check for a duplicate (`search_events`,
/// `list_tasks`). Not `delete_task`, `undelete_task` or `update_task`.
pub const WRITE_TOOLS: [&str; 6] = [
    "create_event",
    "search_events",
    "create_task",
    "complete_task",
    "uncomplete_task",
    "list_tasks",
];

/// The tools a token of `kind` may call.
pub fn allowed_tools(kind: TokenKind) -> &'static [&'static str] {
    match kind {
        TokenKind::Read => &READ_TOOLS,
        TokenKind::Write => &WRITE_TOOLS,
    }
}

/// Whether a token of `kind` may call `tool`.
pub fn is_allowed(kind: TokenKind, tool: &str) -> bool {
    allowed_tools(kind).contains(&tool)
}

/// The most pages of `tools/list` followed.
const MAX_LIST_PAGES: usize = 10;

/// The credentials an [`McpClient`] uses.
pub trait Auth {
    /// Which token this is; it decides the tool allowlist.
    fn kind(&self) -> TokenKind;
    /// The scopes it holds, space separated.
    fn scope(&self) -> &str;
    /// A bearer token that is good now, refreshing it first when it is about to expire.
    fn access_token(&mut self) -> Result<Secret, Error>;
    /// Get a new bearer token after the server refused the current one.
    fn refresh(&mut self) -> Result<(), Error>;
}

/// What the server said about itself in `initialize`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ServerInfo {
    /// `serverInfo.name`.
    pub name: String,
    /// `serverInfo.version`.
    pub version: String,
    /// The protocol version both sides agreed on.
    pub protocol_version: String,
}

/// A tool a server offers.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ToolInfo {
    /// The tool name.
    pub name: String,
    /// The `readOnlyHint` annotation, when the server sets it.
    pub read_only: Option<bool>,
}

/// A client for one MCP endpoint.
pub struct McpClient<A> {
    http: Http,
    url: String,
    client_name: String,
    client_version: String,
    auth: A,
    server: Option<ServerInfo>,
    session: Option<String>,
    secrets: Vec<String>,
    next_id: i64,
}

impl<A> fmt::Debug for McpClient<A> {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("McpClient")
            .field("url", &self.url)
            .field("initialized", &self.server.is_some())
            .field("has_session", &self.session.is_some())
            .finish_non_exhaustive()
    }
}

impl<A: Auth> McpClient<A> {
    /// A client for `url` (which must pass [`check_url`]) with the timeouts and caps of
    /// `config`. Nothing is sent until the first call.
    pub fn new(config: &Config, url: &str, auth: A) -> Result<McpClient<A>, Error> {
        check_url(url).map_err(Error::Config)?;
        Ok(McpClient {
            http: Http::new(config)?,
            url: url.to_owned(),
            client_name: config.client_name.clone(),
            client_version: config.client_version.clone(),
            auth,
            server: None,
            session: None,
            secrets: Vec::new(),
            next_id: 0,
        })
    }

    /// The credentials.
    pub fn auth(&self) -> &A {
        &self.auth
    }

    /// What the server said in `initialize`, once it has been called.
    pub fn server(&self) -> Option<&ServerInfo> {
        self.server.as_ref()
    }

    /// The endpoint.
    pub fn url(&self) -> &str {
        &self.url
    }

    /// Run `initialize` (once; later calls return the first answer) and send
    /// `notifications/initialized`.
    pub fn initialize(&mut self) -> Result<ServerInfo, Error> {
        self.ensure_initialized()?;
        self.server
            .clone()
            .ok_or_else(|| Error::Protocol("initialize did not complete".to_owned()))
    }

    /// The tools the server offers, following the cursor. `tools/list` is not a tool call, so
    /// the allowlist does not apply: this is how the server's list is compared with ours.
    pub fn list_tools(&mut self) -> Result<Vec<ToolInfo>, Error> {
        self.with_session(|client| {
            client.ensure_initialized()?;
            let mut tools = Vec::new();
            let mut cursor: Option<String> = None;
            for _ in 0..MAX_LIST_PAGES {
                let params = match &cursor {
                    Some(cursor) => json!({ "cursor": cursor }),
                    None => json!({}),
                };
                let result = client.rpc("tools/list", params)?;
                for tool in result
                    .get("tools")
                    .and_then(Value::as_array)
                    .into_iter()
                    .flatten()
                {
                    let Some(name) = tool.get("name").and_then(Value::as_str) else {
                        continue;
                    };
                    tools.push(ToolInfo {
                        name: clean(name, 80),
                        read_only: tool
                            .pointer("/annotations/readOnlyHint")
                            .and_then(Value::as_bool),
                    });
                }
                cursor = result
                    .get("nextCursor")
                    .and_then(Value::as_str)
                    .filter(|c| !c.is_empty())
                    .map(str::to_owned);
                if cursor.is_none() {
                    break;
                }
            }
            Ok(tools)
        })
    }

    /// Whether the token holds a scope that lets `tool` run; [`Error::ScopeMissing`] names the
    /// scopes that would. Nothing is sent. [`McpClient::call_tool`] runs this first, and a
    /// caller that makes several calls can run it for the one that matters most before the rest.
    pub fn check_scope(&self, tool: &str) -> Result<(), Error> {
        let needs = scopes_for_tool(tool);
        let granted = split(self.auth.scope());
        if !needs.is_empty() && !needs.iter().any(|scope| granted.contains(scope)) {
            return Err(Error::ScopeMissing {
                tool: tool.to_owned(),
                kind: self.auth.kind(),
                needs: needs.iter().map(|s| (*s).to_owned()).collect(),
            });
        }
        Ok(())
    }

    /// Call `tool` with `arguments` and return what it produced: the `structuredContent`, or the
    /// JSON in its text content. The allowlist and the scope check run first; a refused call
    /// sends nothing.
    pub fn call_tool(&mut self, tool: &str, arguments: Value) -> Result<Value, Error> {
        let kind = self.auth.kind();
        if !is_allowed(kind, tool) {
            return Err(Error::Refused {
                tool: tool.to_owned(),
                kind,
            });
        }
        self.check_scope(tool)?;
        self.with_session(|client| {
            client.ensure_initialized()?;
            let result = client.rpc(
                "tools/call",
                json!({ "name": tool, "arguments": arguments.clone() }),
            )?;
            let secrets: Vec<&str> = client.secrets.iter().map(String::as_str).collect();
            tool_output(&result, &secrets)
        })
    }

    /// Run `op`; when the server has forgotten the session, start a new one and run it once more.
    fn with_session<T>(&mut self, op: impl Fn(&mut Self) -> Result<T, Error>) -> Result<T, Error> {
        match op(self) {
            Err(Error::SessionExpired) => {
                self.server = None;
                self.session = None;
                op(self)
            }
            other => other,
        }
    }

    fn ensure_initialized(&mut self) -> Result<(), Error> {
        if self.server.is_some() {
            return Ok(());
        }
        let params = json!({
            "protocolVersion": PROTOCOL_VERSIONS[0],
            "capabilities": {},
            "clientInfo": { "name": self.client_name, "version": self.client_version },
        });
        let result = self.rpc("initialize", params)?;
        let version = result
            .get("protocolVersion")
            .and_then(Value::as_str)
            .unwrap_or_default();
        if !PROTOCOL_VERSIONS.contains(&version) {
            return Err(Error::Protocol(format!(
                "the server speaks protocol version {:?}, which this client does not",
                clean(version, 40)
            )));
        }
        let text = |pointer: &str| {
            clean(
                result
                    .pointer(pointer)
                    .and_then(Value::as_str)
                    .unwrap_or_default(),
                80,
            )
        };
        self.server = Some(ServerInfo {
            name: text("/serverInfo/name"),
            version: text("/serverInfo/version"),
            protocol_version: version.to_owned(),
        });
        self.notify_initialized();
        Ok(())
    }

    /// Tell the server the handshake is done. Best effort: a stateless server has nothing to do
    /// with it, and a failure here is not worth stopping for; the next request reports any real
    /// problem.
    fn notify_initialized(&mut self) {
        let Ok(token) = self.auth.access_token() else {
            return;
        };
        let body = json!({ "jsonrpc": "2.0", "method": "notifications/initialized" }).to_string();
        let _ = self.post(&token, body.as_bytes());
    }

    fn post(&self, token: &Secret, body: &[u8]) -> Result<Response, Error> {
        let bearer = format!("Bearer {}", token.expose());
        let mut headers: Vec<(&str, &str)> = vec![
            ("Authorization", &bearer),
            ("Content-Type", "application/json"),
            ("Accept", "application/json, text/event-stream"),
        ];
        if let Some(server) = &self.server {
            headers.push(("MCP-Protocol-Version", &server.protocol_version));
        }
        if let Some(session) = &self.session {
            headers.push(("Mcp-Session-Id", session));
        }
        self.http.post(&self.url, &headers, body)
    }

    /// Send one JSON-RPC request and return its `result`. HTTP 401 refreshes the token once and
    /// sends the request again; a second 401 is an error.
    fn rpc(&mut self, method: &str, params: Value) -> Result<Value, Error> {
        self.next_id += 1;
        let id = self.next_id;
        let body =
            json!({ "jsonrpc": "2.0", "id": id, "method": method, "params": params }).to_string();
        let mut refreshed = false;
        loop {
            let token = self.auth.access_token()?;
            if !self.secrets.iter().any(|s| s == token.expose()) {
                self.secrets.push(token.expose().to_owned());
            }
            let response = self.post(&token, body.as_bytes())?;
            match response.status {
                401 if !refreshed => {
                    drop(response);
                    self.auth.refresh()?;
                    refreshed = true;
                }
                401 => {
                    return Err(Error::Unauthorized {
                        host: response.host,
                    })
                }
                404 if self.session.is_some() && method != "initialize" => {
                    return Err(Error::SessionExpired)
                }
                status if !(200..300).contains(&status) => {
                    let secrets: Vec<&str> = self.secrets.iter().map(String::as_str).collect();
                    return Err(http_error(response, &secrets));
                }
                _ => {
                    if method == "initialize" {
                        self.session = response.session_id.clone();
                    }
                    let secrets: Vec<&str> = self.secrets.iter().map(String::as_str).collect();
                    return read_reply(response, id, &secrets);
                }
            }
        }
    }
}

/// The `result` of the JSON-RPC response to request `id`, from an `application/json` or
/// `text/event-stream` reply.
fn read_reply(mut response: Response, id: i64, secrets: &[&str]) -> Result<Value, Error> {
    let host = response.host.clone();
    match response.content_type.as_str() {
        "application/json" => {
            let bytes = read_all(&host, &mut response.body)?;
            let value: Value = serde_json::from_slice(&bytes)
                .map_err(|_| Error::Protocol("the reply is not JSON".to_owned()))?;
            messages_outcome(&value, id, secrets).unwrap_or_else(|| {
                Err(Error::Protocol(
                    "the reply holds no response to the request".to_owned(),
                ))
            })
        }
        "text/event-stream" => read_event_stream(&host, response.body, id, secrets),
        other => Err(Error::Protocol(format!(
            "unexpected content type {:?}",
            clean(other, 40)
        ))),
    }
}

/// Read server-sent events until the response to request `id` arrives. The stream is dropped
/// right after, so a server that keeps it open does not hold the call.
fn read_event_stream<R: Read>(
    host: &str,
    body: R,
    id: i64,
    secrets: &[&str],
) -> Result<Value, Error> {
    let mut reader = BufReader::new(body);
    let mut data = String::new();
    let mut line = String::new();
    loop {
        line.clear();
        let got = reader
            .read_line(&mut line)
            .map_err(|e| read_error(host, &e))?;
        let text = line.trim_end_matches(['\r', '\n']);
        if text.is_empty() {
            if !data.is_empty() {
                let event = std::mem::take(&mut data);
                let value: Value = serde_json::from_str(&event)
                    .map_err(|_| Error::Protocol("a stream event is not JSON".to_owned()))?;
                if let Some(outcome) = messages_outcome(&value, id, secrets) {
                    return outcome;
                }
            }
            if got == 0 {
                return Err(Error::Protocol(
                    "the stream ended without a response to the request".to_owned(),
                ));
            }
        } else if let Some(field) = text.strip_prefix("data:") {
            if !data.is_empty() {
                data.push('\n');
            }
            data.push_str(field.strip_prefix(' ').unwrap_or(field));
        }
    }
}

/// The outcome carried by a JSON-RPC message or a batch of them; `None` when none of them is the
/// response to request `id` (a notification, a response to another request).
fn messages_outcome(value: &Value, id: i64, secrets: &[&str]) -> Option<Result<Value, Error>> {
    match value {
        Value::Array(items) => items.iter().find_map(|m| message_outcome(m, id, secrets)),
        other => message_outcome(other, id, secrets),
    }
}

fn message_outcome(message: &Value, id: i64, secrets: &[&str]) -> Option<Result<Value, Error>> {
    if let Some(method) = message.get("method").and_then(Value::as_str) {
        // a request or notification from the server
        return (method == "elicitation/create").then(|| {
            Err(Error::NeedsApproval(
                "the server sent an elicitation request".to_owned(),
            ))
        });
    }
    if message.get("id").and_then(Value::as_i64) != Some(id) {
        return None;
    }
    if let Some(error) = message.get("error") {
        return Some(Err(rpc_error(error, secrets)));
    }
    message.get("result").map(|result| Ok(result.clone()))
}

/// The error for a JSON-RPC error object. Google answers a call that needs an approval, from a
/// client that declared no elicitation capability, with code `-32021`
/// (`MissingRequiredClientCapability`); `-32042` is MCP's URL-elicitation-required error.
fn rpc_error(error: &Value, secrets: &[&str]) -> Error {
    let code = error.get("code").and_then(Value::as_i64).unwrap_or(0);
    let message = scrub(
        &clean(
            error
                .get("message")
                .and_then(Value::as_str)
                .unwrap_or_default(),
            300,
        ),
        secrets,
    );
    let wants_elicitation = error
        .pointer("/data/requiredCapabilities/elicitation")
        .is_some();
    if code == -32021 || code == -32042 || wants_elicitation {
        return Error::NeedsApproval(format!("JSON-RPC error {code}: {message}"));
    }
    Error::JsonRpc { code, message }
}

/// The first string under `"reason"` anywhere in `value`, looked for without recursion.
fn find_reason(value: &Value) -> Option<String> {
    let mut pending = vec![value];
    let mut visited = 0;
    while let Some(next) = pending.pop() {
        visited += 1;
        if visited > 200 {
            return None;
        }
        match next {
            Value::Object(map) => {
                if let Some(reason) = map.get("reason").and_then(Value::as_str) {
                    return Some(clean(reason, 64));
                }
                pending.extend(map.values());
            }
            Value::Array(items) => pending.extend(items),
            _ => {}
        }
    }
    None
}

/// The text of the first text block in a tool result's `content`.
fn content_text(result: &Value) -> Option<&str> {
    result
        .get("content")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .filter(|item| item.get("type").and_then(Value::as_str) == Some("text"))
        .find_map(|item| item.get("text").and_then(Value::as_str))
}

/// What a `tools/call` result produced, or the error it reports.
fn tool_output(result: &Value, secrets: &[&str]) -> Result<Value, Error> {
    if result.get("resultType").and_then(Value::as_str) == Some("input_required")
        || result.get("inputRequests").is_some()
    {
        return Err(Error::NeedsApproval(
            "the tool call is waiting for an approval (input_required)".to_owned(),
        ));
    }
    if result.get("isError").and_then(Value::as_bool) == Some(true) {
        let reason = result
            .pointer("/_meta/google.com~1error")
            .and_then(find_reason);
        return Err(Error::Tool {
            reason,
            message: scrub(
                &clean(content_text(result).unwrap_or_default(), 300),
                secrets,
            ),
        });
    }
    if let Some(structured) = result.get("structuredContent").filter(|v| v.is_object()) {
        return Ok(structured.clone());
    }
    match content_text(result) {
        Some(text) => match serde_json::from_str::<Value>(text) {
            Ok(value) if value.is_object() || value.is_array() => Ok(value),
            _ => Err(Error::Protocol(
                "the tool replied with text that is not a JSON object".to_owned(),
            )),
        },
        // Google: an empty object stands for "no matching items"
        None => Ok(json!({})),
    }
}

#[cfg(test)]
mod tests {
    use super::{
        allowed_tools, find_reason, is_allowed, message_outcome, read_event_stream, rpc_error,
        tool_output, READ_TOOLS, WRITE_TOOLS,
    };
    use crate::error::Error;
    use crate::scope::TokenKind;
    use serde_json::json;
    use std::io::Cursor;

    #[test]
    fn a_read_token_may_not_call_a_write_tool_and_a_write_token_only_its_own() {
        for tool in READ_TOOLS {
            assert!(is_allowed(TokenKind::Read, tool), "{tool}");
        }
        for tool in [
            "create_event",
            "update_event",
            "delete_event",
            "respond_to_event",
            "send_message",
            "trash_message",
            "label_message",
            "create_filter",
            "create_draft",
            "suggest_time",
            "create_task",
            "complete_task",
            "uncomplete_task",
            "update_task",
            "delete_task",
            "undelete_task",
            "",
        ] {
            assert!(!is_allowed(TokenKind::Read, tool), "{tool}");
        }
        assert_eq!(allowed_tools(TokenKind::Write), WRITE_TOOLS);
        assert!(!is_allowed(TokenKind::Write, "get_message"));
        assert!(!is_allowed(TokenKind::Write, "list_events"));
        assert!(!is_allowed(TokenKind::Write, "delete_event"));
        for tool in ["list_task_lists", "get_task"] {
            assert!(!is_allowed(TokenKind::Write, tool), "{tool}");
        }
    }

    #[test]
    fn task_deletes_and_edits_are_refused_for_both_tokens() {
        for tool in ["delete_task", "undelete_task", "update_task"] {
            assert!(!is_allowed(TokenKind::Read, tool), "{tool}");
            assert!(!is_allowed(TokenKind::Write, tool), "{tool}");
        }
        for tool in ["create_task", "complete_task", "uncomplete_task"] {
            assert!(is_allowed(TokenKind::Write, tool), "{tool}");
        }
    }

    #[test]
    fn a_stream_yields_the_response_and_skips_other_messages() {
        let stream = "event: message\r\ndata: {\"jsonrpc\":\"2.0\",\"method\":\"notifications/progress\"}\r\n\r\n\
                      : keep-alive\n\
                      data: {\"jsonrpc\":\"2.0\",\"id\":9,\"result\":{\"other\":1}}\n\n\
                      id: 3\ndata: {\"jsonrpc\":\"2.0\",\ndata: \"id\":7,\"result\":{\"ok\":true}}\n\n\
                      data: {\"jsonrpc\":\"2.0\",\"id\":7,\"result\":{\"late\":true}}\n\n";
        let value = read_event_stream("h", Cursor::new(stream), 7, &[]).unwrap();
        assert_eq!(value, json!({"ok": true}));
    }

    #[test]
    fn a_stream_without_the_response_is_an_error() {
        let stream = "data: {\"jsonrpc\":\"2.0\",\"id\":1,\"result\":{}}\n\n";
        match read_event_stream("h", Cursor::new(stream), 2, &[]).unwrap_err() {
            Error::Protocol(text) => assert!(text.contains("ended without"), "{text}"),
            other => panic!("{other}"),
        }
        let truncated = "data: {\"jsonrpc\":\"2.0\",\"id\":2,\"result\":{\"ok\":1}}";
        assert_eq!(
            read_event_stream("h", Cursor::new(truncated), 2, &[]).unwrap(),
            json!({"ok": 1})
        );
    }

    #[test]
    fn an_elicitation_request_on_the_stream_needs_approval() {
        let stream = "data: {\"jsonrpc\":\"2.0\",\"id\":5,\"method\":\"elicitation/create\",\"params\":{}}\n\n";
        match read_event_stream("h", Cursor::new(stream), 1, &[]).unwrap_err() {
            Error::NeedsApproval(_) => {}
            other => panic!("{other}"),
        }
    }

    #[test]
    fn json_rpc_errors_are_typed_and_missing_capability_needs_approval() {
        let missing = json!({"code": -32021, "message": "Action could not be completed.",
            "data": {"requiredCapabilities": {"elicitation": {"form": {}}}}});
        assert!(matches!(rpc_error(&missing, &[]), Error::NeedsApproval(_)));
        let url = json!({"code": -32042, "message": "x"});
        assert!(matches!(rpc_error(&url, &[]), Error::NeedsApproval(_)));
        let plain = json!({"code": -32602, "message": "bad token-123456 arg"});
        match rpc_error(&plain, &["token-123456"]) {
            Error::JsonRpc { code, message } => {
                assert_eq!(code, -32602);
                assert_eq!(message, "bad <redacted> arg");
            }
            other => panic!("{other}"),
        }
    }

    #[test]
    fn a_response_is_picked_out_by_its_id_and_a_batch_is_searched() {
        let batch = json!([
            {"jsonrpc": "2.0", "id": 1, "result": {"a": 1}},
            {"jsonrpc": "2.0", "id": 2, "result": {"b": 2}},
        ]);
        let found = super::messages_outcome(&batch, 2, &[]).unwrap().unwrap();
        assert_eq!(found, json!({"b": 2}));
        assert!(
            message_outcome(&json!({"jsonrpc": "2.0", "id": 3, "result": {}}), 2, &[]).is_none()
        );
    }

    #[test]
    fn a_tool_result_gives_structured_content_or_json_text() {
        let structured = json!({"structuredContent": {"labels": []}, "content": [{"type": "text", "text": "ignored"}]});
        assert_eq!(
            tool_output(&structured, &[]).unwrap(),
            json!({"labels": []})
        );
        let text = json!({"content": [{"type": "text", "text": "{\"threads\":[1]}"}]});
        assert_eq!(tool_output(&text, &[]).unwrap(), json!({"threads": [1]}));
        assert_eq!(
            tool_output(&json!({"content": []}), &[]).unwrap(),
            json!({})
        );
        assert!(matches!(
            tool_output(
                &json!({"content": [{"type": "text", "text": "no results"}]}),
                &[]
            ),
            Err(Error::Protocol(_))
        ));
    }

    #[test]
    fn a_tool_error_carries_googles_reason_when_there_is_one() {
        let denied = json!({
            "isError": true,
            "resultType": "complete",
            "content": [{"type": "text", "text": "Action canceled. The user declined the confirmation request."}],
            "_meta": {"google.com/error": {"code": 400, "status": "FAILED_PRECONDITION",
                "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "UserDeniedAction"}]}}
        });
        match tool_output(&denied, &[]).unwrap_err() {
            Error::Tool { reason, message } => {
                assert_eq!(reason.as_deref(), Some("UserDeniedAction"));
                assert!(message.contains("declined"));
            }
            other => panic!("{other}"),
        }
        let plain =
            json!({"isError": true, "content": [{"type": "text", "text": "label not found"}]});
        match tool_output(&plain, &[]).unwrap_err() {
            Error::Tool {
                reason: None,
                message,
            } => assert_eq!(message, "label not found"),
            other => panic!("{other}"),
        }
    }

    #[test]
    fn an_input_required_result_needs_approval() {
        let pending = json!({"resultType": "input_required", "inputRequests": {"approval_choice": {"method": "elicitation/create"}}, "requestState": "opaque"});
        assert!(matches!(
            tool_output(&pending, &[]),
            Err(Error::NeedsApproval(_))
        ));
    }

    #[test]
    fn the_reason_search_is_bounded_and_finds_nested_values() {
        assert_eq!(
            find_reason(&json!({"a": [{"b": {"reason": "X"}}]})).as_deref(),
            Some("X")
        );
        assert_eq!(find_reason(&json!({"a": 1})), None);
        let mut deep = json!({"reason": "deep"});
        for _ in 0..500 {
            deep = json!([deep.clone(), 1, 2, 3, 4, 5, 6, 7, 8, 9, 10]);
            if deep.to_string().len() > 100_000 {
                break;
            }
        }
        let _ = find_reason(&deep);
    }
}
