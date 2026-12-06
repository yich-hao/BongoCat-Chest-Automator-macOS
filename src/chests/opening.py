"""Shared durable opening state machine; waiting is owned by the scheduler."""

import math
import time
import uuid
from dataclasses import dataclass

from chests import friend_chests, local_chests
from chests.attempts import Attempts

FIRST_VERIFY_DELAY = 1.5


@dataclass
class Submission:
    key: tuple[str, int]
    record: dict
    previous: dict | None
    reserved_at: float
    attempts: int

    def target(self):
        return dict(user=self.key[0], type=self.key[1], attemptId=self.record["submission_id"])


def find_chest(state, key):
    for user in state["users"]:
        if user["id"] == key[0]:
            return next((chest for chest in user["chests"] if chest["type"] == key[1]), None)
    return None


class OpeningController:
    def __init__(self, store=None):
        self.store = store or Attempts()
        self.touched = set()
        self.publish = None

    @staticmethod
    def context(state, local):
        return Attempts.key(state["localUser"], ("context", "local" if local else state["lobby"]))

    @staticmethod
    def next_check(record, now):
        due = record["started_at"] + (record["checks"] + 1) * 30
        return due if due > now else now + 30

    def records(self, state):
        local = state["localUser"]
        for user in state["users"]:
            for kind in (0, 1):
                key = (user["id"], kind)
                yield user, key, self.store.target(local, key)

    def sync(self, schedule, state):
        now, wall = time.monotonic(), time.time()
        previous_locks = schedule.locked_accounts
        schedule.locked_accounts = {
            user["id"]
            for user in state["users"]
            if self.store.account(state["localUser"], user["id"])["locked"]
        }
        for user, key, record in self.records(state):
            track = schedule.tracks.get(key)
            if track is None:
                continue
            if user["id"] in schedule.locked_accounts:
                track.blocked, track.deadline, track.source = True, None, "locked"
            elif record and record["phase"] in ("SUBMITTING", "VERIFY", "LEARN", "BACKOFF"):
                track.blocked = True
                if record["phase"] != "LEARN" or track.source not in (
                    "game-countdown",
                    "observed-clear-estimate",
                ):
                    track.deadline = now + max(0, record["due_at"] - wall)
                    track.source = record["phase"].lower()
                schedule.tracking_states[user["id"]] = "learning"
            elif (
                record
                and record["phase"] == "COOLDOWN"
                and not user["local"]
                and track.ready is False
                and record.get("context") in (None, self.context(state, False))
            ):
                track.cycles = max(track.cycles, record.get("cycles", 1))
                track.seen = True
                if record["due_at"] > wall and track.source not in ("observed-clear-estimate",):
                    track.deadline = now + record["due_at"] - wall
                    track.source = "observed-clear-estimate"
            elif not record and track.source in (
                "locked",
                "verify",
                "backoff",
                "learn",
                "submitting",
            ):
                track.blocked, track.deadline, track.source = False, now, "unknown"
        for user in schedule.users.values():
            schedule.classify(user)
        if previous_locks - schedule.locked_accounts:
            schedule.discovery_at = now
        if schedule.all_tracked and schedule.discovery_at > now:
            schedule.discovery_at = math.inf

    def next_wake(self, schedule, state, *, now=None, verification_only=False, allowed=None):
        now = time.monotonic() if now is None else now
        deadlines = []
        for user, key, record in self.records(state):
            if (
                key not in schedule.tracks
                or (allowed is not None and key not in allowed)
                or not record
                or self.store.account(state["localUser"], key[0])["locked"]
            ):
                continue
            phase = record["phase"]
            if phase == "VERIFY":
                started_at = record.get("started_at", record["due_at"] - FIRST_VERIFY_DELAY)
                deadlines.append(max(record["due_at"], started_at + FIRST_VERIFY_DELAY))
            elif phase == "SUBMITTING" or (
                not verification_only and phase == "BACKOFF" and schedule.can_open(key)
            ):
                deadlines.append(record["due_at"])
        return now + max(0, min(deadlines) - time.time()) if deadlines else math.inf

    def has_verifying(self, state, allowed=None):
        return any(
            record
            and (allowed is None or key in allowed)
            and record["phase"] in ("SUBMITTING", "VERIFY")
            and not self.store.account(state["localUser"], key[0])["locked"]
            for _, key, record in self.records(state)
        )

    def exit_code(self):
        for local, key in self.touched:
            record = self.store.target(local, key)
            if self.store.account(local, key[0])["locked"] or (
                record
                and record["phase"] != "COOLDOWN"
                and record.get("reason") != "unavailable-without-charge"
            ):
                return 1
        return 0

    def summary(self):
        if not self.touched:
            return "No eligible chests."
        confirmed = sum(
            (self.store.target(local, key) or {}).get("phase") == "COOLDOWN"
            for local, key in self.touched
        )
        return f"Opening round complete. Confirmed: {confirmed} | Unconfirmed: {len(self.touched) - confirmed}"

    def learn(self, state, key, reason, log):
        self.store.save(
            state["localUser"],
            key,
            {"phase": "LEARN", "due_at": time.time() + 60, "reason": reason},
        )
        log("opening-result", user=key[0], type=key[1], status="LEARN", reason=reason, nextIn=60)

    def reserve_submission(self, schedule, state, user, key, log, record=None):
        if not schedule.can_open(key):
            return
        chest = find_chest(state, key)
        handler = local_chests if user["local"] else friend_chests
        if chest is None or chest.get("ready") is not True:
            return
        if handler.pending(chest) or chest.get("affordable") is not True:
            self.learn(state, key, "pending-or-balance", log)
            return
        local = state["localUser"]
        previous = record
        if record is None:
            round_id = None
            for kind in (0, 1):
                active = self.store.target(local, (key[0], kind))
                if active and active["phase"] == "VERIFY":
                    round_id = active["round_id"]
                    break
            record = {
                "checks": 0,
                "round_id": round_id or uuid.uuid4().hex,
                "context": self.context(state, user["local"]),
            }
        now = time.time()
        record = dict(
            record,
            phase="SUBMITTING",
            submission_id=uuid.uuid4().hex,
            invocation={},
            started_at=now,
            due_at=now + 30,
        )
        record.pop("early_verify", None)
        record.pop("reason", None)
        record["checks"] = 0
        record["context"] = self.context(state, user["local"])
        self.touched.add((local, key))
        used, retry_at = self.store.reserve(local, key, record, now, previous)
        if retry_at is not None:
            log(
                "opening-result",
                user=key[0],
                type=key[1],
                status="ANOMALY",
                reason="attempt-limit",
                attempts=used,
                nextIn=retry_at - now,
            )
            return
        reserved_at = now
        schedule.submitted(key)
        log(
            "opening-result",
            user=key[0],
            type=key[1],
            status="SUBMITTING",
            submissionId=record["submission_id"],
            roundId=record["round_id"],
            checks=record["checks"],
            attempts=used,
        )
        return Submission(key, record, previous, reserved_at, used)

    def dispatch(self, request, state, submissions, log):
        if not submissions:
            return
        if self.publish:
            self.publish()
        ended = None
        unknown = dict(status="error", attempted=True, transportUncertain=True)
        context = dict(payer=state["localUser"], lobby=state["lobby"])
        try:
            if len(submissions) == 1:
                outcomes = [request("open", **context, **submissions[0].target())]
            else:
                targets = [submission.target() for submission in submissions]
                response = request("open-batch", **context, targets=targets)
                if response.get("status") == "expired" and response.get("attempted") is False:
                    outcomes = [response] * len(submissions)
                else:
                    receipts = {}
                    duplicates = set()
                    for receipt in response.get("results") or ():
                        if isinstance(receipt, dict) and isinstance(receipt.get("attemptId"), str):
                            attempt_id = receipt["attemptId"]
                            if attempt_id in receipts:
                                duplicates.add(attempt_id)
                            receipts[attempt_id] = receipt
                    outcomes = [
                        receipts.get(target["attemptId"], unknown)
                        if target["attemptId"] not in duplicates
                        else unknown
                        for target in targets
                    ]
        except Exception as error:
            from runtime.session import RuntimeEndedError, RuntimeUnavailableError

            outcomes = [dict(unknown, error=str(error))] * len(submissions)
            if isinstance(error, (RuntimeEndedError, RuntimeUnavailableError)):
                ended = error
        for submission, outcome in zip(submissions, outcomes):
            self.finish_submission(state, submission, outcome, log)
        if ended:
            raise ended

    def finish_submission(self, state, submission, outcome, log):
        local, key = state["localUser"], submission.key
        record, previous = submission.record, submission.previous
        if (
            outcome.get("attempted") is False
            and not outcome.get("transportUncertain")
            and outcome.get("status") != "already-attempted"
        ):
            self.store.release_slot(local, key, submission.reserved_at)
            reason = outcome.get("error") or outcome.get("status", "not-submitted")
            log(
                "opening-result",
                user=key[0],
                type=key[1],
                status="ANOMALY",
                reason="invocation-refused",
                detail=reason,
                attempts=submission.attempts - 1,
            )
            if previous:
                retry_record = dict(previous, phase="VERIFY", due_at=time.time() + 60)
                if previous["phase"] == "BACKOFF":
                    retry_record["checks"] = 0
                    retry_record.pop("reason", None)
                self.store.save(
                    local,
                    key,
                    retry_record,
                    expected=record["submission_id"],
                )
            else:
                self.learn(state, key, reason, log)
            return
        now = time.time()
        record = dict(
            record,
            phase="VERIFY",
            invocation={
                k: outcome[k]
                for k in (
                    "attempted",
                    "status",
                    "price",
                    "totalSpentBefore",
                    "totalSpentAfter",
                    "transportUncertain",
                )
                if k in outcome
            },
        )
        record["started_at"] = now
        record["early_verify"] = True
        record["due_at"] = now + FIRST_VERIFY_DELAY
        self.store.save(local, key, record, expected=record["submission_id"])
        log(
            "opening-result",
            user=key[0],
            type=key[1],
            status="VERIFY",
            checks=record["checks"],
            nextIn=max(0, record["due_at"] - time.time()),
            invocation=outcome,
        )

    def verify(
        self,
        schedule,
        state,
        user,
        key,
        record,
        log,
        submit,
        *,
        manual=False,
        retry_allowed=True,
    ):
        self.touched.add((state["localUser"], key))
        handler = local_chests if user["local"] else friend_chests
        chest = find_chest(state, key)
        context_ok = record.get("context") in (None, self.context(state, user["local"]))
        verdict = handler.verdict(chest, record.get("invocation", {})) if context_ok else "OBSERVE"
        local, now = state["localUser"], time.time()
        record = dict(record)
        early = record.pop("early_verify", False)
        if verdict == "SUCCESS":
            seconds = local_chests.cooldown_seconds(chest) if user["local"] else 1800
            track = schedule.tracks[key]
            late_friend_clear = not user["local"] and record["phase"] == "BACKOFF"
            cycles = track.cycles + int(
                not late_friend_clear
                and (track.last_clear is None or time.monotonic() - track.last_clear >= 1795)
            )
            if self.store.complete(local, key, record, now + seconds, max(1, cycles)):
                if not late_friend_clear:
                    schedule.readiness_cleared(key, time.monotonic())
                track = schedule.tracks[key]
                track.deadline = time.monotonic() + seconds
                track.source = "game-countdown" if user["local"] else "observed-clear-estimate"
                log(
                    "opening-result",
                    user=key[0],
                    type=key[1],
                    status="CLEARED" if late_friend_clear else "SUCCESS",
                    inventoryVerified=False,
                    nextIn=seconds,
                    cooldownSource="game-countdown" if user["local"] else "estimate",
                )
            return
        if early and not manual and now < record["started_at"] + 30:
            record["due_at"] = self.next_check(record, now)
            if self.store.save(local, key, record, expected=record["submission_id"]):
                log(
                    "opening-result",
                    user=key[0],
                    type=key[1],
                    status="VERIFY",
                    reason="early-check-unresolved",
                    checks=record["checks"],
                    nextIn=record["due_at"] - now,
                )
            return
        if record["phase"] == "BACKOFF" and now < record["due_at"]:
            if manual:
                log(
                    "opening-result",
                    user=key[0],
                    type=key[1],
                    status="ANOMALY",
                    reason=record.get("reason", "backoff"),
                    nextIn=record["due_at"] - now,
                )
            return
        if verdict == "LEARN":
            self.learn(state, key, "unavailable-without-charge", log)
            return
        retry = bool(
            retry_allowed
            and chest
            and chest.get("ready") is True
            and not handler.pending(chest)
            and chest.get("affordable") is True
            and schedule.can_open(key)
        )
        checks = record.get("checks", 0) + (not manual)
        log(
            "opening-result",
            user=key[0],
            type=key[1],
            status="ANOMALY",
            checks=checks,
            reason="still-ready-retry" if retry else "unresolved-verification",
            ready=chest.get("ready") if chest else None,
            pending=chest.get("pending") if chest else None,
            remainingSeconds=chest.get("remainingSeconds") if chest else None,
            contextMatched=context_ok,
            submissionId=record["submission_id"],
            payment=None if user["local"] else friend_chests.payment(record.get("invocation", {})),
        )
        if retry:
            submit(user, key, record)
            return
        if manual and record["phase"] != "BACKOFF":
            return
        if checks >= 3 or record["phase"] == "BACKOFF":
            self.learn(state, key, "unresolved-verification", log)
            return
        record["checks"] = checks
        record["due_at"] = self.next_check(record, now)
        self.store.save(local, key, record, expected=record["submission_id"])

    def advance(
        self,
        request,
        schedule,
        state,
        log,
        allowed=None,
        *,
        manual=False,
        observed_at=None,
        interrupted=None,
        verification_only=False,
        retry_allowed=True,
        batch=False,
        allow_new=True,
    ):
        observed_at = time.time() if observed_at is None else observed_at
        held = []

        def submit(user, key, record=None):
            submission = self.reserve_submission(schedule, state, user, key, log, record)
            if not submission:
                return
            if batch:
                held.append(submission)
            else:
                self.dispatch(request, state, [submission], log)

        self.sync(schedule, state)
        for user, key, record in list(self.records(state)):
            if interrupted and interrupted():
                break
            if self.store.account(state["localUser"], key[0])["locked"]:
                schedule.locked_accounts.add(key[0])
            if key not in schedule.tracks or key[0] in schedule.locked_accounts:
                continue
            if record and record["phase"] == "SUBMITTING":
                record = dict(
                    record, phase="VERIFY", started_at=time.time(), due_at=time.time() + 30
                )
                self.store.save(state["localUser"], key, record)
            if allowed is not None and key not in allowed:
                continue
            if record and record["phase"] == "VERIFY":
                started_at = record.get("started_at", record["due_at"] - FIRST_VERIFY_DELAY)
                if observed_at >= started_at + FIRST_VERIFY_DELAY and (
                    manual or observed_at >= record["due_at"]
                ):
                    self.verify(
                        schedule,
                        state,
                        user,
                        key,
                        record,
                        log,
                        submit,
                        manual=manual,
                        retry_allowed=retry_allowed and not verification_only,
                    )
                continue
            if verification_only:
                continue
            if record and record["phase"] == "BACKOFF":
                self.verify(schedule, state, user, key, record, log, submit, manual=manual)
                continue
            if (
                record
                and record["phase"] == "LEARN"
                and schedule.tracks[key].ready is False
                and schedule.tracks[key].source in ("game-countdown", "observed-clear-estimate")
            ):
                self.store.discard_learning(state["localUser"], key)
                schedule.tracks[key].blocked = False
                continue
            if (
                record
                and record["phase"] == "LEARN"
                and time.time() < record["due_at"]
                and not manual
            ):
                continue
            if record and record["phase"] == "LEARN":
                chest = find_chest(state, key)
                if chest is None or chest.get("ready") is not True:
                    if not manual or time.time() >= record["due_at"]:
                        self.learn(state, key, "not-ready", log)
                    continue
            if allow_new and (allowed is None or key in allowed) and schedule.can_open(key):
                submit(user, key)
        self.dispatch(request, state, held, log)
        self.sync(schedule, state)
