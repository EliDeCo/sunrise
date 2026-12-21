"""Profile capture lifecycle, environment sanitization, and window helpers for server_bench."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time

ROOT = Path(__file__).resolve().parents[1]
EXE = '.exe' if os.name == 'nt' else ''
BIN = Path(os.environ.get('SUNRISE_BENCH_BIN', ROOT / 'target/release'))
PERF = BIN / f'sunrise-perf{EXE}'

REPORT_MAX_SECONDS = 600
RUN_RECORD = 'server-bench-run'
STRIPPED_PROFILE_ENV = (
    'SUNRISE_TRACE',
    'SUNRISE_PROFILE',
    'SUNRISE_STARTUP_TRACE',
    'SUNRISE_SHADER_PACK_TIMING',
    'SUNRISE_GPU_PASS_DETAIL',
)

PROFILE_STARTED = re.compile(r'(?:^|\]: )Sunrise: capturing to (.+?\.hzperf)\s*$')
SAVED = re.compile(r'(?:^|\]: )Sunrise: Saved (.+?\.hzperf) \(the file stays')
PROFILE_START_FAILED = re.compile(
    r'A performance report is already being recorded'
    r'|sunrise-report \[SECONDS \| stop \| status\]'
    r'|(?:^|\]: )Sunrise: could not start the performance capture: .+'
    r'|(?:System chat: )?sunrise-report\b.*<--\[HERE\]'
    r'|console line refused: .+'
)
PROFILE_SAVE_FAILED = re.compile(r'(?:^|\]: )Sunrise: could not write the performance capture: .+')
SUPERVISOR_CRASHED = re.compile(r'\[Supervisor/(?:WARN|ERROR)\]: The game stopped unexpectedly')


@dataclass
class ProfileSession:
    capture_path: str
    after_start: int
    requested_seconds: int
    ack_delay_seconds: float
    capped: bool
    command: str


def benchmark_server_env(base_env=None) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    for key in STRIPPED_PROFILE_ENV:
        env.pop(key, None)
    return env


def report_line(seconds, extra=''):
    """The console line that records the measure window; the game ends a report at REPORT_MAX_SECONDS."""
    return ' '.join(['sunrise-report', str(min(int(seconds), REPORT_MAX_SECONDS)), *extra.split()])


def saved_capture(lines, expected_path=None):
    """Return the saved capture path logged in `lines`, matching `expected_path` when given."""
    for line in lines:
        if found := SAVED.search(line):
            path = found.group(1)
            if expected_path is None or path == expected_path:
                return path
    return None


def build_profile_coverage(session, measured_seconds, wall_start, *, saved=False):
    covered_seconds = round(min(float(measured_seconds), float(session.requested_seconds)), 3)
    return {
        'complete': bool(saved and not session.capped),
        'partial': bool(saved and session.capped),
        'capped': session.capped,
        'cap_seconds': REPORT_MAX_SECONDS,
        'requested_seconds': session.requested_seconds,
        'measured_seconds': round(float(measured_seconds), 3),
        'start_offset_seconds': 0.0,
        'end_offset_seconds': covered_seconds,
        'covered_seconds': covered_seconds,
        'start_unix': round(wall_start, 3),
        'end_unix': round(wall_start + covered_seconds, 3),
        'ack_delay_seconds': round(session.ack_delay_seconds, 3),
        'capture_path': session.capture_path,
        'saved': bool(saved),
    }


def build_failed_profile_coverage(requested_seconds, measured_seconds):
    raw = int(requested_seconds)
    return {
        'complete': False,
        'partial': False,
        'capped': raw > REPORT_MAX_SECONDS,
        'cap_seconds': REPORT_MAX_SECONDS,
        'requested_seconds': min(raw, REPORT_MAX_SECONDS),
        'measured_seconds': round(float(measured_seconds), 3),
        'covered_seconds': 0.0,
        'saved': False,
    }


def attach_run(capture, record, directory, run=subprocess.run):
    """Adds the run's record to the capture as an attachment, with sunrise-perf."""
    body = Path(directory) / 'run-record.json'
    body.write_text(json.dumps(record))
    run([PERF, 'attach', capture, '--name', RUN_RECORD, '--body', body], check=True, capture_output=True, text=True)


def start_profile(server, kind, args, *, timeout=None, poll_interval=0.05,
                  monotonic=time.monotonic, sleep=time.sleep) -> ProfileSession | None:
    """Request a Sunrise capture and wait for its ack after the pre-command log cursor."""
    if args.profile is None or kind != 'sunrise':
        return None
    requested = min(int(args.seconds), REPORT_MAX_SECONDS)
    capped = args.seconds > REPORT_MAX_SECONDS
    cmd = report_line(args.seconds, args.profile)
    cursor = server.count()
    sent_at = monotonic()
    server.console(cmd)
    while True:
        lines = server.since(cursor)
        for idx, line in enumerate(lines):
            if found := PROFILE_STARTED.search(line):
                return ProfileSession(
                    capture_path=found.group(1),
                    after_start=cursor + idx + 1,
                    requested_seconds=requested,
                    ack_delay_seconds=max(0.0, monotonic() - sent_at),
                    capped=capped,
                    command=cmd,
                )
            if PROFILE_START_FAILED.search(line):
                raise RuntimeError(f'profile capture refused: {line.strip()}')
            if SUPERVISOR_CRASHED.search(line):
                raise RuntimeError(f'server crashed while starting profile capture: {line.strip()}')
        process = getattr(server, 'process', None)
        if process is not None and process.poll() is not None:
            raise RuntimeError('the server exited while starting profile capture:\n'
                               + '\n'.join(server.since(0)[-20:]))
        if timeout is not None and monotonic() - sent_at >= timeout:
            raise RuntimeError(f'no {PROFILE_STARTED.pattern!r} within {timeout} s')
        sleep(poll_interval)


