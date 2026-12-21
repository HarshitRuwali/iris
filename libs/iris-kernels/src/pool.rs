//! A fork-join thread pool for regions of a few tens of microseconds.
//!
//! [`Pool::run`] splits a region into tasks that the caller and the workers claim one by one.
//! Between regions of the same request the workers spin, so the next region starts within a
//! microsecond; after [`SPIN`] without work they sleep and cost nothing.
//!
//! The region ends when every task is finished, not when every worker has looked at it: a
//! worker the kernel has not scheduled yet never delays the others. That matters on a machine
//! that runs other work.

use std::sync::atomic::{AtomicPtr, AtomicU32, AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

/// How long an idle worker spins before it sleeps.
const SPIN: Duration = Duration::from_micros(300);
/// Spins between two looks at the clock.
const SPINS_PER_LOOK: u32 = 64;
/// Bits of the ticket for the next task and for the number of tasks.
const INDEX_BITS: u32 = 20;
const INDEX_MASK: u64 = (1 << INDEX_BITS) - 1;
/// Most tasks one region can have.
pub const MAX_TASKS: usize = INDEX_MASK as usize;

/// Runs task `index` on worker `worker` for the closure behind `data`.
type Call = unsafe fn(data: *const (), index: usize, worker: usize);

struct Shared {
    /// `region << 40 | tasks << 20 | next`. The number of tasks travels in the same word as
    /// the next index, so a worker that wakes up late can never pair an old index with the
    /// size of a newer region.
    ticket: AtomicU64,
    done: AtomicU32,
    data: AtomicPtr<()>,
    call: AtomicUsize,
    panicked: AtomicU32,
    sleepers: AtomicU32,
    lock: Mutex<bool>,
    wake: Condvar,
}

/// The pool; dropping it ends the workers.
pub struct Pool {
    shared: Arc<Shared>,
    workers: Vec<JoinHandle<()>>,
}

fn unpack(ticket: u64) -> (usize, usize) {
    let next = (ticket & INDEX_MASK) as usize;
    let tasks = ((ticket >> INDEX_BITS) & INDEX_MASK) as usize;
    (next, tasks)
}

impl Shared {
    /// Claim and run one task of the current region; false when there is none left.
    fn step(&self, worker: usize) -> bool {
        let ticket = self.ticket.load(Ordering::Acquire);
        let (next, tasks) = unpack(ticket);
        if next >= tasks {
            return false;
        }
        let claimed = self.ticket.compare_exchange_weak(
            ticket,
            ticket + 1,
            Ordering::AcqRel,
            Ordering::Relaxed,
        );
        if claimed.is_err() {
            return true; // someone else took it; look again
        }
        let data = self.data.load(Ordering::Relaxed);
        let call = self.call.load(Ordering::Relaxed);
        // SAFETY: the claim succeeded, so the region this ticket belongs to is still running
        // and its caller waits for `done`; `data` and `call` were stored before the ticket was
        // published and are not replaced until every claimed task is counted in `done`.
        let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| unsafe {
            let call = std::mem::transmute::<usize, Call>(call);
            call(data, next, worker);
        }));
        if result.is_err() {
            self.panicked.store(1, Ordering::Relaxed);
        }
        self.done.fetch_add(1, Ordering::Release);
        true
    }

    /// Spin, then sleep, until the ticket differs from `seen`. False when the pool ends.
    fn wait(&self, seen: u64) -> bool {
        let started = Instant::now();
        loop {
            for _ in 0..SPINS_PER_LOOK {
                if self.ticket.load(Ordering::Acquire) != seen {
                    return true;
                }
                std::hint::spin_loop();
            }
            if started.elapsed() > SPIN {
                break;
            }
        }
        let Ok(mut stop) = self.lock.lock() else {
            return false;
        };
        self.sleepers.fetch_add(1, Ordering::SeqCst);
        while !*stop && self.ticket.load(Ordering::SeqCst) == seen {
            match self.wake.wait(stop) {
                Ok(guard) => stop = guard,
                Err(_) => return false,
            }
        }
        self.sleepers.fetch_sub(1, Ordering::SeqCst);
        !*stop
    }

    fn worker(&self, index: usize) {
        let mut seen = 0;
        while self.wait(seen) {
            while self.step(index) {}
            seen = self.ticket.load(Ordering::Acquire);
            let (next, tasks) = unpack(seen);
            if next < tasks {
                seen = 0; // a new region began in between; ticket 0 is never current again
            }
        }
    }
}

impl Pool {
    /// A pool that runs regions on `threads` threads, the caller included.
    pub fn new(threads: usize) -> Self {
        let shared = Arc::new(Shared {
            ticket: AtomicU64::new(0),
            done: AtomicU32::new(0),
            data: AtomicPtr::new(std::ptr::null_mut()),
            call: AtomicUsize::new(0),
            panicked: AtomicU32::new(0),
            sleepers: AtomicU32::new(0),
            lock: Mutex::new(false),
            wake: Condvar::new(),
        });
        let workers = (1..threads.max(1))
            .filter_map(|index| {
                let shared = Arc::clone(&shared);
                std::thread::Builder::new()
                    .name(format!("kernel-{index}"))
                    .spawn(move || shared.worker(index))
                    .ok()
            })
            .collect();
        Self { shared, workers }
    }

    /// Threads that take part in a region, the caller included.
    pub fn threads(&self) -> usize {
        self.workers.len() + 1
    }

