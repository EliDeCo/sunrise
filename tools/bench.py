#!/usr/bin/env python3
"""Server load bench: the same sunrise-bots load on Sunrise, vanilla 26.3 or Pumpkin.

    python3 tools/bench.py --server sunrise --exe target/release/sunrise-server --bots 50
    python3 tools/bench.py --server vanilla --jar ~/mc/server.jar --bots 50 --pre-generated ~/worlds/seed12345
    python3 tools/bench.py --server pumpkin --exe ./pumpkin --bots 50

Use --scenario spread with --pre-generated to replay the saved-world spread preset.
Each run starts a loopback server in fresh scratch, waits for the bots, warms up,
and reports game ticks, rolling tick queries, process use and observed bot work.
The Sunrise spread preset also measures each tick method via the debug protocol.
Use --profile SECONDS to request a separate performance capture.
"""

import argparse
import datetime
import hashlib
import math
import json
import os
from pathlib import Path
import platform
import random
import re
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import uuid

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tools import lab, process_tree

EXE = '.exe' if os.name == 'nt' else ''
# Which console queries each server has; a figure it lacks is reported as UNSUPPORTED, one it has but never answers fails the run.
SERVERS = {
    'sunrise': {'gametime': True, 'tick_query': True},
    'vanilla': {'gametime': True, 'tick_query': True},
    'pumpkin': {'gametime': True, 'tick_query': False},
}
UNSUPPORTED = 'unsupported'

PROPERTIES = {
    'level-seed': '12345',
    'view-distance': '10',
    'simulation-distance': '10',
    'online-mode': 'false',
    'white-list': 'false',
    'gamemode': 'creative',
    'force-gamemode': 'true',
    'spawn-protection': '0',
    'max-players': '200',
    'difficulty': 'easy',
    'server-ip': '127.0.0.1',
    'enable-query': 'false',
    'enable-rcon': 'false',
}

# Pumpkin's two config files. Bedrock, LAN broadcast and telemetry (plugins' included) are off.
PUMPKIN_CONFIGURATION = '''\
server_address = "127.0.0.1:{port}"
seed = "{seed}"
max_players = 200
view_distance = {view}
simulation_distance = {view}
online_mode = false
default_difficulty = "Easy"
allow_chat_reports = false
encryption = false
lan_broadcast = false

[networking.bedrock]
enabled = false

[networking.lan_broadcast]
enabled = false

[networking.query]
enabled = false

[networking.rcon]
enabled = false
'''
PUMPKIN_FEATURES = '''\
[telemetry]
enabled = false

[plugins]
enabled = false
'''

DONE = re.compile(r'Done|listening|Server started', re.IGNORECASE)
TICK_AVERAGE = re.compile(r'Average time per tick: ([0-9.]+) ?ms')
TICK_PERCENTILES = re.compile(r'P50: ([0-9.]+) ?ms P95: ([0-9.]+) ?ms P99: ([0-9.]+) ?ms')
GAMETIME = re.compile(r'The game time is (-?\d+) tick\(s\)')
COUNTED = re.compile(r'Test passed[.,] count: (\d+)|Test failed', re.IGNORECASE)
PASSED = re.compile(r'Test (passed|failed)\b', re.IGNORECASE)
COORD = r'(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)'
TELEPORTED = re.compile(rf'Teleported (\w+) to {COORD},\s*{COORD},\s*{COORD}')
MARKER_POS = re.compile(rf'following entity data: \[{COORD}[dD],\s*{COORD}[dD],\s*{COORD}[dD]\]')
PROFILE_SUMMARY = re.compile(
    r'^(?:dedicated|integrated) server(?:,\s*([0-9]+(?:\.[0-9]+)?)\s*s)?(?:,\s*(\d+)\s*ticks)?$'
)
PROFILE_SAVED = re.compile(r'Saved\s+(.+?\.hzperf)(?:\s|$)')
PROFILE_MAX_SECONDS = 600
SPREAD_HEIGHT = 320
PRESETS = {
    'spread': dict(bots=50, behaviour='random', spread=10000, warmup=60, seconds=60, leash=96),
}
WORK_FIELDS = ('joined', 'chunks', 'unique', 'forgotten', 'resent', 'pulled_back', 'waited_ticks',
               'attacks', 'moves', 'hotbar', 'placements')
ACTIVITIES = ('wander', 'travel', 'stand', 'hotbar', 'hunt', 'build')
METRICS = ('median', 'p95', 'p99')


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def parse_tick_query(lines):
    """MSPT numbers from the lines `tick query` printed, or None until both lines are there."""
    average = percentiles = None
    for line in lines:
        if (m := TICK_AVERAGE.search(line)) and average is None:
            average = float(m.group(1))
        if (m := TICK_PERCENTILES.search(line)) and percentiles is None:
            percentiles = tuple(float(g) for g in m.groups())
    if average is None or percentiles is None:
        return None
    return {'average': average, 'p50': percentiles[0], 'p95': percentiles[1], 'p99': percentiles[2]}


def parse_gametime(lines):
    """The game time `time query gametime` printed ("The game time is N tick(s)"), or None until it is there."""
    for line in lines:
        if m := GAMETIME.search(line):
            return int(m.group(1))
    return None


def parse_count(lines):
    """What `execute if entity SELECTOR` printed: the count, 0 when nothing matched, None until it answered."""
    for line in lines:
        if m := COUNTED.search(line):
            return int(m.group(1) or 0)
    return None


def resolve_profile(window_seconds, requested, disabled):
    if disabled and requested is not None:
        raise ValueError('--profile cannot be combined with --no-profile')
    if requested is not None and not 1 <= requested <= min(window_seconds, PROFILE_MAX_SECONDS):
        raise ValueError(f'--profile must be between 1 and {min(window_seconds, PROFILE_MAX_SECONDS)} seconds')
    return requested, None


def profile_delay(window_seconds, profile_seconds):
    """Target the midpoint of the measured window for the capture."""
    resolve_profile(window_seconds, profile_seconds, False)
    return (window_seconds - profile_seconds) / 2


