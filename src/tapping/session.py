"""Manual typing launcher and read-only game balance feed."""

import contextlib
import fcntl
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, replace
from pathlib import Path

from project.build import build_typing_helper
from project.config import CHECK_INTERVALS, configured_game_app
from project.diagnostics import Log
from project.storage import launch_gate, write_json
from runtime.session import game_access_path
from tapping.steam_balance import read_steam_balance
from watcher.control import locked, process_identity, run_directory, saved_status, start

SPEEDS = {"low": 200, "mid": 400, "high": 800, "max": 1600}
DEFAULT_SPEED = "mid"
MAX_WPM = 1680
STEAM_FRESH_NS = 60 * 10**9
WATCHER_FRESH_NS = 120 * 10**9


@dataclass(frozen=True)
class BalanceSample:
    clicks: int
    source: str
    sampled_at: int
    account: str
    cached: bool = False


def typing_rate(settings, speed, wpm):
    options = settings.get("typing", {})
    if not isinstance(options, dict):
        raise RuntimeError("Invalid config: typing must be an object")
    preset = options.get("speed", DEFAULT_SPEED) if speed is None else speed
    if speed is None and isinstance(preset, str):
        preset = {"slow": "low", "extra-high": "max"}.get(preset, preset)
    if not isinstance(preset, str) or preset not in SPEEDS:
        raise RuntimeError("Invalid config: typing.speed must be low, mid, high or max")
    target = wpm if wpm is not None else SPEEDS[preset]
    floor = options.get("min_wpm", max(1, target * 8 // 9))
    if type(floor) is not int or not 1 <= floor <= MAX_WPM:
        raise RuntimeError(f"Invalid config: typing.min_wpm must be an integer from 1 to {MAX_WPM}")
    return "custom" if wpm is not None else preset, target, min(floor, target)


def balance_samples(root):
    data = {}
    live = False
    with contextlib.suppress(RuntimeError, OSError):
        data = saved_status(root)
        live = (
            data.get("mode") == "watch"
            and data.get("state") == "running"
            and not data.get("balanceCached")
            and locked(root)
        )
    samples = []
    now = time.time_ns()
    sampled_at = data.get("balanceSampledUnixNs")
    monotonic_sample = data.get("balanceSampledAt")
    if type(sampled_at) is not int and type(monotonic_sample) is int:
        age = time.monotonic_ns() - monotonic_sample
        if age >= 0:
            sampled_at = now - age
    valid_timestamp = type(sampled_at) is int and 0 < sampled_at <= now
    account = data.get("localUser") if valid_timestamp else None
    steam = read_steam_balance(account)
    if steam and 0 < steam[1] <= now:
        samples.append(
            BalanceSample(
                steam[0], "Steam cache", steam[1], steam[2], now - steam[1] > STEAM_FRESH_NS
            )
        )
    clicks = data.get("clicks")
    if type(clicks) is int and clicks >= 0 and account:
        samples.append(
            BalanceSample(
                clicks, "Game", sampled_at, account, not live or now - sampled_at > WATCHER_FRESH_NS
            )
        )
    return samples


def latest_balance(samples):
    return max(samples, key=lambda item: (item.sampled_at, item.source == "Game"), default=None)


def check_lease(profile, sample):
    started_at = time.monotonic()
    delay = 0
    if sample:
        age = max(0, (time.time_ns() - sample.sampled_at) / 10**9)
        delay = max(0, CHECK_INTERVALS[profile] - age)
    return dict(profile=profile, startedAt=started_at, nextReadAt=started_at + delay)


def typing_check_request(root):
    directory = Path(root) / ".state"
    try:
        request = json.loads((directory / "typing-check.json").read_text())
        if request.get("profile") in CHECK_INTERVALS:
            with (directory / "typing.lock").open("rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return request
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return None


def await_watcher(root, cancel):
    cancel()
    if not locked(root):
        configured_game_app(root)
        start(root, watch_mode="passive", cancel=cancel)
    deadline = time.monotonic() + 120
    while locked(root) and time.monotonic() < deadline:
        cancel()
        status = saved_status(root)
        if status.get("workerCommandsVersion") != 1 and status.get("state") == "running":
            raise RuntimeError("Restart the watcher to enable typing checks")
        if status.get("state") == "running" and type(status.get("connectionReadyAt")) in (
            int,
            float,
        ):
            wait = status["connectionReadyAt"] + 2 - time.monotonic()
            if wait <= 0:
                return
        elif status.get("state") in (
            "waiting-game",
            "waiting-ready",
            "sleeping",
            "stopping",
            "error",
        ):
            break
        time.sleep(0.1)
    raise RuntimeError("The game connection is unavailable")


def type_log(root, speed, wpm, thousands, *, check=None, debug=False):
    root = Path(root)
    settings = {}
    with contextlib.suppress(FileNotFoundError):
        settings = json.loads((root / "config.json").read_text(encoding="utf-8"))
    if not isinstance(settings, dict):
        raise RuntimeError("Invalid config: config.json must be an object")
    preset, rate, floor = typing_rate(settings, speed, wpm)
    directory = root / ".state"
    directory.mkdir(exist_ok=True)
    stopping = False

    def terminate(_signum, _frame):
        nonlocal stopping
        stopping = True

    def cancel():
        if stopping:
            raise KeyboardInterrupt

    with contextlib.ExitStack() as cleanup:
        for signum in (signal.SIGTERM, signal.SIGINT):
            cleanup.callback(signal.signal, signum, signal.signal(signum, terminate))
        lease = directory / "typing-check.json"
        try:
            with launch_gate(root, cancel):
                lock = cleanup.enter_context((directory / "typing.lock").open("a"))
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise RuntimeError("A typing session is already active") from None
                lease.unlink(missing_ok=True)
                cleanup.callback(lease.unlink, missing_ok=True)
                write_json(directory / "typing.json", process_identity(os.getpid()))
            cancel()
            helper = build_typing_helper(root)
            log = Log(root, debug, directory=run_directory(root, "type", debug))
            ready = False
            if check:
                try:
                    await_watcher(root, cancel)
                    cancel()
                    ready = True
                except (OSError, RuntimeError) as error:
                    print(
                        f"Live balance checks unavailable. Using local files. {error}", flush=True
                    )
                    log("typing-check-error", error=str(error))
            initial = latest_balance(balance_samples(root))
            if ready:
                request = check_lease(check, initial)
                if initial and request["nextReadAt"] == request["startedAt"]:
                    initial = replace(initial, cached=True)
                write_json(lease, request)
            with tempfile.TemporaryDirectory(prefix="typing-", dir=directory) as temporary:
                return _type_window(
                    root,
                    helper,
                    Path(temporary),
                    preset,
                    rate,
                    floor,
                    thousands,
                    log=log,
                    cancel=cancel,
                    initial=initial,
                )
        except KeyboardInterrupt:
            print("Stopped typing.", flush=True)
            return 0


def _type_window(
    root, helper, temporary, preset, rate, floor, thousands, *, log=None, cancel=None, initial=None
):
    path = temporary / "balance.json"
    previous = initial
    last_steam = (
        (initial.account, initial.clicks) if initial and initial.source == "Steam cache" else None
    )
    observed = None

    def publish(sample):
        if sample is None:
            write_json(path, {"clicks": None})
            return
        write_json(
            path,
            dict(
                clicks=sample.clicks,
                source=sample.source,
                sampledAt=sample.sampled_at,
                account=sample.account,
                cached=sample.cached,
            ),
        )
        if log:
            log(
                "typing-balance",
                source=sample.source,
                clicks=sample.clicks,
                ageSeconds=(time.time_ns() - sample.sampled_at) / 10**9,
                cached=sample.cached,
            )

    publish(initial)

    with contextlib.ExitStack() as cleanup:
        if cancel:
            cancel()
        errors = cleanup.enter_context(tempfile.TemporaryFile(mode="w+t", encoding="utf-8"))
        process = subprocess.Popen(
            [
                str(helper),
                str(path),
                preset,
                str(rate),
                str(floor),
                str((thousands or 0) * 1000),
                str(game_access_path(root)),
            ],
            stderr=errors,
            start_new_session=True,
        )
        try:
            while process.poll() is None:
                if cancel:
                    cancel()
                samples = balance_samples(root)
                usable = []
                for sample in samples:
                    if sample.source == "Steam cache":
                        steam_value = (sample.account, sample.clicks)
                        if steam_value == last_steam:
                            continue
                        last_steam = steam_value
                    usable.append(sample)
                sample = latest_balance(usable)
                if sample and (
                    not previous
                    or previous.account != sample.account
                    or sample.sampled_at > previous.sampled_at
                ):
                    publish(sample)
                    previous = sample
                if not samples and observed is not False and log:
                    log("typing-balance-unavailable", hasBaseline=previous is not None)
                observed = bool(samples)
                try:
                    process.wait(timeout=5 if any(not item.cached for item in samples) else 2)
                    break
                except subprocess.TimeoutExpired:
                    continue
        except KeyboardInterrupt:
            print("Stopped typing.", flush=True)
            return 0
        finally:
            if process.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError):
                        process.kill()
                    process.wait()
        if process.returncode:
            errors.seek(0)
            detail = errors.read(16_384).strip()
            status = process.returncode
            reason = signal.Signals(-status).name if status < 0 else f"exit status {status}"
            message = f"Typing helper stopped with {reason}."
            if detail:
                message += "\n" + detail
            print(message, file=sys.stderr, flush=True)
            if log:
                log("typing-error", error=message)
            with contextlib.suppress(OSError):
                directory = root / "logs"
                directory.mkdir(exist_ok=True)
                stamp = time.strftime("%Y-%m-%d %H:%M:%S %z")
                (directory / "type-last-error.log").write_text(
                    f"{stamp}\n{message}\n", encoding="utf-8"
                )
        return process.returncode
