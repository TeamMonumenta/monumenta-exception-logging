#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Byron Marohn
"""End-to-end smoke test for the exception reporter plugin.

For each target platform this starts a real server with the freshly built plugin jar,
points EXCEPTLOG_INGEST_URL at a stub HTTP endpoint run by this script, triggers the
plugin's test command from the console, and checks that the resulting event arrives
with the expected shape. Standard library only.

Usage:
    ./run.py                                  # all default targets
    ./run.py paper:1.20.4                     # one target
    ./run.py paper:1.20.4 paper:1.21.4        # several versions
    ./run.py --no-build velocity:3.5.0-SNAPSHOT

Server jars come from the PaperMC download API and are cached, along with each server's
working directory, under integration-test/.cache/ so repeat runs start quickly.
"""

from __future__ import annotations

import argparse
import hashlib
import http.server
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
PLUGIN_DIR = HERE.parent
CACHE = HERE / ".cache"
JAR_PREFIX = "MonumentaExceptionReporter-"
USER_AGENT = "monumenta-exception-reporter-integration-test"
FILL_API = "https://fill.papermc.io/v3/projects"

DEFAULT_TARGETS = ["paper:1.20.4", "velocity:3.5.0-SNAPSHOT"]

SYNTHETIC_CLASS_PREFIX = "com.playmonumenta.test.SyntheticException"


@dataclass(frozen=True)
class Platform:
    project: str
    test_command: str
    stop_command: str
    ready_pattern: str
    startup_timeout: float
    extra_args: Callable[[int], list[str]]
    prepare: Callable[[Path, int], None]


def _prepare_paper(server_dir: Path, port: int) -> None:
    (server_dir / "eula.txt").write_text("eula=true\n")
    # Rewritten every run so the port always matches; Paper fills in the other keys.
    (server_dir / "server.properties").write_text(
        f"server-port={port}\n"
        "online-mode=false\n"
        "level-type=minecraft\\:flat\n"
        'generator-settings={"layers":[{"block":"minecraft:bedrock","height":1}],"biome":"minecraft:plains"}\n'
        "generate-structures=false\n"
        "spawn-protection=0\n"
    )


def _prepare_velocity(_server_dir: Path, _port: int) -> None:
    # Velocity writes a default velocity.toml on first start; the port goes on the
    # command line so the generated config never needs editing.
    pass


PLATFORMS: dict[str, Platform] = {
    "paper": Platform(
        project="paper",
        test_command="excepttest",
        stop_command="stop",
        ready_pattern=r"Done \([0-9.]+s\)!",
        # The first run downloads the vanilla jar and libraries, then generates a world.
        startup_timeout=300,
        extra_args=lambda _port: ["--nogui"],
        prepare=_prepare_paper,
    ),
    "velocity": Platform(
        project="velocity",
        test_command="excepttestv",
        stop_command="shutdown",
        ready_pattern=r"Done \([0-9.]+s\)!",
        startup_timeout=120,
        extra_args=lambda port: ["--port", str(port)],
        prepare=_prepare_velocity,
    ),
}


# Sent to the plugin as EXCEPTLOG_INGEST_TOKEN; the stub refuses events without it, as
# the real server does.
INGEST_TOKEN = "integration-test-token"


class StubIngest:
    """Minimal stand-in for the Python server's POST /ingest."""

    def __init__(self) -> None:
        self.events: queue.Queue[dict[str, Any]] = queue.Queue()
        events = self.events

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # pylint: disable=invalid-name
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                if self.headers.get("Authorization") != f"Bearer {INGEST_TOKEN}":
                    self.send_response(401)
                    self.end_headers()
                    return
                try:
                    events.put(json.loads(body))
                except json.JSONDecodeError:
                    events.put({"_unparseable": body.decode(errors="replace")})
                self.send_response(204)
                self.end_headers()

            def log_message(self, format: str, *args: Any) -> None:  # pylint: disable=redefined-builtin
                pass

        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._httpd.server_address[1]}/ingest"
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()

    def wait_for(self, predicate: Callable[[dict[str, Any]], bool], timeout: float) -> dict[str, Any] | None:
        deadline = time.monotonic() + timeout
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                event = self.events.get(timeout=remaining)
            except queue.Empty:
                return None
            if predicate(event):
                return event
        return None

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


