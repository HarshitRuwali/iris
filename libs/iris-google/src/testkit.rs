//! Fake servers for the tests of this crate and of the `iris-google` command: a local HTTP server
//! built on `std::net::TcpListener` (port 0, `127.0.0.1` only), an MCP server on top of it that
//! checks every `tools/call` against the recorded schemas, and a static [`Auth`].
//!
//! Nothing here touches the network, the real home directory or a real token.
//!
//! - [`Server`] answers each request with what its handler returns ([`Reply`]): JSON, an event
//!   stream (optionally held open), raw bytes, or silence. It records every request, so a test
//!   can assert what reached the socket, or that nothing did.
//! - [`McpFake`] speaks enough MCP for the client: `initialize`, `notifications/initialized`,
//!   `tools/list` (the recorded answer of the real server), and `tools/call`, whose arguments it
//!   validates against the recorded input schema of that tool. A call that names an unknown
//!   tool, omits a required argument, sends an argument the schema does not have or one of the
//!   wrong type or outside an enum is recorded in [`McpFake::violations`].

use crate::error::{Error, FileProblem};
use crate::mcp::Auth;
use crate::scope::TokenKind;
use crate::secret::Secret;
use crate::store::{Account, Token};
use serde_json::{json, Map, Value};
use std::io::{self, Read, Write};
use std::net::{Ipv4Addr, Shutdown, SocketAddrV4, TcpListener, TcpStream};
use std::os::unix::fs::PermissionsExt;
use std::path::Path;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};
use std::thread::JoinHandle;
use std::time::Duration;

/// The recorded `tools/list` answer of the Gmail server (`/mcp/v1self`).
pub const GMAIL_TOOLS: &str = include_str!("../tests/fixtures/gmail-self-tools.json");
/// The recorded `tools/list` answer of the Calendar server (`/mcp/v1`).
pub const CALENDAR_TOOLS: &str = include_str!("../tests/fixtures/calendar-tools.json");
/// The recorded `tools/list` answer of the Tasks server (`/mcp/v1self`).
pub const TASKS_TOOLS: &str = include_str!("../tests/fixtures/tasks-self-tools.json");

fn locked<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

/// One request a fake server received.
#[derive(Debug, Clone)]
pub struct Request {
    /// `GET`, `POST`, ...
    pub method: String,
    /// The request target (`/token`, `/mcp/v1`).
    pub target: String,
    /// The headers, names lower-cased.
    pub headers: Vec<(String, String)>,
    /// The body.
    pub body: Vec<u8>,
}

impl Request {
    /// The value of a header.
    pub fn header(&self, name: &str) -> Option<&str> {
        let name = name.to_ascii_lowercase();
        self.headers
            .iter()
            .find(|(key, _)| *key == name)
            .map(|(_, value)| value.as_str())
    }

    /// The body as JSON.
    pub fn json(&self) -> Option<Value> {
        serde_json::from_slice(&self.body).ok()
    }

    /// The body as a form (`a=b&c=d`), decoded.
    pub fn form(&self) -> Vec<(String, String)> {
        crate::encode::parse_query(&String::from_utf8_lossy(&self.body))
    }
}

/// What a fake server answers.
#[derive(Debug, Clone)]
pub enum Reply {
    /// A JSON (or any text) body with a status and extra headers.
    Json {
        /// The status.
        status: u16,
        /// The body.
        body: String,
        /// Extra headers.
        headers: Vec<(String, String)>,
    },
    /// An event stream with these `data:` events; the connection stays open for `hold`
    /// afterwards, as a server that does not close the stream would.
    Sse {
        /// One JSON text per event.
        events: Vec<String>,
        /// How long to keep the connection open after the last event.
        hold: Duration,
        /// Extra headers.
        headers: Vec<(String, String)>,
    },
    /// Wait this long, then close the connection without a reply.
    Stall(Duration),
}

impl Reply {
    /// A 200 JSON reply.
    pub fn json(body: &Value) -> Reply {
        Reply::status_json(200, body)
    }

    /// A JSON reply with a status.
    pub fn status_json(status: u16, body: &Value) -> Reply {
        Reply::Json {
            status,
            body: body.to_string(),
            headers: Vec::new(),
        }
    }

