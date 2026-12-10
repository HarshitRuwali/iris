//! Gmail, Google Calendar and Google Tasks for Iris, through Google's hosted MCP servers.
//!
//! From 2027-02-01 Google requires AI agents to read Workspace data through its hosted MCP
//! servers or its command-line tool, not the REST APIs. This crate is that access layer, in
//! Rust, with no async runtime. It reads mail, events and tasks, creates calendar events and
//! tasks, and ticks or unticks a task; it does nothing else, and it enforces that itself instead
//! of trusting the scopes alone.
//!
//! The rules, each one enforced in code and tested:
//!
//! - **Two tokens per account, never mixed.** A *read* token (`read.json`) may carry the four
//!   read scopes and no other; a *write* token (`write.json`, obtained by a separate sign-in)
//!   may carry `calendar.events` and `tasks` and no other. The scope set is checked on every
//!   sign-in, load and refresh ([`scope`]). The read path never loads the write token.
//! - **A tool allowlist in the client** ([`mcp`]): a read token may call eleven read tools, a
//!   write token the writes (`create_event`, `create_task`, `complete_task`, `uncomplete_task`)
//!   and the two searches that check for a duplicate. The server's other tools (trash, labels,
//!   filters, drafts, `delete_event`, `update_task`, `delete_task`, ...) are refused locally,
//!   before anything is sent.
//! - **No approvals.** The client declares no elicitation capability and never answers one.
//! - **Secrets stay out of text.** Tokens, codes, the client secret and `Authorization` headers
//!   live in [`secret::Secret`] and never appear in an error, a log or a `Debug` string; server
//!   text that reaches an error is cut, cleaned and scrubbed ([`error`], [`http`]).
//! - **Credential files are private**: the directory is 0700, a file is created with mode 0600
//!   before its first byte is written, and a client secret that group or others can read is
//!   refused ([`store`]).
//! - **Only Google, or this machine** ([`config`]): `https` to a Google host, or `http` to
//!   `127.0.0.1` (tests). Redirects are never followed.
//!
//! Layout: [`oauth`] signs in and refreshes, [`credentials`] keeps a token fresh, [`mcp`] is the
//! protocol client, [`gmail`], [`calendar`] and [`tasks`] are the typed calls on top of it, and
//! [`zone`] reads the machine's zone files. With the `testkit` feature, [`testkit`] has the fake
//! OAuth and MCP servers the tests run against.

pub mod calendar;
pub mod config;
pub mod credentials;
pub mod encode;
pub mod error;
mod fields;
pub mod gmail;
pub mod http;
pub mod mcp;
pub mod oauth;
pub mod random;
pub mod scope;
pub mod secret;
pub mod store;
pub mod tasks;
#[cfg(any(test, feature = "testkit"))]
pub mod testkit;
pub mod time;
pub mod zone;

#[cfg(test)]
mod tests;
