use std::{
    sync::{Condvar, Mutex},
    time::{Duration, Instant},
};

/// FNV-1a 64-bit digest for deterministic per-bot workload fingerprints.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct Digest(u64);

impl Digest {
    const OFFSET: u64 = 0xcbf2_9ce4_8422_2325;
    const PRIME: u64 = 0x0000_0100_0000_01b3;

    pub(crate) fn new() -> Self {
        Self(Self::OFFSET)
    }

    fn mix_bytes(&mut self, bytes: &[u8]) {
        for &b in bytes {
            self.0 ^= u64::from(b);
            self.0 = self.0.wrapping_mul(Self::PRIME);
        }
    }

    pub(crate) fn mix_u64(&mut self, v: u64) {
        self.mix_bytes(&v.to_le_bytes());
    }

    pub(crate) fn mix_i32(&mut self, v: i32) {
        self.mix_bytes(&v.to_le_bytes());
    }

    pub(crate) fn hex(self) -> String {
        format!("{:016x}", self.0)
    }
}

impl Default for Digest {
    fn default() -> Self {
        Self::new()
    }
}

pub(crate) fn chunk_of(pos: [f64; 3]) -> [i32; 2] {
    [(pos[0].floor() as i32) >> 4, (pos[2].floor() as i32) >> 4]
}

/// Per-bot spatial and target trace accumulated over a measurement window.
#[derive(Clone, Debug, PartialEq, Eq, Default)]
pub(crate) struct BotTrace {
    pub(crate) start_chunk: Option<[i32; 2]>,
    pub(crate) end_chunk: Option<[i32; 2]>,
    pub(crate) chunk_transitions: u64,
    pub(crate) chunks_digest: Digest,
    pub(crate) targets_digest: Digest,
}

impl BotTrace {
    pub(crate) fn reset(&mut self, chunk: Option<[i32; 2]>) {
        self.start_chunk = chunk;
        self.end_chunk = chunk;
        self.chunk_transitions = 0;
        self.chunks_digest = Digest::new();
        if let Some([cx, cz]) = chunk {
            self.chunks_digest.mix_i32(cx);
            self.chunks_digest.mix_i32(cz);
        }
        self.targets_digest = Digest::new();
    }

    pub(crate) fn record_chunk(&mut self, tick: u64, chunk: [i32; 2]) {
        if self.start_chunk.is_none() {
            self.reset(Some(chunk));
        } else if self.end_chunk != Some(chunk) {
            self.end_chunk = Some(chunk);
            self.chunk_transitions += 1;
            self.chunks_digest.mix_u64(tick);
            self.chunks_digest.mix_i32(chunk[0]);
            self.chunks_digest.mix_i32(chunk[1]);
        }
    }

    pub(crate) fn record_hotbar(&mut self, tick: u64, slot: i16) {
        self.targets_digest.mix_u64(1);
        self.targets_digest.mix_u64(tick);
        self.targets_digest.mix_i32(i32::from(slot));
    }

    pub(crate) fn record_placement(&mut self, tick: u64, pos: [i32; 3], face: i32) {
        self.targets_digest.mix_u64(2);
        self.targets_digest.mix_u64(tick);
        self.targets_digest.mix_i32(pos[0]);
        self.targets_digest.mix_i32(pos[1]);
        self.targets_digest.mix_i32(pos[2]);
        self.targets_digest.mix_i32(face);
    }

    pub(crate) fn record_attack(&mut self, tick: u64, target_pos: [f64; 3]) {
        self.targets_digest.mix_u64(3);
        self.targets_digest.mix_u64(tick);
        self.targets_digest.mix_i32(target_pos[0].floor() as i32);
        self.targets_digest.mix_i32(target_pos[1].floor() as i32);
        self.targets_digest.mix_i32(target_pos[2].floor() as i32);
    }

    pub(crate) fn record_move_target(&mut self, tick: u64, target: [f64; 3]) {
        self.targets_digest.mix_u64(4);
        self.targets_digest.mix_u64(tick);
        self.targets_digest.mix_i32(target[0].floor() as i32);
        self.targets_digest.mix_i32(target[2].floor() as i32);
    }

