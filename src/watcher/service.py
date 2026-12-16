"""Worker process setup, game connection lifecycle, and recovery."""

import signal
import time
from datetime import datetime, timezone
from types import SimpleNamespace

from chests.database import Players
from chests.opening import OpeningController
from chests.scheduler import Schedule
from project.build import build_helpers
from project.config import configured_game_app, load_config, target_policy
from project.diagnostics import Log
from runtime.power import PowerMonitor
from runtime.session import (
    GameProcessUnavailableError,
    NativeSession,
    RuntimeCleanupError,
    RuntimeEndedError,
    RuntimeUnavailableError,
    SystemSleepError,
    game_pid,
)
from watcher.control import Instance, ensure_debugger_released
from watcher.game_control import game_launch_ready
from watcher.session import refresh_policy, run_session
from watcher.worker_commands import WorkerCommands

RECOVERY_DELAY = 300
WAKE_RECONNECT_DELAY = 15
WAKE_RETRY_DELAY = 30


def run(root, args, instance=None, *, cancel=None):
    app = configured_game_app(root)
    log = Log(
        root, args.debug, args.watch, args.open_once, instance.run_directory if instance else None
    )
    if instance and log.directory:
        instance.update(debugDirectory=str(log.directory))
    database = Players(root) if instance and (args.watch or args.open_once) else None
    schedule = Schedule(database, policy=target_policy(load_config(root)))
    opening = OpeningController()
    power = PowerMonitor(log)
    session = None
    ready_pid = None
    previous_game_pid = None
    generation = power.generation

    def check_interruption():
        if cancel:
            cancel()
        power.check()

    def progress(stage, *, cleanup=False):
        if instance:
            instance.update(**{"cleanupStage" if cleanup else "startupStage": stage})
        log("shutdown" if cleanup else "startup", stage=stage)

    def release():
        nonlocal session
        closing, session = session, None
        try:
            if closing:
                closing.close()
        except BaseException:
            power.acknowledge(False)
            if instance:
                instance.update(debuggerCleanup="unconfirmed")
            raise
        if closing and instance:
            instance.update(debuggerCleanup="confirmed", debuggerGamePid=None, cleanupStage=None)
        power.acknowledge()

    def publish_waiting(state, *, reconnect_at=None, **fields):
        if instance:
            deadline = None
            if reconnect_at is not None:
                seconds = max(0, reconnect_at - time.monotonic())
                deadline = datetime.fromtimestamp(time.time() + seconds, timezone.utc).isoformat()
            instance.update(state=state, nextCheckAt=deadline, **fields)

    try:
        while True:
            pid = None
            fast_recovery = False
            wake_recovery = False
            try:
                check_interruption()
                if power.generation != generation:
                    raise SystemSleepError("Power state changed before connecting to the game")
                pid = ready_pid if ready_pid is not None else game_pid(app)
                ready_pid = None
                if instance:
                    instance.update(
                        state="attaching",
                        gamePid=pid,
                        nextCheckAt=None,
                        adapter=None,
                        debuggerCleanup="pending",
                        debuggerGamePid=pid,
                    )
                progress("Starting debugger")
                try:
                    session = NativeSession(
                        root, log, pid=pid, app=app, interrupt=check_interruption, progress=progress
                    )
                except RuntimeCleanupError:
                    if instance:
                        instance.update(debuggerCleanup="unconfirmed")
                    raise
                except BaseException:
                    if instance:
                        instance.update(
                            debuggerCleanup="confirmed", debuggerGamePid=None, cleanupStage=None
                        )
                    raise
                if previous_game_pid is not None and pid != previous_game_pid:
                    log(
                        "game-process-changed",
                        previousPid=previous_game_pid,
                        pid=pid,
                        discardedPending=len(opening.pending),
                    )
                    opening.clear_pending(schedule)
                previous_game_pid = pid
                if instance:
                    instance.update(
                        debuggerCleanup="confirmed",
                        debuggerGamePid=None,
                        cleanupStage=None,
                        adapter=getattr(session, "adapter", None),
                    )
                return run_session(root, args, session, schedule, log, instance, opening)
            except RuntimeCleanupError:
                power.acknowledge(False)
                raise
            except (RuntimeEndedError, RuntimeUnavailableError) as error:
                if not args.watch:
                    raise
                ready_pid = None
                fast_recovery = isinstance(error, GameProcessUnavailableError)
                wake_recovery = isinstance(error, SystemSleepError)
                delay = WAKE_RECONNECT_DELAY if wake_recovery else RECOVERY_DELAY
                log(
                    "recovering",
                    message=str(error),
                    nextReadIn=1 if fast_recovery else delay,
                    resourceRetry=False,
                )
                if instance:
                    instance.update(error=str(error))
                reconnecting = instance and instance.data.get("manualCheck") == "Reconnecting to game"
                if reconnecting:
                    commands = getattr(instance, "commands", None)
                    command = commands.receive(action="open-now") if commands else None
                    if command:
                        commands.reply(command, error=str(error))
            finally:
                release()
            if fast_recovery:
                opening.clear_pending(schedule)
            schedule.reset_users(list(schedule.users), time.monotonic())
            retry_at = time.monotonic() + delay
            sleeping = power.sleeping.is_set()
            if instance:
                pending = instance.data.get("manualCheck") in (
                    "Reading game data",
                    "Reconnecting to game",
                    "Verifying openings",
                )
                if pending:
                    instance.update(manualCheck="Waiting for game; use open-now to retry")
                    log("manual-check", status="waiting", reason=instance.data.get("error"))
                waiting_state = "waiting-ready" if pid and not fast_recovery else "waiting-game"
                publish_waiting(
                    "sleeping" if sleeping else waiting_state,
                    reconnect_at=retry_at if wake_recovery and not sleeping else None,
                    gamePid=None,
                    **schedule.status_snapshot(time.monotonic(), time.time(), opening.pending),
                )
            while True:
                if cancel:
                    cancel()
                if power.error:
                    raise RuntimeError(power.error)
                commands = getattr(instance, "commands", None)
                command = commands.receive(exclude="open-now") if commands else None
                if command:
                    if command["action"] == "watch" and command["value"] in (
                        None,
                        "active",
                        "passive",
                    ):
                        if command["value"] is not None:
                            instance.update(watchMode=command["value"])
                        commands.reply(command, mode=instance.data["watchMode"])
                    else:
                        commands.reply(command, error="Game connection is waiting. See status.")
                refresh_policy(root, schedule, log, instance)
                current_generation = power.generation
                sleeping = power.sleeping.is_set()
                if current_generation != generation:
                    generation = current_generation
                    fast_recovery = False
                    wake_recovery = True
                    retry_at = time.monotonic() + WAKE_RECONNECT_DELAY
                    publish_waiting(
                        "sleeping" if sleeping else "waiting-game",
                        reconnect_at=None if sleeping else retry_at,
                    )
                if sleeping:
                    power.acknowledge()
                    time.sleep(1)
                    continue

                pending = commands.peek() if commands else None
                opening_requested = isinstance(pending, dict) and pending["action"] == "open-now"
                if opening_requested:
                    instance.update(manualCheck="Reconnecting to game")
                    log("manual-check", status="retrying-game-detection")
                if fast_recovery or opening_requested or time.monotonic() >= retry_at:
                    if not (fast_recovery or wake_recovery):
                        break
                    try:
                        candidate = game_pid(app)
                    except GameProcessUnavailableError:
                        candidate = None
                    launch_ready = (
                        candidate is not None
                        and (wake_recovery or candidate != pid)
                        and game_launch_ready(app, candidate)
                    )
                    if power.generation != generation or power.sleeping.is_set():
                        continue
                    if launch_ready:
                        ready_pid = candidate
                        break
                    if wake_recovery:
                        retry_at = time.monotonic() + WAKE_RETRY_DELAY
                        publish_waiting(
                            "waiting-game" if candidate is None else "waiting-ready",
                            reconnect_at=retry_at,
                        )
                    if opening_requested:
                        instance.update(manualCheck="Waiting for game; use open-now to retry")
                        log("manual-check", status="waiting", reason="Game is not ready")
                        command = commands.receive(action="open-now")
                        if command:
                            commands.reply(command, error="Game is not ready. See status.")
                getattr(instance, "wait_for_check", time.sleep)(1)
    except Exception as error:
        log("error", message=str(error))
        if instance:
            instance.update(state="error", error=str(error))
        raise
    except KeyboardInterrupt:
        log("interrupted")
        raise
    finally:
        try:
            if instance:
                instance.update(
                    state="stopping",
                    gamePid=None,
                    **schedule.status_snapshot(time.monotonic(), time.time(), opening.pending),
                )
        finally:
            try:
                release()
            finally:
                power.close()
                if database:
                    database.close()
        log("stopped", message="Session ended; no background opener installed")


