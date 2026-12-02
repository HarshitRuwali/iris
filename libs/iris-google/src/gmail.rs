//! Gmail reads through the hosted MCP server: search threads, fetch a message as raw MIME, a
//! thread's messages without their bodies, and the labels.
//!
//! Only four tools are called (`search_threads`, `get_message`, `get_thread`, `list_labels`),
//! all read-only, and the client's allowlist would refuse any other. What the server filters out
//! of a search (spam, confidential-mode, encrypted, suspicious or prompt-injection content, or
//! an administrator's data policy) is reported in [`SearchResult::omitted`], so a caller never
//! mistakes a filtered result for an empty mailbox.

use crate::encode::base64_decode;
use crate::error::Error;
use crate::fields::{count, each_page, items, text, texts};
use crate::mcp::{Auth, McpClient};
use serde_json::{json, Value};

/// Threads asked for per page: the server's maximum.
pub const SEARCH_PAGE_SIZE: usize = 50;
/// The most pages a search follows, whatever `max` is.
pub const MAX_SEARCH_PAGES: usize = 100;

/// One message as the server summarises it. No body.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct MessageSummary {
    /// The message id.
    pub id: String,
    /// The thread it is in.
    pub thread_id: Option<String>,
    /// The subject, when the view includes it.
    pub subject: Option<String>,
    /// The snippet, when the view includes it.
    pub snippet: Option<String>,
    /// The sender as written in the message.
    pub sender: Option<String>,
    /// The date, RFC 3339 UTC.
    pub date: Option<String>,
    /// The label ids.
    pub label_ids: Vec<String>,
}

/// A thread in a search result, or fetched by id.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct ThreadSummary {
    /// The thread id.
    pub id: String,
    /// How many messages the thread has in all.
    pub message_count: Option<u64>,
    /// The messages the server returned for it (a search returns up to five).
    pub messages: Vec<MessageSummary>,
}

/// Content the server left out of a search, and why.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Omitted {
    /// The reason code (`SPAM`, `CONFIDENTIAL`, `ENCRYPTED`, `PROMPT_INJECTION_SUSPECTED`, ...).
    pub reason: String,
    /// How many items.
    pub count: u64,
}

/// The outcome of a search.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct SearchResult {
    /// The threads found, newest first as the server orders them, at most `max`.
    pub threads: Vec<ThreadSummary>,
    /// What the server filtered out, summed over the pages read. Empty when it reported nothing
    /// (it does not report everything it filters).
    pub omitted: Vec<Omitted>,
}

/// A Gmail label.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Label {
    /// The label id (`INBOX`, `Label_12`).
    pub id: String,
    /// The display name.
    pub name: String,
    /// `SYSTEM` or `USER`.
    pub kind: Option<String>,
}

/// Whether `id` looks like a Gmail message or thread id.
fn valid_id(id: &str) -> bool {
    (1..=64).contains(&id.len())
        && id
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_')
}

fn checked_id(what: &str, id: &str) -> Result<(), Error> {
    if valid_id(id) {
        Ok(())
    } else {
        Err(Error::Input(format!(
            "{what} must be 1 to 64 letters, digits, - or _"
        )))
    }
}

fn message_summary(message: &Value) -> Option<MessageSummary> {
    Some(MessageSummary {
        id: text(message, "id")?,
        thread_id: text(message, "threadId"),
        subject: text(message, "subject"),
        snippet: text(message, "snippet"),
        sender: text(message, "sender"),
        date: text(message, "date"),
        label_ids: texts(message, "labelIds"),
    })
}

fn thread_summary(thread: &Value) -> Option<ThreadSummary> {
    Some(ThreadSummary {
        id: text(thread, "id")?,
        message_count: count(thread, "messageCount"),
        messages: items(thread, "messages")
            .iter()
            .filter_map(message_summary)
            .collect(),
    })
}

fn add_omitted(total: &mut Vec<Omitted>, page: &Value) {
    let counts = page
        .pointer("/omittedContent/omittedReasonCounts")
        .and_then(Value::as_array)
        .map_or(&[][..], Vec::as_slice);
    for entry in counts {
        let (Some(reason), Some(n)) = (text(entry, "reason"), count(entry, "omittedCount")) else {
            continue;
        };
        match total.iter_mut().find(|o| o.reason == reason) {
            Some(existing) => existing.count += n,
            None => total.push(Omitted { reason, count: n }),
        }
    }
}

/// Gmail over one MCP connection.
#[derive(Debug)]
pub struct Gmail<A> {
    mcp: McpClient<A>,
}

impl<A: Auth> Gmail<A> {
    /// Wrap a client for the Gmail endpoint.
    pub fn new(mcp: McpClient<A>) -> Gmail<A> {
        Gmail { mcp }
    }

