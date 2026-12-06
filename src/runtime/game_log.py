"""Read only newly appended game log lines; never replay old session events."""

import os
import re
from pathlib import Path


class GameLog:
    def __init__(self, path=None):
        self.path = (
            Path(path) if path else Path.home() / "Library/Logs/Irox Games/BongoCat/Player.log"
        )
        self.identity = None
        self.offset = 0
        self.partial = b""
        self.error = None
        try:
            stat = self.path.stat()
            self.identity = (stat.st_dev, stat.st_ino)
            self.offset = stat.st_size
        except OSError:
            pass

    def read(self):
        try:
            with self.path.open("rb") as handle:
                stat = os.fstat(handle.fileno())
                identity = (stat.st_dev, stat.st_ino)
                if identity != self.identity or stat.st_size < self.offset:
                    self.offset, self.partial = 0, b""
                self.identity = identity
                handle.seek(self.offset)
                data = self.partial + handle.read()
                self.offset = handle.tell()
            self.error = None
        except OSError as error:
            message = str(error)
            if message == self.error:
                return []
            self.error = message
            return [dict(kind="log-unavailable", message=message)]
        lines = data.split(b"\n")
        self.partial = lines.pop()
        events = []
        for raw in lines:
            line = raw.decode("utf-8", errors="replace").strip()
            member = re.search(r"User (.+) changed state: (.+)", line)
            if member:
                name, change = member.groups()
                if any(word in change for word in ("Disconnected", "Left", "Kicked", "Banned")):
                    events.append(dict(kind="member-left", name=name, detail=change))
                elif "Entered" in change:
                    events.append(dict(kind="member-entered", name=name, detail=change))
            elif "Chest Exchange failed after multiple retries, giving up!" in line:
                events.append(dict(kind="exchange-failed", detail=line))
            elif "Chest Exchange failed, retrying!" in line:
                events.append(dict(kind="exchange-retrying", detail=line))
            elif (
                "SteamServersDisconnected" in line
                or "SteamServerConnectFailure" in line
                or "Failed to reconnect to Steam" in line
            ):
                events.append(dict(kind="connection-lost", detail=line))
            elif "[Multiplayer]" in line:
                if any(
                    word in line for word in ("Leaving lobby", "LobbyLeave:", "LobbyEnterFailed:")
                ):
                    events.append(dict(kind="room-left", detail=line))
                elif "LobbyEnterSuccess:" in line:
                    events.append(dict(kind="room-joined", detail=line))
                elif "Entering lobby" in line:
                    events.append(dict(kind="room-entering", detail=line))
        return events
