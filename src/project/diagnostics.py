"""Ordered runtime events and opt-in diagnostic logs."""

import datetime
import json
import threading
import time
import uuid
from pathlib import Path


def clean(value):
    return "".join(c if c.isprintable() else " " for c in str(value))


class Log:
    def __init__(self, root, enabled=False, watch=False, opening=False, directory=None):
        self.directory, self.lock = None, threading.Lock()
        if enabled:
            stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H-%M-%SZ")
            name = (
                ("watch-" if watch else "open-once-" if opening else "scan-")
                + stamp
                + "-"
                + uuid.uuid4().hex[:8]
            )
            self.directory = Path(directory) if directory else Path(root) / "tests/output" / name
            self.directory.mkdir(parents=True, exist_ok=True)
            print("Debug evidence:", self.directory, flush=True)

    def __call__(self, phase, **fields):
        row = dict(
            fields,
            phase=phase,
            timestamp=datetime.datetime.now(datetime.timezone.utc).isoformat(),
            uptime=time.monotonic(),
        )
        with self.lock:
            if self.directory:
                with (self.directory / "events.jsonl").open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            if phase == "startup":
                print(f"{row['timestamp']} Startup: {fields['stage']}", flush=True)
            if phase == "shutdown":
                print(f"{row['timestamp']} Shutdown: {fields['stage']}", flush=True)
            if phase in (
                "runtime-ready",
                "opening-result",
                "schedule",
                "error",
                "stopped",
                "recovering",
                "game-log",
                "game-process-changed",
                "membership",
                "manual-check",
                "sleep-detected",
                "power",
                "target-policy",
                "watcher-command",
                "runtime-error",
                "debugger-cleanup",
                "adapter-cleanup",
            ):
                print(
                    row["timestamp"] + " " + phase + ": " + json.dumps(fields, ensure_ascii=False),
                    flush=True,
                )
