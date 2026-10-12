//! Core types shared across the Iris workspace.

use std::fmt;

/// Crate version, taken from the workspace package version.
pub const VERSION: &str = env!("CARGO_PKG_VERSION");

/// Action tier used by the Iris policy layer, from least to most risky.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum Tier {
    /// Read-only observation.
    Observe,
    /// Changes that can be undone.
    Reversible,
    /// Changes with real side effects that need care.
    Impactful,
    /// Changes that cannot be undone.
    Irreversible,
    /// Actions that are never allowed.
    Never,
}

impl fmt::Display for Tier {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let name = match self {
            Tier::Observe => "observe",
            Tier::Reversible => "reversible",
            Tier::Impactful => "impactful",
            Tier::Irreversible => "irreversible",
            Tier::Never => "never",
        };
        f.write_str(name)
    }
}

/// Identifier of a known person (for example, a speaker-id label).
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct PersonId(pub String);

impl fmt::Display for PersonId {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tier_display_is_lowercase_name() {
        assert_eq!(Tier::Observe.to_string(), "observe");
        assert_eq!(Tier::Never.to_string(), "never");
        assert!(!VERSION.is_empty());
    }
}
