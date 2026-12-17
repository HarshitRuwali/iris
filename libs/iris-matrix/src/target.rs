//! Where a post goes: the app (push), the home room, a room, or a thread in a room.
//!
//! On the wire a target is one string: `push` (a push notification to the Hermes Mobile app, with
//! the gateway falling back to the Matrix home room), `matrix` (the gateway's home room),
//! `matrix:<room>`, or `matrix:<room>:$<event>` (a thread). The client checks only that the
//! string is `push`, `matrix` or starts with `matrix:`; the plugin in the gateway decides the rest. [`Target::parse`] applies
//! exactly that check, so the command line accepts what the Python client accepts. The
//! constructors [`Target::room`] and [`Target::thread`] are stricter: they build the string from
//! parts and refuse a part that is not a Matrix id.

use iris_core::text;
use std::fmt;
use std::str::FromStr;

/// A valid target string. It cannot be built from a string the client would refuse.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Target(String);

/// Why a target could not be built.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TargetError {
    /// The string is not `push` or `matrix` and does not start with `matrix:`.
    NotMatrix,
    /// The room id is empty, does not start with `!`, or has a space, a control character or
    /// `:$` (the plugin splits a thread off at the first `:$`).
    BadRoom,
    /// The event id is empty, does not start with `$`, or has a space or a control character.
    BadEvent,
}

impl fmt::Display for TargetError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(match self {
            TargetError::NotMatrix => {
                "the target must be 'push', 'matrix' or 'matrix:<room>[:<thread>]'"
            }
            TargetError::BadRoom => {
                "a Matrix room id starts with '!' and has no spaces, control characters or ':$'"
            }
            TargetError::BadEvent => {
                "a Matrix event id starts with '$' and has no spaces or control characters"
            }
        })
    }
}

impl std::error::Error for TargetError {}

/// Whether `id` is one id: `sigil` and at least one more character, with no space or control character.
fn is_id(id: &str, sigil: char) -> bool {
    id.starts_with(sigil)
        && id.chars().count() > 1
        && !id.chars().any(|c| text::is_space(c) || c.is_control())
}

impl Target {
    /// A push notification to the app (`push`): text only, and the gateway sends it to the
    /// Matrix home room instead when the push adapter cannot.
    pub fn push() -> Target {
        Target("push".to_owned())
    }

    /// Whether this is [`Target::push`].
    pub fn is_push(&self) -> bool {
        self.0 == "push"
    }

    /// The gateway's Matrix home room (`matrix`).
    pub fn home() -> Target {
        Target("matrix".to_owned())
    }

    /// The room with id `room`, as `!id:server` or a v12 `!id` (`matrix:<room>`).
    pub fn room(room: &str) -> Result<Target, TargetError> {
        if !is_id(room, '!') || room.contains(":$") {
            return Err(TargetError::BadRoom);
        }
        Ok(Target(format!("matrix:{room}")))
    }

    /// The thread whose root is `event` (`$id`) in `room` (`matrix:<room>:<event>`).
    pub fn thread(room: &str, event: &str) -> Result<Target, TargetError> {
        let room = Target::room(room)?;
        if !is_id(event, '$') {
            return Err(TargetError::BadEvent);
        }
        Ok(Target(format!("{}:{event}", room.0)))
    }

    /// A target written as a string, with the check the client applies and no other: `push`,
    /// `matrix` or anything that starts with `matrix:`.
    pub fn parse(raw: &str) -> Result<Target, TargetError> {
        if raw == "push" || raw == "matrix" || raw.starts_with("matrix:") {
            Ok(Target(raw.to_owned()))
        } else {
            Err(TargetError::NotMatrix)
        }
    }

    /// The string that goes on the wire.
    pub fn as_str(&self) -> &str {
        &self.0
    }
}

impl fmt::Display for Target {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl FromStr for Target {
    type Err = TargetError;

    fn from_str(raw: &str) -> Result<Target, TargetError> {
        Target::parse(raw)
    }
}

#[cfg(test)]
mod tests {
    use super::{Target, TargetError};

