//! Running a command: the library calls, the JSON lines, the exit status and the hints.
//!
//! Every record on stdout is a JSON object with `"account"` and `"type"`. Errors never go to
//! stdout; they are one line on stderr (and sometimes a hint line), and the exit status says
//! which kind. The library keeps tokens, codes and the client secret out of every error, so
//! nothing printed here can hold one.

use crate::cli::{self, AuthMode, Command};
use crate::help;
use iris_core::atomic;
use iris_core::paths::Env;
use iris_google_access::calendar::{create_event_arguments, Calendar, Event, EventTime, NewEvent};
use iris_google_access::config::Config;
use iris_google_access::credentials::Credentials;
use iris_google_access::error::{Error, FileProblem, SignInProblem};
use iris_google_access::gmail::Gmail;
use iris_google_access::mcp::{is_allowed, McpClient};
use iris_google_access::oauth::{parse_redirect, Loopback, Redirect, SignIn, PASTE_REDIRECT_URI};
use iris_google_access::scope::{scopes_for_tool, short, split, TokenKind, TASKS_READONLY};
use iris_google_access::store::{default_root, Account, ClientSecret, Token};
use iris_google_access::tasks::{create_task_arguments, due_utc, NewTask, Task, Tasks};
use iris_google_access::time::now_unix;
use iris_google_access::zone::{task_zone, DEFAULT_LOCALTIME, DEFAULT_ZONEINFO};
use serde_json::{json, Map, Value};
use std::io::{BufRead, Read, Write};
use std::path::{Path, PathBuf};
use std::time::Duration;

/// Everything went as asked.
pub const EXIT_OK: u8 = 0;
/// Something failed: the network, the server, a tool.
pub const EXIT_FAILED: u8 = 1;
/// The command line is wrong.
pub const EXIT_USAGE: u8 = 2;
/// A file or a scope is missing; sign in or set up.
pub const EXIT_NOT_SET_UP: u8 = 3;
/// A safety rule refused: a scope, a tool, a file mode, a URL, a state mismatch.
pub const EXIT_REFUSED: u8 = 4;
/// An approval or a policy stands in the way.
pub const EXIT_APPROVAL: u8 = 5;
/// Google answered with an HTTP or OAuth error.
pub const EXIT_GOOGLE: u8 = 6;

/// How long `auth --listen` waits for the redirect.
const SIGN_IN_TIMEOUT: Duration = Duration::from_secs(600);

/// The tools of the Gmail server and of the Calendar server that this program calls.
const GMAIL_TOOLS: [&str; 4] = ["search_threads", "get_thread", "get_message", "list_labels"];
const CALENDAR_TOOLS: [&str; 5] = [
    "list_calendars",
    "list_events",
    "get_event",
    "search_events",
    "create_event",
];

const TASKS_TOOLS: [&str; 6] = [
    "list_task_lists",
    "list_tasks",
    "get_task",
    "create_task",
    "complete_task",
    "uncomplete_task",
];

/// Why a command did not finish.
enum Failure {
    Google(Error),
    /// stdout is closed.
    Output,
}

impl From<Error> for Failure {
    fn from(error: Error) -> Failure {
        Failure::Google(error)
    }
}

/// The exit status for an error.
fn exit_code(error: &Error) -> u8 {
    match error {
        Error::Input(_) => EXIT_USAGE,
        Error::File {
            problem: FileProblem::Missing,
            ..
        }
        | Error::ScopeMissing { .. } => EXIT_NOT_SET_UP,
        Error::File {
            problem: FileProblem::TooOpen(_),
            ..
        }
        | Error::Scope(_)
        | Error::Config(_)
        | Error::Refused { .. }
        | Error::DuplicateCheckUnavailable { .. }
        | Error::SignIn(SignInProblem::StateMismatch | SignInProblem::StateMissing) => EXIT_REFUSED,
        Error::NeedsApproval(_) => EXIT_APPROVAL,
        Error::Tool {
            reason: Some(reason),
            ..
        } if reason == "UserDeniedAction" || reason == "AdminPolicyBlock" => EXIT_APPROVAL,
        Error::Http { .. }
        | Error::Unauthorized { .. }
        | Error::SignIn(SignInProblem::Denied(_)) => EXIT_GOOGLE,
        _ => EXIT_FAILED,
    }
}

