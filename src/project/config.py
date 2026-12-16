"""Project-local settings and validated default/custom Bongo Cat bundle paths."""

import json
import os
import plistlib
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path

from project.storage import launch_gate, write_json

OPEN_MODES = ("self", "friends", "all")
FRIEND_LISTS = ("whitelist", "blacklist")
CHECK_INTERVALS = {"low": 300, "mid": 60, "high": 30}
CHECK_PROFILES = ("off", *CHECK_INTERVALS)
DEFAULT_IDLE_PROFILE = "mid"
DEFAULT_SPEED = "mid"


@dataclass(frozen=True)
class TargetPolicy:
    open_mode: str = "all"
    whitelist: frozenset[str] = frozenset()
    blacklist: frozenset[str] = frozenset()
    idle_profile: str = DEFAULT_IDLE_PROFILE
    friend_filter: str = "blacklist"

    @property
    def idle_check(self):
        return self.idle_profile != "off"

    def allows(self, user):
        if user["local"]:
            return self.open_mode != "friends"
        if self.open_mode == "self":
            return False
        if self.friend_filter == "whitelist":
            return user["id"] in self.whitelist
        if self.friend_filter == "blacklist":
            return user["id"] not in self.blacklist
        return user["id"] not in self.blacklist and (
            not self.whitelist or user["id"] in self.whitelist
        )


def valid_steam_id(value):
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 20
        and value.isascii()
        and value.isdecimal()
        and value[0] != "0"
        and int(value) < 2**64
    )


def target_policy(settings):
    mode = settings.get("open_mode", "all")
    idle_profile = settings.get("idle_check", DEFAULT_IDLE_PROFILE)
    if type(idle_profile) is bool:
        idle_profile = DEFAULT_IDLE_PROFILE if idle_profile else "off"
    friends = settings.get("friends", {})
    if mode not in OPEN_MODES:
        raise RuntimeError("Invalid config: open_mode must be self, friends or all")
    if not isinstance(friends, dict):
        raise RuntimeError("Invalid config: friends must be an object")
    if idle_profile not in CHECK_PROFILES:
        raise RuntimeError("Invalid config: idle_check must be off, low, mid or high")
    lists = []
    for name in FRIEND_LISTS:
        values = friends.get(name, [])
        if not isinstance(values, list) or not all(map(valid_steam_id, values)):
            raise RuntimeError(f"Invalid config: friends.{name} must contain Steam ID strings")
        lists.append(frozenset(values))
    if "friend_filter" in friends and friends["friend_filter"] not in FRIEND_LISTS:
        raise RuntimeError("Invalid config: friends.friend_filter must be whitelist or blacklist")
    friend_filter = friends.get("friend_filter", "legacy" if lists[0] else "blacklist")
    return TargetPolicy(mode, *lists, idle_profile, friend_filter)


def load_config(root, *, create=True, validate_targets=True):
    path = Path(root) / "config.json"
    if create and not path.exists():
        return reset_config(root)
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as error:
        raise RuntimeError(
            f"Cannot read {path}: {error}. Fix this file; it has not been overwritten."
        ) from error
    if not isinstance(settings, dict) or not isinstance(
        settings.get("game_app_path"), (str, type(None))
    ):
        raise RuntimeError(
            f"Invalid {path}: game_app_path must be a path string or null. File unchanged."
        )
    if validate_targets:
        target_policy(settings)
    return settings


def save_config(root, settings):
    write_json(Path(root) / "config.json", settings)


def reset_config(root):
    settings = {
        "game_app_path": None,
        "open_mode": "all",
        "idle_check": DEFAULT_IDLE_PROFILE,
        "friends": {"whitelist": [], "blacklist": [], "friend_filter": "blacklist"},
        "typing": {"speed": DEFAULT_SPEED},
    }
    save_config(root, settings)
    return settings


def set_open_mode(root, mode):
    if mode not in OPEN_MODES:
        raise ValueError("Open mode must be self, friends or all")
    settings = load_config(root, validate_targets=False)
    settings["open_mode"] = mode
    settings.setdefault("friends", {"whitelist": [], "blacklist": []})
    target_policy(settings)
    save_config(root, settings)


def set_idle_check(root, profile):
    settings = load_config(root, validate_targets=False)
    settings["idle_check"] = profile
    target_policy(settings)
    save_config(root, settings)


def set_friend_filter(root, value):
    settings = load_config(root)
    settings.setdefault("friends", {})["friend_filter"] = value
    target_policy(settings)
    save_config(root, settings)


