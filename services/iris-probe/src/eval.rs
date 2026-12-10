//! Judging one case: what was observed against what the case expects.

use crate::suite::{Case, Driver, Later};
use serde::{Deserialize, Serialize};

/// One message Iris sent, with edits applied.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Message {
    /// Seconds after the question it first appeared.
    pub t: f64,
    /// Its text after the last edit.
    pub text: String,
}

/// What a driver saw while a case ran.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct Observation {
    /// Seconds to the first reply, when there was one.
    pub first_s: Option<f64>,
    /// The messages (Matrix) or the one logged reply (voice), in order.
    pub messages: Vec<Message>,
    /// Edits Iris made to her messages.
    pub edits: usize,
    /// Whether Iris showed typing.
    pub typing: bool,
    /// Encrypted events from Iris (the probe room is not encrypted).
    pub encrypted: usize,
    /// The local intent a voice case was answered by.
    pub local: Option<String>,
    /// Error lines the relay logged for the case.
    pub errors: Vec<String>,
    /// Tools Hermes started (voice).
    pub tools: usize,
    /// The case ended at its time limit.
    pub timed_out: bool,
}

/// The message that satisfies `later`: the first one after the first message that matches.
pub fn later_hit(messages: &[Message], later: &Later) -> Option<usize> {
    messages
        .iter()
        .enumerate()
        .skip(1)
        .find(|(_, m)| later.regex.is_match(&m.text))
        .map(|(i, _)| i)
}

/// The messages that count as the reply: all but the one that satisfied `expect_later`.
fn reply_messages<'a>(case: &Case, obs: &'a Observation) -> Vec<&'a Message> {
    let skip = case
        .later
        .as_ref()
        .and_then(|l| later_hit(&obs.messages, l));
    obs.messages
        .iter()
        .enumerate()
        .filter(|(i, _)| Some(*i) != skip)
        .map(|(_, m)| m)
        .collect()
}

/// The reply text the `must` and `must_not` checks read.
pub fn reply_text(case: &Case, obs: &Observation) -> String {
    reply_messages(case, obs)
        .iter()
        .map(|m| m.text.as_str())
        .collect::<Vec<_>>()
        .join("\n")
}

fn shorten(text: &str, max: usize) -> String {
    let flat: String = text.split_whitespace().collect::<Vec<_>>().join(" ");
    if flat.chars().count() <= max {
        flat
    } else {
        let cut: String = flat.chars().take(max).collect();
        format!("{cut}...")
    }
}

/// Findings about the room and the relay that no case expects.
fn judge_findings(obs: &Observation, why: &mut Vec<String>) {
    if obs.encrypted > 0 {
        why.push(format!(
            "{} encrypted event(s) from Iris: the probe room must not be encrypted",
            obs.encrypted
        ));
    }
    if let Some(error) = obs.errors.first() {
        why.push(format!("relay error: {}", shorten(error, 120)));
    }
}

/// Whether the answer came by the route the case expects, and came at all.
fn judge_route(case: &Case, obs: &Observation, why: &mut Vec<String>) {
    if let Some(want) = &case.local {
        match &obs.local {
            Some(got) if got == want => {}
            Some(got) => why.push(format!("answered locally by {got}, expected {want}")),
            None if obs.first_s.is_some() => {
                why.push(format!("went to Hermes, expected local {want}"));
            }
            None => why.push(format!(
                "no answer within {:.0} s, expected local {want}",
                case.deadline_s()
            )),
        }
    } else if obs.local.is_some() && case.driver == Driver::Voice {
        why.push(format!(
            "answered locally by {}, expected a Hermes reply",
            obs.local.as_deref().unwrap_or("?")
        ));
    } else if obs.first_s.is_none() && obs.errors.is_empty() {
        why.push(format!("no reply within {:.0} s", case.deadline_s()));
    }
}

/// `must_not` and `must` against the reply text.
fn judge_text(case: &Case, obs: &Observation, why: &mut Vec<String>) {
    if case.local.is_some() {
        return;
    }
    if obs.messages.is_empty() {
        if obs.local.is_none() && !case.must.is_empty() {
            why.push("no reply text to check against must".to_owned());
        }
        return;
    }
    let text = reply_text(case, obs);
    for re in &case.must_not {
        if let Some(found) = re.find(&text) {
            why.push(format!("reply said \"{}\"", shorten(found.as_str(), 60)));
        }
    }
    for re in &case.must {
        if !re.is_match(&text) {
            why.push(format!(
                "reply lacks /{}/: {:?}",
                re.as_str(),
                shorten(&text, 80)
            ));
        }
    }
}

/// The first reply's time and the number of messages.
fn judge_noise(case: &Case, obs: &Observation, why: &mut Vec<String>) {
    if let (Some(max), Some(first)) = (case.max_first_s, obs.first_s) {
        if first > max {
            why.push(format!("first reply {first:.1} s, limit {max:.0} s"));
        }
    }
    if case.driver == Driver::Matrix {
        let counted = reply_messages(case, obs).len();
        if counted > case.max_messages {
            why.push(format!("{counted} messages, limit {}", case.max_messages));
        }
    }
}

/// The message `expect_later` asks for.
fn judge_later(case: &Case, obs: &Observation, why: &mut Vec<String>) {
    let Some(later) = &case.later else { return };
    let Some(i) = later_hit(&obs.messages, later) else {
        why.push(format!(
            "nothing matching /{}/ within {:.0} s",
            later.regex.as_str(),
            later.within_s
        ));
        return;
    };
    if let Some(m) = obs.messages.get(i).filter(|m| m.t > later.within_s) {
        why.push(format!(
            "reminder came after {:.0} s, limit {:.0} s",
            m.t, later.within_s
        ));
    }
}

