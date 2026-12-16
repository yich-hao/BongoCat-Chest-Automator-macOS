"""Compact cached game/chest status; rendering never queries the game."""

import ctypes
import datetime
import math
import os
import select
import shutil
import subprocess
import sys
import termios
import tty
from pathlib import Path

from project.diagnostics import clean
from watcher.control import allowed_log, saved_status, status_data

_libc = ctypes.CDLL(None)
_libc.wcswidth.argtypes = [ctypes.c_wchar_p, ctypes.c_size_t]
_libc.wcswidth.restype = ctypes.c_int


def width(value):
    # shortcut: macOS cell widths may differ from terminal-specific emoji ligatures.
    return max(0, _libc.wcswidth(value, len(value)))


def pad(value, size):
    return value + " " * max(0, size - width(value))


def duration(seconds):
    seconds = max(0, math.ceil(seconds))
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    if hours:
        return f"{hours}h{minutes:02d}m{seconds:02d}s"
    if minutes:
        return f"{minutes}m{seconds:02d}s"
    return f"{seconds}s"


def insufficient(chest):
    return chest.get("ready") is True and chest.get("affordable") is False


def chest_time(chest, active, now):
    if not active:
        return "PAUSED"
    if chest.get("enabled") is False:
        return "OFF"
    phase = chest.get("phase")
    if phase in ("SUBMITTING", "VERIFY"):
        remaining = (
            duration(chest["stateDueAt"] - now) if chest.get("stateDueAt") is not None else "--"
        )
        return (
            f"VERIFY {chest.get('checks', 0)}/3 {remaining}"
            if phase == "VERIFY"
            else f"{phase} {remaining}"
        )
    if chest.get("ready") is True:
        if chest.get("pending"):
            return "PENDING"
        if insufficient(chest):
            return "READY*"
        if phase == "LEARN" and chest.get("affordable") is True:
            return "READY"
        return "WAIT" if chest.get("blocked") else "READY"
    if chest.get("dueAt") is not None:
        return duration(chest["dueAt"] - now)
    return "LEARN"


