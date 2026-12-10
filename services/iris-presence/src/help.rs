//! The help text of each command, as Python's `argparse` printed it at 80 columns.

/// What `iris-presence -h` prints.
pub const MAIN_HELP: &str = "usage: iris-presence [-h] {tick,status,away,home,auto} ...\n\niris-presence: is the owner home, away or unknown, and what Iris does when\nthat changes.\n\npositional arguments:\n  {tick,status,away,home,auto}\n    tick                decide now (the timer runs this)\n    status              print the decision and the reason\n    away                manual override: away until it expires\n    home                'I'm back': clear the override, home now\n    auto                clear the override, decide from the signals\n\noptions:\n  -h, --help            show this help message and exit\n";
/// The usage line of the same, which an error prints.
pub const MAIN_USAGE: &str = "usage: iris-presence [-h] {tick,status,away,home,auto} ...";

/// What `iris-presence tick -h` prints.
pub const TICK_HELP: &str = "usage: iris-presence tick [-h] [--dry-run]\n\noptions:\n  -h, --help  show this help message and exit\n  --dry-run   decide and print, write nothing\n";
/// The usage line of the same, which an error prints.
pub const TICK_USAGE: &str = "usage: iris-presence tick [-h] [--dry-run]";

/// What `iris-presence status -h` prints.
pub const STATUS_HELP: &str = "usage: iris-presence status [-h] [--json]\n\noptions:\n  -h, --help  show this help message and exit\n  --json      print presence.json as is\n";
/// The usage line of the same, which an error prints.
pub const STATUS_USAGE: &str = "usage: iris-presence status [-h] [--json]";

/// What `iris-presence away -h` prints.
pub const AWAY_HELP: &str = "usage: iris-presence away [-h] [--until UNTIL] [--for FOR_DAYS] [{day,days}]\n\npositional arguments:\n  {day,days}      after --for N\n\noptions:\n  -h, --help      show this help message and exit\n  --until UNTIL   a date (YYYY-MM-DD [HH:MM]), a weekday or tomorrow\n  --for FOR_DAYS  N days from now\n";
/// The usage line of the same, which an error prints.
pub const AWAY_USAGE: &str =
    "usage: iris-presence away [-h] [--until UNTIL] [--for FOR_DAYS] [{day,days}]";

/// What `iris-presence home -h` prints.
pub const HOME_HELP: &str =
    "usage: iris-presence home [-h]\n\noptions:\n  -h, --help  show this help message and exit\n";
/// The usage line of the same, which an error prints.
pub const HOME_USAGE: &str = "usage: iris-presence home [-h]";

/// What `iris-presence auto -h` prints.
pub const AUTO_HELP: &str =
    "usage: iris-presence auto [-h]\n\noptions:\n  -h, --help  show this help message and exit\n";
/// The usage line of the same, which an error prints.
pub const AUTO_USAGE: &str = "usage: iris-presence auto [-h]";
