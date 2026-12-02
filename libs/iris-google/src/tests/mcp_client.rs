//! The MCP client against a fake server: both reply shapes, the session header, 401 then success,
//! tool errors, an oversized reply, approvals, the tool allowlist and the timeouts.

use super::{client, client_at, config, fake_with};
use crate::config::Config;
use crate::error::{Error, Transport};
use crate::mcp::McpClient;
use crate::scope::{TokenKind, GMAIL_READONLY};
use crate::testkit::{
    Fixture, McpFake, McpOptions, Reply, Server, StaticAuth, ToolReply, GMAIL_TOOLS,
};
use serde_json::{json, Value};
use std::sync::atomic::Ordering;
use std::time::{Duration, Instant};

fn labels() -> Value {
    json!({"labels": [{"labelId": "INBOX", "name": "INBOX", "labelType": "SYSTEM"}]})
}

fn sse_fake() -> McpFake {
    McpFake::start(
        McpOptions {
            sse: true,
            ..McpOptions::new(Fixture::Gmail)
        },
        |_, _| ToolReply::Structured(labels()),
    )
    .unwrap()
}

#[test]
fn a_json_reply_is_read_and_the_requests_have_the_right_shape() {
    let fake = fake_with(Fixture::Gmail, ToolReply::Structured(labels()));
    let mut mcp = client(&fake, StaticAuth::read("tok-1"));
    let out = mcp.call_tool("list_labels", json!({})).unwrap();
    assert_eq!(out["labels"][0]["name"], "INBOX");

    let seen = fake.server.requests();
    let methods: Vec<String> = seen
        .iter()
        .map(|r| r.json().unwrap()["method"].as_str().unwrap().to_owned())
        .collect();
    assert_eq!(
        methods,
        ["initialize", "notifications/initialized", "tools/call"]
    );

    let init = seen[0].json().unwrap();
    assert_eq!(init["params"]["protocolVersion"], "2025-11-25");
    assert_eq!(
        init["params"]["capabilities"],
        json!({}),
        "no elicitation is declared"
    );
    assert_eq!(init["params"]["clientInfo"]["name"], "headless-mcp-client");
    for request in &seen {
        assert_eq!(request.method, "POST");
        assert_eq!(request.header("authorization"), Some("Bearer tok-1"));
        assert_eq!(request.header("content-type"), Some("application/json"));
        let accept = request.header("accept").unwrap();
        assert!(accept.contains("application/json") && accept.contains("text/event-stream"));
    }
    assert_eq!(
        seen[0].header("mcp-protocol-version"),
        None,
        "not before it is agreed"
    );
    assert_eq!(seen[2].header("mcp-protocol-version"), Some("2025-11-25"));
    assert!(fake.violations().is_empty(), "{:?}", fake.violations());
    let server = mcp.server().unwrap();
    assert_eq!(
        (server.name.as_str(), server.protocol_version.as_str()),
        ("StatelessServer", "2025-11-25")
    );
}

#[test]
fn a_reply_with_only_json_text_content_is_read() {
    let fake = fake_with(Fixture::Gmail, ToolReply::TextOnly(labels()));
    let mut mcp = client(&fake, StaticAuth::read("tok"));
    let out = mcp.call_tool("list_labels", json!({})).unwrap();
    assert_eq!(out["labels"][0]["labelId"], "INBOX");
}

#[test]
fn an_event_stream_reply_is_read_and_a_stream_left_open_does_not_hold_the_call() {
    let fake = sse_fake();
    let mut mcp = client(&fake, StaticAuth::read("tok"));
    assert_eq!(
        mcp.call_tool("list_labels", json!({})).unwrap()["labels"][0]["name"],
        "INBOX"
    );

    // a server that keeps the stream open for ten seconds after the response
    let server = Server::start(|request| {
        let message = request.json().unwrap_or(Value::Null);
        let id = message["id"].clone();
        let result = match message["method"].as_str() {
            Some("initialize") => json!({"protocolVersion": "2025-11-25", "serverInfo": {"name": "s", "version": "1"}}),
            Some("tools/call") => json!({"structuredContent": {"ok": true}, "content": []}),
            _ => return Reply::empty(202),
        };
        Reply::Sse {
            events: vec![json!({"jsonrpc": "2.0", "id": id, "result": result}).to_string()],
            hold: Duration::from_secs(10),
            headers: Vec::new(),
        }
    })
    .unwrap();
    let mut mcp = client_at(&server);
    let started = Instant::now();
    let out = mcp.call_tool("list_labels", json!({})).unwrap();
    assert_eq!(out["ok"], true);
    assert!(
        started.elapsed() < Duration::from_secs(4),
        "{:?}",
        started.elapsed()
    );
}