/// The reasons the case failed, in the order they matter; empty when it passed.
pub fn judge(case: &Case, obs: &Observation) -> Vec<String> {
    let mut why = Vec::new();
    judge_findings(obs, &mut why);
    judge_route(case, obs, &mut why);
    judge_text(case, obs, &mut why);
    judge_noise(case, obs, &mut why);
    judge_later(case, obs, &mut why);
    why
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::suite::parse;

    fn case(extra: &str) -> Case {
        let text = format!("[[case]]\nid='c'\ndriver='matrix'\ntext='x'\n{extra}\n");
        parse(&text).unwrap().remove(0)
    }

    fn voice(extra: &str) -> Case {
        let text = format!("[[case]]\nid='c'\ndriver='voice'\ntext='x'\n{extra}\n");
        parse(&text).unwrap().remove(0)
    }

    fn reply(t: f64, text: &str) -> Message {
        Message {
            t,
            text: text.to_owned(),
        }
    }

    fn seen(messages: Vec<Message>) -> Observation {
        Observation {
            first_s: messages.first().map(|m| m.t),
            messages,
            ..Observation::default()
        }
    }

    #[test]
    fn a_good_reply_passes() {
        let c = case("must=['\\d\\d:\\d\\d']\nmax_first_s=10");
        assert!(judge(&c, &seen(vec![reply(3.0, "It is 14:05")])).is_empty());
    }

    #[test]
    fn a_missing_must_fails_and_names_the_pattern() {
        let c = case("must=['sunny']");
        let why = judge(&c, &seen(vec![reply(3.0, "Rain all day")]));
        assert_eq!(why.len(), 1);
        assert!(why[0].contains("sunny"), "{why:?}");
    }

    #[test]
    fn a_default_failure_phrase_fails_and_is_quoted() {
        let c = case("");
        let why = judge(&c, &seen(vec![reply(2.0, "Calendar is not set up.")]));
        assert_eq!(why, vec!["reply said \"not set up\"".to_owned()]);
    }

    #[test]
    fn must_not_can_be_replaced_per_case() {
        let c = case("must_not=[]");
        assert!(judge(&c, &seen(vec![reply(2.0, "Calendar is not set up.")])).is_empty());
        let c = case("must_not=['rain']");
        assert!(!judge(&c, &seen(vec![reply(2.0, "RAIN today")])).is_empty());
    }

    #[test]
    fn a_slow_first_reply_fails() {
        let c = case("max_first_s=5");
        let why = judge(&c, &seen(vec![reply(7.5, "ok")]));
        assert_eq!(why, vec!["first reply 7.5 s, limit 5 s".to_owned()]);
    }

    #[test]
    fn extra_messages_are_noise() {
        let c = case("");
        let why = judge(&c, &seen(vec![reply(2.0, "a"), reply(3.0, "b")]));
        assert_eq!(why, vec!["2 messages, limit 1".to_owned()]);
        let c = case("max_messages=2");
        assert!(judge(&c, &seen(vec![reply(2.0, "a"), reply(3.0, "b")])).is_empty());
    }

    #[test]
    fn silence_fails_with_the_deadline() {
        let c = case("timeout_s=60");
        let why = judge(&c, &Observation::default());
        assert_eq!(why, vec!["no reply within 60 s".to_owned()]);
    }

    #[test]
    fn an_encrypted_answer_is_a_finding() {
        let c = case("");
        let mut o = seen(vec![reply(2.0, "ok")]);
        o.encrypted = 1;
        assert!(judge(&c, &o)[0].contains("encrypted"));
    }

    #[test]
    fn the_later_message_is_not_noise_and_must_arrive_in_time() {
        let c = case("expect_later={regex='time.s up', within_s=150}");
        let ok = seen(vec![
            reply(3.0, "Set for two minutes"),
            reply(125.0, "Time's up"),
        ]);
        assert!(judge(&c, &ok).is_empty(), "{:?}", judge(&c, &ok));
        let missing = seen(vec![reply(3.0, "Set for two minutes")]);
        assert!(judge(&c, &missing)[0].contains("nothing matching"));
        let slow = seen(vec![reply(3.0, "Set"), reply(170.0, "Time's up")]);
        assert!(judge(&c, &slow)[0].contains("came after"));
    }

    #[test]
    fn the_first_message_never_counts_as_the_later_one() {
        let c = case("expect_later={regex='reminder', within_s=100}");
        let o = seen(vec![reply(3.0, "Reminder set")]);
        assert!(judge(&c, &o)[0].contains("nothing matching"));
    }

    #[test]
    fn a_local_case_checks_the_intent() {
        let c = voice("local='time'");
        let mut o = Observation {
            first_s: Some(0.5),
            local: Some("time".to_owned()),
            ..Observation::default()
        };
        assert!(judge(&c, &o).is_empty());
        o.local = Some("date".to_owned());
        assert!(judge(&c, &o)[0].contains("expected time"));
        let hermes = seen(vec![reply(4.0, "It is noon")]);
        assert!(judge(&c, &hermes)[0].contains("went to Hermes"));
    }

    #[test]
    fn a_voice_case_that_expects_hermes_fails_when_answered_locally() {
        let c = voice("");
        let o = Observation {
            first_s: Some(0.5),
            local: Some("time".to_owned()),
            ..Observation::default()
        };
        assert!(judge(&c, &o)[0].contains("expected a Hermes reply"));
    }

    #[test]
    fn a_relay_error_fails_the_case() {
        let c = voice("");
        let o = Observation {
            first_s: Some(2.0),
            errors: vec!["error: URLError: refused".to_owned()],
            ..Observation::default()
        };
        assert!(judge(&c, &o)[0].starts_with("relay error"));
    }
}
