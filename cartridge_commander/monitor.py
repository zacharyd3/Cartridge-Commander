"""Progress lines for the container log while something is running.

Jobs log their milestones themselves; this fills the silence between them.
A background thread reports what is still running, how long it has gone
without progress, which code it is in, and what the app is costing the host,
so a hang or a slow server can be explained from ``docker logs`` alone.

Environment:
  LOG_PROGRESS_SECONDS  how often to report while something runs (default 60,
                        0 = off).  After 10 minutes a job that is making
                        progress is reported a fifth as often.
"""

import contextlib
import os
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from . import state as shared_state
from .logsetup import get_logger

try:
    PROGRESS_SECONDS = max(int(os.getenv("LOG_PROGRESS_SECONDS", "60")), 0)
except ValueError:
    PROGRESS_SECONDS = 60

# App memory above this is reported as a WARNING, even with nothing running.
HIGH_MEMORY_MB = 1024

_PKG_DIR = os.path.dirname(os.path.abspath(__file__)) + os.sep
_log = get_logger("progress")

# Startup steps in progress: {name: monotonic start time}
_steps: Dict[str, float] = {}


@contextlib.contextmanager
def startup_step(name: str):
    """Mark a startup step, so it is reported while it runs, and log how long
    it took if that was noticeable."""
    started = time.monotonic()
    _steps[name] = started
    try:
        yield
    finally:
        _steps.pop(name, None)
        took = time.monotonic() - started
        if took >= 1:
            get_logger("app").info("Startup: %s took %.1fs.", name, took)


def _running_jobs() -> List[Tuple[str, Dict[str, Any]]]:
    """(name, state without its log) of every running job."""
    out = []
    for name in ("inventory", "backup", "restore", "verify", "format", "changer"):
        with getattr(shared_state, f"_{name}_lock"):
            job = getattr(shared_state, f"_{name}_job")
            if job.get("running"):
                out.append((name, {k: v for k, v in job.items() if k != "log"}))
    return out


def _describe_job(name: str, job: Dict[str, Any]) -> str:
    from .state import bytes_human, secs_human
    bits = [str(job.get("status") or "running")]
    if name == "inventory":
        bits.append(f"{job.get('scanned', 0)}/{job.get('total_slots', 0)} slots")
    elif name == "backup" and job.get("bytes_total"):
        bits.append(f"{bytes_human(job.get('bytes_written') or 0)} of {bytes_human(job['bytes_total'])}"
                    f" ({job.get('percent') or 0:.1f}%) at {bytes_human(job.get('speed_bps') or 0)}/s")
        if job.get("current_tape"):
            bits.append(f"tape {job['current_tape']}")
    elif name == "verify" and job.get("bytes_verified"):
        bits.append(f"{bytes_human(job['bytes_verified'])} read")
    if job.get("eta_seconds"):
        bits.append(f"ETA {secs_human(job['eta_seconds'])}")
    msg = job.get("last_message") or job.get("detail")
    return ", ".join(bits) + (f' -- "{str(msg)[:200]}"' if msg else "")


def _where(filename: str, functions: Tuple[str, ...]) -> str:
    """Where the thread started in one of ``functions`` of ``filename`` is right
    now (not a helper thread it started), innermost call first: "db.py:690 list_all_known_indexes < inventory_worker.py:282 …"."""
    me = threading.get_ident()
    for tid, frame in list(sys._current_frames().items()):
        if tid == me:
            continue
        calls = []
        while frame is not None:
            path = frame.f_code.co_filename
            if path.startswith(_PKG_DIR):
                calls.append((path[len(_PKG_DIR):], frame.f_lineno, frame.f_code.co_name))
            frame = frame.f_back
        if calls and calls[-1][0] == filename and calls[-1][2] in functions:
            return " < ".join(f"{f}:{line} {fn}" for f, line, fn in calls[:3])
    return ""


