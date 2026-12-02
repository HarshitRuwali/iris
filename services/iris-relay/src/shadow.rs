//! The shadow loop: look at the sessions the relay kept, decide what it would have done, print one
//! line each.
//!
//! The relay moves every session it takes from the spool into `voice-notes/`, so the shadow reads
//! that directory, oldest session first, and never the spool: it cannot race the relay for a file
//! and cannot interfere with it. A session the relay deleted instead (one it dropped) is not
//! there to read; the line says `gone` for one that vanished while the shadow was looking, and
//! otherwise there is no line. The README says what that leaves out.
//!
//! The shadow remembers the last session it processed in its own state file. With no state it
//! starts after the newest session present (only what comes later is new), unless `--from` or
//! `--once` says otherwise.

use crate::decide::Engine;
use crate::line::ShadowLine;
use crate::model::Model;
use crate::observe::{self, Looked};
use crate::state::State;
use iris_core::log;
use iris_spool::{names, Entry};
use std::io::{self, Write};
use std::time::Duration;

/// How the loop runs.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Options {
    /// Process what is there and stop, instead of watching.
    pub once: bool,
    /// Start after this session (milliseconds); the stored state is not used.
    pub from: Option<u64>,
    /// Seconds between two looks at the directory.
    pub interval: Duration,
}

impl Default for Options {
    fn default() -> Self {
        Options {
            once: false,
            from: None,
            interval: Duration::from_secs(2),
        }
    }
}

/// The shadow, between two looks at the directory.
pub struct Shadow<'a> {
    engine: &'a Engine,
    last: Option<u64>,
    model: Model,
    /// A save that failed is reported once, until one works.
    save_failed: bool,
    /// A directory that cannot be read is reported once, until it can.
    list_failed: bool,
    processed: u64,
}

impl<'a> Shadow<'a> {
    /// A shadow that continues from the stored state, or after the session `from` when one is
    /// given (the model then starts empty, so a replay does not depend on what ran last).
    pub fn new(engine: &'a Engine, from: Option<u64>) -> Shadow<'a> {
        let (last, model) = match from {
            Some(from) => (Some(from), Model::default()),
            None => {
                let saved = State::load(&engine.settings().state_dir);
                (saved.last_ms, saved.model)
            }
        };
        Shadow {
            engine,
            last,
            model,
            save_failed: false,
            list_failed: false,
            processed: 0,
        }
    }

    /// The milliseconds of the last session processed, if any.
    pub fn last(&self) -> Option<u64> {
        self.last
    }

    /// How many sessions have been processed.
    pub fn processed(&self) -> u64 {
        self.processed
    }

    /// List the sessions in `voice-notes/`, or say once that it cannot be done.
    fn entries<W: Write>(&mut self, out: &mut W) -> Vec<Entry> {
        match names::list(&self.engine.settings().notes_dir) {
            Ok(found) => {
                self.list_failed = false;
                found
            }
            Err(e) => {
                if !self.list_failed {
                    let _ = log::write_line(
                        out,
                        &format!("shadow: cannot read the notes directory ({:?})", e.kind()),
                    );
                }
                self.list_failed = true;
                Vec::new()
            }
        }
    }

    /// With no stored state, make the newest session present the starting point: only a session
    /// that comes later is processed. A shadow that already has a starting point is left alone.
    pub fn baseline<W: Write>(&mut self, out: &mut W) -> io::Result<()> {
        if self.last.is_some() {
            return Ok(());
        }
        let newest = self.entries(out).iter().map(|e| e.ms).max();
        self.last = newest;
        log::write_line(
            out,
            &format!(
                "shadow: baseline={} (earlier sessions are not processed; --from 0 replays them)",
                newest.map_or("none".to_string(), |ms| ms.to_string())
            ),
        )
    }

    /// Process every session newer than the last one, oldest first. Returns how many.
    pub fn poll<W: Write>(&mut self, out: &mut W) -> usize {
        let entries = self.entries(out);
        let mut count = 0;
        for entry in entries {
            if self.last.is_some_and(|last| entry.ms <= last) {
                continue;
            }
            self.process(&entry, out);
            count += 1;
        }
        // once per look, not per session: a replay of a long history would otherwise sync the
        // state file to disk thousands of times, and a repeated line after a crash does no harm
        if count > 0 {
            self.save(out);
        }
        count
    }

    fn process<W: Write>(&mut self, entry: &Entry, out: &mut W) {
        let line = match observe::look(entry) {
            Looked::Gone => ShadowLine::bare(entry.ms, 0, "gone"),
            Looked::Unreadable(why) => ShadowLine::bare(entry.ms, 0, &format!("unreadable:{why}")),
            Looked::Seen(seen) => {
                let world = observe::world(self.engine.settings(), seen.taken_at);
                self.engine.decide(&mut self.model, &seen, &world)
            }
        };
        let _ = log::write_line(out, &line.render());
        self.last = Some(entry.ms);
        self.processed += 1;
    }

    fn save<W: Write>(&mut self, out: &mut W) {
        let state = State {
            last_ms: self.last,
            model: self.model.clone(),
        };
        match state.save(&self.engine.settings().state_dir) {
            Ok(()) => self.save_failed = false,
            Err(e) => {
                if !self.save_failed {
                    let _ = log::write_line(
                        out,
                        &format!("shadow: cannot save its state ({:?})", e.kind()),
                    );
                }
                self.save_failed = true;
            }
        }
    }
}

/// Run the shadow: print a start line, then either process what is there and return (`once`) or
/// look again every `interval`, forever.
pub fn run<W: Write>(engine: &Engine, options: &Options, out: &mut W) -> io::Result<u64> {
    let mut shadow = Shadow::new(engine, options.from);
    let settings = engine.settings();
    log::write_line(
        out,
        &format!(
            "shadow: start notes={} state={} mode={}",
            settings.notes_dir.display(),
            settings.state_dir.display(),
            if options.once { "once" } else { "poll" }
        ),
    )?;
    if !options.once {
        shadow.baseline(out)?;
    }
    shadow.poll(out);
    if options.once {
        log::write_line(
            out,
            &format!(
                "shadow: done processed={} last={}",
                shadow.processed(),
                shadow
                    .last()
                    .map_or("none".to_string(), |ms| ms.to_string())
            ),
        )?;
        return Ok(shadow.processed());
    }
    loop {
        std::thread::sleep(options.interval);
        shadow.poll(out);
    }
}