    /// A reply with a status and no body.
    pub fn empty(status: u16) -> Reply {
        Reply::Json {
            status,
            body: String::new(),
            headers: Vec::new(),
        }
    }
}

type Handler = Box<dyn FnMut(&Request) -> Reply + Send>;

/// A local HTTP server. It stops when dropped.
pub struct Server {
    port: u16,
    requests: Arc<Mutex<Vec<Request>>>,
    stop: Arc<AtomicBool>,
    thread: Option<JoinHandle<()>>,
}

fn find(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack.windows(needle.len()).position(|w| w == needle)
}

fn read_request(stream: &mut TcpStream) -> io::Result<Request> {
    stream.set_read_timeout(Some(Duration::from_secs(5)))?;
    let mut buffer = Vec::new();
    let mut chunk = [0u8; 4096];
    let head_end = loop {
        if let Some(at) = find(&buffer, b"\r\n\r\n") {
            break at;
        }
        let got = stream.read(&mut chunk)?;
        if got == 0 {
            return Err(io::ErrorKind::UnexpectedEof.into());
        }
        buffer.extend_from_slice(&chunk[..got]);
    };
    let head = String::from_utf8_lossy(&buffer[..head_end]).into_owned();
    let mut lines = head.split("\r\n");
    let mut first = lines.next().unwrap_or_default().split(' ');
    let method = first.next().unwrap_or_default().to_owned();
    let target = first.next().unwrap_or_default().to_owned();
    let headers: Vec<(String, String)> = lines
        .filter_map(|line| line.split_once(':'))
        .map(|(k, v)| (k.trim().to_ascii_lowercase(), v.trim().to_owned()))
        .collect();
    let length = headers
        .iter()
        .find(|(k, _)| k == "content-length")
        .and_then(|(_, v)| v.parse::<usize>().ok())
        .unwrap_or(0);
    let mut body = buffer[head_end + 4..].to_vec();
    while body.len() < length {
        let got = stream.read(&mut chunk)?;
        if got == 0 {
            return Err(io::ErrorKind::UnexpectedEof.into());
        }
        body.extend_from_slice(&chunk[..got]);
    }
    body.truncate(length);
    Ok(Request {
        method,
        target,
        headers,
        body,
    })
}

fn reason(status: u16) -> &'static str {
    match status {
        200 => "OK",
        202 => "Accepted",
        400 => "Bad Request",
        401 => "Unauthorized",
        403 => "Forbidden",
        404 => "Not Found",
        500 => "Internal Server Error",
        _ => "Status",
    }
}

/// A response head: the status line and fixed headers in `first`, then `headers`, then the
/// blank line.
fn head(first: &str, headers: &[(String, String)]) -> String {
    let extra: String = headers
        .iter()
        .map(|(name, value)| format!("{name}: {value}\r\n"))
        .collect();
    format!("{first}{extra}\r\n")
}

fn write_reply(stream: &mut TcpStream, reply: &Reply) -> io::Result<()> {
    match reply {
        Reply::Json {
            status,
            body,
            headers,
        } => {
            let first = format!(
                "HTTP/1.1 {status} {}\r\nContent-Type: application/json; charset=UTF-8\r\n\
                 Content-Length: {}\r\nConnection: close\r\n",
                reason(*status),
                body.len()
            );
            stream.write_all(head(&first, headers).as_bytes())?;
            stream.write_all(body.as_bytes())?;
        }
        Reply::Sse {
            events,
            hold,
            headers,
        } => {
            let first = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\
                         Cache-Control: no-cache\r\nConnection: close\r\n";
            stream.write_all(head(first, headers).as_bytes())?;
            for event in events {
                stream.write_all(format!("event: message\r\ndata: {event}\r\n\r\n").as_bytes())?;
            }
            stream.flush()?;
            std::thread::sleep(*hold);
        }
        Reply::Stall(wait) => std::thread::sleep(*wait),
    }
    stream.flush()
}