/// A second line that says what to do about an error, when there is something to say.
fn hint(error: &Error, account: &str) -> Option<String> {
    match error {
        Error::File {
            path,
            problem: FileProblem::Missing,
        } => {
            let name = path.file_name()?.to_string_lossy().into_owned();
            Some(match name.as_str() {
                "client_secret.json" => format!(
                    "copy the Desktop client's JSON to {} with mode 0600 (README, step 5)",
                    path.display()
                ),
                "write.json" => format!(
                    "sign in the write token first: iris-google auth --account {account} --write --listen PORT"
                ),
                _ => format!("sign in first: iris-google auth --account {account} --listen PORT"),
            })
        }
        Error::Http { class, status, .. } if class == "invalid_grant" => Some(format!(
            "the refresh token was revoked or expired ({status}); sign in again: iris-google auth --account {account} --listen PORT"
        )),
        Error::Http { class, .. } if class.contains("SERVICE_DISABLED") || class.contains("ACCESS_NOT_CONFIGURED") => {
            Some("enable the Gmail MCP, Calendar MCP and Tasks MCP APIs in the Cloud project of this account's OAuth client (README, step 3)".to_owned())
        }
        Error::ScopeMissing { kind, .. } => {
            let write = if *kind == TokenKind::Write { " --write" } else { "" };
            Some(format!(
                "this token does not hold that scope (it was not granted, or was added after the sign-in); sign in again to grant it: iris-google auth --account {account}{write} --listen PORT"
            ))
        }
        Error::Http {
            status: 401 | 403 | 404,
            ..
        } => {
            Some("Google's pages do not say whether consumer @gmail.com accounts are served by the hosted MCP servers; the status above is what the server answered".to_owned())
        }
        Error::Unauthorized { .. } => Some(format!(
            "sign in again: iris-google auth --account {account} --listen PORT"
        )),
        _ => None,
    }
}

/// The settings: Google's endpoints, with the `IRIS_GOOGLE_*` overrides applied and checked.
fn config_from(env: &Env) -> Result<Config, Error> {
    let mut config = Config::default();
    for (variable, target) in [
        ("IRIS_GOOGLE_AUTH_URL", &mut config.auth_url),
        ("IRIS_GOOGLE_TOKEN_URL", &mut config.token_url),
        ("IRIS_GOOGLE_GMAIL_URL", &mut config.gmail_mcp_url),
        ("IRIS_GOOGLE_CALENDAR_URL", &mut config.calendar_mcp_url),
        ("IRIS_GOOGLE_TASKS_URL", &mut config.tasks_mcp_url),
    ] {
        if let Some(value) = env.get(variable) {
            let text = value
                .to_str()
                .ok_or_else(|| Error::Config(format!("{variable} is not valid UTF-8")))?;
            *target = text.to_owned();
        }
    }
    config.validate()?;
    Ok(config)
}

/// A record with the fields of `fields` plus `account` and `type`.
fn record(account: &str, kind: &str, fields: Value) -> Value {
    let mut map = match fields {
        Value::Object(map) => map,
        _ => Map::new(),
    };
    map.insert("account".to_owned(), json!(account));
    map.insert("type".to_owned(), json!(kind));
    Value::Object(map)
}

fn error_json(error: &Error) -> Value {
    json!({ "class": error.class(), "status": error.http_status(), "detail": error.to_string() })
}

fn scopes_of(scope: &str) -> Vec<String> {
    split(scope).iter().map(|s| short(s).to_owned()).collect()
}

fn time_json(time: &Option<EventTime>) -> Value {
    match time {
        Some(t) => json!({ "date_time": t.date_time, "date": t.date, "time_zone": t.time_zone }),
        None => Value::Null,
    }
}

fn event_json(event: &Event) -> Value {
    json!({
        "id": event.id,
        "summary": event.summary,
        "status": event.status,
        "location": event.location,
        "start": time_json(&event.start),
        "end": time_json(&event.end),
        "link": event.html_link,
    })
}

fn task_json(task: &Task) -> Value {
    json!({
        "id": task.id,
        "title": task.title,
        "notes": task.description,
        "completed": task.completed,
        "deleted": task.deleted,
        "scheduled_date": task.scheduled_date,
        "scheduled_time": task.scheduled_time,
        "time_zone": task.time_zone,
        "deadline_date": task.deadline_date,
        "list": task.task_list_id,
        "recurring": task.recurring,
        "link": task.link,
    })
}

struct Ctx<'a> {
    config: Config,
    root: PathBuf,
    /// The link that names the system zone, and the directory of zone files.
    localtime: PathBuf,
    zoneinfo: PathBuf,
    stdin: &'a mut dyn BufRead,
    out: &'a mut dyn Write,
    err: &'a mut dyn Write,
}

