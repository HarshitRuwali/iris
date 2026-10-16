//! Types for the Hermes run event stream. No HTTP client yet.

use serde::{Deserialize, Serialize};

/// One event from `GET /v1/runs/{id}/events`. Every event carries `event`,
/// `run_id` and `timestamp`; the `event` field selects the variant.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "event")]
pub enum RunEvent {
    /// A tool call began.
    #[serde(rename = "tool.started")]
    ToolStarted { run_id: String, timestamp: f64 },
    /// A tool call finished.
    #[serde(rename = "tool.completed")]
    ToolCompleted { run_id: String, timestamp: f64 },
    /// Reasoning text is available.
    #[serde(rename = "reasoning.available")]
    ReasoningAvailable { run_id: String, timestamp: f64 },
    /// A streamed chunk of the reply.
    #[serde(rename = "message.delta")]
    MessageDelta { run_id: String, timestamp: f64 },
    /// An interim message during the run.
    #[serde(rename = "message.interim")]
    MessageInterim { run_id: String, timestamp: f64 },
    /// Hermes is waiting for an approval decision.
    #[serde(rename = "approval.request")]
    ApprovalRequest { run_id: String, timestamp: f64 },
    /// An approval decision was recorded.
    #[serde(rename = "approval.responded")]
    ApprovalResponded { run_id: String, timestamp: f64 },
    /// The run finished successfully.
    #[serde(rename = "run.completed")]
    RunCompleted { run_id: String, timestamp: f64 },
    /// The run failed.
    #[serde(rename = "run.failed")]
    RunFailed { run_id: String, timestamp: f64 },
    /// The run was cancelled.
    #[serde(rename = "run.cancelled")]
    RunCancelled { run_id: String, timestamp: f64 },
    /// The run was interrupted.
    #[serde(rename = "run.interrupted")]
    RunInterrupted { run_id: String, timestamp: f64 },
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn deserialises_approval_request() {
        let json = r#"{"event":"approval.request","run_id":"r1","timestamp":1.0}"#;
        let ev: RunEvent = serde_json::from_str(json).unwrap();
        assert_eq!(
            ev,
            RunEvent::ApprovalRequest {
                run_id: "r1".into(),
                timestamp: 1.0
            }
        );
    }
}
