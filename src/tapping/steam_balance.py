"""Read Bongo Cat's last saved Steam click balance without contacting the game."""

import struct
from pathlib import Path

APP_ID = "3419430"
STEAM_STATS = Path.home() / "Library/Application Support/Steam/appcache/stats"
STEAM_ID_BASE = 76561197960265728
NUMBER_FORMATS = {2: "<i", 3: "<f", 4: "<I", 6: "<I", 7: "<Q"}


def _key_values(data):
    offset = 0

    def string():
        nonlocal offset
        end = data.index(b"\0", offset)
        value = data[offset:end].decode("utf-8", errors="replace")
        offset = end + 1
        return value

    def group(depth):
        nonlocal offset
        if depth > 24:
            raise ValueError("Steam stats cache nesting is too deep")
        values = {}
        while offset < len(data):
            kind = data[offset]
            offset += 1
            if kind == 8:
                return values
            key = string()
            if kind == 0:
                value = group(depth + 1)
            elif kind == 1:
                value = string()
            else:
                fmt = NUMBER_FORMATS[kind]
                (value,) = struct.unpack_from(fmt, data, offset)
                offset += struct.calcsize(fmt)
            values[key] = value
        raise ValueError("Unterminated Steam stats cache")

    result = group(0)
    if offset != len(data):
        raise ValueError("Unexpected data after Steam stats cache")
    return result


def read_steam_balance(account=None, directory=STEAM_STATS):
    """Return clicks, file mtime in ns and the cache owner's Steam ID."""
    try:
        if account:
            account_id = int(account)
            candidates = {account_id, account_id - STEAM_ID_BASE}
            paths = [directory / f"UserGameStats_{value}_{APP_ID}.bin" for value in candidates]
            paths = [path for path in paths if path.is_file()]
        else:
            paths = list(directory.glob(f"UserGameStats_*_{APP_ID}.bin"))
        if len(paths) != 1:
            return None
        path = paths[0]
        identity = int(path.name.split("_")[1])
        if identity <= 0:
            return None
        if identity < STEAM_ID_BASE:
            identity += STEAM_ID_BASE
        schema = _key_values((directory / f"UserGameStatsSchema_{APP_ID}.bin").read_bytes())
        ids = {
            spec.get("name"): key
            for key, spec in schema[APP_ID]["stats"].items()
            if isinstance(spec, dict)
        }
        before = path.stat()
        values = _key_values(path.read_bytes())["cache"]
        after = path.stat()
        if (before.st_ino, before.st_mtime_ns) != (after.st_ino, after.st_mtime_ns):
            return None
        gained = values[ids["BongoTap"]]["data"]
        spent = values[ids["BongoMinus"]]["data"]
        if type(gained) is not int or type(spent) is not int or min(gained, spent) < 0:
            return None
        return max(0, gained - spent), after.st_mtime_ns, str(identity)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, struct.error):
        return None