fn serve(mut stream: TcpStream, requests: &Mutex<Vec<Request>>, handler: &Mutex<Handler>) {
    let _ = stream.set_nonblocking(false);
    let Ok(request) = read_request(&mut stream) else {
        return;
    };
    locked(requests).push(request.clone());
    let reply = (locked(handler))(&request);
    let _ = write_reply(&mut stream, &reply);
    let _ = stream.shutdown(Shutdown::Both);
}

impl Server {
    /// Start a server on a free port of `127.0.0.1` that answers each request with `handler`.
    pub fn start(handler: impl FnMut(&Request) -> Reply + Send + 'static) -> io::Result<Server> {
        let listener = TcpListener::bind(SocketAddrV4::new(Ipv4Addr::LOCALHOST, 0))?;
        listener.set_nonblocking(true)?;
        let port = listener.local_addr()?.port();
        let requests = Arc::new(Mutex::new(Vec::new()));
        let stop = Arc::new(AtomicBool::new(false));
        let handler: Arc<Mutex<Handler>> = Arc::new(Mutex::new(Box::new(handler)));
        let thread = {
            let (requests, stop) = (Arc::clone(&requests), Arc::clone(&stop));
            std::thread::spawn(move || {
                while !stop.load(Ordering::Relaxed) {
                    match listener.accept() {
                        Ok((stream, _)) => {
                            let (requests, handler) = (Arc::clone(&requests), Arc::clone(&handler));
                            std::thread::spawn(move || serve(stream, &requests, &handler));
                        }
                        Err(_) => std::thread::sleep(Duration::from_millis(5)),
                    }
                }
            })
        };
        Ok(Server {
            port,
            requests,
            stop,
            thread: Some(thread),
        })
    }

    /// `http://127.0.0.1:PORT`.
    pub fn url(&self) -> String {
        format!("http://127.0.0.1:{}", self.port)
    }

    /// A URL on this server.
    pub fn url_for(&self, path: &str) -> String {
        format!("{}{path}", self.url())
    }

    /// Every request received so far, oldest first.
    pub fn requests(&self) -> Vec<Request> {
        locked(&self.requests).clone()
    }

    /// How many requests have been received.
    pub fn count(&self) -> usize {
        locked(&self.requests).len()
    }
}

impl Drop for Server {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::SeqCst);
        let _ = self.thread.take().map(JoinHandle::join);
    }
}

// ---- schema checks ------------------------------------------------------------------------

fn type_matches(kind: &str, value: &Value) -> bool {
    match kind {
        "string" => value.is_string(),
        "integer" => value.is_i64() || value.is_u64(),
        "number" => value.is_number(),
        "boolean" => value.is_boolean(),
        "array" => value.is_array(),
        "object" => value.is_object(),
        _ => true,
    }
}

/// The schema that `schema` points at with `$ref` (into `root`'s `$defs`), or `schema` itself.
fn resolve<'s>(root: &'s Value, schema: &'s Value) -> &'s Value {
    schema
        .get("$ref")
        .and_then(Value::as_str)
        .and_then(|reference| reference.strip_prefix("#/$defs/"))
        .and_then(|name| root.pointer(&format!("/$defs/{name}")))
        .unwrap_or(schema)
}

/// Check the type and the enum of `value`. `false` when its type is wrong, so its members are
/// not looked at.
fn check_value(schema: &Value, value: &Value, path: &str, problems: &mut Vec<String>) -> bool {
    if let Some(kind) = schema.get("type").and_then(Value::as_str) {
        if !type_matches(kind, value) {
            problems.push(format!("{path}: expected {kind}"));
            return false;
        }
    }
    let options = schema.get("enum").and_then(Value::as_array);
    if options.is_some_and(|options| !options.contains(value)) {
        problems.push(format!("{path}: {value} is not one of the allowed values"));
    }
    true
}

/// The members still to be checked: a schema, the value it applies to, and where it is.
type Pending<'s, 'v> = Vec<(&'s Value, &'v Value, String)>;

