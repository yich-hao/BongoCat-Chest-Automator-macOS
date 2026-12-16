"""Friend-list selection and confirmed settings resets."""

import contextlib
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException

from chests.database import Players
from cli.table import print_table
from project.config import (
    clear_friend_lists,
    configured_game_app,
    default_game_app,
    edit_friend_list,
    load_config,
    reset_config,
    set_friend_filter,
    target_policy,
    validate_game_app,
)
from project.storage import launch_gate
from watcher.control import locked, request_command, saved_status, start, stop_watcher


def confirmed(prompt):
    try:
        return input(prompt + " [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def lobby_names(root, *, fresh=False):
    if not locked(root):
        return {}
    status = saved_status(root)
    if status.get("state") != "running":
        return {}
    if fresh:
        snapshot = request_command(root, "scan")["state"]
        if snapshot.get("localInLobby"):
            return {u["id"]: u["name"] for u in snapshot["users"] if not u["local"]}
        return {}
    if status.get("roomMode") != "in-lobby":
        return {}
    return {u["steamId"]: u["name"] for u in status.get("accounts", ()) if not u["local"]}


def steam_name(steam_id):
    try:
        with urllib.request.urlopen(
            f"https://steamcommunity.com/profiles/{steam_id}/?xml=1", timeout=2
        ) as response:
            profile = ET.fromstring(response.read(256 * 1024))
        if profile.findtext("steamID64") == steam_id:
            return profile.findtext("steamID")
    except (OSError, HTTPException, ET.ParseError):
        pass
    return None


def player_names(root, identities, lobby):
    names = {identity: lobby[identity] for identity in identities if identity in lobby}
    missing = [identity for identity in identities if not names.get(identity)]
    if missing and Players.path(root).exists():
        with contextlib.closing(Players(root, read_only=True)) as players:
            names.update(players.names(missing))
    missing = [identity for identity in missing if not names.get(identity)]
    if missing:
        with ThreadPoolExecutor(max_workers=4) as pool:
            names.update(zip(missing, pool.map(steam_name, missing)))
    return names


def choose_players(identities):
    try:
        choice = input("Select numbers separated by spaces, or q to cancel: ").strip()
    except EOFError:
        return ()
    if not choice or choice.lower() == "q":
        return ()
    try:
        numbers = list(dict.fromkeys(int(word) for word in choice.split()))
    except ValueError as error:
        raise ValueError("Enter player numbers separated by spaces.") from error
    if any(number < 1 or number > len(identities) for number in numbers):
        raise ValueError("A player number is out of range.")
    return tuple(identities[number - 1] for number in numbers)


def friend_list(root, list_name, action=None, steam_ids=()):
    picking = not steam_ids
    if picking:
        policy = target_policy(load_config(root))
        listed = getattr(policy, list_name)
        if action == "add":
            lobby = lobby_names(root, fresh=True)
            identities = sorted(lobby, key=lambda identity: (lobby[identity].casefold(), identity))
            names = lobby
        else:
            lobby = lobby_names(root)
            if action == "del":
                with contextlib.suppress(RuntimeError):
                    lobby = lobby_names(root, fresh=True)
            identities = sorted(listed)
            names = player_names(root, identities, lobby)
        if not identities:
            print("No online lobby members." if action == "add" else f"{list_name.title()} is empty.")
            return
        headers = ("Player", "Steam ID", "In list" if action == "add" else "Status")
        if action:
            headers = ("#", *headers)
        rows = []
        for number, identity in enumerate(identities, 1):
            marker = "--"
            if action == "add":
                marker = "Yes" if identity in listed else "No"
            elif identity in lobby:
                marker = "In room"
            row = (names.get(identity) or "Unknown", identity, marker)
            rows.append((number, *row) if action else row)
        print_table(headers, rows, right=(0,) if action else ())
        if action is None:
            return
        steam_ids = choose_players(identities)
        if not steam_ids:
            return

    with launch_gate(root):
        changed = edit_friend_list(root, list_name, steam_ids, add=action == "add")
        current = target_policy(load_config(root)).friend_filter
    print(f"{list_name.title()} updated." if changed else "No changes.")
    if changed and current != list_name and confirmed(f"Switch friend filter to {list_name}?"):
        with launch_gate(root):
            set_friend_filter(root, list_name)
        print(f"Friend filter set to {list_name}.")


def reset(root, scope):
    if scope == "config":
        print("Restore default settings and clear both friend lists.")
        if locked(root):
            try:
                validate_game_app(default_game_app())
            except ValueError:
                print(
                    "The default Bongo Cat installation is unavailable. "
                    "Restart requires a game path."
                )
    else:
        print("Clear player statistics, timers and both friend lists.")
        if (root / "config.json").exists() and target_policy(
            load_config(root, create=False)
        ).friend_filter == "whitelist":
            print("The empty whitelist will allow no friends.")
    if not confirmed("Continue?"):
        print("Reset cancelled.")
        return

    with launch_gate(root):
        previous = saved_status(root) if locked(root) else None
        if previous is not None:
            if previous.get("mode") != "watch":
                raise RuntimeError("Wait for the running game operation to finish before resetting.")
            stop_watcher(root)
        if scope == "config":
            reset_config(root)
            print("Settings restored to defaults.")
        else:
            # Validate the config before clearing the database.
            has_config = (root / "config.json").exists()
            if has_config:
                load_config(root, create=False)
            Players(root, reset=True).close()
            try:
                if has_config:
                    clear_friend_lists(root)
            except OSError as error:
                raise RuntimeError(
                    f"Database cleared, but the friend lists could not be saved: {error}"
                ) from error
            print("Player database cleared and initialized.")
    if previous is not None:
        configured_game_app(root, interactive=False)
        start(root, previous.get("debug", False), previous.get("watchMode", "active"))
