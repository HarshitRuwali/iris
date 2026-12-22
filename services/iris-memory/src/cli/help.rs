//! The help of each command, as Python's `argparse` printed it at 80 columns.

pub const MAIN: &str = r#"usage: iris-memory [-h] [--db DB] [--no-semantic]
                   {profile,recall,remember,forget,episodes,log,summarise,distill,export,seed,import-hermes,sync,mcp} ...

Iris's own memory.

positional arguments:
  {profile,recall,remember,forget,episodes,log,summarise,distill,export,seed,import-hermes,sync,mcp}
    profile             print the always-loaded index
    recall              facts relevant to a query
    remember            save a fact
    forget              delete a fact by id
    episodes            recent or searched exchanges
    log                 record one exchange
    summarise           summarise a day with a model
    distill             extract durable facts from recent exchanges
    export              the memory as Markdown
    seed                the owner-stated facts in seed.json
    import-hermes       one-time seed from Hermes's notes (read-only)
    sync                push every active fact to the semantic index
    mcp                 the MCP server on stdio

options:
  -h, --help            show this help message and exit
  --db DB               the SQLite file (default IRIS_MEMORY_DB or the data
                        dir)
  --no-semantic         keyword search only
"#;
pub const PROFILE: &str = r#"usage: iris-memory profile [-h] [--scope {personal,work}]

options:
  -h, --help            show this help message and exit
  --scope {personal,work}
                        which scope to read (default personal; work content
                        never mixes in)
"#;
pub const RECALL: &str = r#"usage: iris-memory recall [-h] [--scope {personal,work}] [-k LIMIT] query

positional arguments:
  query

options:
  -h, --help            show this help message and exit
  --scope {personal,work}
                        which scope to read (default personal; work content
                        never mixes in)
  -k, --limit LIMIT     how many (default 5)
"#;
pub const REMEMBER: &str = r#"usage: iris-memory remember [-h]
                            --type {user,preference,project,device,reference}
                            --name NAME --description DESCRIPTION --body BODY
                            [--source SOURCE] [--scope {personal,work}]

options:
  -h, --help            show this help message and exit
  --type {user,preference,project,device,reference}
  --name NAME
  --description DESCRIPTION
                        one line
  --body BODY
  --source SOURCE
  --scope {personal,work}
                        which scope to save into; a work signal in the text
                        forces work (default personal; work content never
                        mixes in)
"#;
pub const FORGET: &str = r#"usage: iris-memory forget [-h] id

positional arguments:
  id

options:
  -h, --help  show this help message and exit
"#;
pub const EPISODES: &str = r#"usage: iris-memory episodes [-h] [-n COUNT] [--query QUERY] [--since SINCE]
                            [--scope {personal,work}]

options:
  -h, --help            show this help message and exit
  -n, --count COUNT     how many (default 10)
  --query QUERY         search instead of listing the latest
  --since SINCE         with --query: only exchanges after this ISO time
  --scope {personal,work}
                        which scope to read (default personal; work content
                        never mixes in)
"#;
pub const LOG: &str = r#"usage: iris-memory log [-h] --origin ORIGIN --said SAID [--reply REPLY]
                       [--actions ACTIONS] [--work]

options:
  -h, --help         show this help message and exit
  --origin ORIGIN    voice, matrix, skill:lamp, ...
  --said SAID
  --reply REPLY
  --actions ACTIONS  a JSON list
  --work             file it in the work scope
"#;
pub const SUMMARISE: &str = r#"usage: iris-memory summarise [-h] [--date DATE] [--force]
                             [--scope {personal,work,all}]

options:
  -h, --help            show this help message and exit
  --date DATE           YYYY-MM-DD, default yesterday
  --force               redo a day that has a summary
  --scope {personal,work,all}
                        which scope to summarise (default all; work content
                        never mixes in)
"#;
pub const DISTILL: &str = r#"usage: iris-memory distill [-h] [--since SINCE] [--dry-run]
                           [--scope {personal,work}]

options:
  -h, --help            show this help message and exit
  --since SINCE         ISO time, from the first exchange at or after it;
                        default where the last pass stopped
  --dry-run             show the operations, write nothing
  --scope {personal,work}
                        which scope to read and write (default personal; work
                        content never mixes in)
"#;
pub const EXPORT: &str = r#"usage: iris-memory export [-h] [--out OUT] [--all] [--scope {personal,work}]

options:
  -h, --help            show this help message and exit
  --out OUT             write this file (0600) instead of printing
  --all                 include superseded facts
  --scope {personal,work}
                        which scope to read (default personal; work content
                        never mixes in)
"#;
pub const SEED: &str = r#"usage: iris-memory seed [-h] [--apply] [--file FILE]

options:
  -h, --help   show this help message and exit
  --apply      write them (default: show the plan)
  --file FILE  another seed file
"#;
pub const IMPORT_HERMES: &str = r#"usage: iris-memory import-hermes [-h] [--apply] [--dir DIR]

options:
  -h, --help  show this help message and exit
  --apply     write them (default: show the plan)
  --dir DIR   Hermes's memories folder
"#;
pub const SYNC: &str = r#"usage: iris-memory sync [-h]

options:
  -h, --help  show this help message and exit
"#;
pub const MCP: &str = r#"usage: iris-memory mcp [-h]

options:
  -h, --help  show this help message and exit
"#;