/// Queue the members of `value` for checking, and record the required properties it lacks and the
/// properties `schema` does not have.
fn expand<'s, 'v>(
    schema: &'s Value,
    value: &'v Value,
    path: &str,
    pending: &mut Pending<'s, 'v>,
    problems: &mut Vec<String>,
) {
    match value {
        Value::Object(map) => {
            let required = schema.get("required").and_then(Value::as_array);
            for name in required.into_iter().flatten().filter_map(Value::as_str) {
                if !map.contains_key(name) {
                    problems.push(format!("{path}: missing required {name}"));
                }
            }
            let properties = schema.get("properties").and_then(Value::as_object);
            for (key, member) in map {
                match properties.and_then(|p| p.get(key)) {
                    Some(member_schema) => {
                        pending.push((member_schema, member, format!("{path}.{key}")));
                    }
                    None => problems.push(format!("{path}.{key}: not an argument of the tool")),
                }
            }
        }
        Value::Array(list) => {
            if let Some(items) = schema.get("items") {
                for (at, member) in list.iter().enumerate() {
                    pending.push((items, member, format!("{path}[{at}]")));
                }
            }
        }
        _ => {}
    }
}

/// What is wrong with `value` as an instance of `schema` (a JSON schema with `$defs` at its
/// root, as the tools' input schemas are): a wrong type, a value outside an enum, a missing
/// required property, a property the schema does not have. Empty when it conforms.
pub fn schema_violations(root: &Value, value: &Value) -> Vec<String> {
    let mut problems = Vec::new();
    let mut pending = vec![(root, value, "$".to_owned())];
    while let Some((schema, value, path)) = pending.pop() {
        let schema = resolve(root, schema);
        if check_value(schema, value, &path, &mut problems) {
            expand(schema, value, &path, &mut pending, &mut problems);
        }
    }
    problems
}

// ---- the MCP fake -------------------------------------------------------------------------

/// What a fake tool returns.
#[derive(Debug, Clone)]
pub enum ToolReply {
    /// A result with `structuredContent` (and the same JSON as text, as Google sends it).
    Structured(Value),
    /// A result with the JSON only as text content.
    TextOnly(Value),
    /// A result with `isError: true` and this text.
    Error(String),
    /// A result with `isError: true` and Google's `ErrorInfo` reason in `_meta`
    /// (`UserDeniedAction`, `AdminPolicyBlock`).
    Blocked {
        /// The tool's text.
        message: String,
        /// The `reason` of the `ErrorInfo`.
        reason: String,
    },
    /// A JSON-RPC error object.
    RpcError(Value),
    /// A result of type `input_required` (the server asks for an approval).
    InputRequired,
    /// Anything else, sent as is.
    Raw(Reply),
}

/// Which recorded server a fake imitates.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Fixture {
    /// The Gmail server.
    Gmail,
    /// The Calendar server.
    Calendar,
    /// The Tasks server.
    Tasks,
}

/// How an [`McpFake`] behaves.
#[derive(Debug, Clone)]
pub struct McpOptions {
    /// The recorded schemas it serves and checks against.
    pub fixture: Fixture,
    /// Answer with an event stream instead of plain JSON.
    pub sse: bool,
    /// Hand out this `Mcp-Session-Id` in `initialize` and require it afterwards.
    pub session_id: Option<String>,
}

impl McpOptions {
    /// JSON replies, no session.
    pub fn new(fixture: Fixture) -> McpOptions {
        McpOptions {
            fixture,
            sse: false,
            session_id: None,
        }
    }
}

struct McpShared {
    tools: Value,
    expected_token: Mutex<Option<String>>,
    violations: Mutex<Vec<String>>,
    calls: Mutex<Vec<(String, Value)>>,
}

/// A fake MCP server for one of the recorded servers.
pub struct McpFake {
    /// The HTTP server underneath, for its URL and request log.
    pub server: Server,
    shared: Arc<McpShared>,
}

fn rpc_message(id: &Value, outcome: Result<Value, Value>) -> Value {
    match outcome {
        Ok(result) => json!({"jsonrpc": "2.0", "id": id, "result": result}),
        Err(error) => json!({"jsonrpc": "2.0", "id": id, "error": error}),
    }
}

fn wrap(message: &Value, options: &McpOptions, mut headers: Vec<(String, String)>) -> Reply {
    if options.sse {
        return Reply::Sse {
            events: vec![message.to_string()],
            hold: Duration::ZERO,
            headers,
        };
    }
    headers.push(("X-Fake".to_owned(), "mcp".to_owned()));
    Reply::Json {
        status: 200,
        body: message.to_string(),
        headers,
    }
}