def parse_profile_output(lines):
    """Path, recorded seconds and tick count from `sunrise-server report`'s output."""
    path = seconds = ticks = None
    for line in lines:
        stripped = line.strip()
        if (m := PROFILE_SUMMARY.match(stripped)) and (m.group(1) or m.group(2)):
            if m.group(1) is not None:
                seconds = float(m.group(1))
            if m.group(2) is not None:
                ticks = int(m.group(2))
        if (m := PROFILE_SAVED.search(stripped)) and path is None:
            path = m.group(1)
    return {'path': path, 'seconds': seconds, 'ticks': ticks}


def report_command(exe, scratch, seconds):
    return [str(Path(exe).resolve()), '--dir', str(scratch), 'report', str(seconds)]


def start_profile(exe, scratch, seconds):
    env = lab.game_env(SUNRISE_HOME=scratch / 'sunrise-home')
    return subprocess.Popen(report_command(exe, scratch, seconds), cwd=scratch, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            encoding='utf-8', errors='replace', env=env)


def stop_process(proc):
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def find_capture(scratch, reported_path):
    if reported_path:
        candidate = Path(reported_path)
        if not candidate.is_absolute():
            candidate = scratch / candidate
        if candidate.is_file():
            return candidate
    reports = Path(scratch) / 'reports'
    if reports.is_dir():
        matches = sorted(reports.glob('profile-*.hzperf'))
        if matches:
            return matches[-1]
    return None


def finish_profile(proc, start_error, scratch, destination, requested_seconds):
    """Waits for `sunrise-server report`, copies the capture into --out and returns the report entry."""
    if start_error is not None:
        return {'recording': False, 'error': start_error}
    if proc is None:
        return {'recording': False, 'error': 'capture did not start inside the measured window'}
    timeout = requested_seconds + 90
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        return {'recording': True, 'error': f'sunrise-server report timed out after {timeout} s'}
    except OSError as e:
        return {'recording': True, 'error': str(e)}
    if proc.returncode != 0:
        detail = (stderr or stdout or '').strip().splitlines()
        suffix = f': {detail[-1]}' if detail else ''
        return {'recording': True, 'error': f'sunrise-server report exited with {proc.returncode}{suffix}'}
    parsed = parse_profile_output(stdout.splitlines())
    source = find_capture(scratch, parsed['path'])
    if source is None:
        return {'recording': True, 'error': 'sunrise-server report finished without a capture file'}
    try:
        shutil.copy2(source, destination)
    except OSError as e:
        return {'recording': True, 'error': f'could not copy capture to {destination}: {e}'}
    return {
        'recording': True,
        'path': str(destination),
        'seconds': parsed['seconds'],
        'ticks': parsed['ticks'],
    }


def tps(start_ticks, end_ticks, seconds):
    """Game ticks per wall-clock second over the window."""
    if seconds <= 0:
        raise ValueError(f'a window of {seconds} s has no tick rate')
    return round((end_ticks - start_ticks) / seconds, 2)


def percentile(values, p):
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(p / 100 * len(ordered)))]


def cpu_seconds(text):
    """ps's cumulative CPU time: [[DD-]HH:]MM:SS[.ss]."""
    days, _, rest = text.rpartition('-')
    seconds = 0.0
    for part in rest.split(':'):
        seconds = seconds * 60 + float(part)
    return seconds + (float(days) * 86400 if days else 0)


def tree_usage(root):
    """RSS (bytes) and CPU seconds of a process and all its descendants; None without `ps`."""
    try:
        out = subprocess.run(['ps', '-A', '-o', 'pid=,ppid=,rss=,time='], capture_output=True, text=True).stdout
    except OSError:
        return None
    rows = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 4:
            rows[int(parts[0])] = (int(parts[1]), int(parts[2]) * 1024, cpu_seconds(parts[3]))
    tree, frontier = {root}, [root]
    while frontier:
        parent = frontier.pop()
        for pid, (ppid, _, _) in rows.items():
            if ppid == parent and pid not in tree:
                tree.add(pid)
                frontier.append(pid)
    return sum(rows[p][1] for p in tree if p in rows), sum(rows[p][2] for p in tree if p in rows)


def prepare(kind, directory, port, args, env=None):
    """Writes the server's settings into its scratch folder and returns the command that starts it."""
    directory = Path(directory)
    if args.pre_generated:
        shutil.copytree(args.pre_generated, directory / 'world')
    props = dict(PROPERTIES, **{'server-port': str(port), 'level-seed': str(args.seed),
                                'view-distance': str(args.view_distance),
                                'simulation-distance': str(args.view_distance)})
    if kind == 'pumpkin':
        config = directory / 'config'
        config.mkdir()
        (config / 'configuration.toml').write_text(PUMPKIN_CONFIGURATION.format(
            port=port, seed=args.seed, view=args.view_distance))
        (config / 'features.toml').write_text(PUMPKIN_FEATURES)
        if args.pumpkin_config:
            with (config / 'configuration.toml').open('a') as f:
                f.write('\n' + Path(args.pumpkin_config).read_text())
        return [Path(args.exe).resolve()]
    (directory / 'server.properties').write_text(''.join(f'{k}={v}\n' for k, v in props.items()))
    (directory / 'eula.txt').write_text('eula=true\n')
    if kind == 'vanilla':
        return ['java', f'-Xms{args.heap}', f'-Xmx{args.heap}', '-jar', Path(args.jar).resolve(), 'nogui']
    server = Path(args.exe).resolve()
    subprocess.run([server, '--dir', directory, 'import', directory / 'server.properties'], check=True,
                   capture_output=True, cwd=directory, env=env)
    toml = directory / 'server.toml'
    settings = re.sub(r'(?m)^bind = "127\.0\.0\.1:8130"', 'bind = ""', toml.read_text())
    toml.write_text(settings)
    config = ['engine.restart_on_crash=false', 'backups.every=0']
    for key, value in (('engine.path', getattr(args, 'engine', None)),
                       ('engine.resources', getattr(args, 'resources', None))):
        if value:
            config.append(f'{key}={Path(value).resolve()}')
    subprocess.run([server, '--dir', directory, 'config', 'set', *config], check=True,
                   capture_output=True, cwd=directory, env=env)
    return [server, '--dir', directory, 'run']