def edit_friend_list(root, list_name, steam_ids, *, add):
    if not all(map(valid_steam_id, steam_ids)):
        raise ValueError("Invalid Steam ID. Find IDs with status --all --verbose.")
    settings = load_config(root)
    friends = settings.setdefault("friends", {})
    ids = friends.get(list_name, [])
    updated = list(dict.fromkeys([*ids, *steam_ids])) if add else [
        value for value in ids if value not in steam_ids
    ]
    if set(updated) == set(ids):
        return False
    # Keep an implicit blacklist active when the first whitelist entry is added.
    if target_policy(settings).friend_filter == "blacklist":
        friends.setdefault("friend_filter", "blacklist")
    friends[list_name] = updated
    save_config(root, settings)
    return True


def clear_friend_lists(root):
    settings = load_config(root)
    friends = settings.setdefault("friends", {})
    friends.update(whitelist=[], blacklist=[])
    save_config(root, settings)


def validate_game_app(value):
    if not isinstance(value, (str, Path)) or not str(value).strip():
        raise ValueError("BongoCat.app path is empty")
    text = str(value).strip()
    app = Path(text).expanduser()
    if not app.exists():
        try:
            parts = shlex.split(text)
        except ValueError:
            parts = []
        if len(parts) == 1:
            app = Path(parts[0]).expanduser()
    app = app.resolve()
    if app.suffix != ".app" and (app / "BongoCat.app").is_dir():
        app = (app / "BongoCat.app").resolve()
    try:
        with (app / "Contents/Info.plist").open("rb") as handle:
            info = plistlib.load(handle)
    except (OSError, ValueError, plistlib.InvalidFileException) as error:
        raise ValueError(f"Not a readable BongoCat.app bundle: {app}") from error
    if (
        not isinstance(info, dict)
        or info.get("CFBundleIdentifier") != "com.Irox-Games.BongoCat"
        or info.get("CFBundleExecutable") != "BongoCat"
    ):
        raise ValueError(f"Wrong application bundle: {app}")
    executable = app / "Contents/MacOS/BongoCat"
    if not executable.is_file() or not os.access(executable, os.X_OK):
        raise ValueError(f"Bongo Cat executable is missing or not executable: {executable}")
    managed = app / "Contents/Resources/Data/Managed"
    for name in ("Assembly-CSharp.dll", "Heathen.Steamworks.dll", "UnityEngine.CoreModule.dll"):
        if not (managed / name).is_file() or not os.access(managed / name, os.R_OK):
            raise ValueError(f"Required game assembly is missing or unreadable: {managed / name}")
    return app


def set_game_app(root, value):
    app = validate_game_app(value)
    settings = load_config(root)
    settings["game_app_path"] = str(app)
    save_config(root, settings)
    return app


def default_game_app():
    return Path.home() / "Library/Application Support/Steam/steamapps/common/BongoCat/BongoCat.app"


def configured_game_app(root, *, interactive=None):
    if (Path(root) / "config.json").exists():
        settings = load_config(root, create=False)
    else:
        with launch_gate(root):
            settings = load_config(root)
    if not settings.get("game_app_path"):
        try:
            app = validate_game_app(default_game_app())
        except ValueError:
            pass
        else:
            with launch_gate(root):
                settings = load_config(root)
                if not settings.get("game_app_path"):
                    settings["game_app_path"] = str(app)
                    save_config(root, settings)
                    return app
    try:
        return validate_game_app(settings.get("game_app_path"))
    except ValueError as error:
        problem = str(error)
    repair = (
        "In Steam: Library > Bongo Cat > Properties > Installed Files > Browse.\n"
        "Drag BongoCat.app from Finder into Terminal or paste its pathname.\n"
        f'Run: {shlex.quote(str(Path(root) / "scripts/run.sh"))} --set-game-path "/path/to/BongoCat.app"\n'
        f"Settings: {Path(root) / 'config.json'}"
    )
    if interactive is None:
        interactive = sys.stdin.isatty()
    if not interactive:
        raise RuntimeError(problem + "\n" + repair)
    print(problem + "\n" + repair, file=sys.stderr)
    while True:
        print("BongoCat.app path: ", end="", file=sys.stderr, flush=True)
        try:
            value = input()
        except EOFError as error:
            raise RuntimeError("No path supplied.\n" + repair) from error
        try:
            with launch_gate(root):
                app = set_game_app(root, value)
        except ValueError as error:
            print(str(error), file=sys.stderr)
            continue
        print(f"Saved game path: {app}", file=sys.stderr)
        return app