impl Ctx<'_> {
    fn emit(&mut self, value: &Value) -> Result<(), Failure> {
        writeln!(self.out, "{value}")
            .and_then(|()| self.out.flush())
            .map_err(|_| Failure::Output)
    }

    fn note(&mut self, text: &str) {
        let _ = writeln!(self.err, "{text}");
    }

    fn account(&self, name: &str) -> Result<Account, Error> {
        Account::open(&self.root, name)
    }

    fn credentials(&self, account: &Account, kind: TokenKind) -> Result<Credentials, Error> {
        Credentials::load(account.clone(), kind, self.config.clone())
    }

    fn gmail(&self, account: &Account, kind: TokenKind) -> Result<Gmail<Credentials>, Error> {
        let auth = self.credentials(account, kind)?;
        Ok(Gmail::new(McpClient::new(
            &self.config,
            &self.config.gmail_mcp_url,
            auth,
        )?))
    }

    fn calendar(&self, account: &Account, kind: TokenKind) -> Result<Calendar<Credentials>, Error> {
        let auth = self.credentials(account, kind)?;
        Ok(Calendar::new(McpClient::new(
            &self.config,
            &self.config.calendar_mcp_url,
            auth,
        )?))
    }

    fn tasks(&self, account: &Account, kind: TokenKind) -> Result<Tasks<Credentials>, Error> {
        let auth = self.credentials(account, kind)?;
        Ok(Tasks::new(McpClient::new(
            &self.config,
            &self.config.tasks_mcp_url,
            auth,
        )?))
    }
}

/// Run the command line `args` and return the exit status.
pub fn execute(
    args: &[String],
    env: &Env,
    stdin: &mut dyn BufRead,
    out: &mut dyn Write,
    err: &mut dyn Write,
) -> u8 {
    let command = match cli::parse(args) {
        Ok(Command::Help) => {
            let _ = write!(out, "{}", help::help());
            return EXIT_OK;
        }
        Ok(command) => command,
        Err(message) => {
            let _ = write!(err, "iris-google: {message}\n{}", help::USAGE);
            return EXIT_USAGE;
        }
    };
    let account_name = account_of(&command).to_owned();
    let setup = config_from(env).and_then(|config| Ok((config, default_root(env)?)));
    let (config, root) = match setup {
        Ok(pair) => pair,
        Err(error) => {
            let _ = writeln!(err, "iris-google: {error}");
            return exit_code(&error);
        }
    };
    let path_of = |variable: &str, default: &str| {
        env.get(variable)
            .map_or_else(|| PathBuf::from(default), PathBuf::from)
    };
    let mut ctx = Ctx {
        config,
        root,
        localtime: path_of("IRIS_GOOGLE_LOCALTIME", DEFAULT_LOCALTIME),
        zoneinfo: path_of("IRIS_GOOGLE_ZONEINFO", DEFAULT_ZONEINFO),
        stdin,
        out,
        err,
    };
    match dispatch(&mut ctx, &command) {
        Ok(()) => EXIT_OK,
        Err(Failure::Output) => EXIT_FAILED,
        Err(Failure::Google(error)) => {
            ctx.note(&format!("iris-google: {error}"));
            if let Some(line) = hint(&error, &account_name) {
                ctx.note(&format!("iris-google: {line}"));
            }
            exit_code(&error)
        }
    }
}

fn account_of(command: &Command) -> &str {
    match command {
        Command::Help => "",
        Command::Auth { account, .. }
        | Command::Check { account }
        | Command::Tools { account }
        | Command::GmailSearch { account, .. }
        | Command::GmailRaw { account, .. }
        | Command::GmailLabels { account }
        | Command::CalendarEvents { account, .. }
        | Command::CalendarCreate { account, .. }
        | Command::TasksLists { account }
        | Command::TasksList { account, .. }
        | Command::TasksAdd { account, .. }
        | Command::TasksDone { account, .. }
        | Command::TasksUndone { account, .. } => account,
    }
}

