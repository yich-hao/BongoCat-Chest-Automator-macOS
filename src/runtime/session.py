"""One LLDB bootstrap per watcher session, followed by a local game connection."""

import fcntl
import json
import os
import queue
import shlex
import socket
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from project.build import runtime_image
from project.config import configured_game_app, validate_game_app
from runtime.bootstrap import PREFIX
from runtime.transport import GameConnection, peer_pid

INITIALIZATION_ERRORS = {
    "Live game instances not initialized",
    "Local Steam identity unavailable",
    "Lobby membership unavailable",
}


def game_access_path(root):
    return Path(root) / ".state/game-access.lock"


@contextmanager
def game_access(root):
    path = game_access_path(root)
    path.parent.mkdir(exist_ok=True)
    with path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


class RuntimeUnavailableError(RuntimeError):
    """A queued query did not complete; retrying reads is safe, opening requests are not."""


class RuntimeEndedError(RuntimeError):
    """Release this session before read-only recovery can attach to a fresh game."""


class RuntimeCleanupError(RuntimeError):
    """Debugger release was not confirmed; never resume automatically."""


class RuntimePausedError(RuntimeEndedError):
    """Release the debugger and wait for a fresh, read-only initialization."""


class SystemSleepError(RuntimePausedError):
    """A power notification or the continuous clock detected system sleep."""


class GameProcessUnavailableError(RuntimePausedError):
    """The game process has exited or is absent, so watch for a fresh PID."""


def game_pid(app):
    found = subprocess.run(["pgrep", "-x", "BongoCat"], capture_output=True, text=True)
    pids = found.stdout.split()
    if not pids:
        raise GameProcessUnavailableError("Game is not running")
    if len(pids) != 1:
        raise RuntimeError("Exactly one running BongoCat process is required")
    pid = int(pids[0])
    try:
        executable = Path(
            subprocess.check_output(["ps", "-p", str(pid), "-o", "comm="], text=True).strip()
        ).resolve()
    except subprocess.CalledProcessError as error:
        raise GameProcessUnavailableError("Game exited during process discovery") from error
    if executable != (Path(app) / "Contents/MacOS/BongoCat").resolve():
        raise RuntimeError(
            "Running Bongo Cat does not match config.json. Start the configured game or update --set-game-path; no attachment performed."
        )
    return pid


