"""In-memory account learning, independent cooldowns and membership checks."""

import math
import time
from dataclasses import dataclass

from chests.local_chests import cooldown_seconds
from project.config import CHECK_INTERVALS, TargetPolicy

DISCOVERY = 300.0
COOLDOWN = 1800.0
MEMBERSHIP = 60.0
OPENING_WINDOW = 10.0
CHEST_DEADLINES = ("game-countdown", "observed-clear-estimate", "ready", "balance-restored")
VERIFICATION_DEADLINES = ("verify", "submitting")


@dataclass
class Track:
    ready: bool | None = None
    affordable: bool | None = None
    pending: bool = False
    deadline: float | None = None
    blocked: bool = False
    source: str = "unknown"
    seen: bool = False
    cycles: int = 0
    last_clear: float | None = None
    counted: bool = False


class Schedule:
    def __init__(self, database=None, policy=None):
        self.database = database
        self.policy = policy or TargetPolicy()
        self.policy_error = None
        self.counts = {}
        self.room = None
        self.users = {}
        self.tracks = {}
        self.tracking_states = {}
        self.mode = "checking"
        self.offline_room = None
        self.discovery_at = 0.0
        self.members_at = 0.0
        self.last_snapshot_at = None

    def set_policy(self, policy, now, error=None):
        if self.policy == policy and self.policy_error == error:
            return False
        previous = self.policy
        targets_changed = (
            previous.open_mode, previous.whitelist, previous.blacklist, previous.friend_filter
        ) != (
            policy.open_mode,
            policy.whitelist,
            policy.blacklist,
            policy.friend_filter,
        ) or error != self.policy_error
        self.policy, self.policy_error = policy, error
        if targets_changed:
            self.discovery_at = (
                now if any(self.enabled(user) for user in self.users.values()) else math.inf
            )
        return True

    def enabled(self, user):
        return not self.policy_error and self.policy.allows(user)

    def reset_users(self, ids, now):
        for key, track in self.tracks.items():
            if key[0] in ids:
                # Preserve the guard for any submitted call.
                track.deadline, track.source = None, "unknown"
                track.ready = None
                track.affordable = None
                track.pending = False
                track.seen, track.cycles, track.last_clear = False, 0, None
        for identity in ids:
            if identity in self.tracking_states:
                self.tracking_states[identity] = "unobserved"
        self.discovery_at = now

    def game_events(self, events, now):
        for event in events:
            kind = event["kind"]
            ids = [
                identity
                for identity, user in self.users.items()
                if user["name"] == event.get("name")
            ]
            if kind in ("member-left", "member-entered"):
                self.discovery_at = now
            local_left = kind == "member-left" and self.room and ids == [self.room[1]]
            if kind in ("room-left", "room-entering", "connection-lost") or local_left:
                self.offline_room = self.room
                self.mode = "offline"
                self.discovery_at = now
            elif kind == "room-joined":
                self.offline_room = None
                self.mode = "checking"
                self.discovery_at = now

    def membership(self, state, now):
        room = (state["lobby"], state["localUser"])
        previous_room = self.room
        changed_room = room != self.room
        if changed_room:
            if self.room is not None and room[1] != self.room[1]:
                self.reset_users(self.users, now)
            else:
                # Preserve personal cooldowns without inferring readiness changes across rooms.
                for (identity, _), track in self.tracks.items():
                    if not self.users[identity]["local"]:
                        track.ready = track.affordable = None
                        if track.source != "observed-clear-estimate":
                            track.deadline, track.source = None, "unknown"
            self.offline_room = None
            self.room = room
        joined = state["localInLobby"]
        if not joined:
            # A later real false-to-true membership transition can confirm rejoining.
            self.offline_room = None
        self.mode = "in-lobby" if joined and self.offline_room is None else "offline"
        users = {u["id"]: u for u in state["users"] if u["local"] or self.mode == "in-lobby"}
        changed_users = users.keys() != self.users.keys()
        if self.database and (self.mode == "in-lobby" or not joined):
            arrivals = {
                identity for identity, user in users.items()
                if previous_room is not None and not user["local"]
                and (changed_room or identity not in self.users)
            }
            self.database.observe_members(
                [
                    user for identity, user in users.items()
                    if identity in arrivals or identity not in self.users
                    or (user["name"], user["local"]) != (
                        self.users[identity]["name"], self.users[identity]["local"]
                    )
                ],
                arrivals,
            )
        self.users = users
        self.tracking_states = {
            identity: self.tracking_states.get(identity, "unobserved") for identity in users
        }
        wanted = {(identity, kind) for identity in users for kind in (0, 1)}
        self.tracks = {key: self.tracks.get(key, Track()) for key in wanted}
        if self.all_tracked:
            self.discovery_at = math.inf
        elif changed_room or changed_users or math.isinf(self.discovery_at):
            self.discovery_at = now
        self.members_at = now + MEMBERSHIP

    def update(self, state, now):
        self.last_snapshot_at = now
        self.membership(state, now)
        targets = []
        saved = self.database.timers([
            identity for identity, user in self.users.items() if not user["local"]
        ]) if self.database else {}
        timer_updates = {}
        wall = time.time()
        for user in state["users"]:
            if user["id"] not in self.users:
                continue
            for chest in user["chests"]:
                key = (user["id"], chest["type"])
                track = self.tracks[key]
                ready = chest["ready"]
                if ready is not None and type(ready) is not bool:
                    raise ValueError("Readiness must be true, false or unknown")
                if ready is True and track.ready is False:
                    track.blocked = False
                track.blocked = track.blocked or chest.get("attemptBlocked", False)
                remaining = cooldown_seconds(chest) if user["local"] else None
                expired = (
                    track.deadline is not None
                    and track.deadline <= now
                    and track.source in ("game-countdown", "observed-clear-estimate")
                )
                if ready is True:
                    track.seen = True
                if ready is None:
                    if user["local"] or expired or track.source != "observed-clear-estimate":
                        track.deadline = None
                        track.source = (
                            "missed-cooldown"
                            if expired or track.source == "missed-cooldown"
                            else "unknown"
                        )
                elif ready is False:
                    if remaining is not None:
                        track.seen = True
                        track.deadline, track.source = now + remaining, "game-countdown"
                    elif expired or track.source == "missed-cooldown":
                        track.deadline, track.source = None, "missed-cooldown"
                    elif track.ready is True:
                        track.deadline, track.source = now + COOLDOWN, "observed-clear-estimate"
                        if not user["local"] and not track.blocked:
                            timer_updates[key] = int(wall + COOLDOWN)
                    elif track.deadline is not None and track.deadline > now:
                        pass
                    else:
                        track.deadline, track.source = None, "unknown"
                elif track.blocked:
                    track.deadline, track.source = None, "verify"
                elif (user["local"] and chest.get("pending")) or not chest.get("affordable"):
                    track.deadline, track.source = now + DISCOVERY, "pending-or-balance-check"
                else:
                    due = (
                        min(now, track.deadline)
                        if track.deadline is not None and track.source in CHEST_DEADLINES
                        else now
                    )
                    track.deadline, track.source = due if self.enabled(user) else None, "ready"
                    if self.enabled(user):
                        targets.append(key)
                track.ready = ready
                track.affordable = chest.get("affordable")
                track.pending = bool(user["local"] and chest.get("pending"))
                due = saved.get(key)
                if due is not None and key not in timer_updates:
                    if ready is True or due <= wall:
                        timer_updates[key] = None
                    elif track.deadline is None and not track.blocked:
                        track.deadline, track.source = now + due - wall, "observed-clear-estimate"
                        track.seen = True
            self.classify(user)
        if self.database and timer_updates:
            self.database.save_timers(timer_updates)
        self.discovery_at = now + DISCOVERY if not self.all_tracked else math.inf
        return targets

    def classify(self, user):
        tracks = [self.tracks[(user["id"], kind)] for kind in (0, 1)]
        timed = [
            t.deadline is not None and t.source in ("game-countdown", "observed-clear-estimate")
            for t in tracks
        ]
        covered = all(timed)
        # Two observed cycles support only a provisional single-category inference.
        single = not user["local"] and any(
            t.cycles >= 2 and timed[k] and tracks[1 - k].ready is False and not tracks[1 - k].seen
            for k, t in enumerate(tracks)
        )
        self.tracking_states[user["id"]] = (
            "tracked"
            if covered or single
            else "learning"
            if any(t.seen for t in tracks)
            else "unobserved"
        )

    def readiness_cleared(self, key, now):
        track = self.tracks.get(key)
        if track is None or not track.blocked or track.ready is not False:
            return
        if track.counted:
            return
        track.counted = True
        self.counts[key] = self.counts.get(key, 0) + 1
        if track.last_clear is None or now - track.last_clear >= COOLDOWN - 5:
            track.cycles += 1
        track.last_clear = now
        self.classify(self.users[key[0]])
        self.discovery_at = math.inf if self.all_tracked else now + DISCOVERY

    @property
    def all_tracked(self):
        return all(
            self.tracking_states[identity] == "tracked"
            for identity, user in self.users.items()
            if self.enabled(user)
        )

    def can_open(self, key):
        return (
            key in self.tracks
            and self.enabled(self.users[key[0]])
            and (self.users[key[0]]["local"] or self.mode == "in-lobby")
        )

    def waiting_for_balance(self):
        return (
            (key, track)
            for key, track in self.tracks.items()
            if track.ready is True
            and track.affordable is False
            and not track.blocked
            and not track.pending
            and self.can_open(key)
        )

    def balance_changed(self, affordable, now):
        if not isinstance(affordable, list) or len(affordable) != 2:
            return
        for (_, kind), track in self.waiting_for_balance():
            if affordable[kind] is True:
                track.deadline, track.source = now, "balance-restored"

    def submitted(self, key):
        track = self.tracks[key]
        track.blocked = True
        track.counted = False
        track.deadline, track.source = None, "submitting"
        self.tracking_states[key[0]] = "learning"

    def query_due(self, now):
        return now >= self.discovery_at or any(
            t.deadline is not None and t.deadline <= now
            for key, t in self.tracks.items()
            if self.enabled(self.users[key[0]])
        )

    def next_wake(self):
        deadlines = [
            t.deadline
            for key, t in self.tracks.items()
            if t.deadline is not None and self.enabled(self.users[key[0]])
        ]
        return min([self.members_at, self.discovery_at] + deadlines)

    def opening_at(self, *, group=False):
        deadlines = [
            track.deadline
            for key, track in self.tracks.items()
            if track.deadline is not None and track.source in CHEST_DEADLINES and self.can_open(key)
        ]
        if not deadlines:
            return math.inf
        first = min(deadlines)
        return max(due for due in deadlines if due <= first + OPENING_WINDOW) if group else first

    def next_read(
        self,
        now,
        last_request_at,
        verify_at,
        *,
        active=True,
        typing_check=None,
        last_balance_at=-math.inf,
        last_opening_at=-math.inf,
        group_openings=False,
    ):
        opening = self.opening_at(group=group_openings) if active else math.inf
        full = self.discovery_at
        missed_friend = False
        for key, track in self.tracks.items() if active else ():
            if not self.can_open(key):
                continue
            if track.source == "missed-cooldown" and not self.users[key[0]]["local"]:
                missed_friend = True
            if track.deadline is None:
                continue
            if track.source not in CHEST_DEADLINES and track.source not in VERIFICATION_DEADLINES:
                full = min(full, track.deadline)
        profile = self.policy.idle_profile if active and self.policy.idle_check else "off"
        if typing_check:
            cadence = CHECK_INTERVALS[typing_check["profile"]]
            ordinary = max(
                typing_check.get("nextReadAt", typing_check["startedAt"]),
                last_balance_at + cadence,
            )
        elif profile != "off":
            ordinary = last_request_at + CHECK_INTERVALS[profile]
        else:
            ordinary = math.inf
        ordinary = max(ordinary, last_opening_at + MEMBERSHIP)
        if active and profile == "off" and self.last_snapshot_at is not None:
            # Reuse a nearby opening or verification snapshot instead of pausing twice.
            fallback = self.last_snapshot_at + COOLDOWN
            upcoming = min(opening, verify_at)
            if fallback <= ordinary:
                return (upcoming if upcoming <= fallback + OPENING_WINDOW else fallback), "snapshot"
        urgent = min(opening, verify_at)
        if urgent <= ordinary or opening <= max(now, ordinary) + MEMBERSHIP:
            return urgent, "snapshot"
        if profile == "off":
            return ordinary, "balance"
        return ordinary, "snapshot" if full <= ordinary or missed_friend else "members"

    def status_snapshot(self, now, wall_time, pending=None):
        pending = pending or {}
        accounts = []
        for identity, user in self.users.items():
            chests = []
            for kind in (0, 1):
                track = self.tracks[(identity, kind)]
                record = pending.get((identity, kind), {})
                timed = track.deadline is not None and track.source in (
                    "game-countdown",
                    "observed-clear-estimate",
                )
                chests.append(
                    dict(
                        type=kind,
                        ready=track.ready,
                        affordable=track.affordable,
                        pending=track.pending,
                        blocked=track.blocked,
                        source=track.source,
                        dueAt=wall_time + track.deadline - now if timed else None,
                        count=self.counts.get((identity, kind), 0),
                        enabled=self.enabled(user),
                        phase=record.get("phase"),
                        checks=record.get("checks", 0),
                        stateDueAt=record.get("due_at"),
                    )
                )
            accounts.append(
                dict(name=user["name"], steamId=identity, local=user["local"], chests=chests)
            )
        return dict(accounts=accounts, totalCount=sum(self.counts.values()))
