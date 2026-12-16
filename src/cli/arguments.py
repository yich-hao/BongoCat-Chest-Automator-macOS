"""Command-line argument definitions and help."""

import argparse
import contextlib
import io

from project.config import (
    CHECK_INTERVALS,
    CHECK_PROFILES,
    DEFAULT_IDLE_PROFILE,
    DEFAULT_SPEED,
    FRIEND_LISTS,
    OPEN_MODES,
)
from tapping.session import MAX_WPM, SPEEDS


CHECK_LABELS = {
    profile: f"{profile} {f'{seconds // 60} min' if seconds % 60 == 0 else f'{seconds}s'}"
    for profile, seconds in CHECK_INTERVALS.items()
}
SPEED_ARGUMENT = "{" + "|".join(SPEEDS) + "}"
CHECK_ARGUMENT = "{" + "|".join(CHECK_INTERVALS) + "}"
WATCH_MODES = ("active", "passive")
WPM_RANGE = f"1–{MAX_WPM}"
FRIEND_ACTIONS = ("add", "del")
FRIEND_LIST_HELP = "Display the list, select members by number, or supply Steam IDs."
TYPE_RATES = (
    "WPM: "
    + ", ".join(
        f"{preset} {wpm}" + (" (default)" if preset == DEFAULT_SPEED else "")
        for preset, wpm in SPEEDS.items()
    )
    + "."
)
TYPE_CHECK = "Check balance: " + ", ".join(CHECK_LABELS.values()) + "."
TYPE_CONNECTION = "Starts a passive watcher if needed. Omit for local reads."
WATCH_HELP = "Enable or pause auto-opening."
MODE_HELP = "Who to open for (default: all)."
IDLE_VALUES = (
    "off, "
    + ", ".join(
        label + (" (default)" if profile == DEFAULT_IDLE_PROFILE else "")
        for profile, label in CHECK_LABELS.items()
    )
    + "."
)
WPM_HELP = "Custom WPM, in place of --speed."
KEYS_HELP = "Stop after K thousand characters (default: unlimited)."
PASSIVE_HELP = "Connect and wait with auto-opening paused."
STATUS_ALL_HELP = "Show all accounts (default: 10)."
STATUS_VERBOSE_HELP = "Include Steam IDs, PIDs, log paths and errors."
WATCHER_DEBUG_HELP = "Save watcher diagnostics to tests/output/."
TYPE_DEBUG_HELP = "Save balance diagnostics to tests/output/."

COMMAND_HELP = {
    "start": "Start the active watcher (default command).",
    "restart": "Restart the watcher with its saved settings.",
    "stop": "Stop the watcher and typing.",
    "restart-game": "Relaunch Bongo Cat via Steam and restore the watcher if running.",
    "type": "Type in a temporary window. Esc stops.",
    "status": "Show live status. q or Esc exits.",
    "stats": "Show saved friend visits, openings and estimated timers.",
    "logs": "Show the latest run log, newest first.",
    "watch": WATCH_HELP,
    "scan": "Read balance and chests once.",
    "open-now": "Open eligible chests, verify, then print status once.",
    "mode": MODE_HELP,
    "friend-filter": "Show or switch the active friend filter.",
    "whitelist": "Show or edit the whitelist.",
    "blacklist": "Show or edit the blacklist.",
    "idle-check": f"Show/set active idle: {IDLE_VALUES}",
    "reset": "Restore default settings or clear the player database.",
}


HELP = f"""Run directly
  start                                 {COMMAND_HELP["start"]}
    --passive                             {PASSIVE_HELP}
    --debug                               {WATCHER_DEBUG_HELP}
  restart                               {COMMAND_HELP["restart"]}
  stop                                  {COMMAND_HELP["stop"]}
  restart-game                          {COMMAND_HELP["restart-game"]}
  type                                  {COMMAND_HELP["type"]}
{"    --speed " + SPEED_ARGUMENT:<42}{TYPE_RATES}
{"    --wpm " + WPM_RANGE:<42}{WPM_HELP}
    --keys K                              {KEYS_HELP}
{"    --check " + CHECK_ARGUMENT:<42}{TYPE_CHECK}
                                          {TYPE_CONNECTION}
    --debug                               {TYPE_DEBUG_HELP}
  status                                {COMMAND_HELP["status"]}
    --all                                 {STATUS_ALL_HELP}
    --verbose                             {STATUS_VERBOSE_HELP}
  stats                                 {COMMAND_HELP["stats"]}
    --all                                 Show all saved friends (default: 10).
  logs                                  {COMMAND_HELP["logs"]}
  -h, --help                            Show this help.

Requires a running watcher
{"  watch [" + "|".join(WATCH_MODES) + "]":<40}{WATCH_HELP}
  scan                                  {COMMAND_HELP["scan"]}
  open-now                              {COMMAND_HELP["open-now"]}

Settings
{"  mode [" + "|".join(OPEN_MODES) + "]":<40}{MODE_HELP}
  friend-filter [whitelist|blacklist]   {COMMAND_HELP["friend-filter"]}
  whitelist [add|del [STEAM_ID ...]]    {COMMAND_HELP["whitelist"]}
  blacklist [add|del [STEAM_ID ...]]    {COMMAND_HELP["blacklist"]}
{"  idle-check [" + "|".join(CHECK_PROFILES) + "]":<40}{COMMAND_HELP["idle-check"]}
  --set-game-path PATH                  Save the path to BongoCat.app or its folder.
  reset config                          Restore default settings and clear both lists.
  reset database                        Clear player statistics, timers and both lists."""


