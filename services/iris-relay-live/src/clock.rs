//! Time: the wall clock, the steady clock and alarms, behind traits so a test can hold or move
//! them, and the local-time formats of the journal and the notes.

use std::collections::BinaryHeap;
use std::ffi::CString;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex, MutexGuard, PoisonError};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

/// `mutex`, also after a thread died holding it: the relay goes on, as it always has.
pub fn lock<T: ?Sized>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(PoisonError::into_inner)
}

/// The two clocks.
pub trait Clock: Send + Sync {
    /// Unix seconds.
    fn now(&self) -> f64;
    /// Seconds on a clock that never goes back.
    fn mono(&self) -> f64;
}

/// The machine's clocks.
pub struct SystemClock {
    start: Instant,
}

impl Default for SystemClock {
    fn default() -> SystemClock {
        SystemClock {
            start: Instant::now(),
        }
    }
}

impl Clock for SystemClock {
    fn now(&self) -> f64 {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_or(0.0, |d| d.as_secs_f64())
    }

    fn mono(&self) -> f64 {
        self.start.elapsed().as_secs_f64()
    }
}

/// `seconds` as a wait; nothing for a negative or impossible number.
pub fn span(seconds: f64) -> Duration {
    Duration::try_from_secs_f64(seconds.max(0.0)).unwrap_or(Duration::from_secs(3600))
}

/// The local time `at` (unix seconds) in a `strftime` format, as Python's `time.strftime`.
pub fn strftime(format: &str, at: f64) -> String {
    formatted(format, at, libc::localtime_r)
}

/// The time now as an HTTP `Date` header has it.
pub fn http_date() -> String {
    let now = SystemClock::default().now();
    formatted("%a, %d %b %Y %H:%M:%S GMT", now, libc::gmtime_r)
}

type Split = unsafe extern "C" fn(*const libc::time_t, *mut libc::tm) -> *mut libc::tm;

fn formatted(format: &str, at: f64, split: Split) -> String {
    let Ok(format) = CString::new(format) else {
        return String::new();
    };
    let secs = at.floor() as libc::time_t;
    let mut out = [0u8; 256];
    // SAFETY: `tm` is plain data for which zero is valid; every pointer is valid for the call and
    // `strftime` writes at most the length it is given.
    let written = unsafe {
        let mut tm: libc::tm = std::mem::zeroed();
        split(&secs, &mut tm);
        libc::strftime(out.as_mut_ptr().cast(), out.len(), format.as_ptr(), &tm)
    };
    String::from_utf8_lossy(&out[..written]).into_owned()
}

/// Print one journal line, `HH:MM:SS <text>`.
pub fn log(text: &str) {
    let now = SystemClock::default().now();
    iris_core::log::line(&format!("{} {text}", strftime("%H:%M:%S", now)));
}

/// Work an alarm does when its time comes.
pub type Job = Box<dyn FnOnce() + Send>;

/// Stops an alarm that has not gone off yet.
#[derive(Clone, Default)]
pub struct Cancel(Arc<AtomicBool>);

impl Cancel {
    pub fn cancel(&self) {
        self.0.store(true, Ordering::SeqCst);
    }

    pub fn is_cancelled(&self) -> bool {
        self.0.load(Ordering::SeqCst)
    }
}

/// Runs work after a delay: his timers, the bridge line, the progress clips.
pub trait Alarms: Send + Sync {
    /// Run `job` in `seconds`, unless the returned [`Cancel`] stops it first.
    fn after(&self, seconds: f64, job: Job) -> Cancel;
}

struct Alarm {
    due: Instant,
    order: u64,
    stop: Cancel,
    job: Job,
}

impl PartialEq for Alarm {
    fn eq(&self, other: &Alarm) -> bool {
        self.order == other.order
    }
}
impl Eq for Alarm {}
impl PartialOrd for Alarm {
    fn partial_cmp(&self, other: &Alarm) -> Option<std::cmp::Ordering> {
        Some(self.cmp(other))
    }
}
impl Ord for Alarm {
    /// The heap gives its greatest first: the alarm due soonest.
    fn cmp(&self, other: &Alarm) -> std::cmp::Ordering {
        (other.due, other.order).cmp(&(self.due, self.order))
    }
}

#[derive(Default)]
struct Queue {
    heap: BinaryHeap<Alarm>,
    order: u64,
}

/// One thread that waits for every alarm there is; each job runs in a thread of its own, so a
/// slow one delays nobody.
pub struct AlarmClock {
    shared: Arc<(Mutex<Queue>, Condvar)>,
}

impl AlarmClock {
    pub fn start() -> AlarmClock {
        let shared = Arc::new((Mutex::new(Queue::default()), Condvar::new()));
        let mine = Arc::clone(&shared);
        spawn("alarms", move || wait_for_alarms(&mine));
        AlarmClock { shared }
    }
}

