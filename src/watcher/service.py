"""Worker process setup, game connection lifecycle, and recovery."""

import signal
import time
from types import SimpleNamespace

from chests.attempts import Attempts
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
    game_pid,
)
from watcher.control import Instance, ensure_debugger_released
from watcher.game_control import game_launch_ready
from watcher.session import refresh_policy, run_session
from watcher.worker_commands import WorkerCommands


def run(root, args, instance=None, *, cancel=None):
    app = configured_game_app(root)
    log = Log(
        root, args.debug, args.watch, args.open_once, instance.run_directory if instance else None
    )
    if instance and log.directory:
        instance.update(debugDirectory=str(log.directory))
    store = Attempts(root if instance else None) if args.watch or args.open_once else None
    if args.watch and (
        not getattr(instance, "commands", None) or instance.data["watchMode"] == "active"
    ):
        count = store.recover_all()
        log("opening-result", status="RECOVERED", lockedAccounts=count, reason="watcher-start")
    schedule = Schedule(store, policy=target_policy(load_config(root)))
    opening = OpeningController(store)
    power = PowerMonitor(log)
    session = None
    manual_recovery = False
    ready_pid = None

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

    try:
        while True:
            pid = None
            fast_recovery = False
            try:
                check_interruption()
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
                if instance:
                    instance.update(
                        debuggerCleanup="confirmed",
                        debuggerGamePid=None,
                        cleanupStage=None,
                        adapter=getattr(session, "adapter", None),
                    )
                manual, manual_recovery = manual_recovery, False
                return run_session(root, args, session, schedule, log, instance, opening, manual=manual)
            except RuntimeCleanupError:
                power.acknowledge(False)
                raise
            except (RuntimeEndedError, RuntimeUnavailableError) as error:
                if not args.watch:
                    raise
                ready_pid = None
                fast_recovery = isinstance(error, GameProcessUnavailableError)
                log(
                    "recovering",
                    message=str(error),
                    nextReadIn=1 if fast_recovery else 300,
                    resourceRetry=False,
                )
                if instance:
                    instance.update(error=str(error))
            finally:
                release()
            schedule.reset_users(list(schedule.users), time.monotonic())
            generation = power.generation
            until = time.monotonic() + 300
            if instance:
                pending = instance.data.get("manualCheck") in (
                    "Reading game data",
                    "Reconnecting to game",
                )
                if manual_recovery or pending:
                    manual_recovery = False
                    instance.update(manualCheck="Waiting for game; use check to retry")
                    log("manual-check", status="waiting", reason=instance.data.get("error"))
                instance.update(
                    state="sleeping"
                    if power.sleeping.is_set()
                    else "waiting-ready"
                    if pid and not fast_recovery
                    else "waiting-game",
                    gamePid=None,
                    nextCheckAt=None,
                    **schedule.status_snapshot(time.monotonic(), time.time()),
                )
            while fast_recovery or time.monotonic() < until or power.sleeping.is_set():
                if cancel:
                    cancel()
                if power.error:
                    raise RuntimeError(power.error)
                commands = getattr(instance, "commands", None)
                command = commands.receive() if commands else None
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
                if schedule.room:
                    previous_locks = schedule.locked_accounts.copy()
                    opening.sync(
                        schedule,
                        dict(
                            localUser=schedule.room[1],
                            lobby=schedule.room[0],
                            users=list(schedule.users.values()),
                        ),
                    )
                    if instance and previous_locks != schedule.locked_accounts:
                        instance.update(**schedule.status_snapshot(time.monotonic(), time.time()))
                if power.generation != generation:
                    generation = power.generation
                    fast_recovery = False
                    until = time.monotonic() + 300
                    if instance:
                        instance.update(
                            state="sleeping" if power.sleeping.is_set() else "waiting-game",
                            nextCheckAt=None,
                        )
                if power.sleeping.is_set():
                    power.acknowledge()
                elif instance and getattr(instance, "check_pending", False):
                    instance.check_pending = False
                    manual_recovery = True
                    instance.update(manualCheck="Reconnecting to game")
                    log("manual-check", status="retrying-game-detection")
                    if not fast_recovery:
                        break
                if fast_recovery and not power.sleeping.is_set():
                    try:
                        candidate = game_pid(app)
                    except GameProcessUnavailableError:
                        candidate = None
                    if (
                        candidate is not None
                        and candidate != pid
                        and game_launch_ready(app, candidate)
                    ):
                        ready_pid = candidate
                        break
                if power.sleeping.is_set():
                    time.sleep(1)
                else:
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
        if instance:
            instance.update(
                state="stopping",
                gamePid=None,
                **schedule.status_snapshot(time.monotonic(), time.time()),
            )
        try:
            release()
        finally:
            power.close()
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
            idleCheck=policy.idle_profile,
            targetPolicyVersion=1,
            openingStateVersion=2,
            checkCommandVersion=1,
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