def _update_coverage(result, session, *, saved):
    existing = result.get('profile_coverage') if isinstance(result.get('profile_coverage'), dict) else {}
    measured = existing.get('measured_seconds', result.get('measured_seconds', session.requested_seconds))
    wall_start = existing.get('start_unix', (result.get('measure_window') or {}).get('start_unix', 0.0))
    result['profile_coverage'] = build_profile_coverage(session, measured, wall_start, saved=saved)


def finish_profile(server, session, result, out, name, *, run=subprocess.run,
                   timeout=120, poll_interval=0.2, monotonic=time.monotonic, sleep=time.sleep):
    """Wait for the active session's saved capture, copy it, update coverage, and attach the run record."""
    if session is None:
        return
    directory = Path(server.directory)
    out = Path(out)
    started_wait = monotonic()
    try:
        while True:
            lines = server.since(session.after_start)
            saved_path = saved_capture(lines, expected_path=session.capture_path)
            if saved_path is not None:
                break
            for line in lines:
                if PROFILE_SAVE_FAILED.search(line):
                    raise RuntimeError(f'profile capture save failed: {line.strip()}')
                if SUPERVISOR_CRASHED.search(line):
                    raise RuntimeError(f'server crashed before saving profile capture: {line.strip()}')
            process = getattr(server, 'process', None)
            if process is not None and process.poll() is not None:
                raise RuntimeError('the server exited before saving profile capture:\n'
                                   + '\n'.join(server.since(0)[-20:]))
            if monotonic() - started_wait >= timeout:
                raise RuntimeError(f'no saved capture for {session.capture_path!r} within {timeout} s')
            sleep(poll_interval)
        source = Path(saved_path)
        if not source.is_absolute():
            source = directory / source
        out.mkdir(parents=True, exist_ok=True)
        dest = out / f'{name}.hzperf'
        shutil.copyfile(source, dest)
    except (RuntimeError, OSError) as error:
        result['profile_error'] = str(error)
        result.pop('profile', None)
        _update_coverage(result, session, saved=False)
        return
    result['profile'] = dest.name
    _update_coverage(result, session, saved=True)
    try:
        attach_run(dest, {k: v for k, v in result.items() if k != 'bots_failed'}, directory, run)
    except (subprocess.CalledProcessError, OSError) as error:
        result['profile_error'] = str(error)


def sample_server_window(
    server,
    seconds,
    *,
    sample_usage,
    query_tick,
    load_status=None,
    interval=1.0,
    query_interval=5.0,
    monotonic=time.monotonic,
    sleep=time.sleep,
):
    """Sample RSS, CPU, and tick timings for the full `seconds` window starting now."""
    measure_start = monotonic()
    _, last_cpu = sample_usage(server.process.pid)
    last_time = measure_start
    next_query = measure_start
    rss, cpu, ticks, load_samples, sample_failures = [], [], [], [], 0
    while monotonic() - measure_start < seconds:
        remaining = seconds - (monotonic() - measure_start)
        sleep(min(interval, remaining))
        now = monotonic()
        r, c = sample_usage(server.process.pid)
        rss.append(r)
        dt = now - last_time
        cpu.append((c - last_cpu) / dt * 100 if dt > 0 else 0.0)
        last_cpu, last_time = c, now
        if now >= next_query:
            if load_status is not None:
                try:
                    game = load_status()
                    if not game:
                        raise ValueError('no game status sample')
                except (subprocess.SubprocessError, OSError, ValueError):
                    sample_failures += 1
                else:
                    ticks.append(game['mspt'])
                    load_samples.append({
                        'seconds': round(now - measure_start, 2),
                        'tps': game['tps'],
                        'mspt': game['mspt'],
                        'levels': game.get('levels', []),
                        'players': {
                            p['name']: {
                                'ping_ms': p['ping_ms'],
                                'position': p['position'],
                                'pending_send_bytes': p.get('pending_send_bytes'),
                            }
                            for p in game['players']
                        },
                    })
            elif (t := query_tick(server)) is not None:
                ticks.append(t)
            next_query = now + query_interval
    return measure_start, monotonic(), rss, cpu, ticks, load_samples, sample_failures


def select_bot_window(measured, measure_start, measure_end):
    """Return bot throughput samples whose monotonic timestamps fall inside [measure_start, measure_end]."""
    return [sample for at, sample in measured if measure_start <= at <= measure_end]
