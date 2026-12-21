//! The help of each command, as Python's `argparse` printed it at 80 columns.

pub const MAIN: &str = r#"usage: iris-notify [-h] {tick,status,test,dry-run} ...

iris-notify: proactive notices, spoken when the owner is home and posted to
Matrix when he is away.

positional arguments:
  {tick,status,test,dry-run}
    tick                one pass over every source
    status              what is on and where a notice would go
    test                send one sample notice through the routing
    dry-run             a tick that writes nothing, with previews

options:
  -h, --help            show this help message and exit
"#;
pub const TICK: &str = r#"usage: iris-notify tick [-h]

options:
  -h, --help  show this help message and exit
"#;
pub const STATUS: &str = r#"usage: iris-notify status [-h] [--json]

options:
  -h, --help  show this help message and exit
  --json      print it as JSON
"#;
pub const TEST: &str = r#"usage: iris-notify test [-h] [--work] {meeting,alert,t3,wrap,weekly,speaker}

positional arguments:
  {meeting,alert,t3,wrap,weekly,speaker}

options:
  -h, --help            show this help message and exit
  --work                mark the sample as work content
"#;
pub const DRY_RUN: &str = r#"usage: iris-notify dry-run [-h]

options:
  -h, --help  show this help message and exit
"#;
