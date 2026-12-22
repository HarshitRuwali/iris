//! Keeping the GPU awake for work that is about to come.
//!
//! An idle integrated GPU drops to a tenth of its clock at once and needs about 200 ms of work
//! to get back up. A decode that starts cold therefore takes three times as long as the same
//! decode a moment later. Whoever knows that one is coming calls [`Awake::until`]; a thread then
//! runs a tiny shader over and over, on a queue of its own.

use crate::gpu::{Dispatch, Gpu, Lane};
use std::sync::{Arc, Condvar, Mutex, PoisonError};
use std::thread::JoinHandle;
use std::time::Instant;

/// Turns of the shader's loop: about a millisecond at full clock, ten at the lowest.
const TURNS: u32 = 200_000;

#[derive(Default)]
struct Wish {
    until: Option<Instant>,
    stop: bool,
}

pub struct Awake {
    wish: Arc<(Mutex<Wish>, Condvar)>,
    thread: Option<JoinHandle<()>>,
}

impl Awake {
    /// Uses the second queue of `gpu`; without one, waking does nothing.
    pub fn new(gpu: &mut Gpu) -> Result<Self, String> {
        let wish = Arc::new((Mutex::new(Wish::default()), Condvar::new()));
        let shader = gpu.shader(include_bytes!(concat!(env!("OUT_DIR"), "/spin.spv")))?;
        let room = gpu.buffer(256, false)?;
        let work = Dispatch {
            shader,
            bindings: gpu.bind(&[(room, 0)])?,
            immediate: [TURNS, 0, 0, 0],
            groups: [1, 1, 1],
        };
        let thread = match gpu.second_lane()? {
            Some(lane) => {
                let wish = Arc::clone(&wish);
                let run = move || spin(&wish, lane, work);
                let thread = std::thread::Builder::new().name("gpu-awake".into());
                Some(thread.spawn(run).map_err(|e| e.to_string())?)
            }
            None => None,
        };
        Ok(Self { wish, thread })
    }

    /// Keep the GPU busy until `until`, or let go of it with a time that has passed.
    pub fn until(&self, until: Instant) {
        let (wish, changed) = &*self.wish;
        wish.lock().unwrap_or_else(PoisonError::into_inner).until = Some(until);
        changed.notify_one();
    }
}

fn spin(wish: &(Mutex<Wish>, Condvar), mut lane: Lane, work: Dispatch) {
    let (wish, changed) = wish;
    let mut now = wish.lock().unwrap_or_else(PoisonError::into_inner);
    while !now.stop {
        if now.until.is_some_and(|until| until > Instant::now()) {
            drop(now);
            if lane.run(&[&[work]]).is_err() {
                return; // the decode will meet the same error and report it
            }
            now = wish.lock().unwrap_or_else(PoisonError::into_inner);
        } else {
            now = changed.wait(now).unwrap_or_else(PoisonError::into_inner);
        }
    }
}

impl Drop for Awake {
    fn drop(&mut self) {
        let (wish, changed) = &*self.wish;
        wish.lock().unwrap_or_else(PoisonError::into_inner).stop = true;
        changed.notify_one();
        if let Some(thread) = self.thread.take() {
            let _ = thread.join(); // it cannot panic, and there is nothing to do if it did
        }
    }
}

#[cfg(test)]
mod tests {
    use super::Awake;
    use crate::gpu::Gpu;
    use std::time::{Duration, Instant};

    #[test]
    fn the_thread_ends_at_once_even_while_it_should_keep_the_gpu_awake() {
        let mut gpu = match Gpu::open() {
            Ok(gpu) => gpu,
            Err(e) => {
                eprintln!("skipped: {e}");
                return;
            }
        };
        let awake = Awake::new(&mut gpu).unwrap();
        // Letting go and waking again both work, in any order.
        awake.until(Instant::now());
        awake.until(Instant::now() + Duration::from_secs(60));
        std::thread::sleep(Duration::from_millis(30));
        // In a thread of its own, so that a drop that never ends fails instead of hanging.
        let (done, ended) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            drop(awake);
            done.send(())
        });
        if ended.recv_timeout(Duration::from_secs(5)).is_err() {
            std::mem::forget(gpu); // the thread still uses it
            panic!("the thread did not end");
        }
    }
}