fn dispatch(ctx: &mut Ctx, command: &Command) -> Result<(), Failure> {
    match command {
        Command::Help => Ok(()),
        Command::Auth {
            account,
            write,
            mode,
        } => auth(ctx, account, *write, mode),
        Command::Check { account } => check(ctx, account),
        Command::Tools { account } => tools(ctx, account),
        Command::GmailSearch {
            account,
            query,
            max,
        } => gmail_search(ctx, account, query, *max),
        Command::GmailRaw { account, id, out } => gmail_raw(ctx, account, id, out.as_deref()),
        Command::GmailLabels { account } => gmail_labels(ctx, account),
        Command::CalendarEvents {
            account,
            from,
            to,
            calendar,
        } => calendar_events(ctx, account, from, to, calendar.as_deref()),
        Command::CalendarCreate {
            account,
            title,
            start,
            end,
            description,
            calendar,
            dry_run,
        } => {
            let new = NewEvent {
                title: title.clone(),
                start: start.clone(),
                end: end.clone(),
                description: description.clone(),
                calendar: calendar.clone(),
                attendees: Vec::new(),
            };
            calendar_create(ctx, account, &new, *dry_run)
        }
        Command::TasksLists { account } => tasks_lists(ctx, account),
        Command::TasksList {
            account,
            list,
            due_by,
            show_completed,
        } => tasks_list(
            ctx,
            account,
            list.as_deref(),
            due_by.as_deref(),
            *show_completed,
        ),
        Command::TasksAdd {
            account,
            title,
            notes,
            due,
            list,
            time_zone,
            dry_run,
        } => {
            let new = NewTask {
                title: title.clone(),
                notes: notes.clone(),
                due: due.clone(),
                list: list.clone(),
                time_zone: time_zone.clone(),
                zoneinfo: None,
            };
            tasks_add(ctx, account, &new, *dry_run)
        }
        Command::TasksDone { account, id } => tasks_tick(ctx, account, id, true),
        Command::TasksUndone { account, id } => tasks_tick(ctx, account, id, false),
    }
}

fn read_line(stdin: &mut dyn BufRead) -> Result<String, Error> {
    let mut line = String::new();
    (&mut *stdin)
        .take(8192)
        .read_line(&mut line)
        .map_err(|_| Error::Input("cannot read the redirect from stdin".to_owned()))?;
    Ok(line)
}

/// Start a sign-in of `kind`: bind the loopback listener for `--listen`, or use the paste address.
fn begin_sign_in(
    client: &ClientSecret,
    config: &Config,
    kind: TokenKind,
    mode: &AuthMode,
) -> Result<(SignIn, Option<Loopback>), Error> {
    match mode {
        AuthMode::Listen(port) => {
            let listener = Loopback::bind(*port)?;
            let sign_in = SignIn::start(client, config, kind, &listener.redirect_uri())?;
            Ok((sign_in, Some(listener)))
        }
        AuthMode::Paste => Ok((
            SignIn::start(client, config, kind, PASTE_REDIRECT_URI)?,
            None,
        )),
    }
}

/// Wait for the redirect on the listener, or read the pasted address from stdin.
fn receive_redirect(
    ctx: &mut Ctx,
    sign_in: &SignIn,
    listener: Option<Loopback>,
) -> Result<Redirect, Error> {
    let Some(listener) = listener else {
        ctx.note("open the url above in a browser and approve. The browser then lands on a page that cannot connect; copy that page's whole address, paste it here and press Enter:");
        return parse_redirect(&read_line(ctx.stdin)?);
    };
    let port = listener.port();
    ctx.note(&format!(
        "open the url above in a browser and approve. If the browser is on another machine, first run:\n  ssh -L {port}:127.0.0.1:{port} <this machine>\nwaiting up to ten minutes for the redirect on 127.0.0.1:{port} ..."
    ));
    listener.wait(sign_in.state(), SIGN_IN_TIMEOUT)
}

fn auth(ctx: &mut Ctx, name: &str, write: bool, mode: &AuthMode) -> Result<(), Failure> {
    let account = ctx.account(name)?;
    let client = ClientSecret::load(&account)?;
    let kind = if write {
        TokenKind::Write
    } else {
        TokenKind::Read
    };
    let (sign_in, listener) = begin_sign_in(&client, &ctx.config, kind, mode)?;
    if write {
        ctx.note(
            "this stores the WRITE token: it can create calendar events and read nothing else",
        );
    }
    ctx.emit(&record(
        name,
        "auth_url",
        json!({ "kind": kind.label(), "url": sign_in.url(), "redirect_uri": sign_in.redirect_uri() }),
    ))?;
    let redirect = receive_redirect(ctx, &sign_in, listener)?;
    let token = sign_in.finish(&redirect, &client, &ctx.config, &account)?;
    let expires_in = token.expires_at as i64 - now_unix() as i64;
    ctx.emit(&record(
        name,
        "signed_in",
        json!({
            "kind": kind.label(),
            "scopes": scopes_of(&token.scope),
            "path": account.token_path(kind).display().to_string(),
            "expires_in": expires_in,
        }),
    ))
}

