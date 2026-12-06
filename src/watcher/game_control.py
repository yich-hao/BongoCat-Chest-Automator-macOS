"""Normal macOS game quit and Steam relaunch, with exclusive watcher ownership."""

import subprocess
import time

from project.config import configured_game_app
from runtime.session import RuntimePausedError, game_pid
from watcher.control import Instance, locked, saved_status, start, stop_watcher

QUIT_SCRIPT = """
function run(argv) {
    ObjC.import("AppKit");
    var app = $.NSRunningApplication.runningApplicationWithProcessIdentifier(Number(argv[0]));
    if (!app || app.isNil()) throw Error("Game exited before the quit request");
    if (ObjC.unwrap(app.bundleIdentifier) !== "com.Irox-Games.BongoCat" ||
        ObjC.unwrap(app.bundleURL.path) !== argv[1])
        throw Error("Game identity changed; no quit request sent");
    if (!app.terminate) throw Error("macOS did not accept the normal quit request");
}
"""

READY_SCRIPT = """
function run(argv) {
    ObjC.import("AppKit");
    var deadline = Date.now() + 60000;
    while (true) {
        var app = $.NSRunningApplication.runningApplicationWithProcessIdentifier(Number(argv[0]));
        if (app && !app.isNil()) {
            var id = ObjC.unwrap(app.bundleIdentifier);
            var url = app.bundleURL;
            var path = url && !url.isNil() ? ObjC.unwrap(url.path) : null;
            if ((id && id !== "com.Irox-Games.BongoCat") || (path && path !== argv[1]))
                throw Error("Game identity changed while launching");
            if (app.terminated) throw Error("Game exited before finishing launch");
            if (id && path && app.finishedLaunching) return "ready";
        }
        if (argv[2] === "probe") return "waiting";
        if (Date.now() >= deadline) throw Error("Game did not finish launching within 60 seconds");
        $.NSRunLoop.currentRunLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(0.2));
    }
}
"""


def running_game(app):
    try:
        return game_pid(app)
    except RuntimePausedError:
        return None


def game_launch_ready(app, pid):
    try:
        result = subprocess.run(
            [
                "/usr/bin/osascript",
                "-l",
                "JavaScript",
                "-e",
                READY_SCRIPT,
                "--",
                str(pid),
                str(app),
                "probe",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except subprocess.TimeoutExpired:
        return False
    if result.returncode:
        if running_game(app) != pid:
            return False
        raise RuntimeError("Game initialization failed: " + result.stderr.strip())
    return result.stdout.strip() == "ready"


def restart_game_process(app, progress):
    old_pid = running_game(app)
    if old_pid is not None:
        progress("Requesting normal game quit")
        result = subprocess.run(
            [
                "/usr/bin/osascript",
                "-l",
                "JavaScript",
                "-e",
                QUIT_SCRIPT,
                "--",
                str(old_pid),
                str(app),
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode:
            raise RuntimeError("Normal game quit failed: " + result.stderr.strip())
        deadline = time.monotonic() + 20
        progress("Waiting for game to exit (up to 20s)")
        while (current := running_game(app)) is not None:
            if current != old_pid:
                raise RuntimeError("Game process changed during quit; no second launch requested")
            if time.monotonic() >= deadline:
                raise RuntimeError("Game did not exit within 20 seconds; no force quit or relaunch")
            time.sleep(0.2)
    progress("Launching Bongo Cat through Steam")
    subprocess.run(["/usr/bin/open", "-g", "steam://run/3419430"], check=True, timeout=15)
    deadline = time.monotonic() + 60
    progress("Waiting for the configured game (up to 60s)")
    while (new_pid := running_game(app)) is None:
        if time.monotonic() >= deadline:
            raise RuntimeError("Game launch was not confirmed within 60 seconds; check Steam")
        time.sleep(0.2)
    if new_pid == old_pid:
        raise RuntimeError("The old game process is still present; restart was not confirmed")
    progress("Waiting for macOS game initialization (up to 60s)")
    result = subprocess.run(
        [
            "/usr/bin/osascript",
            "-l",
            "JavaScript",
            "-e",
            READY_SCRIPT,
            "--",
            str(new_pid),
            str(app),
        ],
        capture_output=True,
        text=True,
        timeout=65,
    )
    if result.returncode:
        raise RuntimeError("Game initialization failed: " + result.stderr.strip())
    if running_game(app) != new_pid:
        raise RuntimeError("Game process changed during initialization; watcher not resumed")
    return new_pid


def restart_game(root):
    app = configured_game_app(root)
    previous = saved_status(root)
    was_running = locked(root)
    if was_running:
        if previous.get("mode") != "watch":
            raise RuntimeError("Another operation owns the game; wait for it to finish")
        print("Restarting game: stopping watcher and releasing debugger...", flush=True)
        stop_watcher(root)
        if saved_status(root).get("exitCode") != 0:
            raise RuntimeError("Watcher cleanup was not successful; game restart canceled")
    operation = Instance(root, "restart-game")
    try:

        def progress(stage):
            operation.update(state="starting", startupStage=stage)
            print("Restarting game: " + stage, flush=True)

        pid = restart_game_process(app, progress)
        operation.update(
            state="stopped",
            startupStage=None,
            gamePid=pid,
            exitCode=0,
            debuggerCleanup="confirmed",
            debuggerGamePid=None,
        )
        print(f"Game restarted (PID {pid}).", flush=True)
    except BaseException as error:
        operation.update(state="error", error=str(error) or "Game restart interrupted", exitCode=1)
        if was_running:
            print("Watcher remains stopped; start it after the game is ready.", flush=True)
        raise
    finally:
        operation.close()
    if was_running:
        print("Restoring background watcher...", flush=True)
        start(root, previous.get("debug", False), previous.get("watchMode", "active"))
    else:
        print("Watcher remains stopped.", flush=True)