    /// Run `task(index, worker)` for every index below `tasks`, and return when all are done.
    /// `worker` is below [`Pool::threads`] and no two running tasks share one, so it can pick a
    /// scratch buffer. Panics when a task panicked.
    pub fn run<F: Fn(usize, usize) + Sync>(&mut self, tasks: usize, task: F) {
        assert!(tasks <= MAX_TASKS, "too many tasks in one region");
        if tasks <= 1 || self.workers.is_empty() {
            (0..tasks).for_each(|index| task(index, 0));
            return;
        }
        unsafe fn call<F: Fn(usize, usize) + Sync>(data: *const (), index: usize, worker: usize) {
            // SAFETY: `data` is the `&task` of the region this index belongs to (see `step`).
            let task = unsafe { &*data.cast::<F>() };
            task(index, worker);
        }
        let s = &*self.shared;
        s.data.store(
            std::ptr::from_ref(&task).cast_mut().cast(),
            Ordering::Relaxed,
        );
        s.call.store(call::<F> as Call as usize, Ordering::Relaxed);
        s.done.store(0, Ordering::Relaxed);
        let region = (s.ticket.load(Ordering::Relaxed) >> (2 * INDEX_BITS)) + 1;
        let ticket = region << (2 * INDEX_BITS) | (tasks as u64) << INDEX_BITS;
        s.ticket.store(ticket, Ordering::SeqCst);
        if s.sleepers.load(Ordering::SeqCst) > 0 {
            let _ = s.lock.lock().map(|_| ()); // no worker is between its check and its sleep now
            s.wake.notify_all();
        }
        while s.step(0) {}
        let mut spins = 0u32;
        while s.done.load(Ordering::Acquire) < tasks as u32 {
            spins += 1;
            if spins.is_multiple_of(512) {
                std::thread::yield_now(); // a worker with a claimed task may need this core
            } else {
                std::hint::spin_loop();
            }
        }
        let failed = s.panicked.swap(0, Ordering::Relaxed) != 0;
        assert!(!failed, "a pool task panicked");
    }
}

impl Drop for Pool {
    fn drop(&mut self) {
        if let Ok(mut stop) = self.shared.lock.lock() {
            *stop = true;
        }
        // Change the ticket too, so spinning workers look at `stop`.
        self.shared
            .ticket
            .fetch_add(1 << (2 * INDEX_BITS), Ordering::SeqCst);
        self.shared.wake.notify_all();
        for worker in self.workers.drain(..) {
            let _ = worker.join(); // it cannot panic outside a task, which `run` reports
        }
    }
}

#[cfg(test)]
mod tests {
    use super::Pool;
    use std::sync::atomic::{AtomicU32, AtomicUsize, Ordering};

    #[test]
    fn every_task_runs_exactly_once() {
        let mut pool = Pool::new(4);
        for tasks in [0, 1, 2, 3, 7, 64, 1000] {
            let hits: Vec<AtomicU32> = (0..tasks).map(|_| AtomicU32::new(0)).collect();
            pool.run(tasks, |i, _| {
                hits[i].fetch_add(1, Ordering::Relaxed);
            });
            assert!(hits.iter().all(|h| h.load(Ordering::Relaxed) == 1));
        }
    }

    #[test]
    fn many_short_regions_never_mix() {
        // Each region writes its own number; a task of an older region would leave a stale one.
        let mut pool = Pool::new(6);
        let cells: Vec<AtomicUsize> = (0..37).map(|_| AtomicUsize::new(0)).collect();
        for region in 1..20_000 {
            let tasks = 1 + region % 37;
            pool.run(tasks, |i, _| cells[i].store(region, Ordering::Relaxed));
            assert!(cells[..tasks]
                .iter()
                .all(|c| c.load(Ordering::Relaxed) == region));
        }
    }

    #[test]
    fn workers_are_distinct_and_in_range() {
        let mut pool = Pool::new(3);
        let busy: Vec<AtomicU32> = (0..pool.threads()).map(|_| AtomicU32::new(0)).collect();
        pool.run(500, |_, w| {
            assert_eq!(busy[w].swap(1, Ordering::AcqRel), 0, "worker shared");
            std::hint::spin_loop();
            busy[w].store(0, Ordering::Release);
        });
    }

    #[test]
    fn sleeping_workers_wake_up_again() {
        let mut pool = Pool::new(4);
        for _ in 0..3 {
            std::thread::sleep(super::SPIN * 4);
            let n = AtomicU32::new(0);
            pool.run(64, |_, _| {
                n.fetch_add(1, Ordering::Relaxed);
            });
            assert_eq!(n.load(Ordering::Relaxed), 64);
        }
    }

    #[test]
    fn a_panicking_task_is_reported_and_the_pool_survives() {
        let mut pool = Pool::new(3);
        let r = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            pool.run(8, |i, _| assert_ne!(i, 5, "task five fails"));
        }));
        assert!(r.is_err());
        let n = AtomicU32::new(0);
        pool.run(8, |_, _| {
            n.fetch_add(1, Ordering::Relaxed);
        });
        assert_eq!(n.load(Ordering::Relaxed), 8);
    }

    #[test]
    fn one_thread_runs_inline() {
        let mut pool = Pool::new(1);
        assert_eq!(pool.threads(), 1);
        let n = AtomicU32::new(0);
        pool.run(5, |_, w| {
            assert_eq!(w, 0);
            n.fetch_add(1, Ordering::Relaxed);
        });
        assert_eq!(n.load(Ordering::Relaxed), 5);
    }
}
