"""Atomic opening state, account anomalies and manual locks."""

import contextlib
import copy
import fcntl
import hashlib
import json
import math
import time
from pathlib import Path

from project.storage import write_json

PHASES = {"SUBMITTING", "VERIFY", "LEARN", "BACKOFF", "COOLDOWN"}
ATTEMPT_WINDOW = 1800
ATTEMPT_LIMIT = 3


class Attempts:
    def __init__(self, root=None, *, read_only=False):
        self.path = Path(root) / ".state/attempts.json" if root is not None else None
        self.data = {"version": 2, "targets": {}, "accounts": {}}
        self.signature = None
        self.seen_file = False
        if self.path and read_only:
            self.seen_file = True
            self.read()
        elif self.path:
            self.path.parent.mkdir(exist_ok=True)
            with self.edit():
                pass

    @staticmethod
    def key(local, key):
        return hashlib.sha256(json.dumps([local, *key], separators=(",", ":")).encode()).hexdigest()

    @classmethod
    def account_key(cls, local, owner):
        return cls.key(local, (owner, "account"))

    @staticmethod
    def valid_hash(value):
        return (
            isinstance(value, str)
            and len(value) == 64
            and all(c in "0123456789abcdef" for c in value)
        )

    def read(self):
        if not self.path:
            return self.data
        try:
            stat = self.path.stat()
            signature = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
            if signature == self.signature:
                return self.data
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            if self.seen_file:
                raise RuntimeError(
                    "Opening state disappeared; refusing automatic opening"
                ) from None
            return {"version": 2, "targets": {}, "accounts": {}}
        except (ValueError, OSError) as error:
            raise RuntimeError(f"Cannot read opening state: {error}") from error
        if isinstance(data, dict) and "version" not in data:
            if not all(self.valid_hash(k) and type(v) is bool for k, v in data.items()):
                raise RuntimeError("Invalid legacy opening guard file")
            # Historical calls lack receipts; observe them instead of immediately retrying.
            now = time.time()
            data = {
                "version": 2,
                "accounts": {},
                "targets": {
                    key: {
                        "phase": "VERIFY",
                        "checks": 0,
                        "due_at": now + 30,
                        "started_at": now,
                        "submission_id": "legacy-" + key,
                        "round_id": "legacy",
                        "invocation": {},
                        "context": None,
                    }
                    for key in data
                },
            }
        if (
            not isinstance(data, dict)
            or data.get("version") != 2
            or not isinstance(data.get("targets"), dict)
            or not isinstance(data.get("accounts"), dict)
        ):
            raise RuntimeError("Invalid opening state file; refusing automatic opening")
        submissions = data.get("submissions", {})
        if not isinstance(submissions, dict) or any(
            not self.valid_hash(key)
            or not isinstance(times, list)
            or len(times) > ATTEMPT_LIMIT
            or any(type(at) not in (int, float) or not math.isfinite(at) or at < 0 for at in times)
            for key, times in submissions.items()
        ):
            raise RuntimeError("Invalid submission budget; refusing automatic opening")
        for key, value in data["targets"].items():
            if (
                not self.valid_hash(key)
                or not isinstance(value, dict)
                or not isinstance(value.get("phase"), str)
                or value.get("phase") not in PHASES
                or type(value.get("due_at")) not in (int, float)
                or not math.isfinite(value["due_at"])
                or value["due_at"] < 0
                or type(value.get("checks", 0)) is not int
                or not 0 <= value.get("checks", 0) <= 3
                or not isinstance(value.get("invocation", {}), dict)
                or type(value.get("early_verify", False)) is not bool
                or type(value.get("cycles", 0)) is not int
                or not 0 <= value.get("cycles", 0) <= 2
                or (
                    value.get("account_key") is not None
                    and not self.valid_hash(value["account_key"])
                )
            ):
                raise RuntimeError("Invalid target opening state; refusing automatic opening")
            if value["phase"] in ("SUBMITTING", "VERIFY", "BACKOFF") and (
                not isinstance(value.get("submission_id"), str)
                or not value["submission_id"]
                or not isinstance(value.get("round_id"), str)
                or not value["round_id"]
                or type(value.get("started_at", value["due_at"])) not in (int, float)
                or not math.isfinite(value.get("started_at", value["due_at"]))
                or (value.get("context") is not None and not self.valid_hash(value["context"]))
                or (value["phase"] == "VERIFY" and value.get("checks", 0) >= 3)
            ):
                raise RuntimeError("Invalid verification receipt; refusing automatic opening")
        for key, value in data["accounts"].items():
            if (
                not self.valid_hash(key)
                or not isinstance(value, dict)
                or type(value.get("major_count")) is not int
                or not 0 <= value["major_count"] <= 3
                or type(value.get("locked")) is not bool
                or value["locked"] != (value["major_count"] >= 3)
                or (
                    value.get("last_failed_round") is not None
                    and not isinstance(value["last_failed_round"], str)
                )
            ):
                raise RuntimeError("Invalid account lock state; refusing automatic opening")
        self.data, self.signature, self.seen_file = data, signature, True
        return self.data

    @contextlib.contextmanager
    def edit(self):
        if self.path:
            with self.path.with_suffix(".lock").open("a") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                self.data = copy.deepcopy(self.read())
                try:
                    yield self.data
                    write_json(self.path, self.data)
                    self.seen_file = True
                finally:
                    self.signature = None
        else:
            yield self.data

    def target(self, local, key):
        return copy.deepcopy(self.read()["targets"].get(self.key(local, key)))

    def account(self, local, owner):
        return dict(
            self.read()["accounts"].get(
                self.account_key(local, owner), {"major_count": 0, "locked": False}
            )
        )

    def save(self, local, key, record, expected=None):
        with self.edit() as data:
            current = data["targets"].get(self.key(local, key), {})
            if expected is not None and current.get("submission_id") != expected:
                return False
            data["targets"][self.key(local, key)] = dict(
                record, account_key=self.account_key(local, key[0])
            )
        return True

    def discard_learning(self, local, key):
        with self.edit() as data:
            target = self.key(local, key)
            if data["targets"].get(target, {}).get("phase") == "LEARN":
                del data["targets"][target]

    def reserve(self, local, key, record, now, previous):
        """Persist a slot and the matching receipt in the same transaction."""
        with self.edit() as data:
            target = self.key(local, key)
            submissions = data.setdefault("submissions", {})
            times = [at for at in submissions.get(target, []) if at > now - ATTEMPT_WINDOW]
            if len(times) >= ATTEMPT_LIMIT:
                due = min(times) + ATTEMPT_WINDOW
                data["targets"][target] = dict(
                    previous or record, phase="BACKOFF", due_at=due, reason="attempt-limit"
                )
                return len(times), due
            submissions[target] = [*times, now]
            data["targets"][target] = dict(record, account_key=self.account_key(local, key[0]))
            return len(times) + 1, None

    def release_slot(self, local, key, reserved_at):
        with self.edit() as data:
            target = self.key(local, key)
            times = data["submissions"][target]
            times.remove(reserved_at)
            if not times:
                del data["submissions"][target]

    def complete(self, local, key, record, due_at, cycles=1):
        with self.edit() as data:
            current = data["targets"].get(self.key(local, key), {})
            if current.get("submission_id") != record.get("submission_id"):
                return False
            account = data["accounts"].setdefault(
                self.account_key(local, key[0]), {"major_count": 0, "locked": False}
            )
            if account["locked"]:
                return False
            account["major_count"] = 0
            data["targets"][self.key(local, key)] = {
                "phase": "COOLDOWN",
                "due_at": due_at,
                "cycles": min(2, cycles),
                "context": record.get("context"),
                "account_key": self.account_key(local, key[0]),
            }
        return True

    def fail_round(self, local, key, record, now):
        with self.edit() as data:
            current = data["targets"].get(self.key(local, key), {})
            if current.get("submission_id") != record.get("submission_id"):
                return None
            account = data["accounts"].setdefault(
                self.account_key(local, key[0]), {"major_count": 0, "locked": False}
            )
            added = account.get("last_failed_round") != record["round_id"]
            if added:
                account["major_count"] = min(3, account["major_count"] + 1)
                account["last_failed_round"] = record["round_id"]
            account["locked"] = account["major_count"] >= 3
            data["targets"][self.key(local, key)] = dict(
                record,
                phase="BACKOFF",
                due_at=now + 1800,
                account_key=self.account_key(local, key[0]),
            )
            result = dict(account, added=added)
        return result

    def unlock(self, local, owner):
        with self.edit() as data:
            account = data["accounts"].get(self.account_key(local, owner))
            if not account or not account["locked"]:
                raise RuntimeError("This account is not locked")
            account.update(major_count=0, locked=False, last_failed_round=None)
            for kind in (0, 1):
                key = self.key(local, (owner, kind))
                if data["targets"].get(key, {}).get("phase") != "COOLDOWN":
                    data["targets"].pop(key, None)

    def recover_all(self):
        with self.edit() as data:
            locked = {key for key, account in data["accounts"].items() if account["locked"]}
            locked_rounds = {
                account["last_failed_round"]
                for account in data["accounts"].values()
                # Migrated legacy calls share a label across unrelated accounts.
                if account["locked"] and account.get("last_failed_round") not in (None, "legacy")
            }
            for account in data["accounts"].values():
                account.update(major_count=0, locked=False, last_failed_round=None)
            data["targets"] = {
                key: record
                for key, record in data["targets"].items()
                if record["phase"] == "COOLDOWN"
                or record.get("reason") == "attempt-limit"
                or (
                    record["phase"] not in ("BACKOFF", "LEARN")
                    and record.get("account_key") not in locked
                    and record.get("round_id") not in locked_rounds
                )
            }
        return len(locked)