def render_status(data, all_users=False, verbose=False, now=None):
    now = datetime.datetime.now(datetime.timezone.utc).timestamp() if now is None else now
    running = data.get("running", False)
    state = data.get("state", "running") if running else "stopped"
    watcher = {
        "starting": "Starting",
        "attaching": "Starting",
        "running": "Running",
        "waiting-game": "Waiting",
        "waiting-ready": "Waiting",
        "sleeping": "Sleeping",
        "stopping": "Stopping",
        "stopped": "Stopped",
        "error": "Error",
    }.get(state, "Unknown")
    game = {
        "running": "Running",
        "attaching": "Starting",
        "waiting-game": "Waiting",
        "waiting-ready": "Not ready",
        "sleeping": "Sleeping",
    }.get(state, "Unknown")
    room = (
        {"in-lobby": "Connected", "offline": "Outside lobby", "checking": "Checking"}.get(
            data.get("roomMode"), "Unknown"
        )
        if state == "running"
        else "Unknown"
    )
    accounts = sorted(
        data.get("accounts", []), key=lambda a: (not a.get("local"), clean(a["name"]).casefold())
    )
    users = len(accounts) if "accounts" in data else data.get("users", 0)
    lines = [f"Watcher: {watcher} | Game: {game} | Room: {room} | Users: {users}"]
    if data.get("typingRunning"):
        lines[0] += " | Typing: Running"
    if not running and data.get("debuggerCleanup") in ("pending", "unconfirmed"):
        lines.append("Debugger detachment was not confirmed.")
    if running and data.get("watchMode") in ("active", "passive"):
        lines[0] += f" | Watch: {data['watchMode'].title()}"
    clicks = data.get("clicks")
    balance = f"{clicks:,}" if type(clicks) is int else "--"
    if clicks is not None and (
        state != "running"
        or data.get("balanceCached")
        or (data.get("watchMode") and not data.get("balanceSampledAt"))
    ):
        balance += " (cached)"
    if state == "running" and any(
        chest_time(c, True, now) == "READY*" for a in accounts for c in a.get("chests", [])
    ):
        balance += " (INSUFFICIENT)"
    lines.append(f"Clicks: {balance}")
    next_check = "--"
    next_label = "Next check"
    if running and data.get("nextCheckAt"):
        next_check = duration(
            datetime.datetime.fromisoformat(data["nextCheckAt"]).timestamp() - now
        )
        if state in ("waiting-game", "waiting-ready"):
            next_label = "Reconnect"
    lines.append(f"{next_label} in {next_check} | CNT={data.get('totalCount', 0)}")
    if data.get("openMode"):
        lines[-1] += f" | Mode: {clean(data['openMode'])}"
    if data.get("friendFilter"):
        friend_filter = data["friendFilter"]
        label = "whitelist + blacklist" if friend_filter == "legacy" else clean(friend_filter)
        lines[-1] += f" | Friend filter: {label}"
    if "idleCheck" in data:
        idle_check = data["idleCheck"]
        idle_label = (
            idle_check.title()
            if isinstance(idle_check, str)
            else {True: "On", False: "Off"}.get(idle_check, "--")
        )
        lines[-1] += " | Idle check: " + idle_label
    if data.get("typingCheck"):
        lines[-1] += f" | Typing check: {clean(data['typingCheck']).title()}"
    if data.get("configError"):
        lines.append("Opening paused: " + clean(data["configError"]))
    if state in ("starting", "attaching") and data.get("startupStage"):
        lines.append(f"Startup: {clean(data['startupStage'])}")
    if state == "stopping" and data.get("cleanupStage"):
        lines.append(f"Shutdown: {clean(data['cleanupStage'])}")
    if running and data.get("manualCheck"):
        lines.append(f"Open now: {clean(data['manualCheck'])}")
    selected = accounts if all_users else accounts[:10]
    if selected:
        lines.append("")
        names = [
            clean(a["name"]).replace("|", "¦")
            + (f" [{clean(a['steamId'])}]" if verbose and a.get("steamId") else "")
            for a in selected
        ]
        name_width = max(width(name) for name in names)
        times = []
        counts = []
        for account in selected:
            chests = {c["type"]: c for c in account["chests"]}
            times.append([chest_time(chests.get(k, {}), state == "running", now) for k in (0, 1)])
            counted = []
            for kind in (0, 1):
                chest = chests.get(kind, {})
                count = f"CNT={chest.get('count', 0)}"
                outcome = chest.get("openingResult")
                counted.append(f"{count} {outcome}" if outcome else count)
            counts.append(counted)
        time_widths = [max(width(row[k]) for row in times) for k in (0, 1)]
        count_widths = [max(width(row[k]) for row in counts) for k in (0, 1)]
        for name, remaining, counted in zip(names, times, counts):
            boxes = [
                f"Chest {k + 1}: {pad(remaining[k], time_widths[k])} / {pad(counted[k], count_widths[k])}"
                for k in (0, 1)
            ]
            lines.append(f"{pad(name, name_width)} | " + " | ".join(boxes).rstrip())
    elif users:
        lines.append("Chest data unavailable; waiting for a fresh snapshot.")
    if len(accounts) > len(selected):
        lines.append(
            f"Showing {len(selected)}/{len(accounts)} users. Show all: ./scripts/run.sh status --all"
        )
    if verbose:
        lines.append("")
        fields = [
            ("Process ID", data.get("pid")),
            ("Game process ID", data.get("gamePid")),
            ("Mode", data.get("mode")),
            ("Debug", "Enabled" if data.get("debug") else "Disabled"),
        ]
        for key, label in (("startedAt", "Started"), ("updatedAt", "Updated")):
            if data.get(key):
                value = (
                    datetime.datetime.fromisoformat(data[key])
                    .astimezone()
                    .strftime("%Y-%m-%d %H:%M:%S %Z")
                )
                fields.append((label, value))
        fields += [
            ("Log", data.get("log")),
            ("Debug files", data.get("debugDirectory")),
            ("Last error", data.get("error") or "None"),
        ]
        if "exitCode" in data:
            fields.append(("Exit code", data["exitCode"]))
        lines += [
            f"{label + ':':<18} {clean(value)}" for label, value in fields if value is not None
        ]
    return "\n".join(lines) + "\n"


