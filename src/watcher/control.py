"""Project-local process ownership, status, background commands and log viewing."""

import contextlib
import datetime
import fcntl
import json
import os
import select
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

from project.storage import launch_gate, write_json
from watcher.worker_commands import WorkerCommands


def stamp():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def run_directory(root, mode, debug):
    parent = Path(root) / ("tests/output" if debug else "logs")
    name = (
        mode
        + "-"
        + datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H-%M-%SZ")
        + "-"
        + uuid.uuid4().hex[:8]
    )
    return parent / name


def allowed_log(root, path):
    return any(
        path.is_relative_to(Path(root).resolve() / directory)
        for directory in ("logs", "tests/output")
    )


def saved_status(root):
    try:
        data = json.loads((Path(root) / ".state/current.json").read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        raise RuntimeError(f"Cannot read runtime status: {error}") from error
    if not isinstance(data, dict):
        raise RuntimeError("Invalid runtime status")
    return data


def process_locked(root, name):
    path = Path(root) / ".state" / name
    if not path.exists():
        return False
    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def locked(root):
    return process_locked(root, "worker.lock")


def typing_locked(root):
    return process_locked(root, "typing.lock")


def process_identity(pid):
    return dict(
        pid=pid,
        processStarted=subprocess.check_output(
            ["ps", "-p", str(pid), "-o", "lstart="], text=True
        ).strip(),
        processCommand=subprocess.check_output(
            ["ps", "-p", str(pid), "-o", "command="], text=True
        ).strip(),
    )


class Tee:
    def __init__(self, console, log):
        self.console, self.log = console, log

    def write(self, text):
        self.console.write(text)
        self.log.write(text)
        self.log.flush()
        return len(text)

    def flush(self):
        self.console.flush()
        self.log.flush()

    def isatty(self):
        return self.console.isatty()


class Instance:
    def __init__(self, root, mode, debug=False):
        self.root = Path(root).resolve()
        self.directory = self.root / ".state"
        self.directory.mkdir(exist_ok=True)
        self.check_pending = False
        self.lock = (self.directory / "worker.lock").open("a")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.lock.close()
            raise RuntimeError("Already running; use status, stop or restart") from None
        self.redirects = contextlib.ExitStack()
        self.log_file = None
        self.check_read = self.check_write = None
        try:
            if mode == "watch":
                self.check_read, self.check_write = os.pipe()
                self.redirects.callback(os.close, self.check_read)
                self.redirects.callback(os.close, self.check_write)
                os.set_blocking(self.check_read, False)
                os.set_blocking(self.check_write, False)
            previous = {}
            with contextlib.suppress(RuntimeError):
                previous = saved_status(self.root)
            accounts = previous.get("accounts")
            accounts = accounts if isinstance(accounts, list) else []
            local_user = previous.get("localUser") or next(
                (a.get("steamId") for a in accounts if isinstance(a, dict) and a.get("local")), None
            )
            local_user = local_user if isinstance(local_user, str) else None
            self.data = dict(
                **process_identity(os.getpid()),
                mode=mode,
                debug=debug,
                startedAt=stamp(),
                state="starting",
                startupStage="Starting worker",
                gamePid=None,
                localUser=local_user,
                clicks=previous.get("clicks"),
                balanceSampledAt=previous.get("balanceSampledAt"),
                balanceSampledUnixNs=previous.get("balanceSampledUnixNs"),
                balanceCached=True,
                debuggerCleanup=previous.get("debuggerCleanup", "confirmed"),
                debuggerGamePid=previous.get("debuggerGamePid"),
            )
            run = os.environ.get("BONGO_RUN_DIRECTORY")
            if run:
                self.run_directory = Path(run).resolve()
                if not allowed_log(self.root, self.run_directory):
                    raise RuntimeError("Run directory is outside this project")
            else:
                self.run_directory = run_directory(self.root, mode, debug)
            self.run_directory.mkdir(parents=True, exist_ok=True)
            self.data["log"] = str(self.run_directory / "run.log")
            if not run:
                self.log_file = Path(self.data["log"]).open("a", encoding="utf-8", buffering=1)
                self.redirects.enter_context(
                    contextlib.redirect_stdout(Tee(sys.stdout, self.log_file))
                )
                self.redirects.enter_context(
                    contextlib.redirect_stderr(Tee(sys.stderr, self.log_file))
                )
            self.update()
        except BaseException:
            self.close()
            raise

    def update(self, **fields):
        self.data.update(fields, updatedAt=stamp())
        write_json(self.directory / "current.json", self.data)

    def wake_check(self):
        self.check_pending = True
        if self.check_write is not None:
            with contextlib.suppress(BlockingIOError):
                os.write(self.check_write, b"c")

    def wait_for_check(self, seconds):
        if self.check_pending:
            return
        if self.check_read is None:
            time.sleep(seconds)
        elif select.select([self.check_read], [], [], seconds)[0]:
            with contextlib.suppress(BlockingIOError):
                os.read(self.check_read, 4096)

    def close(self):
        self.check_read = self.check_write = None
        try:
            self.redirects.close()
            if self.log_file:
                self.log_file.close()
        finally:
            self.lock.close()


def owner_pid(root, data):
    if not isinstance(data, dict):
        raise RuntimeError("Invalid process ownership record")
    pid = data.get("pid")
    if type(pid) is not int or pid <= 1:
        raise RuntimeError("Runtime is starting; try stop again shortly")
    try:
        current = process_identity(pid)
    except subprocess.CalledProcessError as error:
        raise RuntimeError("Owner process disappeared; no signal sent") from error
    expected_command = data.get("processCommand")
    command_matches = (
        current["processCommand"] == expected_command
        if expected_command
        else str(Path(root).resolve() / "src/main.py") in current["processCommand"]
    )
    if current["processStarted"] != data.get("processStarted") or not command_matches:
        raise RuntimeError("Process identity does not match; no signal sent")
    return pid


def request_check(root):
    if not locked(root):
        raise RuntimeError("Watcher is not running; use start first")
    data = saved_status(root)
    reject_starting(data)
    if data.get("mode") != "watch" or data.get("state") in ("stopped", "stopping", "error"):
        raise RuntimeError("No active watcher accepts checks")
    if data.get("checkCommandVersion") != 1:
        raise RuntimeError("The running version requires restart before check")
    if data.get("watchMode") == "passive":
        raise RuntimeError("Use scan or open-once while the watcher is passive")
    try:
        os.kill(owner_pid(root, data), signal.SIGUSR1)
    except ProcessLookupError:
        raise RuntimeError("Watcher exited; check was not sent") from None
    if data.get("state") in ("waiting-game", "waiting-ready", "sleeping"):
        print("Priority check requested. See status for reconnection and read results.")
    else:
        print("Priority check requested. See status for the read result.")


def request_command(root, action, value=None):
    data = saved_status(root)
    if not locked(root) or data.get("mode") != "watch":
        raise RuntimeError("Watcher is not running. Use start or start --passive first.")
    reject_starting(data)
    if data.get("workerCommandsVersion") != 1:
        raise RuntimeError("Restart the watcher to use this command")
    generation = data["startedAt"]

    def running():
        return locked(root) and saved_status(root).get("startedAt") == generation

    return WorkerCommands(root, generation).call(action, value, running)


def reject_starting(data):
    if data.get("state") in ("starting", "attaching"):
        raise RuntimeError("Watcher is starting. Use status or stop.")


def ensure_debugger_released(root):
    status = saved_status(root)
    if status.get("debuggerCleanup") not in ("pending", "unconfirmed"):
        return
    pid = status.get("debuggerGamePid")
    if type(pid) is int and pid > 1:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
    raise RuntimeError(
        "Debugger detachment was not confirmed. Quit the affected Bongo Cat process before starting the watcher."
    )


def stop_watcher(root):
    if not locked(root):
        ensure_debugger_released(root)
        return False
    try:
        os.kill(owner_pid(root, saved_status(root)), signal.SIGINT)
    except (ProcessLookupError, RuntimeError):
        if locked(root):
            raise
    began = time.monotonic()
    deadline = began + 40
    next_notice = began
    previous_stage = None
    while locked(root):
        now = time.monotonic()
        if now >= deadline:
            raise RuntimeError("Watcher is still stopping. See status for debugger cleanup.")
        data = saved_status(root)
        stage = data.get("cleanupStage") or "Waiting for watcher to exit"
        if stage != previous_stage or now >= next_notice:
            print(f"Stopping: {stage} ({now - began:.0f}s)", flush=True)
            previous_stage = stage
            next_notice = now + 5
        time.sleep(0.1)
    status = saved_status(root)
    if status.get("debuggerCleanup") in ("pending", "unconfirmed"):
        raise RuntimeError("Watcher exited but debugger detachment was not confirmed. See logs.")
    if status.get("exitCode", 0) != 0:
        raise RuntimeError("Watcher exited with an error. See logs.")
    return True


def stop(root):
    with launch_gate(root):
        typing = typing_locked(root)
        typing_signaled = False
        errors = []
        if typing:
            try:
                path = Path(root) / ".state/typing.json"
                os.kill(owner_pid(root, json.loads(path.read_text())), signal.SIGTERM)
                typing_signaled = True
            except (OSError, ValueError, RuntimeError) as error:
                if typing_locked(root):
                    errors.append(f"Could not stop typing: {error}")
        try:
            watcher = stop_watcher(root)
        except (OSError, RuntimeError) as error:
            watcher = False
            errors.append(str(error))
        if typing_signaled:
            deadline = time.monotonic() + 20
            while typing_locked(root) and time.monotonic() < deadline:
                time.sleep(0.1)
        if typing_locked(root):
            errors.append("Typing is still running.")
        if errors:
            raise RuntimeError(" ".join(errors))
        print("Stopped" if watcher or typing else "Not running")


def start(root, debug=False, watch_mode="active", *, cancel=None):
    with contextlib.ExitStack() as launch:
        launch.enter_context(launch_gate(root, cancel))
        root = Path(root).resolve()
        if locked(root):
            raise RuntimeError("Already running; use status, stop or restart")
        ensure_debugger_released(root)
        run = run_directory(root, "watch", debug)
        run.mkdir(parents=True)
        command = [sys.executable, "-u", str(root / "src/main.py"), "_worker", watch_mode]
        if debug:
            command.append("--debug")
        with (run / "run.log").open("a", encoding="utf-8") as handle:
            child = subprocess.Popen(
                command,
                cwd=root,
                stdin=subprocess.DEVNULL,
                stdout=handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=dict(os.environ, BONGO_RUN_DIRECTORY=str(run)),
            )
        began = time.monotonic()
        ownership_deadline = began + 8
        deadline = began + 120
        owned = False
        previous_stage = None
        next_notice = began
        print("Starting background watcher...", flush=True)
        try:
            while time.monotonic() < deadline:
                if cancel:
                    cancel()
                result = child.poll()
                if result is not None:
                    data = saved_status(root)
                    if result == 0 and data.get("pid") == child.pid and data.get("exitCode") == 0:
                        print("Watcher startup stopped.", flush=True)
                        return child
                    raise RuntimeError(f"Start failed; see {run / 'run.log'}")
                data = saved_status(root)
                if (
                    locked(root)
                    and data.get("pid") == child.pid
                    and data.get("log") == str(run / "run.log")
                ):
                    owned = True
                    launch.close()
                    state = data.get("state")
                    if state == "running":
                        mode = data.get("watchMode", watch_mode)
                        adapter = {
                            "reused": "Connected to existing adapter",
                            "loaded": "Loaded new adapter",
                        }.get(data.get("adapter"))
                        ready = f"Ready ({mode}, {time.monotonic() - began:.1f}s)"
                        print(f"{ready} | {adapter}" if adapter else ready, flush=True)
                        return child
                    if state in ("waiting-game", "waiting-ready", "sleeping"):
                        print(
                            f"Watcher started; {state.replace('-', ' ')}. Use status for updates."
                        )
                        return child
                    stage = data.get("startupStage") or "Initializing"
                    now = time.monotonic()
                    if stage != previous_stage or now >= next_notice:
                        print(f"Starting: {stage} ({now - began:.0f}s)", flush=True)
                        previous_stage, next_notice = stage, now + 5
                if not owned and time.monotonic() >= ownership_deadline:
                    break
                time.sleep(0.1)
        except KeyboardInterrupt:
            if not owned:
                child.send_signal(signal.SIGINT)
                child.wait(timeout=40)
                raise
            if cancel:
                cancel()
            print(
                "Startup tracking ended; the worker continues in the background. Use status or stop.",
                flush=True,
            )
            return child
        if owned:
            print("Watcher is still initializing; use status or logs for progress.", flush=True)
            return child
        child.send_signal(signal.SIGINT)
        child.wait(timeout=40)
        raise RuntimeError(
            f"Start is not confirmed; check status and {run / 'run.log'} before retrying"
        )


def status_data(root):
    from chests.attempts import Attempts
    from project.config import DEFAULT_IDLE_PROFILE, load_config, target_policy

    data = saved_status(root)
    local = data.get("localUser") or next(
        (a.get("steamId") for a in data.get("accounts", []) if a.get("local")), None
    )
    if local and data.get("openingStateVersion") == 2:
        try:
            store = Attempts(root, read_only=True)
            for account in data.get("accounts", []):
                owner = account.get("steamId")
                if not owner:
                    continue
                locked_account = store.account(local, owner)["locked"]
                for chest in account.get("chests", []):
                    record = store.target(local, (owner, chest["type"]))
                    chest["phase"] = (
                        "LOCKED" if locked_account else record["phase"] if record else None
                    )
                    chest["checks"] = record.get("checks", 0) if record else 0
                    chest["stateDueAt"] = record["due_at"] if record else None
                    if not record and not locked_account:
                        chest["blocked"] = False
        except RuntimeError as error:
            data["openingStateError"] = str(error)
    data["running"] = locked(root) and data.get("mode") != "type"
    data["typingRunning"] = typing_locked(root)
    if not data["running"]:
        data["state"] = "stopped"
    if not data["running"] or "idleCheck" not in data:
        data["idleCheck"] = DEFAULT_IDLE_PROFILE
        if (Path(root) / "config.json").exists():
            try:
                data["idleCheck"] = target_policy(load_config(root, create=False)).idle_profile
            except RuntimeError:
                data["idleCheck"] = None
    affordable = data.get("affordableByType")
    if isinstance(affordable, list) and len(affordable) == 2:
        for account in data.get("accounts", []):
            for chest in account.get("chests", []):
                kind = chest.get("type")
                if kind in (0, 1):
                    chest["affordable"] = affordable[kind]
    return data
