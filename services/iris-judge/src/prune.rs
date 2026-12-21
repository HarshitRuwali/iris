//! `iris-judge prune`: disk safety for the room log, then the judge's logs trimmed. Counts and
//! sizes only are printed, never text.

use std::ffi::CString;
use std::fs;
use std::io::Write;
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::OpenOptionsExt;
use std::path::Path;

use iris_core::paths::Env;
use serde_json::Value;

use crate::config::{env_float, Config, Paths};
use crate::files::parse_line;
use crate::pyfmt::{complain, general, os_error, say, warn};
use crate::time::{now_ms, utc_day, DAY_MS};

const GB: f64 = 1_073_741_824.0;

/// A day directory's name.
fn is_day(name: &str) -> bool {
    name.len() == 10
        && name.bytes().enumerate().all(|(i, b)| match i {
            4 | 7 => b == b'-',
            _ => b.is_ascii_digit(),
        })
}

/// (files, bytes) under `path`, symlinks not followed.
fn tree_stats(path: &Path) -> (u64, u64) {
    let (mut files, mut size) = (0, 0);
    let mut folders = vec![path.to_path_buf()];
    while let Some(folder) = folders.pop() {
        let Ok(entries) = fs::read_dir(&folder) else {
            continue;
        };
        for entry in entries.flatten() {
            let Ok(meta) = fs::symlink_metadata(entry.path()) else {
                continue;
            };
            if meta.is_dir() {
                folders.push(entry.path());
            } else if !(meta.is_symlink() && entry.path().is_dir()) {
                files += 1;
                size += meta.len();
            }
        }
    }
    (files, size)
}

/// The bytes free to this user on the file system of `path`.
fn free_bytes(path: &Path) -> Option<u64> {
    let name = CString::new(path.as_os_str().as_bytes()).ok()?;
    // SAFETY: an all-zero statvfs is a valid value (integers only).
    let mut stats: libc::statvfs = unsafe { std::mem::zeroed() };
    // SAFETY: a NUL-terminated path and a pointer to a live struct.
    let failed = unsafe { libc::statvfs(name.as_ptr(), &mut stats) };
    (failed == 0).then(|| stats.f_bavail.saturating_mul(stats.f_frsize))
}

fn day_names(room: &Path) -> Vec<String> {
    let Ok(entries) = fs::read_dir(room) else {
        return Vec::new();
    };
    let mut days: Vec<String> = entries
        .flatten()
        .filter(|e| e.file_type().is_ok_and(|t| t.is_dir()))
        .filter_map(|e| e.file_name().into_string().ok())
        .filter(|n| is_day(n))
        .collect();
    days.sort();
    days
}

/// Delete the oldest whole day directories of `room` while it holds more than `max_bytes` or
/// less than `min_free` bytes are free; never `today`'s. Returns what was removed.
pub fn prune_room(
    room: &Path,
    max_bytes: f64,
    min_free: f64,
    today: &str,
    free: &dyn Fn() -> f64,
) -> Vec<(String, u64, u64)> {
    let stats: Vec<(String, u64, u64)> = day_names(room)
        .into_iter()
        .map(|day| {
            let (files, size) = tree_stats(&room.join(&day));
            (day, files, size)
        })
        .collect();
    let mut total: u64 = stats.iter().map(|s| s.2).sum();
    let mut removed = Vec::new();
    for (day, files, size) in stats {
        if total as f64 <= max_bytes && free() >= min_free {
            break;
        }
        if day.as_str() >= today {
            break; // sorted: nothing after this one may go either
        }
        let _ = fs::remove_dir_all(room.join(&day));
        total = total.saturating_sub(size);
        removed.push((day, files, size));
    }
    removed
}

/// Whether a log line is kept: it parses and is not older than the cutoff.
fn keep(line: &str, cutoff: i64) -> bool {
    let Some(row) = parse_line(line) else {
        return false;
    };
    let at = row.get("at").and_then(Value::as_i64);
    let stamp = at.or_else(|| row.get("heard_ms").and_then(Value::as_i64));
    stamp.is_none_or(|s| s >= cutoff)
}

fn replace_private(path: &Path, text: &str) -> std::io::Result<()> {
    let mut name = path.as_os_str().to_os_string();
    name.push(format!(".{}.tmp", std::process::id()));
    let mut file = fs::OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(true)
        .mode(0o600)
        .open(&name)?;
    file.write_all(text.as_bytes())?;
    file.sync_all()?;
    fs::rename(&name, path)
}