class NativeSession:
    def __init__(self, root, log, pid=None, app=None, interrupt=None, progress=None):
        self.root, self.log, self.sequence = Path(root), log, 0
        # Darwin's continuous clock includes sleep; Python's mach_absolute_time clock does not.
        self.sleep_baseline = time.clock_gettime(time.CLOCK_MONOTONIC_RAW) - time.monotonic()
        self.messages = queue.Queue()
        self.interrupt = interrupt
        self.progress = progress
        self.app = (
            validate_game_app(app)
            if app is not None
            else configured_game_app(self.root, interactive=False)
        )
        if pid is None:
            pid = game_pid(self.app)
        self.pid = pid
        try:
            executable = Path(
                subprocess.check_output(["ps", "-p", str(pid), "-o", "comm="], text=True).strip()
            ).resolve()
        except subprocess.CalledProcessError as error:
            raise GameProcessUnavailableError("Game exited before debugger attachment") from error
        if executable != (self.app / "Contents/MacOS/BongoCat").resolve():
            raise RuntimeError(
                "Running Bongo Cat does not match config.json. Start the configured game or update --set-game-path; no attachment performed."
            )
        self.connection = None
        self.temporary = tempfile.TemporaryDirectory(prefix="bongo-", dir="/tmp")
        try:
            helper = runtime_image(self.root)
            endpoint = Path(self.temporary.name) / "rpc"
            fields = [str(pid), str(self.app), str(helper), str(endpoint), str(os.getpid())]
            directory = getattr(log, "directory", None)
            if isinstance(directory, Path) and os.environ.get("BONGO_ATTACH_PACKETS") == "1":
                fields.append(str(directory / f"attach-{pid}-{time.time_ns()}.log"))
            command = shlex.join(fields)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                listener.bind(str(endpoint))
                listener.listen(1)
                with game_access(self.root):
                    self.check_awake()
                    architecture, self.adapter = self._connect(command)
                try:
                    listener.settimeout(2)
                    sock, _ = listener.accept()
                    self.connection = GameConnection(sock)
                    if peer_pid(sock) != self.pid:
                        raise RuntimeError("Unexpected game connection peer")
                    hello = self.connection.receive(2, self.check_awake)
                except OSError as error:
                    self.check_game_process()
                    raise RuntimeUnavailableError(
                        f"Game connection setup failed: {error}"
                    ) from error
                if hello != dict(event="hello", version=1, pid=self.pid):
                    raise RuntimeError("Invalid game connection greeting")
            self.log(
                "runtime-ready",
                pid=self.pid,
                architecture=architecture,
                transport="local-socket",
                adapter=self.adapter,
            )
        except BaseException:
            if self.connection:
                self.connection.close()
            self.temporary.cleanup()
            raise

    def _connect(self, command):
        self.process = subprocess.Popen(
            [
                "lldb",
                "--no-lldbinit",
                "--batch",
                "-o",
                "command script import " + shlex.quote(str(self.root / "src/runtime/bootstrap.py")),
                "-o",
                "bongo-runtime-session " + command,
            ],
            cwd=self.root,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        try:
            reply = self._message(90)
            if reply.get("event") != "ready":
                raise RuntimeError("Runtime session failed: " + str(reply))
        except (KeyboardInterrupt, RuntimePausedError):
            self._close(wait_for_attach=True)
            raise
        except BaseException:
            self._close()
            self.check_game_process()
            raise

        self._close()
        return reply["architecture"], reply["adapter"]

    def _read(self):
        try:
            for line in self.process.stdout:
                if line.startswith(PREFIX):
                    message = json.loads(line[len(PREFIX) :])
                    if not isinstance(message, dict):
                        raise ValueError("Debugger message must be an object")
                    self.messages.put(message)
                else:
                    self.log("debugger", message=line.rstrip())
        except Exception as error:
            self.messages.put(dict(event="fatal", error=f"Debugger output failed: {error}"))
        finally:
            self.messages.put(dict(event="eof"))

    def _message(self, timeout):
        deadline = time.monotonic() + timeout
        while True:
            if getattr(self, "interrupt", None):
                self.interrupt()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("Debugger response timed out; no automatic retry")
            try:
                message = self.messages.get(timeout=min(0.1, remaining))
            except queue.Empty:
                continue
            if message.get("event") == "progress":
                stage = message.get("stage")
                if not isinstance(stage, str):
                    raise RuntimeError("Invalid debugger progress message")
                if getattr(self, "progress", None):
                    self.progress(stage)
                continue
            if message.get("event") == "diagnostic":
                self.log("debugger-timing", **{k: v for k, v in message.items() if k != "event"})
                continue
            return message

    def request(self, action, **fields):
        started = time.perf_counter()
        try:
            with game_access(self.root):
                return self._request(action, **fields)
        except Exception as error:
            self.log(
                "runtime-error",
                action=action,
                elapsed=time.perf_counter() - started,
                error=str(error),
            )
            raise

    def _request(self, action, **fields):
        self.check_awake()
        self.sequence += 1
        request = dict(fields, action=action, id=self.sequence, expiresUnixTime=time.time() + 8)
        self.log("runtime-request", request=request)
        started = time.perf_counter()
        try:
            self.connection.send(request)
            reply = self.connection.receive(10, self.check_awake)
        except (OSError, ValueError) as error:
            self.check_game_process()
            raise RuntimeUnavailableError(
                f"Game connection lost or reply invalid: {error}"
            ) from error
        if reply.get("event") != "reply" or reply.get("id") != self.sequence:
            raise RuntimeError("Unexpected game reply; no retry: " + str(reply))
        self.log("runtime-reply", **dict(reply, elapsed=time.perf_counter() - started))
        data = reply.get("data")
        if not isinstance(data, dict):
            raise RuntimeError("Game reply data must be an object; no automatic retry")
        if data.get("sessionEnded"):
            error_type = (
                GameProcessUnavailableError if data.get("gameExited") else RuntimeEndedError
            )
            raise error_type(
                data.get("error", "Game session ended")
                + "; release the old session before recovery"
            )
        self.check_awake()
        if not data.get("transportUncertain") and data.get("version") != 1:
            raise RuntimeError("Native protocol version mismatch; no automatic retry")
        if action not in ("open", "open-batch", "prepare"):
            if data.get("transportUncertain") or data.get("status") == "expired":
                raise RuntimeUnavailableError(data.get("error", "Queued read expired"))
            if data.get("status") == "error":
                message = data.get("error", "Native query failed")
                if message in INITIALIZATION_ERRORS:
                    raise RuntimeUnavailableError(message)
                raise RuntimeError(message)
        return data

    def check_awake(self):
        if getattr(self, "interrupt", None):
            self.interrupt()
        slept = (
            time.clock_gettime(time.CLOCK_MONOTONIC_RAW) - time.monotonic() - self.sleep_baseline
        )
        if slept > 1:
            self.log("sleep-detected", sleepSeconds=round(slept, 1), resourceRetry=False)
            raise SystemSleepError(
                "System sleep/resume detected; release this session before read-only recovery"
            )
        self.check_game_process()

    def check_game_process(self):
        if getattr(self, "pid", None):
            try:
                os.kill(self.pid, 0)
            except ProcessLookupError:
                raise GameProcessUnavailableError("Game process exited") from None

    def close(self):
        acknowledged = False
        try:
            if self.progress:
                self.progress("Closing game connection", cleanup=True)
            self.sequence += 1
            self.connection.send(dict(action="close", id=self.sequence))
            deadline = time.monotonic() + 2
            while True:
                message = self.connection.receive(
                    deadline - time.monotonic(), self.check_game_process
                )
                if message == dict(event="closed", id=self.sequence):
                    acknowledged = True
                    self.connection.receive(deadline - time.monotonic(), self.check_game_process)
                    raise ValueError("Game sent data after acknowledging shutdown")
                if message.get("event") != "reply" or message.get("id") != self.sequence - 1:
                    raise ValueError("Unexpected game connection shutdown reply")
        except (GameProcessUnavailableError, ConnectionError):
            self.log(
                "adapter-cleanup",
                confirmed=True,
                reason="acknowledged" if acknowledged else "peer closed",
            )
        except (OSError, ValueError) as error:
            # Closing the controller socket invalidates the session even if no ACK arrives.
            self.log("adapter-cleanup", confirmed=False, error=str(error))
        finally:
            self.connection.close()
            self.temporary.cleanup()

    def _close(self, *, wait_for_attach=False):
        began = time.monotonic()
        if self.process.poll() is None:
            if getattr(self, "progress", None):
                self.progress(
                    "Waiting for debugger startup and detachment"
                    if wait_for_attach
                    else "Detaching debugger",
                    cleanup=True,
                )
            try:
                self.process.stdin.write('{"action":"close"}\n')
                self.process.stdin.flush()
                self.process.stdin.close()
            except (BrokenPipeError, OSError):
                pass
            try:
                self.process.wait(timeout=90 if wait_for_attach else 15)
            except subprocess.TimeoutExpired:
                if wait_for_attach:
                    raise RuntimeCleanupError(
                        "Attach did not reach a safe detach point. See logs before restarting."
                    ) from None
                self.process.terminate()
                try:
                    self.process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    raise RuntimeCleanupError(
                        "Debugger did not exit; check game/debugger before restarting"
                    ) from None
        self.reader.join(timeout=2)
        detach_failed = False
        cleanup_confirmed = False
        while not self.messages.empty():
            message = self.messages.get()
            self.log("runtime-shutdown", data=message)
            if message.get("event") == "detached" and not message.get("success"):
                detach_failed = True
            if message.get("event") in ("not-attached", "session-ended") or (
                message.get("event") == "detached" and message.get("success")
            ):
                cleanup_confirmed = True
        self.log(
            "debugger-cleanup",
            elapsed=time.monotonic() - began,
            confirmed=cleanup_confirmed and not detach_failed,
            exitCode=self.process.poll(),
        )
        if detach_failed:
            raise RuntimeCleanupError("Debugger detach failed; automatic recovery is disabled")
        if not cleanup_confirmed:
            raise RuntimeCleanupError(
                "Debugger cleanup was not confirmed; automatic recovery is disabled"
            )
