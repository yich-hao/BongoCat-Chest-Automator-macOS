"""Command-line argument definitions and help."""

import argparse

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
FRIEND_ACTIONS = ("add", "remove")
FRIEND_ACTION_ARGUMENT = "{" + "|".join(FRIEND_ACTIONS) + "}"
FRIEND_LIST_HELP = "Edit friend filters by Steam ID. Find IDs with status --all --verbose."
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
WATCH_VALUES = "active (auto-open), passive (connected, auto-opening paused)."
TARGET_VALUES = "self (you), friends (eligible lobby friends), all (both, default)."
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


HELP = f"""Run directly
  start                                 Start the active watcher (default command).
    --passive                             {PASSIVE_HELP}
    --debug                               {WATCHER_DEBUG_HELP}
  restart                               Restart the watcher with its saved settings.
  stop                                  Stop the watcher and typing.
  restart-game                          Relaunch Bongo Cat via Steam and restore the watcher if running.
  type                                  Type in a temporary window. Esc stops.
{"    --speed " + SPEED_ARGUMENT:<42}{TYPE_RATES}
{"    --wpm " + WPM_RANGE:<42}{WPM_HELP}
    --keys K                              {KEYS_HELP}
{"    --check " + CHECK_ARGUMENT:<42}{TYPE_CHECK}
                                          {TYPE_CONNECTION}
    --debug                               {TYPE_DEBUG_HELP}
  status                                Show live status. q or Esc exits.
    --all                                 {STATUS_ALL_HELP}
    --verbose                             {STATUS_VERBOSE_HELP}
  stats                                 Show saved friend visits, openings and estimated timers.
    --all                                 Show all saved friends (default: 10).
  logs                                  Show the latest run log, newest first.

Requires a running watcher
{"  watch [" + "|".join(WATCH_MODES) + "]":<40}Show or set mode: {WATCH_VALUES}
  scan                                  Read balance and chests once.
  open-once                             Open eligible chests once and verify.
  check                                 Check and open now. Requires active mode.

Settings
  reset config                          Restore default settings. Stop the watcher first.
  reset database                        Clear saved player statistics. Stop the watcher first.
{"  targets [" + "|".join(OPEN_MODES) + "]":<40}Show or save targets: {TARGET_VALUES}
{"  whitelist " + FRIEND_ACTION_ARGUMENT + " STEAM_ID":<40}Add or remove a Steam ID from the friend whitelist.
{"  blacklist " + FRIEND_ACTION_ARGUMENT + " STEAM_ID":<40}Add or remove a Steam ID from the friend blacklist.
                                        Find IDs with status --all --verbose.
{"  idle-check [" + "|".join(CHECK_PROFILES) + "]":<40}Show/set active idle: {IDLE_VALUES}
  --set-game-path PATH                  Save the path to BongoCat.app or its folder.
  -h, --help                            Show this help."""


def cli_parser():
    parser = argparse.ArgumentParser(
        prog="./scripts/run.sh",
        usage="%(prog)s [command] [options]",
        description=HELP,
        add_help=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("-h", "--help", action="help", help=argparse.SUPPRESS)
    parser.add_argument("--set-game-path", metavar="PATH", help=argparse.SUPPRESS)
    parser.add_argument("--debug", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--passive", action="store_true", help=argparse.SUPPRESS)
    commands = parser.add_subparsers(dest="command", help=argparse.SUPPRESS)
    for name in ("stop", "restart-game", "scan", "check", "logs", "open-once"):
        commands.add_parser(name)
    reset = commands.add_parser("reset", description="Stop the watcher before resetting data.")
    reset.add_argument(
        "value",
        metavar="{config|database}",
        choices=("config", "database"),
        help="config restores defaults. database clears saved player statistics and timers.",
    )
    for name, choices, details in (
        ("targets", OPEN_MODES, TARGET_VALUES),
        ("watch", WATCH_MODES, WATCH_VALUES),
        ("idle-check", CHECK_PROFILES, IDLE_VALUES),
    ):
        commands.add_parser(name).add_argument(
            "value",
            metavar="|".join(choices),
            nargs="?",
            choices=choices,
            help=f"{details} Omit to show.",
        )
    for name in FRIEND_LISTS:
        list_parser = commands.add_parser(name, description=FRIEND_LIST_HELP)
        list_parser.add_argument("action", metavar=FRIEND_ACTION_ARGUMENT, choices=FRIEND_ACTIONS)
        list_parser.add_argument("steam_id", metavar="STEAM_ID")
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
    return parser