/// Rewrite `path` without the rows older than `keep_days` days. Returns the rows dropped.
pub fn trim_jsonl(path: &Path, keep_days: i64, now: i64) -> std::io::Result<usize> {
    let cutoff = now.saturating_sub(keep_days.saturating_mul(DAY_MS));
    let Ok(text) = fs::read_to_string(path) else {
        return Ok(0);
    };
    let lines = iris_core::text::lines(&text);
    let kept: Vec<&str> = lines.iter().copied().filter(|l| keep(l, cutoff)).collect();
    if kept.len() == lines.len() {
        return Ok(0);
    }
    let body: String = kept.iter().map(|l| format!("{l}\n")).collect();
    replace_private(path, &body)?;
    Ok(lines.len() - kept.len())
}

fn prune_days(env: &Env, room: &Path) {
    let max_gb = env_float(env, "IRIS_ROOM_MAX_GB", 60.0);
    let min_free_gb = env_float(env, "IRIS_ROOM_MIN_FREE_GB", 30.0);
    let free = || free_bytes(room).unwrap_or(0) as f64;
    let today = utc_day(now_ms());
    let removed = prune_room(room, max_gb * GB, min_free_gb * GB, &today, &free);
    for (day, files, size) in &removed {
        let mb = *size as f64 / 1e6;
        say(&format!(
            "prune: removed room day {day}: {files} files, {mb:.1} MB"
        ));
    }
    let entries = fs::read_dir(room).into_iter().flatten().flatten();
    let used: u64 = entries
        .filter(|e| e.file_name().to_str().is_some_and(is_day))
        .map(|e| tree_stats(&e.path()).1)
        .sum();
    let left = free();
    say(&format!(
        "prune: room {:.2} GB (limit {}), free {:.1} GB (minimum {}), removed {} days",
        used as f64 / GB,
        general(max_gb),
        left / GB,
        general(min_free_gb),
        removed.len()
    ));
    if left < min_free_gb * GB {
        warn("still below the free-space minimum with only today's day left");
    }
}

/// The exit code.
pub fn run(env: &Env) -> u8 {
    let config = Config::from_env(env);
    let paths = Paths::from_env(env);
    if paths.room.is_dir() {
        prune_days(env, &paths.room);
    }
    for name in ["log.jsonl", "outcomes.jsonl"] {
        let path = paths.judge.join(name);
        let days = config.log_days;
        match trim_jsonl(&path, days, now_ms()) {
            Ok(dropped) => say(&format!(
                "prune: {name}: {dropped} rows older than {days} days dropped"
            )),
            Err(e) => {
                complain(&os_error(&e, &path));
                return 1;
            }
        }
    }
    0
}

#[cfg(test)]
mod tests {
    use super::*;
    use iris_core::scratch::{names_in, Scratch};

    fn room(tag: &str) -> Scratch {
        let dir = Scratch::new(tag).expect("scratch");
        for day in ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"] {
            fs::create_dir(dir.join(day)).expect("day");
            for i in 0..2 {
                fs::write(dir.join(day).join(format!("{i}.wav")), [b'x'; 500]).expect("wav");
            }
        }
        dir
    }

    #[test]
    fn the_oldest_days_go_while_over_the_limit_and_never_today() {
        let dir = room("judge-prune");
        let free = || 1e12;
        let removed = prune_room(dir.path(), 2500.0, 0.0, "2026-12-04", &free);
        assert_eq!(removed.len(), 2);
        assert_eq!(removed[0], ("2026-12-01".to_string(), 2, 1000));
        prune_room(dir.path(), 0.0, 0.0, "2026-12-04", &free);
        assert_eq!(names_in(dir.path()), ["2026-12-04"]);
    }

    #[test]
    fn old_and_broken_rows_are_trimmed() {
        let dir = Scratch::new("judge-trim").expect("scratch");
        let path = dir.join("log.jsonl");
        let now = 100 * DAY_MS;
        let rows = format!(
            "{{\"heard_ms\": {}}}\nnot json\n{{\"at\": {now}}}\n{{\"x\": 1}}\n",
            now - 40 * DAY_MS
        );
        fs::write(&path, rows).expect("log");
        assert_eq!(trim_jsonl(&path, 30, now).expect("trim"), 2);
        let kept = fs::read_to_string(&path).expect("log");
        assert_eq!(kept, format!("{{\"at\": {now}}}\n{{\"x\": 1}}\n"));
    }
}