def live_status(render):
    fd = sys.stdin.fileno()
    original = termios.tcgetattr(fd)
    previous = []
    first_row = first_column = 0
    try:
        tty.setcbreak(fd)
        while True:
            columns, rows = shutil.get_terminal_size()
            height = max(1, rows - 2)
            lines = render().splitlines()
            first_row = min(first_row, max(0, len(lines) - height))
            first_column = min(
                first_column, max(0, max(map(width, lines), default=0) - columns + 1)
            )
            visible = [
                _visible_line(line, first_column, columns - 1)
                for line in lines[first_row : first_row + height]
            ]
            if visible != previous:
                old_height = min(len(previous), max(0, rows - 1))
                removed = max(0, old_height - len(visible))
                update = (f"\x1b[{old_height}A" if old_height else "") + "".join(
                    f"\r\x1b[2K{line}\n" for line in visible + [""] * removed
                )
                if removed:
                    update += f"\x1b[{removed}A"
                print(update, end="", flush=True)
                previous = visible
            if not select.select([fd], [], [], 1)[0]:
                continue
            key = os.read(fd, 32)
            if key.endswith(b"\x1b") and select.select([fd], [], [], 0.03)[0]:
                key += os.read(fd, 32)
            if not key or key.endswith(b"\x1b") or b"q" in key:
                break
            if key in (b"j", b"\x1b[B", b"\x1bOB"):
                first_row += 1
            elif key in (b"k", b"\x1b[A", b"\x1bOA"):
                first_row = max(0, first_row - 1)
            elif key in (b"l", b"\x1b[C", b"\x1bOC"):
                first_column += 8
            elif key in (b"h", b"\x1b[D", b"\x1bOD"):
                first_column = max(0, first_column - 8)
    except KeyboardInterrupt:
        pass
    finally:
        termios.tcsetattr(fd, termios.TCSAFLUSH, original)


def _visible_line(line, offset, columns):
    position = 0
    visible = []
    for char in line:
        cells = width(char)
        if position + cells > offset + columns:
            break
        if position >= offset:
            visible.append(char)
        position += cells
    return "".join(visible)


def status(root, all_users=False, verbose=False):
    data = {}

    def render():
        nonlocal data
        data = status_data(root)
        return render_status(data, all_users, verbose)

    if sys.stdin.isatty() and sys.stdout.isatty() and os.environ.get("TERM") not in (None, "dumb"):
        live_status(render)
    else:
        print(render(), end="")
    return data


def logs(root):
    data = saved_status(root)
    if not data.get("log"):
        raise RuntimeError("No run log yet")
    path = Path(data["log"]).resolve()
    if not allowed_log(root, path):
        raise RuntimeError("Log path is outside this project")
    if not path.is_file():
        raise RuntimeError(f"Log is missing: {path}")
    print(f"Log (newest first): {path}", file=sys.stderr)
    if not sys.stdout.isatty():
        subprocess.run(["/usr/bin/tail", "-r", str(path)], check=True)
        return
    reverse = subprocess.Popen(["/usr/bin/tail", "-r", str(path)], stdout=subprocess.PIPE)
    try:
        subprocess.run(
            ["less"], stdin=reverse.stdout, env=dict(os.environ, LESSSECURE="1"), check=True
        )
    finally:
        reverse.stdout.close()
        if reverse.poll() is None:
            reverse.terminate()
        reverse.wait()
