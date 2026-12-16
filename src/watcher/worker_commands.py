"""Local watcher commands with a priority opening slot and private replies."""

import fcntl
import json
import tempfile
import time
from pathlib import Path

from project.storage import write_json


class WorkerCommands:
    def __init__(self, root, generation):
        self.directory = Path(root) / ".state"
        self.pending = self.directory / "command.json"
        self.priority = self.directory / "open-now.json"
        self.generation = generation

    def _read(self, path):
        try:
            return json.loads(path.read_text())
        except (FileNotFoundError, ValueError):
            return None

    def peek(self):
        return self._available(self._read(self.priority)) or self._available(
            self._read(self.pending)
        )

    def _available(self, command, *, report_expiry=False):
        if (
            isinstance(command, dict)
            and command.get("generation") == self.generation
            and command.get("action") in ("scan", "watch", "open-now")
            and "value" in command
        ):
            try:
                if self.reply_path(command).parent.is_dir():
                    if time.monotonic() < command["expires"]:
                        return command
                    if report_expiry:
                        self.reply(command, error="The watcher did not accept the command in time.")
            except (KeyError, TypeError, RuntimeError):
                pass
        return None

    def receive(self, action=None, *, exclude=None):
        paths = (self.priority, self.pending)
        if action == "open-now":
            paths = (self.priority,)
        elif exclude == "open-now":
            paths = (self.pending,)
        if not any(path.exists() for path in paths):
            return None
        with (self.directory / "command.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for path in paths:
                command = self._available(self._read(path), report_expiry=True)
                path.unlink(missing_ok=True)
                if command:
                    return command
        return None

    def reply_path(self, command):
        name = command["reply"]
        if Path(name).name != name or not name.startswith("command-"):
            raise RuntimeError("Invalid watcher reply path")
        return self.directory / name / "reply.json"

    def reply(self, command, **result):
        try:
            write_json(self.reply_path(command), result)
        except FileNotFoundError:
            pass

    def call(self, action, value, running, *, wake=None):
        # A late connection and its initial snapshot can precede 120s of verification.
        deadline = time.monotonic() + (240 if action == "open-now" else 180)
        path = self.priority if action == "open-now" else self.pending
        with tempfile.TemporaryDirectory(prefix="command-", dir=self.directory) as directory:
            command = dict(
                action=action,
                value=value,
                generation=self.generation,
                expires=min(deadline, time.monotonic() + 60),
                reply=Path(directory).name,
            )
            with (self.directory / "command.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                if self._available(self._read(path), report_expiry=True):
                    raise RuntimeError("A watcher command is pending. Try again shortly.")
                write_json(path, command)
            if wake:
                wake()
            reply = self.reply_path(command)
            waiting_for_acceptance = True
            while time.monotonic() < deadline:
                try:
                    result = json.loads(reply.read_text())
                except FileNotFoundError:
                    if not running():
                        raise RuntimeError(
                            "The watcher exited before replying. Check logs."
                        ) from None
                    if waiting_for_acceptance and time.monotonic() >= command["expires"]:
                        with (self.directory / "command.lock").open("a") as lock:
                            fcntl.flock(lock, fcntl.LOCK_EX)
                            if self._read(path) == command:
                                path.unlink(missing_ok=True)
                                raise RuntimeError(
                                    "The watcher did not accept the command in time."
                                ) from None
                        waiting_for_acceptance = False
                    time.sleep(0.1)
                    continue
                if result.get("error"):
                    raise RuntimeError(result["error"])
                return result
            raise RuntimeError("The watcher did not reply. Check logs for the outcome.")