fn tool_result(reply: ToolReply) -> Result<Value, Value> {
    let text = |v: &Value| json!([{"type": "text", "text": v.to_string()}]);
    match reply {
        ToolReply::Structured(v) => Ok(json!({"content": text(&v), "structuredContent": v})),
        ToolReply::TextOnly(v) => Ok(json!({"content": text(&v)})),
        ToolReply::Error(message) => Ok(json!({
            "isError": true,
            "content": [{"type": "text", "text": message}],
        })),
        ToolReply::Blocked { message, reason } => Ok(json!({
            "isError": true,
            "resultType": "complete",
            "content": [{"type": "text", "text": message}],
            "_meta": {"google.com/error": {
                "code": 400,
                "status": "FAILED_PRECONDITION",
                "details": [{
                    "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                    "reason": reason,
                    "domain": "mcp.googleapis.com",
                }],
            }},
        })),
        ToolReply::RpcError(error) => Err(error),
        ToolReply::InputRequired => Ok(json!({
            "resultType": "input_required",
            "inputRequests": {"approval_choice": {"method": "elicitation/create", "params": {"mode": "form"}}},
            "requestState": "opaque",
        })),
        ToolReply::Raw(_) => Ok(Value::Null),
    }
}

/// How a fake MCP server answers one request.
struct McpHandler<F> {
    options: McpOptions,
    shared: Arc<McpShared>,
    tools: F,
}

impl<F: FnMut(&str, &Value) -> ToolReply> McpHandler<F> {
    fn handle(&mut self, request: &Request) -> Reply {
        if let Some(refusal) = self.refuse_token(request) {
            return refusal;
        }
        let Some(message) = request.json() else {
            return Reply::empty(400);
        };
        let id = message.get("id").cloned().unwrap_or(Value::Null);
        let method = message
            .get("method")
            .and_then(Value::as_str)
            .unwrap_or_default();
        if let Some(refusal) = self.refuse_session(request, method) {
            return refusal;
        }
        let mut headers = Vec::new();
        let outcome = match method {
            "initialize" => self.initialize(&message, &mut headers),
            "notifications/initialized" => return Reply::empty(202),
            "tools/list" => Ok(self.shared.tools.clone()),
            "tools/call" => match self.call(&message) {
                Ok(outcome) => outcome,
                Err(reply) => return reply,
            },
            other => Err(json!({"code": -32601, "message": format!("no method {other}")})),
        };
        wrap(&rpc_message(&id, outcome), &self.options, headers)
    }

    /// A 401 when a token is expected and the request does not carry it.
    fn refuse_token(&self, request: &Request) -> Option<Reply> {
        let token = locked(&self.shared.expected_token).clone()?;
        if request.header("authorization") == Some(&format!("Bearer {token}")) {
            return None;
        }
        let error =
            json!({"code": 401, "message": "invalid credentials", "status": "UNAUTHENTICATED"});
        Some(Reply::status_json(401, &json!({ "error": error })))
    }

    /// A 404 when a session was handed out and the request does not carry it.
    fn refuse_session(&self, request: &Request, method: &str) -> Option<Reply> {
        let session = self.options.session_id.as_ref()?;
        if method == "initialize" || request.header("mcp-session-id") == Some(session) {
            return None;
        }
        Some(Reply::status_json(
            404,
            &json!({"error": {"code": 404, "message": "no such session"}}),
        ))
    }

    fn initialize(
        &self,
        message: &Value,
        headers: &mut Vec<(String, String)>,
    ) -> Result<Value, Value> {
        if let Some(session) = &self.options.session_id {
            headers.push(("Mcp-Session-Id".to_owned(), session.clone()));
        }
        let version = message
            .pointer("/params/protocolVersion")
            .cloned()
            .unwrap_or(Value::Null);
        Ok(json!({
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": false}},
            "serverInfo": {"name": "StatelessServer", "version": "ESF"},
        }))
    }