class Server:
    """A server with its console on stdin and its output collected."""

    def __init__(self, command, directory, log_path, env=None):
        self.lines = []
        self.lock = threading.Lock()
        self.log = log_path.open('w', encoding='utf-8')
        env = env or lab.game_env(SUNRISE_HOME=directory / 'sunrise-home')
        self.process = process_tree.popen([str(c) for c in command], cwd=directory, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                        encoding='utf-8', errors='replace', env=env)
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        for line in self.process.stdout:
            with self.lock:
                self.lines.append(line.rstrip('\n'))
            self.log.write(line)
            self.log.flush()

    def count(self):
        with self.lock:
            return len(self.lines)

    def since(self, n):
        with self.lock:
            return self.lines[n:]

    def wait_for(self, regex, timeout):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if any(regex.search(line) for line in self.since(0)):
                return
            if process_tree.ended(self.process):
                self.reader.join()
                raise RuntimeError('the server exited:\n' + '\n'.join(self.since(0)[-20:]))
            time.sleep(0.1)
        raise RuntimeError(f'the server was not up within {timeout} s')

    def ask(self, command, parse, timeout=5):
        """Sends a console command and returns parse(its output lines); raises when nothing parsed in time."""
        start = self.count()
        try:
            self.process.stdin.write(command + '\n')
            self.process.stdin.flush()
        except OSError as e:
            raise RuntimeError(f'`{command}` could not be sent to the server: {e}') from e
        deadline = time.time() + timeout
        while time.time() < deadline:
            if (value := parse(self.since(start))) is not None:
                return value
            time.sleep(0.05)
        raise RuntimeError(f'`{command}` got no parseable answer within {timeout} s; its output: {self.since(start)}')

    def stop(self):
        if not process_tree.ended(self.process):
            try:
                self.process.stdin.write('stop\n')
                self.process.stdin.flush()
                self.reader.join(timeout=60)
                if self.reader.is_alive():
                    process_tree.kill(self.process)
                else:
                    process_tree.ended(self.process)
                self.process.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                process_tree.kill(self.process)
                self.process.wait()
        process_tree.ended(self.process)
        self.reader.join()
        self.process.stdin.close()
        self.process.stdout.close()
        self.log.close()
        return self.process.returncode


def bots_command(args, port):
    return [str(Path(args.bots_bin).resolve()), '--server', f'127.0.0.1:{port}', '--bots', str(args.bots),
            '--behaviour', args.behaviour, '--join-every', str(args.join_every), '--controlled',
            '--seed', str(args.seed), '--view-distance', str(args.view_distance), '--report', '-',
            *(['--rehome'] if args.spread else []), *args.bots_arg]


def spread_spots(bots, side, seed):
    """Draw distinct columns, preserving the archived seeded draw order on the first visit."""
    half = side // 2
    if not 0 < side < 59_999_998 or bots > (2 * half + 1) ** 2:
        raise ValueError(f'--spread {side} cannot assign distinct columns to {bots} bots')
    source = random.Random(seed)
    spots = {}
    while len(spots) < bots:
        spots[source.randint(-half, half), source.randint(-half, half)] = None
    return list(spots)