class ServerProcess:
    """A server child process with its console output captured line by line."""

    def __init__(self, args: list[str], cwd: Path, env: dict[str, str], log_path: Path) -> None:
        self._lines: queue.Queue[str] = queue.Queue()
        self.proc = subprocess.Popen(  # pylint: disable=consider-using-with
            args, cwd=cwd, env=env, text=True, bufsize=1, encoding="utf-8", errors="replace",
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        # Opened after Popen so a failed launch leaves nothing to close.
        self._log = log_path.open("w", encoding="utf-8")  # pylint: disable=consider-using-with
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            self._log.write(line)
            self._log.flush()
            self._lines.put(line.rstrip("\n"))

    def wait_for_line(self, pattern: str, timeout: float) -> str | None:
        regex = re.compile(pattern)
        deadline = time.monotonic() + timeout
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                line = self._lines.get(timeout=min(remaining, 1.0))
            except queue.Empty:
                if self.proc.poll() is not None:
                    return None
                continue
            if regex.search(line):
                return line
        return None

    def send(self, command: str) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(command + "\n")
        self.proc.stdin.flush()

    def stop(self, command: str, timeout: float = 60) -> None:
        if self.proc.poll() is None:
            try:
                self.send(command)
                self.proc.wait(timeout=timeout)
            except (OSError, subprocess.TimeoutExpired):
                self.proc.kill()
                self.proc.wait()
        self._log.close()


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def fetch_json(url: str) -> Any:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def server_jar(project: str, version: str) -> Path:
    """Returns the latest build for project/version, downloading it if it isn't cached.

    Falls back to the newest cached build if the download API can't be reached, so runs
    work offline once a target has been run before.
    """
    try:
        build = fetch_json(f"{FILL_API}/{project}/versions/{version}/builds/latest")
    except OSError as e:
        cached = sorted(
            (CACHE / "jars").glob(f"{project}-{version}-*.jar"),
            key=lambda p: p.stat().st_mtime,
        )
        if not cached:
            raise
        print(f"  download API unreachable ({e}); using cached {cached[-1].name}")
        return cached[-1]

    download = build["downloads"]["server:default"]
    path = CACHE / "jars" / download["name"]
    if path.exists():
        return path

    print(f"  downloading {download['name']}")
    path.parent.mkdir(parents=True, exist_ok=True)
    request = urllib.request.Request(download["url"], headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=300) as response:
        data = response.read()
    digest = hashlib.sha256(data).hexdigest()
    if digest != download["checksums"]["sha256"]:
        raise RuntimeError(f"checksum mismatch for {download['name']}: got {digest}")
    tmp = path.with_suffix(".part")
    tmp.write_bytes(data)
    tmp.rename(path)
    return path


def build_plugin() -> None:
    print("Building plugin")
    subprocess.run(["./gradlew", "build", "-q"], cwd=PLUGIN_DIR, check=True)


def plugin_jar() -> Path:
    jars = [
        p for p in (PLUGIN_DIR / "build" / "libs").glob(f"{JAR_PREFIX}*.jar")
        if not p.name.endswith(("-sources.jar", "-javadoc.jar"))
    ]
    if not jars:
        raise RuntimeError("no plugin jar in plugin/build/libs; build first or drop --no-build")
    return max(jars, key=lambda p: p.stat().st_mtime)


def check_event(event: dict[str, Any], server_id: str) -> list[str]:
    """Returns a list of problems with a received synthetic test event; empty means pass."""
    problems: list[str] = []
    exc = event.get("exception") or {}

    def expect(cond: bool, what: str) -> None:
        if not cond:
            problems.append(what)

    expect(event.get("schema_version") == 1, f"schema_version is {event.get('schema_version')!r}, expected 1")
    expect(event.get("server_id") == server_id, f"server_id is {event.get('server_id')!r}, expected {server_id!r}")
    expect(event.get("level") == "ERROR", f"level is {event.get('level')!r}, expected 'ERROR'")
    expect(isinstance(event.get("timestamp_ms"), int), "timestamp_ms missing or not an int")
    expect(bool(event.get("logger")), "logger is empty")
    expect(bool(event.get("thread")), "thread is empty")
    expect("Synthetic test exception" in str(event.get("message")), f"message is {event.get('message')!r}")
    expect(str(exc.get("class_name", "")).startswith(SYNTHETIC_CLASS_PREFIX),
           f"exception.class_name is {exc.get('class_name')!r}")
    expect("Synthetic test exception" in str(exc.get("message")), f"exception.message is {exc.get('message')!r}")
    frames = exc.get("frames") or []
    expect(len(frames) > 0, "exception.frames is empty")
    if frames:
        expect(all({"class_name", "method", "line"} <= f.keys() for f in frames), "a frame is missing required keys")
    return problems


def run_target(target: str, jar: Path, java: str) -> tuple[bool, str]:
    name, _, version = target.partition(":")
    platform = PLATFORMS.get(name)
    if platform is None or not version:
        return False, f"unknown target {target!r}; expected one of {sorted(PLATFORMS)} as <platform>:<version>"

    server_jar_path = server_jar(platform.project, version)
    server_dir = CACHE / "servers" / f"{name}-{version}"
    plugins_dir = server_dir / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    for old in plugins_dir.glob(f"{JAR_PREFIX}*.jar"):
        old.unlink()
    shutil.copy2(jar, plugins_dir / jar.name)

    port = free_port()
    platform.prepare(server_dir, port)

    server_id = f"itest-{name}-{version}"
    ingest = StubIngest()
    env = dict(os.environ)
    env.update({"EXCEPTLOG_INGEST_URL": ingest.url, "EXCEPTLOG_INGEST_TOKEN": INGEST_TOKEN,
                "EXCEPTLOG_SERVER_NAME": server_id})
    for var in ("EXCEPTLOG_MIN_LEVEL", "EXCEPTLOG_VERBOSE", "HEAPLOG_INGEST_URL", "HEAPLOG_AUTO_DUMP"):
        env.pop(var, None)

    log_path = server_dir / "integration-test.log"
    args = [java, "-Xmx1G", "-jar", str(server_jar_path), *platform.extra_args(port)]
    server: ServerProcess | None = None
    try:
        server = ServerProcess(args, server_dir, env, log_path)
        if server.wait_for_line(platform.ready_pattern, platform.startup_timeout) is None:
            return False, f"server did not finish starting; see {log_path}"
        server.send(platform.test_command)
        event = ingest.wait_for(
            lambda e: str((e.get("exception") or {}).get("class_name", "")).startswith(SYNTHETIC_CLASS_PREFIX),
            timeout=20,
        )
        if event is None:
            return False, f"no synthetic exception event reached the stub ingest; see {log_path}"
        problems = check_event(event, server_id)
        if problems:
            return False, "event received but malformed:\n    " + "\n    ".join(problems)
        return True, f"event received from {event['logger']!r} with {len(event['exception']['frames'])} frames"
    finally:
        if server is not None:
            server.stop(platform.stop_command)
        ingest.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("targets", nargs="*", default=DEFAULT_TARGETS,
                        help=f"<platform>:<version> to test (default: {' '.join(DEFAULT_TARGETS)})")
    parser.add_argument("--no-build", action="store_true", help="use the existing jar in plugin/build/libs")
    parser.add_argument("--java", default="java", help="java executable to run servers with (default: java)")
    opts = parser.parse_args()

    if not opts.no_build:
        build_plugin()
    jar = plugin_jar()
    print(f"Plugin jar: {jar.name}")

    results: list[tuple[str, bool, str]] = []
    for target in opts.targets:
        print(f"[{target}] starting")
        try:
            ok, detail = run_target(target, jar, opts.java)
        except Exception as e:  # pylint: disable=broad-exception-caught
            ok, detail = False, f"{type(e).__name__}: {e}"
        print(f"[{target}] {'PASS' if ok else 'FAIL'}: {detail}")
        results.append((target, ok, detail))

    failed = [t for t, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed" + (f"; failed: {' '.join(failed)}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