    /// Run a `tools/call`: log it, check its arguments against the recorded schema, and answer
    /// with what the test's tool function returns. `Err` carries a reply to send as it is.
    fn call(&mut self, message: &Value) -> Result<Result<Value, Value>, Reply> {
        let name = message
            .pointer("/params/name")
            .and_then(Value::as_str)
            .unwrap_or_default();
        let args = message
            .pointer("/params/arguments")
            .cloned()
            .unwrap_or(Value::Null);
        locked(&self.shared.calls).push((name.to_owned(), args.clone()));
        self.record_violations(name, &args);
        match (self.tools)(name, &args) {
            ToolReply::Raw(reply) => Err(reply),
            other => Ok(tool_result(other)),
        }
    }

    /// Note every way `args` does not fit the recorded input schema of the tool `name`.
    fn record_violations(&self, name: &str, args: &Value) {
        let schema = self
            .shared
            .tools
            .get("tools")
            .and_then(Value::as_array)
            .into_iter()
            .flatten()
            .find(|t| t.get("name").and_then(Value::as_str) == Some(name))
            .and_then(|t| t.get("inputSchema"));
        let found: Vec<String> = match schema {
            None => vec![format!("{name}: not a tool of this server")],
            Some(schema) => schema_violations(schema, args)
                .into_iter()
                .map(|problem| format!("{name}: {problem}"))
                .collect(),
        };
        locked(&self.shared.violations).extend(found);
    }
}

impl McpFake {
    /// Start a fake. `tools` answers each `tools/call` with the tool name and arguments.
    pub fn start(
        options: McpOptions,
        tools: impl FnMut(&str, &Value) -> ToolReply + Send + 'static,
    ) -> io::Result<McpFake> {
        let source = match options.fixture {
            Fixture::Gmail => GMAIL_TOOLS,
            Fixture::Calendar => CALENDAR_TOOLS,
            Fixture::Tasks => TASKS_TOOLS,
        };
        let recorded: Value = serde_json::from_str(source).map_err(io::Error::other)?;
        let shared = Arc::new(McpShared {
            tools: recorded["result"].clone(),
            expected_token: Mutex::new(None),
            violations: Mutex::new(Vec::new()),
            calls: Mutex::new(Vec::new()),
        });
        let mut handler = McpHandler {
            options,
            shared: Arc::clone(&shared),
            tools,
        };
        let server = Server::start(move |request| handler.handle(request))?;
        Ok(McpFake { server, shared })
    }

    /// The URL to give the client.
    pub fn url(&self) -> String {
        self.server.url_for("/mcp")
    }

    /// From now on answer 401 to any request whose bearer token is not `token`.
    pub fn expect_token(&self, token: &str) {
        *locked(&self.shared.expected_token) = Some(token.to_owned());
    }

    /// The `tools/call` requests that did not conform to the recorded schema.
    pub fn violations(&self) -> Vec<String> {
        locked(&self.shared.violations).clone()
    }

    /// The `(tool, arguments)` of every `tools/call` received.
    pub fn calls(&self) -> Vec<(String, Value)> {
        locked(&self.shared.calls).clone()
    }
}

// ---- credentials --------------------------------------------------------------------------

/// A fixed token for tests of the MCP client. `refresh` swaps in `after_refresh`, and counts.
#[derive(Debug)]
pub struct StaticAuth {
    kind: TokenKind,
    scope: String,
    token: Secret,
    after_refresh: Option<Secret>,
    refreshes: Arc<AtomicUsize>,
}

impl StaticAuth {
    /// A token of `kind` holding `scope`.
    pub fn new(kind: TokenKind, scope: &str, token: &str) -> StaticAuth {
        StaticAuth {
            kind,
            scope: scope.to_owned(),
            token: Secret::new(token),
            after_refresh: None,
            refreshes: Arc::new(AtomicUsize::new(0)),
        }
    }

    /// A read token with all the read scopes.
    pub fn read(token: &str) -> StaticAuth {
        StaticAuth::new(TokenKind::Read, &crate::scope::READ_SCOPES.join(" "), token)
    }

    /// A write token with both write scopes.
    pub fn write(token: &str) -> StaticAuth {
        StaticAuth::new(
            TokenKind::Write,
            &crate::scope::WRITE_SCOPES.join(" "),
            token,
        )
    }

