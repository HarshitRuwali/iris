//! Gochi line protocol. Each command is one newline-terminated line, as
//! defined in the firmware's `firmware/src/command.h` (read 2026-10-09):
//! `SHOW face <name>`, `SHOW text <string>`, `SHOW image <base64>`,
//! `SET mood <name>`, `GET state`, `GET fps`, `LIST faces`, `PING`, `SCAN i2c`.
//! `PLAY jingle <name>` and host-bound `EVENT shake|pickup` are additions Iris
//! needs (see docs/gochi-changes.md); they are not in the firmware yet.

/// A command sent to the Gochi display.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Command {
    /// Show a named face.
    ShowFace {
        /// Face name, for example `happy`.
        name: String,
    },
    /// Show a line of text.
    ShowText {
        /// Text to display.
        text: String,
    },
    /// Set the display mood.
    SetMood {
        /// Mood name.
        name: String,
    },
    /// Query the current view and expression.
    GetState,
    /// List all expression names.
    ListFaces,
    /// Liveness check.
    Ping,
}

impl Command {
    /// Encode the command as a single protocol line, including the trailing newline.
    pub fn to_line(&self) -> String {
        match self {
            Command::ShowFace { name } => format!("SHOW face {name}\n"),
            Command::ShowText { text } => format!("SHOW text {text}\n"),
            Command::SetMood { name } => format!("SET mood {name}\n"),
            Command::GetState => "GET state\n".to_string(),
            Command::ListFaces => "LIST faces\n".to_string(),
            Command::Ping => "PING\n".to_string(),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn show_face_line() {
        let cmd = Command::ShowFace {
            name: "happy".into(),
        };
        assert_eq!(cmd.to_line(), "SHOW face happy\n");
        assert_eq!(Command::Ping.to_line(), "PING\n");
    }

    #[test]
    fn verbs_match_command_h() {
        assert_eq!(
            Command::SetMood {
                name: "grumpy".into()
            }
            .to_line(),
            "SET mood grumpy\n"
        );
        assert_eq!(Command::GetState.to_line(), "GET state\n");
        assert_eq!(Command::ListFaces.to_line(), "LIST faces\n");
    }
}
