"""Atomic UTF-8 JSON writes shared by configuration and runtime state."""

import contextlib
import fcntl
import json
import os
import tempfile
import time
from pathlib import Path


def write_json(path, data):
    path = Path(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.stem}-",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            json.dump(data, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@contextlib.contextmanager
def launch_gate(root, cancel=None):
    directory = Path(root) / ".state"
    directory.mkdir(exist_ok=True)
    with (directory / "launch.lock").open("a") as gate:
        while True:
            if cancel:
                cancel()
            try:
                fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(0.1)
        yield