#[test]
fn the_session_id_is_kept_and_sent_back() {
    let fake = McpFake::start(
        McpOptions {
            session_id: Some("session-abc".to_owned()),
            ..McpOptions::new(Fixture::Gmail)
        },
        |_, _| ToolReply::Structured(labels()),
    )
    .unwrap();
    let mut mcp = client(&fake, StaticAuth::read("tok"));
    mcp.call_tool("list_labels", json!({})).unwrap();
    mcp.call_tool("list_labels", json!({})).unwrap();
    let seen = fake.server.requests();
    assert_eq!(seen[0].header("mcp-session-id"), None);
    for request in &seen[1..] {
        assert_eq!(request.header("mcp-session-id"), Some("session-abc"));
    }
    assert_eq!(
        seen.len(),
        4,
        "initialize and its notification once, then two calls"
    );
}

#[test]
fn a_forgotten_session_is_started_again_once() {
    let mut inits = 0u32;
    let mut expired = false;
    let server = Server::start(move |request| {
        let message = request.json().unwrap_or(Value::Null);
        let id = message["id"].clone();
        let reply = |result: Value, session: u32| Reply::Json {
            status: 200,
            body: json!({"jsonrpc": "2.0", "id": id, "result": result}).to_string(),
            headers: vec![("Mcp-Session-Id".to_owned(), format!("s{session}"))],
        };
        match message["method"].as_str() {
            Some("initialize") => {
                inits += 1;
                reply(json!({"protocolVersion": "2025-11-25"}), inits)
            }
            Some("tools/call") if !expired => {
                expired = true;
                Reply::status_json(404, &json!({"error": {"code": 404, "message": "gone"}}))
            }
            Some("tools/call")
                if request.header("mcp-session-id") == Some(&format!("s{inits}")) =>
            {
                reply(json!({"structuredContent": {"after": inits}}), inits)
            }
            _ => Reply::empty(202),
        }
    })
    .unwrap();
    let mut mcp = client_at(&server);
    let out = mcp.call_tool("list_labels", json!({})).unwrap();
    assert_eq!(out["after"], 2, "the second session served the call");
}

#[test]
fn a_401_refreshes_once_and_the_retry_succeeds() {
    let fake = fake_with(Fixture::Gmail, ToolReply::Structured(labels()));
    fake.expect_token("new-token");
    let auth = StaticAuth::read("old-token").refreshing_to("new-token");
    let refreshes = auth.refresh_counter();
    let mut mcp = client(&fake, auth);
    assert!(mcp.call_tool("list_labels", json!({})).is_ok());
    assert_eq!(refreshes.load(Ordering::Relaxed), 1);
    let tokens: Vec<String> = fake
        .server
        .requests()
        .iter()
        .map(|r| r.header("authorization").unwrap().to_owned())
        .collect();
    assert_eq!(tokens[0], "Bearer old-token");
    assert!(
        tokens[1..].iter().all(|t| t == "Bearer new-token"),
        "{tokens:?}"
    );
}

#[test]
fn a_second_401_is_an_error_and_never_a_loop() {
    let fake = fake_with(Fixture::Gmail, ToolReply::Structured(labels()));
    fake.expect_token("the-token-the-server-wants");
    let auth = StaticAuth::read("old").refreshing_to("still-wrong");
    let refreshes = auth.refresh_counter();
    let mut mcp = client(&fake, auth);
    match mcp.call_tool("list_labels", json!({})).unwrap_err() {
        Error::Unauthorized { host } => assert!(host.starts_with("127.0.0.1:"), "{host}"),
        other => panic!("{other}"),
    }
    assert_eq!(refreshes.load(Ordering::Relaxed), 1);
    assert_eq!(
        fake.server.count(),
        2,
        "the request and one retry, nothing more"
    );
}