/// Call each server the read token can reach and print one `check` record per server (counts
/// only). Returns the first failure of Gmail or Calendar, so the caller can end with its exit
/// status. Tasks is optional: its failure is printed with `"warning": true` and one line on
/// stderr, and does not count, so a broken Tasks setup never makes Gmail and Calendar look
/// unavailable.
fn check_servers(
    ctx: &mut Ctx,
    account: &Account,
    name: &str,
    with_tasks: bool,
) -> Result<Option<Error>, Failure> {
    let mut failure: Option<Error> = None;
    let gmail = ctx
        .gmail(account, TokenKind::Read)
        .and_then(|mut g| g.labels());
    let calendar = ctx
        .calendar(account, TokenKind::Read)
        .and_then(|mut c| c.calendars());
    let mut results = vec![
        (
            "gmail",
            ctx.config.gmail_mcp_url.clone(),
            "labels",
            gmail.map(|l| l.len()),
        ),
        (
            "calendar",
            ctx.config.calendar_mcp_url.clone(),
            "calendars",
            calendar.map(|c| c.len()),
        ),
    ];
    // a read token that predates tasks.readonly is reported, not skipped silently
    let lists = if with_tasks {
        ctx.tasks(account, TokenKind::Read)
            .and_then(|mut t| t.lists())
            .map(|l| l.lists.len())
    } else {
        Err(Error::ScopeMissing {
            tool: "list_task_lists".to_owned(),
            kind: TokenKind::Read,
            needs: scopes_for_tool("list_task_lists")
                .iter()
                .map(|s| (*s).to_owned())
                .collect(),
        })
    };
    results.push((
        "tasks",
        ctx.config.tasks_mcp_url.clone(),
        "task_lists",
        lists,
    ));
    for (service, endpoint, noun, result) in results {
        match result {
            Ok(count) => ctx.emit(&record(
                name,
                "check",
                json!({ "service": service, "endpoint": endpoint, "ok": true, noun: count }),
            ))?,
            Err(error) => {
                let optional = service == "tasks";
                ctx.emit(&record(
                    name,
                    "check",
                    json!({ "service": service, "endpoint": endpoint, "ok": false, "warning": optional, "error": error_json(&error) }),
                ))?;
                if optional {
                    ctx.note(&format!(
                        "iris-google: warning: tasks is not working (Gmail and Calendar are unaffected): {error}"
                    ));
                    if let Some(line) = hint(&error, name) {
                        ctx.note(&format!("iris-google: {line}"));
                    }
                } else {
                    failure.get_or_insert(error);
                }
            }
        }
    }
    Ok(failure)
}

fn check(ctx: &mut Ctx, name: &str) -> Result<(), Failure> {
    let account = ctx.account(name)?;
    let mut failure: Option<Error> = None;
    let mut read_ok = false;
    let mut read_has_tasks = false;
    let mut any = false;
    for kind in [TokenKind::Read, TokenKind::Write] {
        if !account.has_token(kind) {
            continue;
        }
        any = true;
        match Token::load(&account, kind) {
            Ok(token) => {
                read_ok |= kind == TokenKind::Read;
                read_has_tasks |=
                    kind == TokenKind::Read && split(&token.scope).contains(&TASKS_READONLY);
                let expires_in = token.expires_at as i64 - now_unix() as i64;
                ctx.emit(&record(
                    name,
                    "token",
                    json!({ "kind": kind.label(), "ok": true, "scopes": scopes_of(&token.scope), "expires_in": expires_in }),
                ))?;
            }
            Err(error) => {
                ctx.emit(&record(
                    name,
                    "token",
                    json!({ "kind": kind.label(), "ok": false, "error": error_json(&error) }),
                ))?;
                failure.get_or_insert(error);
            }
        }
    }
    if !any {
        return Err(Error::File {
            path: account.token_path(TokenKind::Read),
            problem: FileProblem::Missing,
        }
        .into());
    }
    if !account.has_token(TokenKind::Read) {
        // only a write token: it reads nothing, so every read command would fail
        let error = Error::File {
            path: account.token_path(TokenKind::Read),
            problem: FileProblem::Missing,
        };
        ctx.emit(&record(
            name,
            "token",
            json!({ "kind": TokenKind::Read.label(), "ok": false, "error": error_json(&error) }),
        ))?;
        failure.get_or_insert(error);
    }
    if read_ok {
        let found = check_servers(ctx, &account, name, read_has_tasks)?;
        if failure.is_none() {
            failure = found;
        }
    }
    failure.map_or(Ok(()), |error| Err(error.into()))
}