def wait_for_port(port, process, timeout):
    """Returns once the server accepts connections: its "done" line can come before the listener is up."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if process_tree.ended(process):
            raise RuntimeError('the server exited before it listened')
        try:
            socket.create_connection(('127.0.0.1', port), timeout=1).close()
            return
        except OSError:
            time.sleep(0.2)
    raise RuntimeError(f'the server did not listen on {port} within {timeout} s')


def teleported(name, target):
    def parse(lines):
        for line in lines:
            if (match := TELEPORTED.search(line)) and match[1] == name:
                actual = tuple(map(float, match.groups()[1:]))
                if actual != target:
                    raise RuntimeError(f'{name} was teleported to {actual}, expected {target}')
                return actual
        return None
    return parse


def marker_position(lines):
    for line in lines:
        if match := MARKER_POS.search(line):
            return tuple(map(float, match.groups()))
    return None


def passed(lines):
    for line in lines:
        if match := PASSED.search(line):
            return match[1].lower() == 'passed'
    return None


def require_online(sample, wanted):
    if sample.get('failed') or sample.get('online') != wanted or sample.get('joined') != wanted:
        raise RuntimeError(f'expected {wanted} joined and online bots, got '
                           f'{sample.get("joined")} joined, {sample.get("online")} online, {sample.get("failed")} failed')


def wait_ready(bots, wanted, positions=None, timeout=120):
    deadline = time.monotonic() + timeout
    while (remaining := deadline - time.monotonic()) > 0:
        sample = bots.snapshot(remaining)
        if sample.get('failed'):
            require_online(sample, wanted)
        if sample.get('online') == wanted and sample.get('joined') == wanted:
            if positions is None or sample.get('positions') == [[list(pos), True] for pos in positions]:
                return sample
        remaining = deadline - time.monotonic()
        if remaining > 0:
            bots.wait_sample(remaining)
    raise RuntimeError(f'{wanted} bots did not join and acknowledge their loaded destinations within {timeout} s')


def spread(server, bots, args):
    spots = spread_spots(args.bots, args.spread, args.seed)
    names = [f'Bot{i}' for i in range(args.bots)]
    columns = [(x + 0.5, SPREAD_HEIGHT, z + 0.5) for x, z in spots]
    for name, pos in zip(names, columns):
        server.ask(f'tp {name} {pos[0]} {pos[1]} {pos[2]}', teleported(name, pos), timeout=30)
    wait_ready(bots, args.bots, columns, args.start_timeout)
    grounded = []
    tag = f'sunrise_bench_{uuid.uuid4().hex}'
    marker = f'@e[type=minecraft:marker,tag={tag},limit=1]'
    for name, pos in zip(names, columns):
        x, y, z = pos
        if not server.ask(f'execute if loaded {math.floor(x)} {y} {math.floor(z)}', passed, timeout=30):
            raise RuntimeError(f'{name} destination column is unloaded on the server')
        server.ask(f'execute positioned {x} {y} {z} positioned over motion_blocking '
                   f'run summon minecraft:marker ~ ~ ~ {{Tags:["{tag}"]}}',
                   lambda lines: next((True for line in lines if 'Summoned new' in line), None), timeout=30)
        ground = server.ask(f'data get entity {marker} Pos', marker_position, timeout=30)
        server.ask(f'kill {marker}', lambda lines: next((True for line in lines if 'Killed ' in line), None),
                   timeout=30)
        if ground[0] != x or ground[2] != z or not -64 <= ground[1] < y:
            raise RuntimeError(f'{name} destination height probe returned {ground} for column {(x, z)}')
        server.ask(f'tp {name} {x} {ground[1]} {z}', teleported(name, ground), timeout=30)
        grounded.append(ground)
    wait_ready(bots, args.bots, grounded, args.start_timeout)
    return grounded


def split_bot_output(lines):
    samples, rest = [], []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            event = None
        if isinstance(event, dict):
            if 't' in event:
                samples.append(event)
                continue
            if {'spawn', 'tick_method_ns', 'game_tick'} & event.keys():
                continue
        rest.append(line)
    summary = ''.join(rest)
    return samples, json.loads(summary) if summary.strip() else {}


class BotDriver:
    def __init__(self, args, port, log):
        self.process = subprocess.Popen(bots_command(args, port), stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=log, text=True, encoding='utf-8')
        self.lines = []
        self.events = []
        self.changed = threading.Condition()
        self.eof = False
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def read(self):
        try:
            for line in self.process.stdout:
                try:
                    event = json.loads(line)
                except ValueError:
                    event = None
                with self.changed:
                    self.lines.append(line)
                    if isinstance(event, dict):
                        self.events.append(event)
                        self.changed.notify_all()
        finally:
            with self.changed:
                self.eof = True
                self.changed.notify_all()

    def send(self, command):
        self.process.stdin.write(command + '\n')
        self.process.stdin.flush()

    def wait(self, key, after, timeout):
        deadline = time.monotonic() + timeout
        with self.changed:
            while True:
                for i in range(after, len(self.events)):
                    if key in self.events[i]:
                        return i, self.events[i]
                after = len(self.events)
                if self.eof:
                    raise RuntimeError(f'bot driver exited while waiting for {key}')
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f'bot driver did not report {key} within {timeout:g} s')
                self.changed.wait(remaining)

    def wait_sample(self, timeout):
        self.wait('online', len(self.events), timeout)

    def snapshot(self, timeout=30):
        cursor = len(self.events)
        self.send('snapshot')
        return self.wait('snapshot', cursor, timeout)[1]

    def boundary(self):
        cursor = len(self.events)
        self.send('tick')
        return self.wait('game_tick', cursor, 30)

    def finish(self):
        self.send('stop')
        self.process.wait(timeout=30)
        self.reader.join()
        samples, summary = split_bot_output(self.lines)
        if self.process.returncode != 0 or not summary:
            raise RuntimeError(f'bot driver failed (exit {self.process.returncode}): {summary.get("per_bot", [])}')
        return samples, summary

    def close(self):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            stop_process(self.process)
        self.reader.join()
        self.process.stdout.close()


def bytes_per_player_second(per_bot, run_seconds, join_every):
    """The bots' bytes over the seconds they were connected: bot i connects i * join_every after the first and
    stays to the end of the run. So it is each bot's average from its login on, its join included, not the
    measuring window's alone (the bots report one total at the end). None until the bots count bytes (S-6)."""
    counted = [(i, b) for i, b in enumerate(per_bot) if 'bytes_in' in b and not b.get('error')]
    online = sum(max(run_seconds - i * join_every, 0) for i, _ in counted)
    if not counted or online <= 0:
        return None
    return {k: round(sum(b.get(k, 0) for _, b in counted) / online) for k in ('bytes_in', 'bytes_out')}


def summarize(kind, args, ticks, rss, cpu, gametime, window_seconds, summary, start_seconds, run_seconds):
    mean = lambda xs: round(statistics.fmean(xs), 2) if xs else None
    joins = [b['joined_after_ms'] for b in summary.get('per_bot', []) if b.get('joined_after_ms', 0) > 0]
    bandwidth = bytes_per_player_second(summary.get('per_bot', []), run_seconds, args.join_every)
    return {
        'server': kind,
        'bots': args.bots,
        'behaviour': args.behaviour,
        'start_seconds': start_seconds,
        'tps': UNSUPPORTED if gametime is None else tps(*gametime, window_seconds),
        'mspt': {k: UNSUPPORTED if ticks is None else mean([t[k] for t in ticks])
                 for k in ('average', 'p50', 'p95', 'p99')},
        'mspt_worst_p99': UNSUPPORTED if ticks is None else max((t['p99'] for t in ticks), default=None),
        'rss_mb': {'mean': mean([r / 1e6 for r in rss]), 'max': round(max(rss) / 1e6, 1) if rss else None},
        'cpu_percent': mean(cpu),
        'bytes_per_player_second': bandwidth,
        'join_ms': {'p50': percentile(joins, 50), 'worst': max(joins, default=None)},
        'bots_joined': summary.get('joined'),
        'bots_failed': [b for b in summary.get('per_bot', []) if b.get('error')],
        'chunks_total': summary.get('chunks'),
        'tick_queries': UNSUPPORTED if ticks is None else len(ticks),
    }


