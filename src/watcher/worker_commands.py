"""Single pending local command for the watcher, with a private reply per caller."""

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
        self.generation = generation

    def _read(self):
        try:
            return json.loads(self.pending.read_text())
        except (FileNotFoundError, ValueError):
            return None

    def peek(self):
        return self._available(self._read())

    def _available(self, command, *, report_expiry=False):
        if (
            isinstance(command, dict)
            and command.get("generation") == self.generation
            and command.get("action") in ("scan", "open-once", "watch")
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

    def receive(self):
        if not self.pending.exists():
            return None
        with (self.directory / "command.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            command = self._available(self._read(), report_expiry=True)
            self.pending.unlink(missing_ok=True)
            return command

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

    def call(self, action, value, running):
        deadline = time.monotonic() + 180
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
                if self._available(self._read(), report_expiry=True):
                    raise RuntimeError("A watcher command is pending. Try again shortly.")
                write_json(self.pending, command)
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
                            if self._read() == command:
                                self.pending.unlink(missing_ok=True)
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