fn tools(ctx: &mut Ctx, name: &str) -> Result<(), Failure> {
    let account = ctx.account(name)?;
    let kind = if account.has_token(TokenKind::Read) {
        TokenKind::Read
    } else {
        TokenKind::Write
    };
    let mut failure: Option<Error> = None;
    let services = [
        ("gmail", ctx.config.gmail_mcp_url.clone(), &GMAIL_TOOLS[..]),
        (
            "calendar",
            ctx.config.calendar_mcp_url.clone(),
            &CALENDAR_TOOLS[..],
        ),
        ("tasks", ctx.config.tasks_mcp_url.clone(), &TASKS_TOOLS[..]),
    ];
    for (service, endpoint, ours) in services {
        let listed = ctx
            .credentials(&account, kind)
            .and_then(|auth| McpClient::new(&ctx.config, &endpoint, auth))
            .and_then(|mut mcp| mcp.list_tools());
        let listed = match listed {
            Ok(listed) => listed,
            Err(error) => {
                ctx.emit(&record(
                    name,
                    "tools",
                    json!({ "service": service, "endpoint": endpoint, "ok": false, "error": error_json(&error) }),
                ))?;
                failure.get_or_insert(error);
                continue;
            }
        };
        let mut refused = 0;
        for tool in &listed {
            let (read, write) = (
                is_allowed(TokenKind::Read, &tool.name),
                is_allowed(TokenKind::Write, &tool.name),
            );
            refused += usize::from(!read && !write);
            ctx.emit(&record(
                name,
                "tool",
                json!({
                    "service": service, "name": tool.name, "offered": true,
                    "read_only_hint": tool.read_only,
                    "read_allowed": read, "write_allowed": write, "refused": !read && !write,
                }),
            ))?;
        }
        for tool in ours
            .iter()
            .filter(|t| !listed.iter().any(|l| l.name == **t))
        {
            ctx.emit(&record(
                name,
                "tool",
                json!({
                    "service": service, "name": tool, "offered": false,
                    "read_allowed": is_allowed(TokenKind::Read, tool),
                    "write_allowed": is_allowed(TokenKind::Write, tool), "refused": false,
                }),
            ))?;
        }
        ctx.emit(&record(
            name,
            "tools",
            json!({ "service": service, "endpoint": endpoint, "ok": true, "offered": listed.len(), "refused": refused }),
        ))?;
    }
    failure.map_or(Ok(()), |error| Err(error.into()))
}

fn gmail_search(ctx: &mut Ctx, name: &str, query: &str, max: usize) -> Result<(), Failure> {
    let account = ctx.account(name)?;
    let found = ctx.gmail(&account, TokenKind::Read)?.search(query, max)?;
    for thread in &found.threads {
        let messages: Vec<Value> = thread
            .messages
            .iter()
            .map(|m| {
                json!({
                    "id": m.id, "subject": m.subject, "snippet": m.snippet, "sender": m.sender,
                    "date": m.date, "labels": m.label_ids,
                })
            })
            .collect();
        ctx.emit(&record(
            name,
            "thread",
            json!({ "id": thread.id, "message_count": thread.message_count, "messages": messages }),
        ))?;
    }
    let omitted: Vec<Value> = found
        .omitted
        .iter()
        .map(|o| json!({ "reason": o.reason, "count": o.count }))
        .collect();
    ctx.emit(&record(
        name,
        "search",
        json!({ "count": found.threads.len(), "omitted_by_server": omitted }),
    ))
}

fn gmail_raw(ctx: &mut Ctx, name: &str, id: &str, out: Option<&str>) -> Result<(), Failure> {
    let account = ctx.account(name)?;
    let bytes = ctx.gmail(&account, TokenKind::Read)?.message_raw(id)?;
    match out {
        Some(path) => {
            atomic::write_private(Path::new(path), &bytes).map_err(|e| Error::File {
                path: PathBuf::from(path),
                problem: FileProblem::Io(e.kind()),
            })?;
            ctx.emit(&record(
                name,
                "raw",
                json!({ "id": id, "bytes": bytes.len(), "path": path }),
            ))
        }
        None => ctx
            .out
            .write_all(&bytes)
            .and_then(|()| ctx.out.flush())
            .map_err(|_| Failure::Output),
    }
}