    pub(crate) fn record_heading(&mut self, tick: u64, heading: f64) {
        self.targets_digest.mix_u64(5);
        self.targets_digest.mix_u64(tick);
        self.targets_digest.mix_u64(heading.to_bits());
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum BoundaryKind {
    Snapshot,
    GameTime,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct BoundaryRequest {
    pub(crate) bot_tick: u64,
    pub(crate) kind: BoundaryKind,
    pub(crate) reset_trace: bool,
}

#[derive(Default)]
struct CohortState {
    released_tick: u64,
    limit_tick: u64,
    pending: Option<BoundaryRequest>,
    armed_gametime: Option<u64>,
    trace_gen: u64,
    stopped: bool,
}

/// Synchronizes controlled bot ticks at 20 Hz and pauses all live bots at exact boundaries.
pub(crate) struct Cohort {
    state: Mutex<CohortState>,
    tick_cv: Condvar,
    pacer_cv: Condvar,
    done_cv: Condvar,
}

impl Default for Cohort {
    fn default() -> Self {
        Self {
            state: Mutex::new(CohortState::default()),
            tick_cv: Condvar::new(),
            pacer_cv: Condvar::new(),
            done_cv: Condvar::new(),
        }
    }
}

impl Cohort {
    fn lock(&self) -> std::sync::MutexGuard<'_, CohortState> {
        self.state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
    }

    pub(crate) fn run_free(&self) {
        let mut s = self.lock();
        s.limit_tick = u64::MAX;
        s.pending = None;
        self.pacer_cv.notify_all();
        self.tick_cv.notify_all();
    }

    pub(crate) fn schedule(
        &self,
        target_tick: Option<u64>,
        kind: BoundaryKind,
        reset_trace: bool,
    ) -> u64 {
        let mut s = self.lock();
        let target = target_tick.map_or(s.released_tick, |n| n.max(s.released_tick));
        s.limit_tick = target;
        s.pending = Some(BoundaryRequest {
            bot_tick: target,
            kind,
            reset_trace,
        });
        self.pacer_cv.notify_all();
        self.tick_cv.notify_all();
        self.done_cv.notify_all();
        target
    }

    pub(crate) fn stop(&self) {
        let mut s = self.lock();
        s.stopped = true;
        self.tick_cv.notify_all();
        self.pacer_cv.notify_all();
        self.done_cv.notify_all();
    }

    pub(crate) fn bump_trace_gen(&self) -> u64 {
        let mut s = self.lock();
        s.trace_gen += 1;
        s.trace_gen
    }

    pub(crate) fn arm_gametime(&self, bot_tick: u64) {
        self.lock().armed_gametime = Some(bot_tick);
    }

    pub(crate) fn take_armed_gametime(&self) -> Option<u64> {
        self.lock().armed_gametime.take()
    }

    pub(crate) fn notify_bot_change(&self) {
        let _s = self.lock();
        self.tick_cv.notify_all();
        self.done_cv.notify_all();
    }

    pub(crate) fn notify_bot_completed(&self, completed_tick: u64) {
        let s = self.lock();
        if s.pending.is_some_and(|req| completed_tick >= req.bot_tick) {
            self.done_cv.notify_all();
        }
    }

    /// Blocks a controlled bot until tick `completed + 1` is released; returns `(next_tick, trace_gen)`.
    pub(crate) fn wait_for_tick(
        &self,
        completed: u64,
        still_running: impl Fn() -> bool,
    ) -> Option<(u64, u64)> {
        let mut s = self.lock();
        while !s.stopped && still_running() {
            if s.released_tick > completed {
                return Some((completed + 1, s.trace_gen));
            }
            s = self
                .tick_cv
                .wait(s)
                .unwrap_or_else(std::sync::PoisonError::into_inner);
        }
        None
    }

    /// Runs the 20 Hz cohort pacer loop until `stop()`, invoking `on_boundary` at each completed barrier.
    pub(crate) fn run_pacer(
        &self,
        tick_interval: Duration,
        all_reached: impl Fn(u64) -> bool,
        mut on_boundary: impl FnMut(BoundaryRequest),
    ) {
        let mut next_tick_at: Option<Instant> = None;
        loop {
            let boundary = {
                let mut s = self.lock();
                loop {
                    if s.stopped {
                        return;
                    }
                    if s.released_tick < s.limit_tick {
                        let now = Instant::now();
                        let due = match next_tick_at {
                            Some(t)
                                if now.saturating_duration_since(t) <= Duration::from_secs(1) =>
                            {
                                t
                            }
                            _ => now,
                        };
                        if now < due {
                            let (guard, _) = self
                                .pacer_cv
                                .wait_timeout(s, due - now)
                                .unwrap_or_else(std::sync::PoisonError::into_inner);
                            s = guard;
                            continue;
                        }
                        s.released_tick += 1;
                        next_tick_at = Some(due + tick_interval);
                        self.tick_cv.notify_all();
                        continue;
                    }
                    next_tick_at = None;
                    if let Some(req) = s.pending {
                        break req;
                    }
                    s = self
                        .pacer_cv
                        .wait(s)
                        .unwrap_or_else(std::sync::PoisonError::into_inner);
                }
            };
            {
                let mut s = self.lock();
                while !s.stopped && !all_reached(boundary.bot_tick) {
                    s = self
                        .done_cv
                        .wait(s)
                        .unwrap_or_else(std::sync::PoisonError::into_inner);
                }
                if s.stopped {
                    return;
                }
                if s.pending == Some(boundary) {
                    s.pending = None;
                } else {
                    continue;
                }
            }
            on_boundary(boundary);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::{
        Arc,
        atomic::{AtomicU64, Ordering},
    };
    use std::thread;

    #[test]
    fn trace_distinguishes_chunk_paths_and_interaction_targets() {
        let mut a = BotTrace::default();
        let mut b = BotTrace::default();
        a.reset(Some([1, 2]));
        b.reset(Some([1, 2]));
        assert_eq!(a, b);
        a.record_chunk(10, [2, 2]);
        a.record_chunk(20, [1, 2]);
        b.record_chunk(10, [0, 2]);
        b.record_chunk(20, [1, 2]);
        assert_eq!(a.start_chunk, b.start_chunk);
        assert_eq!(a.end_chunk, b.end_chunk);
        assert_eq!(a.chunk_transitions, b.chunk_transitions);
        assert_ne!(a.chunks_digest, b.chunks_digest);

        let mut c = BotTrace::default();
        let mut d = BotTrace::default();
        c.reset(Some([0, 0]));
        d.reset(Some([0, 0]));
        c.record_placement(4, [10, 70, 20], 1);
        d.record_placement(4, [11, 70, 20], 1);
        assert_ne!(c.targets_digest, d.targets_digest);
    }

    #[test]
    fn pacer_pauses_all_bots_at_exact_boundary_before_emitting() {
        let cohort = Arc::new(Cohort::default());
        let done: Vec<Arc<AtomicU64>> = (0..4).map(|_| Arc::new(AtomicU64::new(0))).collect();
        let bots: Vec<_> = done
            .iter()
            .map(|counter| {
                let (c, counter) = (cohort.clone(), counter.clone());
                thread::spawn(move || {
                    let mut tick = 0;
                    while let Some((next, _)) = c.wait_for_tick(tick, || true) {
                        tick = next;
                        counter.store(tick, Ordering::Release);
                        c.notify_bot_completed(tick);
                    }
                })
            })
            .collect();
        let (tx, rx) = std::sync::mpsc::channel();
        let pacer = {
            let (c, done) = (cohort.clone(), done.clone());
            thread::spawn(move || {
                c.run_pacer(
                    Duration::from_millis(1),
                    |target| done.iter().all(|d| d.load(Ordering::Acquire) >= target),
                    |req| {
                        let counts: Vec<u64> =
                            done.iter().map(|d| d.load(Ordering::Acquire)).collect();
                        tx.send((req, counts)).unwrap();
                    },
                );
            })
        };
        cohort.schedule(Some(5), BoundaryKind::Snapshot, false);
        let (req, counts) = rx.recv_timeout(Duration::from_secs(2)).unwrap();
        assert_eq!(req.bot_tick, 5);
        assert_eq!(counts, vec![5, 5, 5, 5]);
        // Bots remain paused at tick 5 until the next schedule.
        thread::sleep(Duration::from_millis(15));
        assert_eq!(
            done.iter()
                .map(|d| d.load(Ordering::Acquire))
                .collect::<Vec<_>>(),
            vec![5, 5, 5, 5]
        );
        cohort.schedule(Some(9), BoundaryKind::GameTime, false);
        let (req2, counts2) = rx.recv_timeout(Duration::from_secs(2)).unwrap();
        assert_eq!(req2.bot_tick, 9);
        assert_eq!(req2.kind, BoundaryKind::GameTime);
        assert_eq!(counts2, vec![9, 9, 9, 9]);
        cohort.stop();
        pacer.join().unwrap();
        for b in bots {
            b.join().unwrap();
        }
    }
}