def measure_window(server, supports, seconds, profile=None, start_profile_fn=None,
                   clock=time.monotonic, sleep=time.sleep, usage_fn=tree_usage, read_time=None):
    """Runs the measured window queries and optionally starts a capture inside it without blocking."""
    profile_at = profile_delay(seconds, profile) if profile is not None else None
    profile_proc = None
    profile_start_error = None
    try:
        query_time = read_time or (lambda: server.ask('time query gametime', parse_gametime, timeout=30))
        first_time = query_time() if supports['gametime'] else None
        began = clock()
        rss, cpu = [], []
        ticks = [] if supports['tick_query'] else None
        usage = usage_fn(server.process.pid)
        last_cpu, last_time = (usage[1] if usage else 0), clock()
        next_query = clock()
        deadline = began + seconds
        next_sample = began + min(1, seconds)
        while clock() < deadline:
            now = clock()
            if profile_at is not None and profile_proc is None and profile_start_error is None:
                delay = began + profile_at - now
                if delay <= 0:
                    try:
                        profile_proc = start_profile_fn()
                    except OSError as e:
                        profile_start_error = str(e)
                elif now + delay < next_sample:
                    sleep(delay)
                    continue
            sleep(max(0, min(next_sample, deadline) - clock()))
            now = clock()
            next_sample = now + 1
            if usage and (u := usage_fn(server.process.pid)):
                rss.append(u[0])
                cpu.append((u[1] - last_cpu) / (now - last_time) * 100)
                last_cpu, last_time = u[1], now
            if ticks is not None and now >= next_query:
                ticks.append(server.ask('tick query', parse_tick_query, timeout=30))
                next_query = now + 5
        last = query_time() if supports['gametime'] else None
        window = clock() - began
        return (first_time, last), window, ticks, rss, cpu, profile_proc, profile_start_error
    except BaseException:
        stop_process(profile_proc)
        raise


def file_identity(path):
    path = Path(path).resolve(strict=True)
    return {'path': str(path), 'sha256': lab.digest(path, 'sha256')}


def world_digest(directory):
    root = Path(directory)
    identity = hashlib.sha256()
    for path in sorted(root.rglob('*')):
        entry = (path.relative_to(root).as_posix(), None if path.is_dir() else lab.digest(path, 'sha256'))
        identity.update(json.dumps(entry, ensure_ascii=True).encode('ascii') + b'\n')
    return identity.hexdigest()


def loaded_counts(server):
    return {name: server.ask(f'execute if entity {selector}', parse_count, timeout=30)
            for name, selector in (('entities', '@e'), ('players', '@a'), ('items', '@e[type=minecraft:item]'))}


def tick_window(events, start, end):
    first = events[start]['game_tick']
    last = events[end]['game_tick']
    samples = [event['tick_method_ns'] for event in events[start + 1:end] if 'tick_method_ns' in event]
    if not samples or len(samples) != last - first or any(type(ns) is not int or ns <= 0 for ns in samples):
        raise RuntimeError(f'incomplete debug tick stream: {len(samples)} samples for ticks {first} to {last}')
    ordered = sorted(samples)
    figures = {'median': statistics.median(ordered) / 1e6}
    figures.update({f'p{p}': ordered[math.ceil(len(ordered) * p / 100) - 1] / 1e6 for p in (95, 99)})
    return {'source': 'debug tick method', 'method_ns': samples, 'mspt': figures}


def measured_work(first, last, samples, wanted):
    for sample in (first, *samples, last):
        require_online(sample, wanted)
    work = {key: last[key] - first[key] for key in WORK_FIELDS}
    work['activity_ticks'] = dict(zip(ACTIVITIES, (b - a for a, b in zip(first['activity_ticks'],
                                                                       last['activity_ticks'], strict=True)),
                                     strict=True))
    if any(value < 0 for key, value in work.items() if key != 'activity_ticks') or any(
            value < 0 for value in work['activity_ticks'].values()):
        raise RuntimeError('bot counters went backwards during measurement')
    return work


def export_world(world, destination):
    destination.mkdir(parents=False)
    try:
        shutil.copytree(world, destination, dirs_exist_ok=True)
    except BaseException:
        shutil.rmtree(destination)
        raise


