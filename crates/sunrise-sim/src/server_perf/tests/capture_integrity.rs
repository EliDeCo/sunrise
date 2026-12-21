use std::io::{self, Write};
use std::sync::{Condvar, Mutex};
use std::time::Duration;

use sunrise_perf_format::CHANNEL_CAPACITY;
use sunrise_perf_format::v1::HealthSample;

use super::*;

#[derive(Clone, Default)]
struct StalledDisk {
    open: Arc<(Mutex<bool>, Condvar)>,
    bytes: Arc<Mutex<Vec<u8>>>,
}

impl StalledDisk {
    fn release(&self) {
        *self.open.0.lock().unwrap() = true;
        self.open.1.notify_all();
    }
}

impl Write for StalledDisk {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        let (lock, cvar) = &*self.open;
        let (guard, timeout) = cvar
            .wait_timeout_while(lock.lock().unwrap(), Duration::from_secs(5), |open| !*open)
            .unwrap();
        assert!(!timeout.timed_out(), "stalled disk was never released");
        drop(guard);
        self.bytes.lock().unwrap().extend_from_slice(buf);
        Ok(buf.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

struct ReleaseOnDrop(StalledDisk);

impl Drop for ReleaseOnDrop {
    fn drop(&mut self) {
        self.0.release();
    }
}

fn fill_channel(tx: &FieldSender) {
    let mut filled = false;
    for i in 0..=CHANNEL_CAPACITY {
        if !tx.send(Field::Health(HealthSample {
            side: S::Server as i32,
            t: i as f64,
            ..Default::default()
        })) {
            filled = true;
            break;
        }
    }
    assert!(filled, "expected writer channel to saturate");
}

fn sample_bench() -> BenchResult {
    BenchResult {
        side: S::Server as i32,
        format: sunrise_bench::FORMAT.to_owned(),
        report_json: r#"{"format":"sunrise-benchmark-report","version":1}"#.to_owned(),
        corpus_id: String::new(),
    }
}

#[test]
fn dropped_mid_capture_span_block_or_mark_sets_dropped_required_while_final_fields_survive() {
    // Subcase 1: mid-capture 5s SpanBlock drop under backpressure.
    {
        let disk = StalledDisk::default();
        let _guard = ReleaseOnDrop(disk.clone());
        let writer = WriterThread::spawn(disk.clone()).unwrap();
        let tx = writer.sender();
        let mut perf = ServerPerf::new(0.0, 250.0);
        perf.join_capture(0.0, 0.0, tx.clone(), PathBuf::new(), options(20.0))
            .unwrap();
        perf.tick(
            0.5,
            10.0,
            Some(TickDetail {
                cpu_ms: Some(9.0),
                spans: tick_spans(10.0),
            }),
            WorldCounts::default,
            Vec::new,
        );
        fill_channel(&tx);

        // Crossing BLOCK_S (5.0s) closes block 0 while the channel is full.
        perf.tick(
            5.5,
            12.0,
            Some(TickDetail {
                cpu_ms: Some(11.0),
                spans: tick_spans(12.0),
            }),
            WorldCounts::default,
            Vec::new,
        );
        let bench = sample_bench();
        assert!(perf.begin_stop(
            6.0,
            R::Normal,
            CaptureEnd {
                bench: vec![bench.clone()],
                ..CaptureEnd::default()
            },
        ));
        disk.release();

        let saved = perf.take_saved(true).pop().unwrap().unwrap();
        assert!(saved.dropped_required);
        assert_eq!(saved.reason, R::Normal);

        drop(perf);
        drop(tx);
        let (disk, samples_missing) = writer.finish_with_sample_status(Ok(())).unwrap();
        assert!(!samples_missing);
        let bytes = disk.bytes.lock().unwrap().clone();
        let capture = sunrise_perf::read_capture(&bytes).unwrap();
        assert_eq!(capture.span_blocks.len(), 1);
        assert_eq!(capture.span_blocks[0].block, 1);
        assert_eq!(capture.span_blocks[0].units, 1);
        assert_eq!(
            text(&capture, capture.span_blocks[0].thread),
            "Server thread"
        );
        assert_eq!(capture.spans.len(), 1);
        assert_eq!(capture.spans[0].count, 2);
        assert_eq!(capture.bench, [bench]);
        assert_eq!(capture.stop.len(), 1);
        assert_eq!(capture.stop[0].reason(), R::Normal);
    }

    // Subcase 2: mid-capture Mark drop under backpressure.
    {
        let disk = StalledDisk::default();
        let _guard = ReleaseOnDrop(disk.clone());
        let writer = WriterThread::spawn(disk.clone()).unwrap();
        let tx = writer.sender();
        let mut perf = ServerPerf::new(0.0, 250.0);
        perf.join_capture(0.0, 0.0, tx.clone(), PathBuf::new(), options(10.0))
            .unwrap();
        perf.tick(
            0.5,
            10.0,
            Some(TickDetail {
                cpu_ms: Some(9.0),
                spans: tick_spans(10.0),
            }),
            WorldCounts::default,
            Vec::new,
        );
        fill_channel(&tx);

        assert!(perf.mark(1.0, "benchmark.travel.begin"));
        let bench = sample_bench();
        assert!(perf.begin_stop(
            2.0,
            R::Normal,
            CaptureEnd {
                bench: vec![bench.clone()],
                ..CaptureEnd::default()
            },
        ));
        disk.release();

        let saved = perf.take_saved(true).pop().unwrap().unwrap();
        assert!(saved.dropped_required);
        assert_eq!(saved.reason, R::Normal);

        drop(perf);
        drop(tx);
        let (disk, samples_missing) = writer.finish_with_sample_status(Ok(())).unwrap();
        assert!(!samples_missing);
        let bytes = disk.bytes.lock().unwrap().clone();
        let capture = sunrise_perf::read_capture(&bytes).unwrap();
        assert!(capture.marks.is_empty());
        assert_eq!(capture.span_blocks.len(), 1);
        assert_eq!(capture.spans.len(), 1);
        assert_eq!(capture.spans[0].count, 1);
        assert_eq!(capture.bench, [bench]);
        assert_eq!(capture.stop.len(), 1);
        assert_eq!(capture.stop[0].reason(), R::Normal);
    }
}

#[test]
fn normal_capture_reports_zero_required_drops_and_effective_gpu_mode() {
    let scratch = Scratch::new("capture-integrity-normal");
    let cases = [
        (GpuMode::Off, R::Normal),
        (GpuMode::Passes, R::Normal),
        (GpuMode::Detail, R::WindowCap),
        (GpuMode::Off, R::WindowCap),
    ];
    for (i, (gpu, reason)) in cases.into_iter().enumerate() {
        let dir = scratch.0.join(format!("case-{i}"));
        let mut perf = ServerPerf::new(0.0, 250.0);
        let mut opts = options(5.0);
        opts.gpu = gpu;
        perf.start_capture(0.0, &dir, opts).unwrap();
        perf.tick(
            0.5,
            10.0,
            Some(TickDetail {
                cpu_ms: Some(9.0),
                spans: tick_spans(10.0),
            }),
            WorldCounts::default,
            Vec::new,
        );
        assert!(perf.mark(1.0, "phase.begin"));
        let saved = perf
            .stop_capture(2.0, reason, CaptureEnd::default())
            .unwrap()
            .unwrap();
        assert!(!saved.dropped_required);
        assert!(!saved.samples_missing);
        assert_eq!(saved.gpu, gpu);
        assert_eq!(saved.reason, reason);

        let capture = read(&saved.path);
        assert_eq!(capture.start[0].options.as_ref().unwrap().gpu(), gpu);
        assert_eq!(capture.stop[0].reason(), reason);
        assert_eq!(capture.marks.len(), 1);
    }
}