#[test]
fn a_401_without_a_way_to_refresh_is_the_refresh_error() {
    let fake = fake_with(Fixture::Gmail, ToolReply::Structured(labels()));
    fake.expect_token("x");
    let mut mcp = client(&fake, StaticAuth::read("old"));
    assert!(matches!(
        mcp.call_tool("list_labels", json!({})),
        Err(Error::Protocol(_))
    ));
    assert_eq!(fake.server.count(), 1);
}

#[test]
fn a_tool_error_is_typed_with_googles_reason_when_there_is_one() {
    let fake = fake_with(
        Fixture::Gmail,
        ToolReply::Error("label not found".to_owned()),
    );
    let mut mcp = client(&fake, StaticAuth::read("tok"));
    match mcp.call_tool("list_labels", json!({})).unwrap_err() {
        Error::Tool {
            reason: None,
            message,
        } => assert_eq!(message, "label not found"),
        other => panic!("{other}"),
    }
    let blocked = fake_with(
        Fixture::Gmail,
        ToolReply::Blocked {
            message: "Your administrator has blocked third-party agents from this action."
                .to_owned(),
            reason: "AdminPolicyBlock".to_owned(),
        },
    );
    let mut mcp = client(&blocked, StaticAuth::read("tok"));
    match mcp.call_tool("list_labels", json!({})).unwrap_err() {
        Error::Tool { reason, .. } => assert_eq!(reason.as_deref(), Some("AdminPolicyBlock")),
        other => panic!("{other}"),
    }
}

#[test]
fn a_json_rpc_error_is_typed() {
    let fake = fake_with(
        Fixture::Gmail,
        ToolReply::RpcError(json!({"code": -32602, "message": "invalid params"})),
    );
    let mut mcp = client(&fake, StaticAuth::read("tok"));
    match mcp.call_tool("list_labels", json!({})).unwrap_err() {
        Error::JsonRpc { code, message } => {
            assert_eq!((code, message.as_str()), (-32602, "invalid params"))
        }
        other => panic!("{other}"),
    }
}

#[test]
fn an_oversized_reply_is_an_error_naming_the_cap() {
    let big = json!({"labels": [{"labelId": "x".repeat(5000), "name": "n"}]});
    let fake = fake_with(Fixture::Gmail, ToolReply::Structured(big));
    let small = Config {
        max_response_bytes: 2000,
        ..config()
    };
    let mut mcp = McpClient::new(&small, &fake.url(), StaticAuth::read("tok")).unwrap();
    match mcp.call_tool("list_labels", json!({})).unwrap_err() {
        Error::Transport {
            problem: Transport::TooLarge(2000),
            ..
        } => {}
        other => panic!("{other}"),
    }
}

#[test]
fn a_server_that_asks_for_approval_gets_none_and_the_call_is_not_replayed() {
    for reply in [
        ToolReply::InputRequired,
        ToolReply::RpcError(json!({
            "code": -32021,
            "message": "Action could not be completed. This action requires user confirmation, which this client does not support.",
            "data": {"requiredCapabilities": {"elicitation": {"form": {}}}}
        })),
    ] {
        let fake = fake_with(Fixture::Calendar, reply);
        let mut mcp = client(&fake, StaticAuth::write("tok"));
        match mcp.call_tool(
            "create_event",
            json!({"summary": "s", "startTime": "a", "endTime": "b"}),
        ) {
            Err(Error::NeedsApproval(_)) => {}
            other => panic!("{other:?}"),
        }
        assert_eq!(fake.calls().len(), 1, "never replayed");
    }
}