fn gmail_labels(ctx: &mut Ctx, name: &str) -> Result<(), Failure> {
    let account = ctx.account(name)?;
    let labels = ctx.gmail(&account, TokenKind::Read)?.labels()?;
    for label in &labels {
        ctx.emit(&record(
            name,
            "label",
            json!({ "id": label.id, "name": label.name, "kind": label.kind }),
        ))?;
    }
    ctx.emit(&record(name, "labels", json!({ "count": labels.len() })))
}

fn calendar_events(
    ctx: &mut Ctx,
    name: &str,
    from: &str,
    to: &str,
    calendar: Option<&str>,
) -> Result<(), Failure> {
    let account = ctx.account(name)?;
    let events = ctx
        .calendar(&account, TokenKind::Read)?
        .events(calendar, from, to)?;
    let calendar_id = calendar.unwrap_or("primary");
    for event in &events {
        let mut fields = event_json(event);
        fields["calendar"] = json!(calendar_id);
        ctx.emit(&record(name, "event", fields))?;
    }
    ctx.emit(&record(
        name,
        "events",
        json!({ "count": events.len(), "calendar": calendar_id }),
    ))
}

fn calendar_create(
    ctx: &mut Ctx,
    name: &str,
    new: &NewEvent,
    dry_run: bool,
) -> Result<(), Failure> {
    if dry_run {
        let arguments = create_event_arguments(new)?;
        return ctx.emit(&record(
            name,
            "dry_run",
            json!({
                "tool": "create_event",
                "token": "write",
                "arguments": arguments,
                "first": "search_events on the primary calendar for the same title and start; nothing is created if one is found",
            }),
        ));
    }
    let account = ctx.account(name)?;
    let created = ctx
        .calendar(&account, TokenKind::Write)?
        .create_event(new)?;
    let kind = if created.existed {
        "event_exists"
    } else {
        "event_created"
    };
    ctx.emit(&record(
        name,
        kind,
        json!({ "event": event_json(&created.event) }),
    ))
}

fn tasks_lists(ctx: &mut Ctx, name: &str) -> Result<(), Failure> {
    let account = ctx.account(name)?;
    let found = ctx.tasks(&account, TokenKind::Read)?.lists()?;
    for list in &found.lists {
        ctx.emit(&record(
            name,
            "task_list",
            json!({ "id": list.id, "title": list.title }),
        ))?;
    }
    ctx.emit(&record(
        name,
        "task_lists",
        json!({ "count": found.lists.len(), "more_than_returned": found.has_more }),
    ))
}

fn tasks_list(
    ctx: &mut Ctx,
    name: &str,
    list: Option<&str>,
    due_by: Option<&str>,
    show_completed: bool,
) -> Result<(), Failure> {
    let account = ctx.account(name)?;
    let found = ctx
        .tasks(&account, TokenKind::Read)?
        .list(list, due_by, show_completed)?;
    for task in &found.tasks {
        ctx.emit(&record(name, "task", task_json(task)))?;
    }
    ctx.emit(&record(
        name,
        "tasks",
        json!({ "count": found.tasks.len(), "more_than_returned": found.has_more, "list": list, "due_by": due_by, "show_completed": show_completed }),
    ))
}

/// `new.time_zone` is the zone asked for; the zone the task is saved in is worked out here, with
/// the offset of `new.due` checked against it.
fn tasks_add(ctx: &mut Ctx, name: &str, new: &NewTask, dry_run: bool) -> Result<(), Failure> {
    let zone = task_zone(
        &new.due,
        new.time_zone.as_deref(),
        &ctx.localtime,
        &ctx.zoneinfo,
    )?;
    let new = &NewTask {
        time_zone: zone,
        zoneinfo: Some(ctx.zoneinfo.clone()),
        ..new.clone()
    };
    let instant = due_utc(new)?;
    if dry_run {
        let arguments = create_task_arguments(new)?;
        return ctx.emit(&record(
            name,
            "dry_run",
            json!({
                "tool": "create_task",
                "token": "write",
                "due_utc": instant,
                "arguments": arguments,
                "first": "list_tasks for open tasks of the list around that day; nothing is created if one has the same title and moment",
            }),
        ));
    }
    let account = ctx.account(name)?;
    let created = ctx.tasks(&account, TokenKind::Write)?.create(new)?;
    let kind = if created.existed {
        "task_exists"
    } else {
        "task_created"
    };
    ctx.emit(&record(
        name,
        kind,
        json!({ "task": task_json(&created.task), "due_utc": instant }),
    ))
}