def run_once(kind, args, out, profile_seconds=None):
    scratch = Path(tempfile.mkdtemp(prefix=f'sunrise-bench-{kind}-', dir=args.scratch_dir)).resolve()
    env = lab.game_env(SUNRISE_HOME=scratch / 'sunrise-home', SUNRISE_LAUNCHER_HOME=scratch / 'launcher-home',
                       XDG_DATA_HOME=scratch / 'xdg-data', XDG_CONFIG_HOME=scratch / 'xdg-config')
    result = {'server': kind, 'bots': args.bots, 'behaviour': args.behaviour,
              'profile': {'recording': False, 'reason': 'disabled' if kind == 'sunrise' else UNSUPPORTED}}
    server = bots = profile_proc = None
    completed = False
    try:
        port = free_port()
        command = prepare(kind, scratch, port, args, env)
        result['world_sha256'] = world_digest(scratch / 'world') if args.pre_generated else None
        result['server_binary'] = file_identity(args.jar if kind == 'vanilla' else args.exe)
        result['bot_binary'] = file_identity(args.bots_bin)
        result['server_commit'] = args.server_commit
        if kind == 'sunrise':
            description = subprocess.run([command[0], '--dir', scratch, 'engine-command', '--json'],
                                         check=True, capture_output=True, cwd=scratch, env=env, text=True)
            engine = json.loads(description.stdout)
            result['engine_binary'] = file_identity(scratch / engine['program'])
            if engine['resources_pending']:
                raise RuntimeError('Sunrise resources need preparation. Pass their prepared directory with --resources.')
            result['resources_manifest'] = file_identity(Path(engine['resources']) / 'sunrise-resources.json')
            result['engine_env'] = engine['env']
        started = time.monotonic()
        server = Server(command, scratch, out / f'{kind}-{args.bots}.log', env=env)
        server.wait_for(DONE, args.start_timeout)
        wait_for_port(port, server.process, 60)
        start_seconds = round(time.monotonic() - started, 2)
        bots_started = time.monotonic()
        with (out / f'{kind}-{args.bots}.bots.log').open('w', encoding='utf-8') as bot_log:
            bots = BotDriver(args, port, bot_log)
            wait_ready(bots, args.bots, timeout=args.start_timeout)
            if args.spread:
                result['spread_positions'] = spread(server, bots, args)
            bots.send('start')
            if args.raw_ticks:
                server.ask('op Bot0', lambda ls: next((True for line in ls if 'Made Bot0 a server operator' in line
                                                       or 'Nothing changed' in line), None), timeout=30)
                bots.send('debug')
                bots.wait('tick_method_ns', 0, 30)
            warmup_cursor = len(bots.events)
            time.sleep(args.warmup)
            result['loaded_start'] = loaded_counts(server)
            require_online(bots.snapshot(), args.bots)
            boundaries = []

            def read_time():
                if args.raw_ticks:
                    cursor, reply = bots.boundary()
                    tick = reply['game_tick']
                else:
                    tick = server.ask('time query gametime', parse_gametime, timeout=30)
                    cursor = len(bots.events)
                sample = bots.snapshot()
                require_online(sample, args.bots)
                boundaries.append((cursor, sample))
                return tick

            measured = measure_window(
                server, SERVERS[kind], args.seconds, profile=profile_seconds,
                start_profile_fn=(lambda: start_profile(args.exe, scratch, profile_seconds))
                if profile_seconds is not None else None, read_time=read_time,
            )
            gametime, window, ticks, rss, cpu, profile_proc, profile_error = measured
            (start, first), (end, last) = boundaries
            result['window'] = {'start_tick': gametime[0], 'end_tick': gametime[1], 'seconds': window}
            result['bot_boundaries'] = {'start': first, 'end': last}
            result['bot_samples'] = [sample for sample in bots.events[warmup_cursor:end] if 'online' in sample]
            samples = [sample for sample in bots.events[start + 1:end] if 'online' in sample]
            result['work'] = measured_work(first, last, samples, args.bots)
            result['work_per_second'] = {key: count / window for key, count in result['work'].items()
                                         if key != 'activity_ticks'}
            if args.raw_ticks:
                result['raw_ticks'] = tick_window(bots.events, start, end)
            result['loaded'] = loaded_counts(server)
            for loaded in (result['loaded_start'], result['loaded']):
                if loaded['players'] != args.bots:
                    raise RuntimeError(f'server counted {loaded["players"]} players, expected {args.bots}')
            run_seconds = time.monotonic() - bots_started
            _, summary = bots.finish()
            result.update(summarize(kind, args, ticks, rss, cpu, gametime, window, summary,
                                    start_seconds, run_seconds))
            result['rolling_mspt'] = {'mean_queries': result['mspt'], 'worst_query_p99': result['mspt_worst_p99']}
            if profile_seconds is not None:
                result['profile'] = finish_profile(profile_proc, profile_error, scratch,
                                                   out / f'{kind}-{args.bots}.hzperf', profile_seconds)
            completed = not run_failed(result)
    except subprocess.CalledProcessError as e:
        result['error'] = f'{e}: {e.stderr or e.stdout}'
    except Exception as e:
        result['error'] = str(e)
    finally:
        try:
            stop_process(profile_proc)
            if bots:
                bots.close()
        except OSError as e:
            result.setdefault('error', str(e))
        finally:
            try:
                if server and server.stop() and not run_failed(result):
                    result['error'] = 'server did not stop cleanly'
                if args.save_world and completed and not run_failed(result):
                    export_world(scratch / 'world', args.save_world)
            except OSError as e:
                result.setdefault('error', str(e))
            finally:
                shutil.rmtree(scratch)
    return result


def format_profile(profile):
    if not isinstance(profile, dict):
        return '-'
    if 'error' in profile:
        return f'failed: {profile["error"].splitlines()[0]}'
    if not profile.get('recording', True):
        return UNSUPPORTED if profile.get('reason') == UNSUPPORTED else 'off'
    parts = []
    if profile.get('seconds') is not None:
        parts.append(f'{profile["seconds"]} s')
    if profile.get('ticks') is not None:
        parts.append(f'{profile["ticks"]} ticks')
    suffix = f' ({", ".join(parts)})' if parts else ''
    return f'{profile.get("path", "-")}{suffix}'


def table(runs):
    """The Markdown table of the design: one column per server, one row per measure."""
    ok = [r for r in runs if 'error' not in r]
    head = '| | ' + ' | '.join(r['server'] for r in ok) + ' |\n|---|' + '---|' * len(ok) + '\n'
    def cell(r, path):
        value = r
        for key in path:
            value = value.get(key) if isinstance(value, dict) else None
        return '-' if value is None else str(value)
    rows = [
        ('Players', ('bots',)),
        ('Entities loaded', ('loaded', 'entities')),
        ('TPS', ('tps',)),
        ('Tick method median ms', ('raw_ticks', 'mspt', 'median')),
        ('Tick method p95 ms', ('raw_ticks', 'mspt', 'p95')),
        ('Tick method p99 ms', ('raw_ticks', 'mspt', 'p99')),
        ('MSPT average (mean of 5 s queries)', ('mspt', 'average')),
        ('MSPT p99 (mean of 5 s queries)', ('mspt', 'p99')),
        ('MSPT p99 (worst query)', ('mspt_worst_p99',)),
        ('RSS mean MB', ('rss_mb', 'mean')),
        ('CPU %', ('cpu_percent',)),
        ('Bytes in per player and s online', ('bytes_per_player_second', 'bytes_in')),
        ('Join p50 ms', ('join_ms', 'p50')),
        ('Join worst ms', ('join_ms', 'worst')),
        ('Start s', ('start_seconds',)),
    ]
    body = ''.join(f'| {name} | ' + ' | '.join(cell(r, path) for r in ok) + ' |\n' for name, path in rows)
    body += '| Profile | ' + ' | '.join(format_profile(r.get('profile')) for r in ok) + ' |\n'
    failed = ''.join(f'\n{r["server"]} failed: {r["error"].splitlines()[0]}\n' for r in runs if 'error' in r)
    return head + body + failed