    /// The token a refresh will switch to.
    pub fn refreshing_to(mut self, token: &str) -> StaticAuth {
        self.after_refresh = Some(Secret::new(token));
        self
    }

    /// How many refreshes have happened (shared, so it can be read after the auth is moved).
    pub fn refresh_counter(&self) -> Arc<AtomicUsize> {
        Arc::clone(&self.refreshes)
    }
}

impl Auth for StaticAuth {
    fn kind(&self) -> TokenKind {
        self.kind
    }

    fn scope(&self) -> &str {
        &self.scope
    }

    fn access_token(&mut self) -> Result<Secret, Error> {
        Ok(self.token.clone())
    }

    fn refresh(&mut self) -> Result<(), Error> {
        self.refreshes.fetch_add(1, Ordering::Relaxed);
        match &self.after_refresh {
            Some(next) => {
                self.token = next.clone();
                Ok(())
            }
            None => Err(Error::Protocol("no refresh token in this test".to_owned())),
        }
    }
}

/// Make `root/<name>` hold the files of a signed-in account: the OAuth client (mode 0600) and,
/// for each of `kinds`, a token with the scopes of that kind that expires in an hour.
pub fn seed_account(root: &Path, name: &str, kinds: &[TokenKind]) -> Result<Account, Error> {
    let account = Account::open(root, name)?;
    account.ensure_dir()?;
    let client = json!({"installed": {
        "client_id": "fake-client.apps.googleusercontent.com",
        "client_secret": "fake-client-secret-value",
    }});
    let path = account.client_secret_path();
    iris_core::atomic::write_private(&path, client.to_string().as_bytes()).map_err(|e| {
        Error::File {
            path: path.clone(),
            problem: FileProblem::Io(e.kind()),
        }
    })?;
    for kind in kinds {
        Token {
            access_token: Secret::new(format!("fake-{}-access", kind.label())),
            refresh_token: Secret::new(format!("fake-{}-refresh", kind.label())),
            expires_at: crate::time::now_unix() + 3600,
            scope: kind.requested_scopes().join(" "),
            client_id: "fake-client.apps.googleusercontent.com".to_owned(),
        }
        .save(&account, *kind)?;
    }
    Ok(account)
}

/// The permission bits of the file at `path`; 0 when it cannot be read.
pub fn mode_of(path: &Path) -> u32 {
    std::fs::metadata(path).map_or(0, |meta| meta.permissions().mode() & 0o777)
}

/// Names of the keys of a JSON object, sorted (for assertions on request bodies).
pub fn keys(value: &Value) -> Vec<String> {
    let mut names: Vec<String> = value
        .as_object()
        .map(Map::keys)
        .into_iter()
        .flatten()
        .cloned()
        .collect();
    names.sort();
    names
}

/// A TZif v2 file: `transitions` as (unix time, type index), `types` as offsets in seconds,
/// and `footer`.
pub fn tzif(transitions: &[(i64, u8)], types: &[i32], footer: &str) -> Vec<u8> {
    let mut out = Vec::new();
    let header = |out: &mut Vec<u8>, time: usize| {
        out.extend_from_slice(b"TZif2");
        out.extend_from_slice(&[0; 15]);
        for count in [0, 0, 0, time, types.len(), 4] {
            out.extend_from_slice(&u32::try_from(count).unwrap().to_be_bytes());
        }
    };
    // a version 1 block with no transitions
    header(&mut out, 0);
    for offset in types {
        out.extend_from_slice(&offset.to_be_bytes());
        out.extend_from_slice(&[0, 0]);
    }
    out.extend_from_slice(b"LMT\0");
    header(&mut out, transitions.len());
    for (at, _) in transitions {
        out.extend_from_slice(&at.to_be_bytes());
    }
    for (_, index) in transitions {
        out.push(*index);
    }
    for offset in types {
        out.extend_from_slice(&offset.to_be_bytes());
        out.extend_from_slice(&[0, 0]);
    }
    out.extend_from_slice(b"LMT\0");
    out.extend_from_slice(format!("\n{footer}\n").as_bytes());
    out
}