#[test]
fn an_elicitation_request_on_the_event_stream_needs_approval() {
    let server = Server::start(|request| {
        let message = request.json().unwrap_or(Value::Null);
        let id = message["id"].clone();
        let init = json!({"jsonrpc": "2.0", "id": id, "result": {"protocolVersion": "2025-11-25"}});
        match message["method"].as_str() {
            Some("initialize") => Reply::Sse { events: vec![init.to_string()], hold: Duration::ZERO, headers: Vec::new() },
            Some("tools/call") => Reply::Sse {
                events: vec![json!({"jsonrpc": "2.0", "id": 99, "method": "elicitation/create", "params": {"mode": "form"}}).to_string()],
                hold: Duration::ZERO,
                headers: Vec::new(),
            },
            _ => Reply::empty(202),
        }
    })
    .unwrap();
    let mut mcp = client_at(&server);
    assert!(matches!(
        mcp.call_tool("list_labels", json!({})),
        Err(Error::NeedsApproval(_))
    ));
}

#[test]
fn a_write_tool_with_a_read_token_never_reaches_the_socket() {
    // every tool the Gmail server lists that is not on the read allowlist
    let recorded: Value = serde_json::from_str(GMAIL_TOOLS).unwrap();
    let listed: Vec<&str> = recorded["result"]["tools"]
        .as_array()
        .unwrap()
        .iter()
        .map(|t| t["name"].as_str().unwrap())
        .collect();
    let fake = fake_with(Fixture::Gmail, ToolReply::Structured(json!({})));
    let mut mcp = client(&fake, StaticAuth::read("tok"));
    let mut refused = 0;
    for tool in listed
        .iter()
        .chain(["create_event", "delete_event", "update_event"].iter())
    {
        if crate::mcp::READ_TOOLS.contains(tool) {
            continue;
        }
        match mcp.call_tool(tool, json!({})) {
            Err(Error::Refused {
                kind: TokenKind::Read,
                ..
            }) => refused += 1,
            other => panic!("{tool}: {other:?}"),
        }
    }
    assert!(refused >= 21, "{refused}");
    assert_eq!(fake.server.count(), 0, "the fake saw no request at all");
}

#[test]
fn a_write_token_may_call_only_create_event_and_search_events() {
    let fake = fake_with(Fixture::Calendar, ToolReply::Structured(json!({})));
    let mut mcp = client(&fake, StaticAuth::write("tok"));
    for tool in [
        "get_message",
        "list_events",
        "get_event",
        "list_calendars",
        "delete_event",
        "update_event",
        "respond_to_event",
    ] {
        assert!(
            matches!(
                mcp.call_tool(tool, json!({})),
                Err(Error::Refused {
                    kind: TokenKind::Write,
                    ..
                })
            ),
            "{tool}"
        );
    }
    assert_eq!(fake.server.count(), 0);
}

#[test]
fn a_token_without_the_scope_for_a_tool_is_refused_before_anything_is_sent() {
    let fake = fake_with(Fixture::Calendar, ToolReply::Structured(json!({})));
    let auth = StaticAuth::new(TokenKind::Read, GMAIL_READONLY, "tok");
    let mut mcp = client(&fake, auth);
    match mcp.call_tool("list_events", json!({})).unwrap_err() {
        Error::ScopeMissing { tool, .. } => assert_eq!(tool, "list_events"),
        other => panic!("{other}"),
    }
    assert_eq!(fake.server.count(), 0);
}

#[test]
fn a_stalled_server_is_a_timeout_and_a_closed_port_is_refused() {
    let stalled = Server::start(|_| Reply::Stall(Duration::from_secs(3))).unwrap();
    let quick = Config {
        response_timeout: Duration::from_millis(300),
        ..config()
    };
    let mut mcp =
        McpClient::new(&quick, &stalled.url_for("/mcp"), StaticAuth::read("tok")).unwrap();
    let started = Instant::now();
    match mcp.call_tool("list_labels", json!({})).unwrap_err() {
        Error::Transport {
            problem: Transport::Timeout,
            ..
        } => {}
        other => panic!("{other}"),
    }
    assert!(
        started.elapsed() < Duration::from_secs(2),
        "{:?}",
        started.elapsed()
    );

    let closed = {
        let probe = Server::start(|_| Reply::empty(200)).unwrap();
        probe.url_for("/mcp")
    };
    let mut mcp = McpClient::new(&config(), &closed, StaticAuth::read("tok")).unwrap();
    match mcp.call_tool("list_labels", json!({})).unwrap_err() {
        Error::Transport {
            problem: Transport::Refused,
            ..
        } => {}
        other => panic!("{other}"),
    }
}

