import asyncio
import itertools
import json
import logging
import os
import shlex
import shutil
import time
from pathlib import Path

import aiohttp
from quart import Quart, request

PORT = int(os.environ.get("HEAPLOG_PORT", "8081"))
HEAPTOOL_PATH = os.environ.get("HEAPLOG_HEAPTOOL_PATH", "/usr/local/bin/heaptool")
HEAPTOOL_EXTRA_ARGS = os.environ.get("HEAPLOG_HEAPTOOL_EXTRA_ARGS", "")
RETENTION_DAYS = int(os.environ.get("HEAPLOG_RETENTION_DAYS", "0"))
HEAPDUMP_DIR = os.environ.get("HEAPLOG_HEAPDUMP_DIR", "/spark")
# heaptool needs about this many bytes of memory per byte of heap dump (0.42 measured on a
# 2.1 GB shard dump; it scales with object count). Before running it, wait until the node
# has that much available plus NODE_RESERVE_MB for everything else.
MEMORY_PER_DUMP_BYTE = float(os.environ.get("HEAPLOG_MEMORY_PER_DUMP_BYTE", "0.6"))
NODE_RESERVE_MB = int(os.environ.get("HEAPLOG_NODE_RESERVE_MB", "8192"))
MEMORY_POLL_SECONDS = int(os.environ.get("HEAPLOG_MEMORY_POLL_SECONDS", "60"))
# A heaptool run killed by a signal (usually OOM) is retried, up to this many runs in all.
MAX_ATTEMPTS = int(os.environ.get("HEAPLOG_MAX_ATTEMPTS", "3"))
RETRY_DELAY_SECONDS = int(os.environ.get("HEAPLOG_RETRY_DELAY_SECONDS", "1800"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

app = Quart(__name__)
# Smallest dump first, as (size, sequence, job): small dumps need the least memory and
# shouldn't wait behind a big one that's waiting for the node to free some up.
_queue: asyncio.PriorityQueue = asyncio.PriorityQueue()
_sequence = itertools.count()
_http_session: aiohttp.ClientSession | None = None


@app.before_serving
async def startup() -> None:
    global _http_session
    _http_session = aiohttp.ClientSession()
    app.add_background_task(_worker)
    log.info("heap-logger started on port %d, heapdump dir: %s", PORT, HEAPDUMP_DIR)


@app.after_serving
async def shutdown() -> None:
    if _http_session:
        await _http_session.close()


@app.post("/ingest")
async def ingest():
    data = await request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        return {"error": "invalid JSON"}, 400
    missing = [f for f in ("heapdump_path", "exception_logger_url", "server_id") if f not in data]
    if missing:
        return {"error": f"missing fields: {missing}"}, 400
    _enqueue(data)
    log.info("queued %s from %s (queue depth: %d)", data["heapdump_path"], data["server_id"], _queue.qsize())
    return "", 202


def _dump_path(job: dict) -> str:
    return os.path.join(HEAPDUMP_DIR, os.path.basename(job["heapdump_path"]))


def _enqueue(job: dict) -> None:
    try:
        size = os.path.getsize(_dump_path(job))
    except OSError:
        size = 0  # goes first, and _process logs it missing
    _queue.put_nowait((size, next(_sequence), job))


async def _worker() -> None:
    while True:
        _, _, job = await _queue.get()
        try:
            await _process(job)
        except Exception:
            log.exception("unhandled error processing %s", job.get("heapdump_path"))
        finally:
            _queue.task_done()


async def _process(job: dict) -> None:
    exception_logger_url: str = job["exception_logger_url"]
    # The tracker's ingest token, passed through from the plugin. Absent from plugins
    # older than ingest tokens, whose tracker didn't ask for one.
    exception_logger_token: str | None = job.get("exception_logger_token")
    server_id: str = job["server_id"]

    heap_path = _dump_path(job)

    if not os.path.isfile(heap_path):
        log.error("heapdump not found: %s", heap_path)
        return

    dump_mb = os.path.getsize(heap_path) // (1024 * 1024)
    needed_mb = int(dump_mb * MEMORY_PER_DUMP_BYTE)
    ceiling_mb = _meminfo_mb("MemTotal") - NODE_RESERVE_MB
    limit_mb = _cgroup_limit_mb()
    if limit_mb is not None:
        ceiling_mb = min(ceiling_mb, limit_mb)
    if needed_mb > ceiling_mb:
        await _give_up(job, heap_path, f"Dump of {dump_mb} MiB needs about {needed_mb} MiB, "
                       f"more than heaptool can have on this node ({ceiling_mb} MiB)")
        return

    if not await _wait_for_memory(job, heap_path, needed_mb):
        _enqueue(job)
        return

    extra = shlex.split(HEAPTOOL_EXTRA_ARGS) if HEAPTOOL_EXTRA_ARGS.strip() else []
    cmd = [HEAPTOOL_PATH, "--json"] + extra + [heap_path]
    log.info("running: %s", " ".join(cmd))

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_bytes, stderr_bytes = await proc.communicate()

    if stderr_bytes:
        log.info("[heaptool] %s", stderr_bytes.decode(errors="replace").rstrip())

    # A negative return code means a signal killed heaptool, usually the OOM killer, and
    # it's worth another try once memory frees up.
    if proc.returncode < 0:
        attempt = job.get("attempt", 1)
        if attempt < MAX_ATTEMPTS:
            log.error("heaptool killed by signal %d on %s (attempt %d of %d), retrying in %ds",
                      -proc.returncode, heap_path, attempt, MAX_ATTEMPTS, RETRY_DELAY_SECONDS)
            app.add_background_task(_requeue, {**job, "attempt": attempt + 1}, RETRY_DELAY_SECONDS)
            return
        await _give_up(job, heap_path, f"heaptool was killed by signal {-proc.returncode} "
                       f"on all {attempt} attempts")
        return

    raw_stdout = stdout_bytes.decode(errors="replace").strip()
    try:
        patterns = json.loads(raw_stdout) if raw_stdout else []
    except json.JSONDecodeError:
        patterns = None
    # Exit 0 with no output is a clean dump, and exit 1 with a list is leaks found (an empty
    # list when every pattern is under --min-pattern-leaked). heaptool also exits 1 when it
    # fails, but prints nothing to stdout then.
    if proc.returncode not in (0, 1) or not isinstance(patterns, list) \
            or (proc.returncode == 1 and not raw_stdout):
        if raw_stdout:
            log.error("heaptool output was: %.500s", raw_stdout)
        await _give_up(job, heap_path, f"heaptool exited with code {proc.returncode} "
                       "without a list of leak patterns")
        return

    _move_to_processed(heap_path)

    if not patterns:
        log.info("no leak patterns found")
        return

    log.info("found %d leak pattern(s), reporting to %s", len(patterns), exception_logger_url)
    timestamp_ms = int(time.time() * 1000)
    for pattern in patterns:
        await _post_exception(exception_logger_url, exception_logger_token,
                              _build_exception(pattern, server_id, timestamp_ms))


def _move_to_processed(heap_path: str) -> None:
    processed_dir = os.path.join(HEAPDUMP_DIR, "processed")
    os.makedirs(processed_dir, exist_ok=True)
    dest = os.path.join(processed_dir, os.path.basename(heap_path))
    shutil.move(heap_path, dest)
    log.info("moved %s -> %s", heap_path, dest)
    _sweep_processed(processed_dir)


async def _give_up(job: dict, heap_path: str, reason: str) -> None:
    """Reports a dump that couldn't be analyzed to the exception-logger, and sets it aside"""
    log.error("giving up on %s: %s", heap_path, reason)
    _move_to_processed(heap_path)
    await _post_exception(job["exception_logger_url"], job.get("exception_logger_token"),
                          _build_failure(reason, heap_path, job["server_id"]))


def _meminfo_mb(field: str) -> int:
    """A field of /proc/meminfo in MiB. In a container this is the node's, not the pod's."""
    with open("/proc/meminfo") as f:
        for line in f:
            if line.startswith(field + ":"):
                return int(line.split()[1]) // 1024
    raise KeyError(field)


def _cgroup_limit_mb() -> int | None:
    try:
        with open("/sys/fs/cgroup/memory.max") as f:
            value = f.read().strip()
    except OSError:
        return None
    return None if value == "max" else int(value) // (1024 * 1024)


async def _wait_for_memory(job: dict, heap_path: str, needed_mb: int) -> bool:
    """Whether the node has enough memory available to run heaptool on this dump now.

    If not, this waits one poll interval and returns False, and the caller puts the job back
    in the queue: the next try is then on whichever dump is smallest, which may be one that
    arrived in the meantime, rather than holding every dump behind this one.
    """
    available_mb = _meminfo_mb("MemAvailable")
    now = time.monotonic()
    if available_mb >= needed_mb + NODE_RESERVE_MB:
        if "waiting_since" in job:
            log.info("waited %ds for memory for %s", int(now - job.pop("waiting_since")), heap_path)
            job.pop("logged_wait")
        return True
    job.setdefault("waiting_since", now)
    if now - job.get("logged_wait", now - 600) >= 600:
        log.info("waiting for memory for %s: needs %d MiB + %d MiB reserve, node has %d MiB available",
                 heap_path, needed_mb, NODE_RESERVE_MB, available_mb)
        job["logged_wait"] = now
    await asyncio.sleep(MEMORY_POLL_SECONDS)
    return False


async def _requeue(job: dict, delay_seconds: int) -> None:
    await asyncio.sleep(delay_seconds)
    _enqueue(job)


def _sweep_processed(processed_dir: str) -> None:
    if RETENTION_DAYS <= 0:
        return
    cutoff = time.time() - RETENTION_DAYS * 86400
    for p in Path(processed_dir).iterdir():
        if p.is_file() and p.stat().st_mtime < cutoff:
            log.info("deleting expired dump: %s", p)
            p.unlink(missing_ok=True)


def _build_exception(pattern: dict, server_id: str, timestamp_ms: int) -> dict:
    instance_count: int = pattern["instance_count"]
    chain: list[dict] = pattern["chain"]
    first_class: str = chain[0]["class_name"] if chain else "unknown"

    frames = [
        {
            "class_name": entry["class_name"],
            "method": entry["field_name"] if entry["field_name"] else "<ref>",
            "file": None,
            "line": -1,
        }
        for entry in chain
    ]

    return {
        "schema_version": 1,
        "server_id": server_id,
        "timestamp_ms": timestamp_ms,
        "level": "ERROR",
        "logger": "com.playmonumenta.memoryleak.HeapAnalyzer",
        "thread": "heap-worker",
        "message": "Memory leak detected in heap dump",
        "exception": {
            "class_name": "com.playmonumenta.memoryleak.MemoryLeakException",
            "message": f"Leaked: {first_class} × {instance_count}",
            "frames": frames,
            "cause": None,
        },
    }


def _build_failure(reason: str, heap_path: str, server_id: str) -> dict:
    # The tracker groups by exception class and message (numbers normalized away), so each
    # kind of failure is one group; the dump's path goes in the log message, which isn't
    # part of the fingerprint.
    return {
        "schema_version": 1,
        "server_id": server_id,
        "timestamp_ms": int(time.time() * 1000),
        "level": "ERROR",
        "logger": "com.playmonumenta.memoryleak.HeapAnalyzer",
        "thread": "heap-worker",
        "message": f"Could not analyze heap dump {heap_path}",
        "exception": {
            "class_name": "com.playmonumenta.memoryleak.HeapAnalysisFailedException",
            "message": reason,
            "frames": [],
            "cause": None,
        },
    }


async def _post_exception(url: str, token: str | None, payload: dict) -> None:
    assert _http_session is not None
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        async with _http_session.post(url, json=payload, headers=headers) as resp:
            if resp.status not in (200, 201, 202, 204):
                body = await resp.text()
                log.warning("exception-logger returned %d: %.200s", resp.status, body)
    except Exception as e:
        log.error("failed to POST to exception-logger (%s): %s", url, e)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT)
