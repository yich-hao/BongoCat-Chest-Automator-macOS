"""Command-line entry point for the watcher and tapping tools."""

import os
import sys
from pathlib import Path

from chests.attempts import Attempts
from cli.arguments import cli_parser
from cli.status import logs, status
from project.config import (
    FRIEND_LISTS,
    configured_game_app,
    edit_friend_list,
    load_config,
    set_game_app,
    set_idle_check,
    set_open_mode,
    target_policy,
)
from project.storage import launch_gate
from tapping.session import MAX_WPM, type_log
from watcher.control import (
    locked,
    reject_starting,
    request_check,
    request_command,
    saved_status,
    start,
    stop,
    stop_watcher,
)
from watcher.game_control import restart_game
from watcher.service import run_worker
from watcher.session import display

ROOT = Path(__file__).resolve().parents[1]


def main():
    arguments = sys.argv[1:]
    try:
        if arguments and arguments[0] == "_worker" and os.environ.get("BONGO_RUN_DIRECTORY"):
            if arguments[1:] not in (
                ["active"],
                ["passive"],
                ["active", "--debug"],
                ["passive", "--debug"],
            ):
                raise RuntimeError("Invalid background worker invocation")
            return run_worker(ROOT, arguments[1], "--debug" in arguments)

        parser = cli_parser()
        args = parser.parse_args(arguments)
        command = args.command or "start"
        if args.set_game_path and (args.command or args.debug or args.passive):
            parser.error("--set-game-path runs on its own")
        if args.passive and command != "start":
            parser.error("--passive requires start")
        if args.debug and command not in ("start", "restart", "type"):
            parser.error("--debug requires start, restart or type")
        if command not in ("stop", "status", "logs") and locked(ROOT):
            reject_starting(saved_status(ROOT))
        if args.set_game_path is not None:
            with launch_gate(ROOT):
                app = set_game_app(ROOT, args.set_game_path)
            print(f"Saved game path: {app}\nSettings: {ROOT / 'config.json'}")
        elif command == "status":
            status(ROOT, args.all_users, args.verbose)
        elif command == "type":
            if args.keys is not None and not 1 <= args.keys <= (2**63 - 1) // 1000:
                parser.error("--keys must be a positive number of thousands")
            if args.wpm is not None and not 1 <= args.wpm <= MAX_WPM:
                parser.error(f"--wpm must be between 1 and {MAX_WPM}")
            return type_log(
                ROOT, args.speed, args.wpm, args.keys, check=args.check, debug=args.debug
            )
        elif command == "logs":
            logs(ROOT)
        elif command == "stop":
            stop(ROOT)
        elif command == "check":
            request_check(ROOT)
        elif command == "restart-game":
            restart_game(ROOT)
        elif command == "watch":
            result = request_command(ROOT, command, args.value)
            print(f"Watch: {result['mode'].title()}")
        elif command == "scan":
            display(request_command(ROOT, command)["state"])
        elif command == "open-once":
            result = request_command(ROOT, command)
            print(result["summary"])
            return result["code"]
        elif command == "unlock":
            if args.value != "all":
                target_policy({"friends": {"whitelist": [args.value]}})
            current = saved_status(ROOT)
            if locked(ROOT) and current.get("openingStateVersion") != 2:
                raise RuntimeError("The running version requires restart before account recovery")
            if args.value == "all":
                count = Attempts(ROOT).recover_all()
                print(
                    f"Restored all accounts ({count} locked); legacy locks and anomalies cleared."
                )
            else:
                local = current.get("localUser") or next(
                    (a.get("steamId") for a in current.get("accounts", []) if a.get("local")), None
                )
                if not local:
                    raise RuntimeError("Local identity unavailable; run a scan first")
                Attempts(ROOT).unlock(local, args.value)
                print(f"Unlocked account {args.value}; anomaly count cleared.")
        elif command == "idle-check":
            with launch_gate(ROOT):
                if args.value:
                    set_idle_check(ROOT, args.value)
                profile = target_policy(load_config(ROOT)).idle_profile
            print(f"Idle check: {profile.title()}" + (" (saved)" if args.value else ""))
        elif command == "targets":
            with launch_gate(ROOT):
                if args.value:
                    set_open_mode(ROOT, args.value)
                targets = target_policy(load_config(ROOT)).open_mode
            print(f"Targets: {targets}" + (" (saved)" if args.value else ""))
        elif command in FRIEND_LISTS:
            add = args.action == "add"
            with launch_gate(ROOT):
                edit_friend_list(ROOT, command, args.steam_id, add=add)
            state = "listed" if add else "not listed"
            print(f"{command.title()}: {args.steam_id} is {state}.")
        elif command in ("start", "restart"):
            if command == "start" and locked(ROOT):
                raise RuntimeError("Already running; use status, watch, stop or restart")
            configured_game_app(ROOT)
            previous = saved_status(ROOT) if command == "restart" else {}
            watch_mode = "passive" if args.passive else previous.get("watchMode", "active")
            if command == "restart":
                was_running = locked(ROOT)
                stop_watcher(ROOT)
                if was_running and saved_status(ROOT).get("exitCode") != 0:
                    raise RuntimeError(
                        "Watcher cleanup was not confirmed. See logs before restarting."
                    )
            debug = args.debug or previous.get("debug", False)
            start(ROOT, debug, watch_mode)
    except KeyboardInterrupt:
        print("Stopped.", flush=True)
    except Exception as error:
        print("Error:", error, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
