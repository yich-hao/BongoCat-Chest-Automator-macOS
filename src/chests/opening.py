"""Opening and verification state for the current watcher run."""

import math
import time
import uuid
from dataclasses import dataclass

from chests import friend_chests, local_chests

FIRST_VERIFY_DELAY = 1.5


@dataclass
class Submission:
    key: tuple[str, int]
    record: dict

    def target(self):
        return dict(user=self.key[0], type=self.key[1], attemptId=self.record["submission_id"])


class OpeningController:
    def __init__(self):
        self.pending = {}
        self.touched = set()
        self.confirmed = set()
        self.unpaid = set()
        self.publish = None

    def start_round(self):
        self.touched.clear()
        self.confirmed.clear()
        self.unpaid.clear()

    def clear_pending(self, schedule):
        self.pending.clear()
        for track in schedule.tracks.values():
            track.blocked = False

    def sync(self, schedule, state):
        wall, now = time.time(), time.monotonic()
        for key, record in list(self.pending.items()):
            track = schedule.tracks.get(key)
            if track is None or record.get("payer", state["localUser"]) != state["localUser"]:
                self.pending.pop(key)
                if track:
                    track.blocked = False
                continue
            if record["phase"] == "LEARN" and track.ready is not True and track.source in (
                "game-countdown", "observed-clear-estimate"
            ):
                self.pending.pop(key)
                track.blocked = False
                continue
            track.blocked = True
            track.deadline = now + max(0, record["due_at"] - wall)
            track.source = record["phase"].lower()

    def next_wake(self, schedule, *, now=None, allowed=None):
        wall = time.time()
        delay = min(
            (record["due_at"] - wall for key, record in self.pending.items()
             if record["phase"] == "VERIFY" and key in schedule.tracks
             and (allowed is None or key in allowed)),
            default=math.inf,
        )
        return (time.monotonic() if now is None else now) + max(0, delay)

    def has_verifying(self, allowed=None):
        return any(
            record["phase"] in ("SUBMITTING", "VERIFY") and (allowed is None or key in allowed)
            for key, record in self.pending.items()
        )

    def exit_code(self):
        return int(bool(self.touched - self.confirmed - self.unpaid))

    def summary(self):
        if not self.touched:
            return "No eligible chests."
        confirmed = len(self.confirmed)
        return f"Opening round complete. Confirmed: {confirmed} | Unconfirmed: {len(self.touched) - confirmed}"

    def learn(self, key, reason, log):
        self.pending[key] = dict(phase="LEARN", due_at=time.time() + 60)
        log("opening-result", user=key[0], type=key[1], status="LEARN", reason=reason, nextIn=60)

    def prepare(self, schedule, state, key, log):
        now = time.time()
        record = {
            "phase": "SUBMITTING",
            "submission_id": uuid.uuid4().hex,
            "payer": state["localUser"],
            "lobby": state["lobby"],
            "due_at": now,
            "checks": 0,
        }
        self.pending[key] = record
        self.touched.add(key)
        self.unpaid.discard(key)
        self.confirmed.discard(key)
        schedule.submitted(key)
        log("opening-result", user=key[0], type=key[1], status="SUBMITTING",
            submissionId=record["submission_id"])
        return Submission(key, record)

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
            self.finish_submission(submission, outcome, log)
        if ended:
            raise ended

    def finish_submission(self, submission, outcome, log):
        key, record = submission.key, submission.record
        if (
            outcome.get("attempted") is False
            and not outcome.get("transportUncertain")
            and outcome.get("status") != "already-attempted"
        ):
            reason = outcome.get("error") or outcome.get("status", "not-submitted")
            self.learn(key, reason, log)
            return
        now = time.time()
        record.update(
            phase="VERIFY", invocation=outcome, started_at=now, due_at=now + FIRST_VERIFY_DELAY
        )
        log("opening-result", user=key[0], type=key[1], status="VERIFY",
            checks=0, nextIn=FIRST_VERIFY_DELAY, invocation=outcome)

    def verify(self, schedule, state, user, chest, key, record, log, *, manual, can_retry):
        self.touched.add(key)
        handler = local_chests if user["local"] else friend_chests
        invocation = record["invocation"]
        matches = user["local"] or state["lobby"] == record["lobby"]
        verdict = handler.verdict(chest, invocation) if matches else "OBSERVE"
        now = time.time()
        if verdict == "SUCCESS":
            seconds = local_chests.cooldown_seconds(chest) if user["local"] else 1800
            estimate = None if user["local"] else int(now + seconds)
            if schedule.database:
                schedule.database.opened(key[0], key[1], estimate)
            track = schedule.tracks[key]
            track.deadline = time.monotonic() + seconds
            track.source = "game-countdown" if user["local"] else "observed-clear-estimate"
            schedule.readiness_cleared(key, time.monotonic())
            track.blocked = False
            self.pending.pop(key)
            self.confirmed.add(key)
            log("opening-result", user=key[0], type=key[1], status="SUCCESS",
                inventoryVerified=False, nextIn=seconds, cooldownSource=track.source)
            return
        if now < record["started_at"] + 30 and not manual:
            record["due_at"] = record["started_at"] + 30
            return
        if verdict == "LEARN":
            self.unpaid.add(key)
            self.learn(key, "unavailable-without-charge", log)
            return
        if can_retry and (verdict == "RETRY" or manual):
            payment = None if user["local"] else friend_chests.payment(invocation)
            if verdict != "RETRY":
                reason = "manual-check-still-ready"
            elif user["local"]:
                reason = "local-chest-ready-again"
            else:
                reason = "friend-chest-still-ready-without-charge"
            log(
                "opening-result",
                user=key[0],
                type=key[1],
                status="ANOMALY",
                reason=reason,
                decision="retry",
                submissionId=record["submission_id"],
                payment=payment,
            )
            return True
        if manual:
            return
        record["checks"] += 1
        log("opening-result", user=key[0], type=key[1], status="ANOMALY",
            checks=record["checks"], reason="unresolved-verification",
            submissionId=record["submission_id"],
            payment=None if user["local"] else friend_chests.payment(invocation))
        if record["checks"] >= 3:
            self.learn(key, "unresolved-verification", log)
        else:
            due = record["started_at"] + (record["checks"] + 1) * 30
            record["due_at"] = due if due > now else now + 30

    def advance(
        self, request, schedule, state, log, allowed=None, *, manual=False, observed_at=None,
        interrupted=None, verification_only=False, retry_allowed=True, batch=False, allow_new=True,
    ):
        observed_at = time.time() if observed_at is None else observed_at
        self.sync(schedule, state)
        held = []
        for user in state["users"]:
            for chest in user["chests"]:
                if interrupted and interrupted():
                    break
                key = (user["id"], chest["type"])
                if key not in schedule.tracks or (allowed is not None and key not in allowed):
                    continue
                record = self.pending.get(key)
                handler = local_chests if user["local"] else friend_chests
                ready = chest.get("ready") is True and chest.get("affordable") is True
                eligible = ready and schedule.can_open(key) and not handler.pending(chest)
                if record and record["phase"] == "VERIFY":
                    if observed_at < record["started_at"] + FIRST_VERIFY_DELAY:
                        continue
                    retry = False
                    can_retry = eligible and retry_allowed and not verification_only and allow_new
                    if manual or observed_at >= record["due_at"]:
                        retry = self.verify(
                            schedule, state, user, chest, key, record, log, manual=manual,
                            can_retry=can_retry,
                        )
                    if not retry:
                        continue
                elif record and record["phase"] == "LEARN":
                    if not manual and time.time() < record["due_at"]:
                        continue
                    self.pending.pop(key)
                    track = schedule.tracks[key]
                    track.blocked = False
                    if track.source == "learn":
                        track.deadline, track.source = None, "unknown"
                if verification_only or not allow_new or not eligible:
                    continue
                if not retry_allowed and key in self.touched:
                    continue
                submission = self.prepare(schedule, state, key, log)
                if batch:
                    held.append(submission)
                else:
                    self.dispatch(request, state, [submission], log)
        self.dispatch(request, state, held, log)
        self.sync(schedule, state)