    /// The plugin's `parse_target`: `(room, thread)` of a target string, `None` for the home room.
    fn plugin_split(target: &str) -> (Option<String>, Option<String>) {
        let rest = target.strip_prefix("matrix:").unwrap_or("");
        let (room, thread) = match rest.split_once(":$") {
            Some((room, event)) if !event.is_empty() => (room, Some(format!("${event}"))),
            Some((room, _)) => (room, None),
            None => (rest, None),
        };
        ((!room.is_empty()).then(|| room.to_owned()), thread)
    }

    #[test]
    fn the_client_check_is_matrix_or_matrix_colon_anything() {
        for good in [
            "push",
            "matrix",
            "matrix:",
            "matrix:!r:example.org",
            "matrix:!r:example.org:$ev",
            "matrix:anything at all",
        ] {
            assert_eq!(Target::parse(good).unwrap().as_str(), good);
            assert_eq!(good.parse::<Target>().unwrap().to_string(), good);
        }
        for bad in [
            "",
            "matrixx",
            "pushx",
            "Push",
            "push:",
            "push ",
            "Matrix",
            "telegram:1",
            " matrix",
            "matrix ",
            "mat",
            ":matrix",
            "#alias:server",
        ] {
            assert_eq!(Target::parse(bad), Err(TargetError::NotMatrix), "{bad:?}");
        }
    }

    #[test]
    fn the_home_room_a_room_and_a_thread_build_the_wire_strings() {
        assert_eq!(Target::home().as_str(), "matrix");
        assert_eq!(Target::push().as_str(), "push");
        assert!(Target::push().is_push() && !Target::home().is_push());
        assert_eq!(
            Target::room("!abc:example.org").unwrap().as_str(),
            "matrix:!abc:example.org"
        );
        assert_eq!(
            Target::room("!v12opaque").unwrap().as_str(),
            "matrix:!v12opaque"
        );
        let thread = Target::thread("!abc:example.org", "$ev1").unwrap();
        assert_eq!(thread.as_str(), "matrix:!abc:example.org:$ev1");
    }

    #[test]
    fn what_the_constructors_build_the_plugin_reads_back_as_the_same_parts() {
        let rooms = [
            "!abc:example.org",
            "!v12opaque",
            "!a-b_c:matrix.example.org:8448",
        ];
        let events = ["$ev1", "$base64url_Hash-0", "$opaque:example.org"];
        for room in rooms {
            let target = Target::room(room).unwrap();
            assert_eq!(
                plugin_split(target.as_str()),
                (Some(room.to_owned()), None),
                "{room}"
            );
            for event in events {
                let target = Target::thread(room, event).unwrap();
                assert_eq!(
                    plugin_split(target.as_str()),
                    (Some(room.to_owned()), Some(event.to_owned())),
                    "{room} {event}"
                );
            }
        }
        assert_eq!(plugin_split("matrix"), (None, None));
    }

    #[test]
    fn a_part_that_is_not_an_id_cannot_build_a_target() {
        for bad in [
            "",
            "!",
            "abc:example.org",
            "#alias:example.org",
            "@user:example.org",
            "!a b:example.org",
            "!a\n:x",
            "!a\u{1f}b",
            "!a:$b",
            "!a\u{85}b",
        ] {
            assert_eq!(Target::room(bad), Err(TargetError::BadRoom), "{bad:?}");
            assert_eq!(
                Target::thread(bad, "$e"),
                Err(TargetError::BadRoom),
                "{bad:?}"
            );
        }
        for bad in ["", "$", "ev1", "$e v", "$e\n", "!room", "$e\u{0}"] {
            assert_eq!(
                Target::thread("!r:x", bad),
                Err(TargetError::BadEvent),
                "{bad:?}"
            );
        }
    }

    #[test]
    fn the_error_text_for_a_bad_string_is_the_python_clients() {
        assert_eq!(
            TargetError::NotMatrix.to_string(),
            "the target must be 'push', 'matrix' or 'matrix:<room>[:<thread>]'"
        );
    }
}