def check(args):
    for kind in args.server:
        if kind not in SERVERS:
            sys.exit(f'--server: {kind!r} is not one of {", ".join(SERVERS)}')
    try:
        profile_seconds, profile_note = resolve_profile(args.seconds, args.profile, args.no_profile)
    except ValueError as e:
        sys.exit(str(e))
    if profile_seconds is not None and 'sunrise' not in args.server:
        sys.exit('--profile needs a Sunrise run')
    if not 1 <= args.bots <= int(PROPERTIES['max-players']):
        sys.exit(f'--bots must be between 1 and {PROPERTIES["max-players"]}')
    if (args.seconds < 1 or args.warmup < 0 or getattr(args, 'start_timeout', 0) < 1
            or not math.isfinite(args.join_every) or args.join_every < 0):
        sys.exit('positive seconds and startup timeout and finite nonnegative warmup and join interval are required')
    if not 0 <= args.seed < 2**63:
        sys.exit('--seed must be a nonnegative signed 64-bit integer')
    if args.spread:
        try:
            spread_spots(args.bots, args.spread, args.seed)
        except ValueError as e:
            sys.exit(str(e))
    if 'vanilla' in args.server and not args.jar:
        sys.exit('vanilla needs --jar, your own server.jar')
    if any(k != 'vanilla' for k in args.server) and not args.exe:
        sys.exit('sunrise and pumpkin need --exe, the server binary')
    if not Path(args.bots_bin).is_file():
        sys.exit(f'{args.bots_bin} is missing: cargo build --release -p sunrise-bots')
    if args.pre_generated and not Path(args.pre_generated).is_dir():
        sys.exit(f'--pre-generated {args.pre_generated} is not a folder')
    if args.save_world and (len(args.server) != 1 or os.path.lexists(args.save_world)):
        sys.exit('--save-world needs one run and a fresh destination')
    if getattr(args, 'raw_ticks', False) and args.server != ['sunrise']:
        sys.exit('raw ticks require one Sunrise run')
    if getattr(args, 'scenario', None) and (not args.pre_generated or not args.spread):
        sys.exit('--scenario spread needs --pre-generated and a nonzero --spread')
    forbidden = {'--server', '--bots', '--name', '--report', '--controlled', '--capture', '--no-read',
                 '--no-loaded', '--behaviour', '--seed', '--view-distance', '--join-every', '--seconds'}
    if forbidden.intersection(args.bots_arg):
        sys.exit('--bots-arg overrides a setting owned by the runner')
    return profile_seconds, profile_note


def run_failed(run):
    return 'error' in run or (isinstance(run.get('profile'), dict) and 'error' in run['profile'])


def comparison_settings(args):
    try:
        bounds = {key: float(value) for key, value in (item.split('=', 1) for item in args.noise)}
    except ValueError:
        sys.exit('--noise requires METRIC=MS')
    if set(bounds) != set(METRICS) or any(not math.isfinite(n) or n < 0 for n in bounds.values()):
        sys.exit('--noise needs finite nonnegative bounds for median, p95 and p99')
    if (args.pairs < 2 or args.server != ['sunrise'] or not args.raw_ticks or not args.pre_generated
            or args.profile is not None or args.save_world or not args.build_command):
        sys.exit('comparison needs at least two pairs, a saved Sunrise spread, a common build command and capture off')
    if bool(args.engine) != bool(args.compare_engine):
        sys.exit('supply explicit engines for both arms or use both supervisors’ default engines')
    return bounds


def compare(pairs, bounds):
    problems = []
    identities = {}
    for pair in pairs:
        a, b = pair['runs']['a'], pair['runs']['b']
        label = f'{pair["stage"]} pair {pair["index"]}'
        if run_failed(a) or run_failed(b) or not a.get('raw_ticks') or not b.get('raw_ticks'):
            problems.append(f'{label} has a failed or incomplete run')
            continue
        for key in ('world_sha256', 'spread_positions', 'work', 'loaded_start', 'loaded'):
            if a[key] != b[key]:
                problems.append(f'{label} differs in {key}')
        for arm, run in (('a', a), ('b' if pair['stage'] == 'ab' else 'a', b)):
            for key in ('server_binary', 'engine_binary', 'bot_binary', 'resources_manifest', 'world_sha256'):
                identity = (arm if key in ('server_binary', 'engine_binary') else 'common', key)
                digest = run[key] if key == 'world_sha256' else run[key]['sha256']
                if digest != identities.setdefault(identity, digest):
                    problems.append(f'{label} changed {key} for {identity[0]}')
    figures = {}
    for metric, bound in bounds.items():
        stages = {}
        for stage in ('aa', 'ab'):
            rows = []
            for pair in pairs:
                a, b = pair['runs']['a'], pair['runs']['b']
                if pair['stage'] == stage and not (run_failed(a) or run_failed(b)) and (
                        a.get('raw_ticks') and b.get('raw_ticks')):
                    x, y = (r['raw_ticks']['mspt'][metric] for r in (a, b))
                    rows.append({'order': pair['order'], 'a': x, 'b': y, 'delta': y - x})
            stages[stage] = rows
        noise = [abs(r['delta']) for r in stages['aa']]
        if noise and max(noise) > bound:
            problems.append(f'A/A {metric} exceeds its noise bound')
        order = {o: statistics.median(group) for o in ('ab', 'ba')
                 if (group := [r['delta'] for r in stages['ab'] if r['order'] == o])}
        if len(order) == 2 and abs(order['ab'] - order['ba']) > bound:
            problems.append(f'A/B {metric} differs by run order')
        effect = None if len(order) != 2 else statistics.mean(order.values())
        verdict = ('inconclusive' if effect is None else
                   'faster' if effect < -bound else 'slower' if effect > bound else 'equal')
        figures[metric] = {'bound_ms': bound, 'max_aa_delta_ms': max(noise, default=None), 'pairs': stages,
                           'ab_order_medians_ms': order, 'ab_delta_ms': effect, 'verdict': verdict}
    directions = {r['verdict'] for r in figures.values()} - {'equal'}
    if len(directions) > 1 or 'inconclusive' in directions:
        problems.append('metrics do not yield a shared direction')
    return {'verdict': 'inconclusive' if problems else next(iter(directions), 'equal'),
            'reasons': problems, 'metrics_ms': figures}