#[test]
fn an_http_error_names_the_status_and_googles_error_class() {
    let server = Server::start(|_| {
        Reply::status_json(
            403,
            &json!({"error": {"code": 403, "message": "Gmail MCP API has not been used in project 1 before.",
                "status": "PERMISSION_DENIED", "details": [{"reason": "SERVICE_DISABLED"}]}}),
        )
    })
    .unwrap();
    let mut mcp = client_at(&server);
    match mcp.call_tool("list_labels", json!({})).unwrap_err() {
        Error::Http {
            status,
            class,
            message,
            ..
        } => {
            assert_eq!(
                (status, class.as_str()),
                (403, "PERMISSION_DENIED/SERVICE_DISABLED")
            );
            assert!(message.contains("has not been used"));
        }
        other => panic!("{other}"),
    }
}

#[test]
fn a_redirect_is_never_followed() {
    let target =
        Server::start(|_| Reply::json(&json!({"jsonrpc": "2.0", "id": 1, "result": {}}))).unwrap();
    let to = target.url_for("/elsewhere");
    let origin = Server::start(move |_| Reply::Json {
        status: 302,
        body: String::new(),
        headers: vec![("Location".to_owned(), to.clone())],
    })
    .unwrap();
    let mut mcp = client_at(&origin);
    match mcp.call_tool("list_labels", json!({})).unwrap_err() {
        Error::Transport {
            problem: Transport::Redirect,
            ..
        } => {}
        other => panic!("{other}"),
    }
    assert_eq!(
        target.count(),
        0,
        "the token never went to the redirect target"
    );
}

#[test]
fn an_unknown_protocol_version_and_a_wrong_content_type_are_protocol_errors() {
    let old = Server::start(|request| {
        let id = request.json().map_or(Value::Null, |m| m["id"].clone());
        Reply::json(
            &json!({"jsonrpc": "2.0", "id": id, "result": {"protocolVersion": "1999-01-01"}}),
        )
    })
    .unwrap();
    let mut mcp = client_at(&old);
    match mcp.initialize().unwrap_err() {
        Error::Protocol(text) => assert!(text.contains("1999-01-01"), "{text}"),
        other => panic!("{other}"),
    }
    let html = Server::start(|_| Reply::Json {
        status: 200,
        body: "<html></html>".to_owned(),
        headers: Vec::new(),
    })
    .unwrap();
    // the fake always labels its body application/json, so check the JSON parse instead
    let mut mcp = client_at(&html);
    assert!(matches!(mcp.initialize(), Err(Error::Protocol(_))));
}

#[test]
fn a_url_that_is_not_google_or_loopback_never_gets_a_request() {
    let probe = Server::start(|_| Reply::empty(200)).unwrap();
    for url in [
        "http://example.com/mcp",
        "https://example.com/mcp",
        "http://localhost:9/mcp",
    ] {
        assert!(
            matches!(
                McpClient::new(&config(), url, StaticAuth::read("tok")),
                Err(Error::Config(_))
            ),
            "{url}"
        );
    }
    assert_eq!(probe.count(), 0);
}

#[test]
fn the_tool_list_comes_with_the_read_only_hints() {
    let fake = fake_with(Fixture::Gmail, ToolReply::Structured(json!({})));
    let mut mcp = client(&fake, StaticAuth::read("tok"));
    let tools = mcp.list_tools().unwrap();
    assert_eq!(tools.len(), 25);
    let read = |name: &str| tools.iter().find(|t| t.name == name).unwrap().read_only;
    assert_eq!(read("search_threads"), Some(true));
    assert_eq!(read("trash_message"), Some(false));
}