fn wait_for_alarms(shared: &(Mutex<Queue>, Condvar)) {
    let (queue, changed) = shared;
    let mut held = lock(queue);
    loop {
        let now = Instant::now();
        match held.heap.peek().map(|a| (a.due, a.stop.is_cancelled())) {
            None => held = changed.wait(held).unwrap_or_else(PoisonError::into_inner),
            Some((due, false)) if due > now => {
                held = changed
                    .wait_timeout(held, due - now)
                    .unwrap_or_else(PoisonError::into_inner)
                    .0;
            }
            Some(_) => {
                if let Some(alarm) = held.heap.pop().filter(|a| !a.stop.is_cancelled()) {
                    spawn("alarm", alarm.job);
                }
            }
        }
    }
}

impl Alarms for AlarmClock {
    fn after(&self, seconds: f64, job: Job) -> Cancel {
        let stop = Cancel::default();
        let mut queue = lock(&self.shared.0);
        queue.order += 1;
        let alarm = Alarm {
            due: Instant::now() + span(seconds),
            order: queue.order,
            stop: stop.clone(),
            job,
        };
        queue.heap.push(alarm);
        self.shared.1.notify_one();
        stop
    }
}

/// Run `body` in a thread. A panic in it is a bug: it ends that thread only and is logged. When
/// no thread can be made the process ends and is started again: doing the work here could wait
/// for a lock this thread holds, and leaving it out would lose a request in silence.
pub fn spawn(name: &'static str, body: impl FnOnce() + Send + 'static) {
    let made = std::thread::Builder::new()
        .name(name.to_string())
        .stack_size(1024 * 1024)
        .spawn(move || guarded(name, body));
    if let Err(e) = made {
        log(&format!("thread {name} not started ({}): ending", e.kind()));
        std::process::exit(1);
    }
}

/// Run `body`; a panic in it is logged and swallowed. `None` then.
pub fn guarded<R>(name: &str, body: impl FnOnce() -> R) -> Option<R> {
    let caught = std::panic::catch_unwind(std::panic::AssertUnwindSafe(body));
    if caught.is_err() {
        log(&format!("error: {name} failed (a bug, see the line above)"));
    }
    caught.ok()
}

#[cfg(test)]
pub mod fake {
    //! Clocks and alarms a test moves by hand.
    use super::*;

    /// Both clocks stand still until moved.
    pub struct FakeClock(Mutex<f64>);

    impl FakeClock {
        pub fn at(now: f64) -> Arc<FakeClock> {
            Arc::new(FakeClock(Mutex::new(now)))
        }

        pub fn forward(&self, seconds: f64) {
            *lock(&self.0) += seconds;
        }
    }

    impl Clock for FakeClock {
        fn now(&self) -> f64 {
            *lock(&self.0)
        }
        fn mono(&self) -> f64 {
            *lock(&self.0)
        }
    }

    /// Alarms that go off only when told to.
    #[derive(Default)]
    pub struct FakeAlarms(Mutex<Vec<(f64, Cancel, Job)>>);

    impl FakeAlarms {
        /// The delays of the alarms still set, in the order they were set.
        pub fn set(&self) -> Vec<f64> {
            let held = lock(&self.0);
            held.iter()
                .filter(|(_, stop, _)| !stop.is_cancelled())
                .map(|(delay, _, _)| *delay)
                .collect()
        }

        /// Every alarm still set goes off now, on this thread.
        pub fn ring(&self) {
            let due = std::mem::take(&mut *lock(&self.0));
            for (_, stop, job) in due {
                if !stop.is_cancelled() {
                    job();
                }
            }
        }
    }

    impl Alarms for FakeAlarms {
        fn after(&self, seconds: f64, job: Job) -> Cancel {
            let stop = Cancel::default();
            lock(&self.0).push((seconds, stop.clone(), job));
            stop
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::mpsc;

    #[test]
    fn alarms_go_off_in_the_order_they_are_due_and_a_cancelled_one_never() {
        let alarms = AlarmClock::start();
        let (tx, rx) = mpsc::channel();
        let send = |n: u32| {
            let tx = tx.clone();
            Box::new(move || tx.send(n).unwrap()) as Job
        };
        alarms.after(0.15, send(2));
        alarms.after(0.05, send(1));
        alarms.after(0.08, send(9)).cancel();
        assert_eq!(rx.recv_timeout(Duration::from_secs(5)), Ok(1));
        assert_eq!(rx.recv_timeout(Duration::from_secs(5)), Ok(2));
        assert!(rx.recv_timeout(Duration::from_millis(60)).is_err());
    }

    #[test]
    fn a_wait_is_never_negative_and_a_panic_ends_only_its_own_work() {
        assert_eq!(span(-4.0), Duration::ZERO);
        assert_eq!(span(f64::INFINITY), Duration::from_secs(3600));
        assert_eq!(guarded("test", || 4), Some(4));
        assert_eq!(guarded("test", || -> u8 { panic!("on purpose") }), None);
    }

    #[test]
    fn the_time_is_formatted_by_the_c_library() {
        assert_eq!(strftime("%Y", 1_700_000_000.0), "2023");
        assert_eq!(strftime("", 0.0), "");
    }
}