#[cfg(test)]
mod tests {
    use super::{schema_violations, Fixture, McpFake, McpOptions, Reply, Server, ToolReply};
    use serde_json::{json, Value};

    fn gmail_schema(tool: &str) -> Value {
        let recorded: Value = serde_json::from_str(super::GMAIL_TOOLS).unwrap();
        recorded["result"]["tools"]
            .as_array()
            .unwrap()
            .iter()
            .find(|t| t["name"] == tool)
            .unwrap()["inputSchema"]
            .clone()
    }

    #[test]
    fn the_schema_check_accepts_good_arguments_and_names_each_fault() {
        let schema = gmail_schema("get_message");
        assert!(
            schema_violations(&schema, &json!({"messageId": "a1", "messageFormat": "RAW"}))
                .is_empty()
        );
        let faults = schema_violations(&schema, &json!({"messageFormat": "BOGUS", "extra": 1}));
        let text = faults.join("|");
        assert!(text.contains("missing required messageId"), "{text}");
        assert!(
            text.contains("messageFormat") && text.contains("allowed"),
            "{text}"
        );
        assert!(text.contains("extra: not an argument"), "{text}");
        let typed = schema_violations(&schema, &json!({"messageId": 7}));
        assert!(typed.join("|").contains("expected string"));
        assert!(!schema_violations(&schema, &json!([])).is_empty());
    }

    #[test]
    fn the_check_follows_refs_into_nested_objects() {
        let recorded: Value = serde_json::from_str(super::CALENDAR_TOOLS).unwrap();
        let create = recorded["result"]["tools"]
            .as_array()
            .unwrap()
            .iter()
            .find(|t| t["name"] == "create_event")
            .unwrap()["inputSchema"]
            .clone();
        let good = json!({"summary": "s", "startTime": "a", "endTime": "b", "notificationLevel": "NONE",
            "attendees": [{"email": "a@example.com"}]});
        assert!(schema_violations(&create, &good).is_empty());
        let bad =
            json!({"summary": "s", "startTime": "a", "endTime": "b", "attendees": [{"name": "x"}]});
        let text = schema_violations(&create, &bad).join("|");
        assert!(
            text.contains("missing required email") && text.contains("attendees[0].name"),
            "{text}"
        );
    }

    fn post(url: &str, body: &str) -> (u16, String) {
        let agent: ureq::Agent = ureq::Agent::config_builder()
            .http_status_as_error(false)
            .build()
            .into();
        let mut reply = agent.post(url).send(body.as_bytes()).unwrap();
        let status = reply.status().as_u16();
        (status, reply.body_mut().read_to_string().unwrap())
    }

    #[test]
    fn the_server_records_requests_and_answers_with_the_handler() {
        let server = Server::start(|request| {
            Reply::json(&json!({"saw": String::from_utf8_lossy(&request.body)}))
        })
        .unwrap();
        let (status, body) = post(&server.url_for("/x"), "hello");
        assert_eq!((status, body.as_str()), (200, "{\"saw\":\"hello\"}"));
        let seen = server.requests();
        assert_eq!(server.count(), 1);
        assert_eq!(
            (seen[0].method.as_str(), seen[0].target.as_str()),
            ("POST", "/x")
        );
    }

    #[test]
    fn the_mcp_fake_serves_the_recorded_list_and_flags_a_bad_call() {
        let fake = McpFake::start(McpOptions::new(Fixture::Gmail), |_, _| {
            ToolReply::Structured(json!({}))
        })
        .unwrap();
        let (status, body) = post(
            &fake.url(),
            &json!({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).to_string(),
        );
        assert_eq!(status, 200);
        let list: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(list["result"]["tools"].as_array().unwrap().len(), 25);
        let call = |name: &str, args: Value| {
            post(
                &fake.url(),
                &json!({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": name, "arguments": args}})
                    .to_string(),
            )
        };
        call("list_labels", json!({}));
        assert!(fake.violations().is_empty());
        call("list_labels", json!({"bogus": 1}));
        call("no_such_tool", json!({}));
        assert_eq!(fake.violations().len(), 2, "{:?}", fake.violations());
        assert_eq!(fake.calls().len(), 3);
    }
}