def expand_action(command, arguments):
    if command in FRIEND_LISTS and arguments and arguments[0]:
        matches = [action for action in FRIEND_ACTIONS if action.startswith(arguments[0])]
        if len(matches) == 1:
            return [matches[0], *arguments[1:]]
    return arguments


def accepts_arguments(parser, arguments):
    output = io.StringIO()
    with contextlib.redirect_stderr(output), contextlib.redirect_stdout(output):
        try:
            parser.parse_args(arguments)
        except SystemExit as result:
            return result.code == 0
    return True


def parse_cli(arguments):
    parser = argparse.ArgumentParser(
        prog="./scripts/run.sh",
        usage="%(prog)s [command] [options]",
        description=HELP,
        add_help=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("-h", "--help", action="help", help=argparse.SUPPRESS)
    parser.add_argument("--set-game-path", metavar="PATH", help=argparse.SUPPRESS)
    global_switches = ("--debug", "--passive")
    for switch in global_switches:
        parser.add_argument(switch, action="store_true", help=argparse.SUPPRESS)
    commands = parser.add_subparsers(dest="command", help=argparse.SUPPRESS)
    legacy_aliases = ("targets",)
    for name in ("stop", "restart-game", "scan", "logs", "open-now"):
        commands.add_parser(name)
    reset = commands.add_parser("reset", description="Confirm before resetting project data.")
    reset.add_argument(
        "value",
        metavar="{config|database}",
        choices=("config", "database"),
        help="config restores defaults. database clears saved player statistics and timers. Both clear the friend lists.",
    )
    for name, choices, details in (
        ("mode", OPEN_MODES, MODE_HELP),
        ("friend-filter", FRIEND_LISTS, "Choose which friend list controls opening."),
        ("watch", WATCH_MODES, WATCH_HELP),
        ("idle-check", CHECK_PROFILES, IDLE_VALUES),
    ):
        aliases = legacy_aliases if name == "mode" else ()
        commands.add_parser(name, aliases=aliases).add_argument(
            "value",
            metavar="|".join(choices),
            nargs="?",
            choices=choices,
            help=f"{details} Omit to show.",
        )
    for name in FRIEND_LISTS:
        list_parser = commands.add_parser(name, description=FRIEND_LIST_HELP)
        list_parser.add_argument("action", metavar="{add|del}", nargs="?", choices=FRIEND_ACTIONS)
        list_parser.add_argument("steam_ids", metavar="STEAM_ID", nargs="*")
    start_parser = commands.add_parser("start")
    start_parser.add_argument(
        "--passive", action="store_true", default=argparse.SUPPRESS, help=PASSIVE_HELP
    )
    start_parser.add_argument(
        "--debug", action="store_true", default=argparse.SUPPRESS, help=WATCHER_DEBUG_HELP
    )
    commands.add_parser("restart").add_argument(
        "--debug", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS
    )
    status_parser = commands.add_parser("status")
    status_parser.add_argument("--all", dest="all_users", action="store_true", help=STATUS_ALL_HELP)
    status_parser.add_argument("--verbose", action="store_true", help=STATUS_VERBOSE_HELP)
    commands.add_parser("stats").add_argument(
        "--all", dest="all_users", action="store_true", help="Show all saved friends (default: 10)."
    )
    typing_parser = commands.add_parser("type")
    rate = typing_parser.add_mutually_exclusive_group()
    rate.add_argument("--speed", metavar=SPEED_ARGUMENT, choices=SPEEDS, help=TYPE_RATES)
    rate.add_argument("--wpm", type=int, metavar=WPM_RANGE, help=WPM_HELP)
    typing_parser.add_argument("--keys", type=int, metavar="K", help=KEYS_HELP)
    typing_parser.add_argument(
        "--check",
        metavar=CHECK_ARGUMENT,
        choices=CHECK_INTERVALS,
        help=f"{TYPE_CHECK} {TYPE_CONNECTION}",
    )
    typing_parser.add_argument(
        "--debug", action="store_true", default=argparse.SUPPRESS, help=TYPE_DEBUG_HELP
    )
    for index, value in enumerate(arguments):
        if value.startswith("--") and len(value) > 2 and any(
            switch.startswith(value) for switch in global_switches
        ):
            continue
        if value and not value.startswith("-"):
            matches = [value] if value in commands.choices else sorted(
                name for name in commands.choices
                if name.startswith(value) and name not in legacy_aliases
            )
            tail = arguments[index + 1:]
            if len(matches) > 1 and tail:
                compatible = [
                    name for name in matches
                    if accepts_arguments(commands.choices[name], expand_action(name, tail))
                ]
                matches = compatible or matches
            if len(matches) > 1:
                for name in matches:
                    description = COMMAND_HELP.get(name, commands.choices[name].description or "")
                    print(f"{name:<20}{description}".rstrip())
                parser.exit(2)
            if matches:
                command = matches[0]
                arguments = [*arguments[:index], command, *expand_action(command, tail)]
        break
    return parser, parser.parse_args(arguments)