fn tasks_tick(ctx: &mut Ctx, name: &str, id: &str, done: bool) -> Result<(), Failure> {
    let account = ctx.account(name)?;
    let mut tasks = ctx.tasks(&account, TokenKind::Write)?;
    let (task, kind) = if done {
        (tasks.complete(id)?, "task_done")
    } else {
        (tasks.uncomplete(id)?, "task_undone")
    };
    ctx.emit(&record(name, kind, json!({ "task": task_json(&task) })))
}

#[cfg(test)]
mod tests {
    use super::{config_from, exit_code, hint, record};
    use iris_core::paths::Env;
    use iris_google_access::error::{Error, FileProblem, SignInProblem};
    use iris_google_access::scope::TokenKind;
    use serde_json::json;
    use std::path::PathBuf;

    #[test]
    fn a_record_carries_the_account_and_the_type() {
        let value = record("work", "label", json!({"id": "INBOX"}));
        assert_eq!(value["account"], "work");
        assert_eq!(value["type"], "label");
        assert_eq!(value["id"], "INBOX");
    }

    #[test]
    fn exit_codes_by_kind_of_error() {
        let missing = Error::File {
            path: PathBuf::from("/x/read.json"),
            problem: FileProblem::Missing,
        };
        let open = Error::File {
            path: PathBuf::from("/x/read.json"),
            problem: FileProblem::TooOpen(0o644),
        };
        assert_eq!(exit_code(&missing), super::EXIT_NOT_SET_UP);
        assert_eq!(exit_code(&open), super::EXIT_REFUSED);
        assert_eq!(exit_code(&Error::Input("x".into())), super::EXIT_USAGE);
        assert_eq!(
            exit_code(&Error::Refused {
                tool: "t".into(),
                kind: TokenKind::Read
            }),
            super::EXIT_REFUSED
        );
        assert_eq!(
            exit_code(&Error::NeedsApproval("x".into())),
            super::EXIT_APPROVAL
        );
        assert_eq!(
            exit_code(&Error::SignIn(SignInProblem::StateMismatch)),
            super::EXIT_REFUSED
        );
        assert_eq!(
            exit_code(&Error::SignIn(SignInProblem::Timeout)),
            super::EXIT_FAILED
        );
        let http = Error::Http {
            status: 403,
            host: "h".into(),
            class: String::new(),
            message: String::new(),
        };
        assert_eq!(exit_code(&http), super::EXIT_GOOGLE);
        assert_eq!(exit_code(&Error::Protocol("x".into())), super::EXIT_FAILED);
    }

    #[test]
    fn hints_name_the_next_step() {
        let client = Error::File {
            path: PathBuf::from("/c/personal/client_secret.json"),
            problem: FileProblem::Missing,
        };
        assert!(hint(&client, "personal")
            .unwrap()
            .contains("client_secret.json"));
        let token = Error::File {
            path: PathBuf::from("/c/personal/write.json"),
            problem: FileProblem::Missing,
        };
        assert!(hint(&token, "personal").unwrap().contains("--write"));
        let grant = Error::Http {
            status: 400,
            host: "h".into(),
            class: "invalid_grant".into(),
            message: String::new(),
        };
        assert!(hint(&grant, "work").unwrap().contains("--account work"));
        let missing = |tool: &str| Error::ScopeMissing {
            tool: tool.into(),
            kind: if tool == "create_task" {
                TokenKind::Write
            } else {
                TokenKind::Read
            },
            needs: vec!["https://www.googleapis.com/auth/tasks".into()],
        };
        let write = hint(&missing("create_task"), "work").unwrap();
        assert!(write.contains("auth --account work --write"), "{write}");
        let read = hint(&missing("list_tasks"), "work").unwrap();
        assert!(read.contains("auth --account work --listen"), "{read}");
        assert_eq!(exit_code(&missing("create_task")), super::EXIT_NOT_SET_UP);
        assert!(hint(&Error::Protocol("x".into()), "p").is_none());
    }

    #[test]
    fn the_endpoint_overrides_are_applied_and_checked() {
        let env = Env::from_pairs([("IRIS_GOOGLE_GMAIL_URL", "http://127.0.0.1:9/mcp")], None);
        assert_eq!(
            config_from(&env).unwrap().gmail_mcp_url,
            "http://127.0.0.1:9/mcp"
        );
        let bad = Env::from_pairs(
            [("IRIS_GOOGLE_TOKEN_URL", "https://example.com/token")],
            None,
        );
        assert!(config_from(&bad).is_err());
        let plain = Env::from_pairs(Vec::<(&str, &str)>::new(), None);
        assert!(config_from(&plain)
            .unwrap()
            .calendar_mcp_url
            .ends_with("/mcp/v1"));
    }
}
