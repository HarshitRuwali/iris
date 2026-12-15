//! Tests that run the clients against the fake servers of [`crate::testkit`]: no network, no real
//! home directory, every server on `127.0.0.1` port 0.

mod fixtures;
mod mcp_client;
mod oauth_flow;
mod redaction;
mod tasks;
mod wrappers;

use crate::config::Config;
use crate::mcp::McpClient;
use crate::testkit::{Fixture, McpFake, McpOptions, Server, StaticAuth, ToolReply};
use serde_json::Value;
use std::time::Duration;

/// Short timeouts, so a test that waits on a stalled fake finishes quickly.
fn config() -> Config {
    Config {
        connect_timeout: Duration::from_secs(2),
        response_timeout: Duration::from_secs(5),
        body_timeout: Duration::from_secs(5),
        ..Config::default()
    }
}

fn client(fake: &McpFake, auth: StaticAuth) -> McpClient<StaticAuth> {
    McpClient::new(&config(), &fake.url(), auth).expect("a client for the fake")
}

/// A client with a read token for the `/mcp` endpoint of the bare server `server`.
fn client_at(server: &Server) -> McpClient<StaticAuth> {
    McpClient::new(&config(), &server.url_for("/mcp"), StaticAuth::read("tok"))
        .expect("a client for the server")
}

/// A fake that answers every tool call with `reply`.
fn fake_with(fixture: Fixture, reply: ToolReply) -> McpFake {
    McpFake::start(McpOptions::new(fixture), move |_, _| reply.clone()).expect("a fake server")
}

/// A fake whose tool answers come from `answer(tool, arguments)`.
fn fake_answering(
    fixture: Fixture,
    answer: impl FnMut(&str, &Value) -> ToolReply + Send + 'static,
) -> McpFake {
    McpFake::start(McpOptions::new(fixture), answer).expect("a fake server")
}