def run_comparison(args, report, report_path):
    bounds = comparison_settings(args)
    report['noise_ms'] = bounds
    report['pairs'] = []
    lab.write_json(report_path, report)
    candidate = argparse.Namespace(**vars(args))
    candidate.exe = args.compare_exe or args.exe
    candidate.engine = args.compare_engine
    candidate.server_commit = args.compare_commit
    for phase, right in (('aa', args), ('ab', candidate)):
        for index in range(args.pairs):
            order = 'ab' if len(report['pairs']) % 2 == 0 else 'ba'
            pair = {'stage': phase, 'index': index + 1, 'order': order, 'runs': {}}
            report['pairs'].append(pair)
            for arm in order:
                directory = args.out / f'{phase}-{index + 1}-{arm}'
                directory.mkdir()
                print(f'{phase.upper()} pair {index + 1}, arm {arm}...', flush=True)
                pair['runs'][arm] = run_once('sunrise', args if arm == 'a' else right, directory)
                lab.write_json(report_path, report)
    report['comparison'] = compare(report['pairs'], bounds)
    lab.write_json(report_path, report)
    print(f'{report["comparison"]["verdict"]}. Wrote {report_path}')
    return int(report['comparison']['verdict'] == 'inconclusive')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--server', type=lambda s: s.split(','), default=['sunrise'],
                        help='sunrise, vanilla or pumpkin (comma-separated, one run each)')
    parser.add_argument('--exe', help='the sunrise-server or Pumpkin binary')
    parser.add_argument('--engine', help='explicit Sunrise game binary for the supervisor')
    parser.add_argument('--resources', help='prepared Sunrise game files')
    parser.add_argument('--server-commit', help='source commit of the measured game binary')
    parser.add_argument('--jar', help="vanilla's server.jar (your own copy)")
    parser.add_argument('--bots-bin', default=str(ROOT / 'target/release' / f'sunrise-bots{EXE}'))
    parser.add_argument('--scenario', choices=PRESETS)
    parser.add_argument('--bots', type=int)
    parser.add_argument('--behaviour')
    parser.add_argument('--join-every', type=float, default=0.5)
    parser.add_argument('--spread', type=int, metavar='BLOCKS',
                        help='spread the bots over a square of this extent (0: stay at world spawn)')
    parser.add_argument('--warmup', type=int)
    parser.add_argument('--seconds', type=int)
    profile = parser.add_mutually_exclusive_group()
    profile.add_argument('--profile', type=int, metavar='SECONDS',
                         help='record a Sunrise performance capture (off by default)')
    profile.add_argument('--no-profile', action='store_true', help='leave capture off')
    parser.add_argument('--seed', type=int, default=12345)
    parser.add_argument('--view-distance', type=int, default=10)
    parser.add_argument('--heap', default='4g', help='the Java heap for vanilla')
    parser.add_argument('--pre-generated', help='saved world folder, copied into each run')
    parser.add_argument('--save-world', type=Path, help='export a successful single run to a fresh directory')
    parser.add_argument('--bots-arg', action='append', default=[], metavar='ARG', help='extra bot argument (repeatable)')
    parser.add_argument('--pumpkin-config', help='extra TOML appended to Pumpkin configuration')
    parser.add_argument('--start-timeout', type=int, default=600)
    parser.add_argument('--out', type=Path, default=ROOT / '.local/bench', help='folder for report.json and logs')
    parser.add_argument('--scratch-dir', type=Path, help='parent of temporary server directories')
    parser.add_argument('--compare-exe', help='Sunrise supervisor binary for arm B')
    parser.add_argument('--compare-engine', help='explicit Sunrise game binary for arm B')
    parser.add_argument('--compare-commit', help='source commit of the arm B binary')
    parser.add_argument('--build-command', help='identical build command used for both arms')
    parser.add_argument('--pairs', type=int, default=5, help='number of pairs in each stage')
    parser.add_argument('--noise', action='append', default=[], metavar='METRIC=MS', help='bound for a paired metric')
    args = parser.parse_args(argv)
    defaults = dict(bots=50, behaviour='mixed', spread=0, warmup=30, seconds=60)
    preset = PRESETS.get(args.scenario, {})
    for key, value in defaults.items():
        if getattr(args, key) is None:
            setattr(args, key, preset.get(key, value))
    if 'leash' in preset and '--leash' not in args.bots_arg:
        args.bots_arg += ['--leash', str(preset['leash'])]
    args.raw_ticks = bool(args.scenario)
    profile_seconds, _ = check(args)
    paired = args.compare_exe is not None or args.compare_engine is not None
    args.out.mkdir(parents=True, exist_ok=not paired)
    settings = {k: str(v) if isinstance(v, Path) else v for k, v in vars(args).items()}
    settings['profile'] = profile_seconds
    report = {
        'kind': 'sunrise-bench',
        'date': datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds'),
        'machine': {'system': platform.system(), 'machine': platform.machine(), 'cpus': os.cpu_count(),
                    'python': platform.python_version()},
        'settings': settings,
        'tools': {'bots': file_identity(args.bots_bin),
                  'scripts_sha256': {path.name: lab.digest(path, 'sha256') for path in
                                     (Path(__file__), Path(lab.__file__), Path(process_tree.__file__), ROOT / 'tools/file_lock.py')}},
    }
    path = args.out / 'report.json'
    if paired:
        return run_comparison(args, report, path)
    runs = []
    for kind in args.server:
        print(f'{kind}, {args.bots} {args.behaviour} bots...', flush=True)
        runs.append(run_once(kind, args, args.out, profile_seconds if kind == 'sunrise' else None))
    report['runs'] = runs
    lab.write_json(path, report)
    print('\n' + table(runs) + f'\nWrote {path}')
    return int(any(run_failed(run) for run in runs))


if __name__ == '__main__':
    sys.exit(main())