    /// The underlying client, for `tools/list`.
    pub fn mcp_mut(&mut self) -> &mut McpClient<A> {
        &mut self.mcp
    }

    /// Search threads with a Gmail query, following `nextPageToken` until `max` threads are
    /// collected or the results end. Pages of up to [`SEARCH_PAGE_SIZE`] are asked for, and at
    /// most [`MAX_SEARCH_PAGES`] are read.
    pub fn search(&mut self, query: &str, max: usize) -> Result<SearchResult, Error> {
        let mut result = SearchResult::default();
        each_page(&mut self.mcp, "search_threads", MAX_SEARCH_PAGES, |page| {
            if let Some(page) = page {
                let room = max.saturating_sub(result.threads.len());
                let found = items(page, "threads").iter().filter_map(thread_summary);
                result.threads.extend(found.take(room));
                add_omitted(&mut result.omitted, page);
            }
            let want = max
                .saturating_sub(result.threads.len())
                .min(SEARCH_PAGE_SIZE);
            (want > 0).then(|| json!({ "query": query, "pageSize": want }))
        })?;
        Ok(result)
    }

    /// The whole MIME message with id `id`, exactly as Gmail holds it. The server returns it in
    /// the `raw` field as base64; either alphabet, padded or not, is accepted.
    pub fn message_raw(&mut self, id: &str) -> Result<Vec<u8>, Error> {
        checked_id("a message id", id)?;
        let reply = self.mcp.call_tool(
            "get_message",
            json!({ "messageId": id, "messageFormat": "RAW" }),
        )?;
        let raw = text(&reply, "raw").ok_or_else(|| {
            Error::Protocol(
                "the reply has no raw field (the server may have filtered the message)".to_owned(),
            )
        })?;
        base64_decode(&raw).ok_or_else(|| Error::Protocol("the raw field is not base64".to_owned()))
    }

    /// A thread's messages without their bodies (`MINIMAL`: ids, subject, snippet, sender, date,
    /// labels).
    pub fn thread_minimal(&mut self, id: &str) -> Result<ThreadSummary, Error> {
        checked_id("a thread id", id)?;
        let reply = self.mcp.call_tool(
            "get_thread",
            json!({ "threadId": id, "messageFormat": "MINIMAL" }),
        )?;
        thread_summary(&reply)
            .ok_or_else(|| Error::Protocol("the thread reply has no id".to_owned()))
    }

    /// All labels of the account.
    pub fn labels(&mut self) -> Result<Vec<Label>, Error> {
        let reply = self.mcp.call_tool("list_labels", json!({}))?;
        Ok(items(&reply, "labels")
            .iter()
            .filter_map(|label| {
                Some(Label {
                    id: text(label, "labelId")?,
                    name: text(label, "name")?,
                    kind: text(label, "labelType"),
                })
            })
            .collect())
    }
}

#[cfg(test)]
mod tests {
    use super::{add_omitted, thread_summary, valid_id, Omitted};
    use serde_json::json;

    #[test]
    fn ids_are_short_plain_words() {
        for id in ["18f123456789abcd", "a", "A-b_9"] {
            assert!(valid_id(id), "{id}");
        }
        for id in ["", "a b", "a/b", "../x", "é", &"a".repeat(65)] {
            assert!(!valid_id(id), "{id:?}");
        }
    }

    #[test]
    fn a_thread_without_an_id_is_skipped_and_counts_may_be_strings() {
        assert!(thread_summary(&json!({"messageCount": 2})).is_none());
        let t = thread_summary(&json!({
            "id": "t1", "messageCount": "3",
            "messages": [{"id": "m1", "subject": "Hi", "labelIds": ["INBOX"]}, {"nope": 1}]
        }))
        .unwrap();
        assert_eq!(t.message_count, Some(3));
        assert_eq!(t.messages.len(), 1);
        assert_eq!(t.messages[0].subject.as_deref(), Some("Hi"));
        assert_eq!(t.messages[0].label_ids, ["INBOX"]);
    }

    #[test]
    fn omitted_counts_are_summed_by_reason() {
        let page = |n: u64| {
            json!({"omittedContent": {"omittedReasonCounts": [
                {"reason": "SPAM", "omittedCount": n}, {"reason": "ENCRYPTED", "omittedCount": 1}]}})
        };
        let mut total = Vec::new();
        add_omitted(&mut total, &page(2));
        add_omitted(&mut total, &page(3));
        add_omitted(&mut total, &json!({}));
        assert_eq!(
            total,
            [
                Omitted {
                    reason: "SPAM".to_owned(),
                    count: 5
                },
                Omitted {
                    reason: "ENCRYPTED".to_owned(),
                    count: 2
                },
            ]
        );
    }
}