class _Usage:
    """CPU, memory and disk use of the app since the previous sample, not
    counting the programs it runs (tar, dd, mbuffer…), plus how the host is
    doing.  Anything /proc doesn't offer is left out."""

    def __init__(self):
        self._at = time.monotonic()
        self._cpu = time.process_time()
        self._io = self._thread_io()
        self.memory_mb = 0

    @staticmethod
    def _thread_io() -> Dict[str, Tuple[int, int]]:
        # Per thread, because the process total jumps by everything a child
        # such as tar read once that child exits.
        out = {}
        try:
            for tid in os.listdir("/proc/self/task"):
                try:
                    with open(f"/proc/self/task/{tid}/io") as f:
                        v = dict(line.split(": ") for line in f.read().splitlines())
                    out[tid] = (int(v["read_bytes"]), int(v["write_bytes"]))
                except (OSError, KeyError, ValueError):
                    pass
        except OSError:
            pass
        return out

    @staticmethod
    def _proc_mb(path: str, key: str) -> Optional[int]:
        try:
            with open(path) as f:
                for line in f:
                    if line.startswith(key + ":"):
                        return int(line.split()[1]) // 1024
        except (OSError, ValueError, IndexError):
            pass
        return None

    def sample(self) -> str:
        from .state import bytes_human
        now, cpu, io = time.monotonic(), time.process_time(), self._thread_io()
        secs = max(now - self._at, 0.001)
        self.memory_mb = self._proc_mb("/proc/self/status", "VmRSS") or 0
        app = [f"memory {self.memory_mb} MB", f"CPU {(cpu - self._cpu) / secs * 100:.0f}%"]
        if io:
            read, wrote = (sum(max(v[i] - self._io.get(t, (0, 0))[i], 0) for t, v in io.items())
                           for i in (0, 1))
            app.append(f"disk read {bytes_human(read / secs)}/s, write {bytes_human(wrote / secs)}/s")
        self._at, self._cpu, self._io = now, cpu, io
        host = []
        try:
            host.append(f"load {os.getloadavg()[0]:.1f}")
        except OSError:
            pass
        free = self._proc_mb("/proc/meminfo", "MemAvailable")
        if free is not None:
            host.append(f"{free} MB memory available")
        return f"app: {', '.join(app)}" + (f" | host: {', '.join(host)}" if host else "")


class _Reporter:
    def __init__(self):
        self.usage = _Usage()
        self._seen: Dict[str, Tuple[Any, float]] = {}      # job -> (progress, since)
        self._reported: Dict[str, float] = {}              # job -> last report
        self._memory_warned = False

    def tick(self) -> None:
        from .state import now_ts, secs_human
        now = time.monotonic()
        usage = self.usage.sample()
        lines = []
        for name, started in list(_steps.items()):
            where = _where("main.py", ("run",))
            lines.append(f"Startup: {name} -- {secs_human(now - started)} so far"
                         + (f" | in: {where}" if where else ""))

        jobs = _running_jobs()
        for gone in set(self._seen) - {n for n, _ in jobs}:
            self._seen.pop(gone, None)
            self._reported.pop(gone, None)
        for name, job in jobs:
            progress = tuple(str(job.get(k)) for k in (
                "started_at", "status", "scanned", "bytes_written", "bytes_verified", "last_message", "detail"))
            if name not in self._seen or self._seen[name][0] != progress:
                self._seen[name] = (progress, now)
            stalled = now - self._seen[name][1]
            elapsed = now_ts() - int(job.get("started_at") or now_ts())
            moving = stalled < PROGRESS_SECONDS
            if (moving and elapsed > 600
                    and now - self._reported.get(name, 0) < PROGRESS_SECONDS * 5 - 1):
                continue
            self._reported[name] = now
            line = f"{name.capitalize()} running for {secs_human(elapsed)}: {_describe_job(name, job)}"
            if not moving and not job.get("paused"):
                where = (_where("routes.py", ("_run",)) if name == "changer"
                         else _where(f"{name}_worker.py", (f"{name}_worker",)))
                line += f" | no progress for {secs_human(stalled)}" + (f", in: {where}" if where else "")
            lines.append(line)

        for cmd, started in list(shared_state._running_cmds.values()):
            if now - started >= 5 and (lines or now - started >= PROGRESS_SECONDS):
                lines.append(f"Waiting on command for {secs_human(now - started)}: $ {cmd}")

        for line in lines:
            _log.info(line)
        high = self.usage.memory_mb >= HIGH_MEMORY_MB
        if high and not self._memory_warned:
            _log.warning("High memory use -- %s", usage)
        elif lines:
            _log.info("Resources -- %s", usage)
        self._memory_warned = high


def start() -> None:
    if not PROGRESS_SECONDS:
        return

    def _loop():
        reporter = _Reporter()
        while True:
            time.sleep(PROGRESS_SECONDS)
            try:
                reporter.tick()
            except Exception:
                _log.exception("Progress report failed")

    threading.Thread(target=_loop, name="progress", daemon=True).start()