def run_worker(root, watch_mode, debug):
    instance = None
    stopping = False

    def terminate(_signum, _frame):
        nonlocal stopping
        stopping = True

    def cancel():
        if stopping:
            if instance and instance.data.get("state") != "stopping":
                instance.update(state="stopping", nextCheckAt=None)
            raise KeyboardInterrupt

    previous_term = signal.signal(signal.SIGTERM, terminate)
    previous_int = signal.signal(signal.SIGINT, terminate)
    previous_check = signal.signal(signal.SIGUSR1, lambda *_: instance and instance.wake_check())
    exit_code = 1
    try:
        instance = Instance(root, "watch", debug)
        ensure_debugger_released(root)
        instance.update(debuggerCleanup="confirmed", debuggerGamePid=None)
        cancel()
        instance.commands = WorkerCommands(root, instance.data["startedAt"])
        policy = target_policy(load_config(root))
        instance.update(
            watchMode=watch_mode,
            openMode=policy.open_mode,
            friendFilter=policy.friend_filter,
            idleCheck=policy.idle_profile,
            targetPolicyVersion=1,
            checkCommandVersion=3,
            workerCommandsVersion=1,
            startupStage="Checking native helpers",
        )
        print("Startup: checking native helpers", flush=True)
        build_helpers(root)
        cancel()
        args = SimpleNamespace(watch=True, open_once=False, debug=debug)
        exit_code = run(root, args, instance, cancel=cancel) or 0
        return exit_code
    except KeyboardInterrupt:
        print("Stopped.", flush=True)
        exit_code = 0
        return 0
    except Exception as error:
        print("Error:", error, flush=True)
        if instance:
            instance.update(error=str(error))
        return 1
    finally:
        try:
            if instance:
                try:
                    instance.update(
                        state="stopped",
                        gamePid=None,
                        nextCheckAt=None,
                        exitCode=exit_code,
                        typingCheck=None,
                        connectionReadyAt=None,
                    )
                finally:
                    instance.close()
        finally:
            signal.signal(signal.SIGTERM, previous_term)
            signal.signal(signal.SIGINT, previous_int)
            signal.signal(signal.SIGUSR1, previous_check)
