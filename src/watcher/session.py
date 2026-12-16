"""Connected watcher loop and snapshot output."""

import datetime
import math
import time

from chests.opening import OpeningController
from project.config import load_config, target_policy
from project.diagnostics import clean
from runtime.game_log import GameLog
from runtime.session import (
    INITIALIZATION_ERRORS,
    RuntimeCleanupError,
    RuntimeEndedError,
    RuntimeUnavailableError,
)
from tapping.session import typing_check_request
from watcher.control import status_data


def display(state):
    print(
        f"Lobby {state['lobby']}; {len(state['users'])} user(s); your clicks: {state['pets']}",
        flush=True,
    )
    for user in state["users"]:
        known = sum(chest["ready"] is not None for chest in user["chests"])
        count = sum(chest["ready"] is True for chest in user["chests"])
        chests = ", ".join(
            f"{c['type']}={'ready' if c['ready'] is True else 'not-ready' if c['ready'] is False else 'unknown'}"
            + (f" ({c['remainingSeconds']}s)" if "remainingSeconds" in c else "")
            for c in user["chests"]
        )
        name = clean(user["name"])
        print(
            f"  {name} [{user['id']}] {'self' if user['local'] else 'friend'}: {count if known == 2 else 'at least ' + str(count)} chest(s); {chests}",
            flush=True,
        )


def refresh_policy(root, schedule, log, instance=None):
    try:
        policy = target_policy(load_config(root, create=False))
        changed = schedule.set_policy(policy, time.monotonic())
    except RuntimeError as error:
        changed = schedule.set_policy(schedule.policy, time.monotonic(), str(error))
    if changed:
        log(
            "target-policy",
            openMode=schedule.policy.open_mode,
            friendFilter=schedule.policy.friend_filter,
            idleCheck=schedule.policy.idle_profile,
            whitelistCount=len(schedule.policy.whitelist),
            blacklistCount=len(schedule.policy.blacklist),
            error=schedule.policy_error,
        )
    if instance and changed:
        instance.update(
            openMode=schedule.policy.open_mode,
            friendFilter=schedule.policy.friend_filter,
            idleCheck=schedule.policy.idle_profile,
            configError=schedule.policy_error,
            targetPolicyVersion=1,
        )
    return changed


def run_session(root, args, session, schedule, log, instance=None, opening=None):
    game_log = GameLog()
    pending_log_events = []
    opening = opening or OpeningController()
    commands = getattr(instance, "commands", None)
    wait_for_check = getattr(instance, "wait_for_check", time.sleep)
    last_request_at = -math.inf
    last_balance_at = -math.inf
    last_opening_at = -math.inf
    snapshot_at = 0.0
    state = None
    typing_check = None
    one_shot = None
    allowed = None
    once_until = math.inf
    draining = False

    def active():
        return instance.data["watchMode"] == "active" if commands else args.watch

    def open_now_pending():
        command = commands.peek() if commands else None
        return isinstance(command, dict) and command["action"] == "open-now"

    def manual_status(status, label):
        log("manual-check", status=status)
        if instance:
            instance.update(manualCheck=label)

    def interrupted():
        if not one_shot and open_now_pending():
            return True
        pending = commands.peek() if commands else None
        return bool(
            active()
            and not one_shot
            and pending
            and pending["action"] == "watch"
            and pending["value"] == "passive"
        )

    def read_log():
        pending_log_events.extend(game_log.read())
        if pending_log_events and schedule.room is not None:
            schedule.game_events(pending_log_events, time.monotonic())
            log(
                "game-log",
                events=list(pending_log_events),
                mode=schedule.mode,
                timeSource="observed-at-read",
            )
            pending_log_events.clear()

    def request(action, *, track_membership=True, **fields):
        nonlocal last_request_at, last_balance_at, last_opening_at
        refresh_policy(root, schedule, log, instance)
        if action != "balance":
            read_log()
        if action in ("prepare", "open"):
            key = (fields["user"], fields["type"])
            if interrupted() or not schedule.can_open(key):
                user = schedule.users.get(fields["user"])
                return dict(
                    status="target-excluded"
                    if schedule.policy_error or (user and not schedule.policy.allows(user))
                    else "room-unavailable",
                    attempted=False,
                )
        withheld = []
        if action == "open-batch":
            targets = []
            paused = interrupted()
            for target in fields["targets"]:
                if not paused and schedule.can_open((target["user"], target["type"])):
                    targets.append(target)
                else:
                    withheld.append(
                        dict(
                            attemptId=target["attemptId"],
                            status="target-unavailable",
                            attempted=False,
                        )
                    )
            if not targets:
                return dict(results=withheld)
            fields["targets"] = targets
        if action == "balance" and active() and any(schedule.waiting_for_balance()):
            fields["includeAffordability"] = True
        response = session.request(action, **fields)
        last_request_at = time.monotonic()
        if action in ("open", "open-batch") and response.get("attempted") is not False:
            last_opening_at = last_request_at
        if withheld:
            response["results"] = (response.get("results") or []) + withheld
        if track_membership and action in ("snapshot", "members"):
            schedule.membership(response["state"], last_request_at)
            if action == "members":
                opening.sync(schedule, response["state"])
        if action in ("balance", "members") and active() and schedule.room:
            current = response["state"]
            if current.get("localUser") == schedule.room[1] and type(current.get("pets")) is int:
                schedule.balance_changed(current.get("affordableByType"), last_request_at)
        if action in ("snapshot", "members", "balance"):
            current = response["state"]
            if type(current.get("pets")) is int:
                last_balance_at = last_request_at
                if instance:
                    instance.update(
                        clicks=current["pets"],
                        balanceSampledAt=time.monotonic_ns(),
                        balanceSampledUnixNs=time.time_ns(),
                        balanceCached=False,
                        **{
                            key: current[key]
                            for key in ("localUser", "affordableByType")
                            if key in current
                        },
                    )
        if action != "balance":
            read_log()
        return response

    def next_read(now):
        verify_at = math.inf
        if state is not None and (active() or one_shot or args.open_once or draining):
            verify_at = opening.next_wake(
                schedule,
                now=now,
                allowed=allowed,
            )
        return schedule.next_read(
            now,
            last_request_at,
            verify_at,
            active=active() and not one_shot,
            typing_check=typing_check,
            last_balance_at=last_balance_at,
            last_opening_at=last_opening_at,
            group_openings=bool(commands),
        )

    def publish():
        if not instance:
            return
        now = time.monotonic()
        deadline = now if not one_shot and open_now_pending() else next_read(now)[0]
        instance.update(
            state="running",
            gamePid=getattr(session, "pid", None),
            roomMode=schedule.mode,
            users=len(schedule.users),
            discoveryPolling=active() and schedule.policy.idle_check and not schedule.all_tracked,
            error=None,
            startupStage=None,
            nextCheckAt=(
                (
                    datetime.datetime.now(datetime.timezone.utc)
                    + datetime.timedelta(seconds=max(0, deadline - now))
                ).isoformat()
                if math.isfinite(deadline)
                else None
            ),
            openMode=schedule.policy.open_mode,
            friendFilter=schedule.policy.friend_filter,
            idleCheck=schedule.policy.idle_profile,
            typingCheck=typing_check["profile"] if typing_check else None,
            configError=schedule.policy_error,
            targetPolicyVersion=1,
            **schedule.status_snapshot(now, time.time(), opening.pending),
        )

    def snapshot(*, initialize=False, track_membership=True):
        nonlocal snapshot_at
        initialize_until = time.monotonic() + 30
        if initialize and instance:
            instance.update(startupStage="Reading chest state")
        waiting = False
        while True:
            snapshot_at = time.time()
            try:
                return request("snapshot", track_membership=track_membership)["state"]
            except RuntimeUnavailableError as error:
                if (
                    not initialize
                    or str(error) not in INITIALIZATION_ERRORS
                    or time.monotonic() >= initialize_until
                ):
                    raise
                if not waiting and instance:
                    stage = "Waiting for live game initialization (up to 30s)"
                    instance.update(startupStage=stage)
                    log("startup", stage=stage)
                    waiting = True
                wait_for_check(max(0, min(1, initialize_until - time.monotonic())))

    def observe(fresh, *, submit=False, priority=False, verify_only=False):
        nonlocal state, last_opening_at
        state = fresh
        schedule.update(state, time.monotonic())
        opening.sync(schedule, state)
        display(state)
        publish()
        if submit or verify_only:
            was_verifying = opening.has_verifying()
            automatic = commands and not (priority or one_shot or args.open_once)
            now = time.monotonic()
            delay_new_openings = automatic and schedule.opening_at() <= now < schedule.opening_at(
                group=True
            )
            opening.advance(
                request,
                schedule,
                state,
                log,
                allowed=allowed,
                manual=priority,
                observed_at=snapshot_at,
                interrupted=interrupted,
                verification_only=verify_only,
                retry_allowed=not (one_shot or args.open_once),
                batch=bool(commands),
                allow_new=not delay_new_openings,
            )
            if was_verifying and not opening.has_verifying():
                last_opening_at = time.monotonic()
            publish()
        if active() or one_shot or args.open_once:
            log(
                "schedule",
                discoveryPolling=active()
                and schedule.policy.idle_check
                and not schedule.all_tracked,
                mode=schedule.mode,
                trackingState=schedule.tracking_states,
                users=len(schedule.users),
                tracks=[
                    dict(
                        user=k[0],
                        type=k[1],
                        source=t.source,
                        nextIn=None
                        if t.deadline is None
                        else round(max(0, t.deadline - time.monotonic()), 1),
                    )
                    for k, t in sorted(schedule.tracks.items())
                ],
            )

    def start_round(fresh):
        nonlocal allowed, once_until
        in_flight = {
            key for key, record in opening.pending.items()
            if record["phase"] in ("SUBMITTING", "VERIFY")
        }
        allowed = {
            (user["id"], chest["type"])
            for user in fresh["users"]
            for chest in user["chests"]
            if args.open_once or (
                chest["ready"] is True and (user["id"], chest["type"]) not in in_flight
            )
        }
        once_until = time.monotonic() + 120
        opening.start_round()
        observe(fresh, submit=True, priority=bool(one_shot))

    def start_open_now(command, *, initialize=False):
        nonlocal one_shot
        manual_status("started", "Reading game data")
        try:
            fresh = snapshot(initialize=initialize)
            one_shot = command
            start_round(fresh)
        except Exception as error:
            one_shot = None
            commands.reply(command, error=str(error))
            raise
        if opening.has_verifying(allowed):
            manual_status("verifying", "Verifying openings")

    def finish_open_now():
        nonlocal one_shot, allowed, once_until
        command = one_shot
        unconfirmed = opening.touched - opening.confirmed
        manual_status(
            "completed",
            f"{len(opening.confirmed)} opened, {len(unconfirmed)} unconfirmed"
            if opening.touched else "No chests submitted",
        )
        one_shot, allowed, once_until = None, None, math.inf
        publish()
        result = status_data(root)
        for account in result.get("accounts", ()):
            for chest in account["chests"]:
                key = (account["steamId"], chest["type"])
                if key in opening.confirmed:
                    chest["openingResult"] = "OPENED"
                elif key in unconfirmed:
                    chest["openingResult"] = "Unconfirmed"
        commands.reply(command, code=int(bool(unconfirmed)), status=result)

    opening.publish = publish if instance else None
    if commands:
        instance.update(connectionReadyAt=time.monotonic())
    initial_open = commands.receive(action="open-now") if open_now_pending() else None
    if initial_open:
        start_open_now(initial_open, initialize=True)
    elif active() or not commands:
        fresh = snapshot(initialize=True)
        if args.open_once:
            start_round(fresh)
        else:
            observe(fresh, submit=active())
    else:
        publish()

    if not (commands or args.watch or args.open_once):
        return 0

    try:
        while True:
            now = time.monotonic()
            if one_shot or args.open_once:
                if not opening.has_verifying(allowed) or now >= once_until:
                    if args.open_once:
                        return 1 if now >= once_until else opening.exit_code()
                    finish_open_now()
            if draining and not opening.has_verifying():
                draining = False
                publish()

            session.check_awake()
            if not one_shot and open_now_pending():
                command = commands.receive(action="open-now")
                if command:
                    start_open_now(command)
                    continue

            policy_changed = refresh_policy(root, schedule, log, instance)
            profile = typing_check_request(root) if commands else None
            if policy_changed or profile != typing_check:
                typing_check = profile
                publish()

            command = None
            if commands:
                command = commands.receive(exclude="open-now") if one_shot else commands.receive()
            if command:
                action, value = command["action"], command["value"]
                log("watcher-command", action=action, value=value)
                if action == "open-now":
                    start_open_now(command)
                    continue
                try:
                    if action == "watch" and value in (None, "active", "passive"):
                        changed = value is not None and active() != (value == "active")
                        if changed:
                            instance.update(watchMode=value)
                            if active():
                                draining = False
                                if not one_shot:
                                    observe(snapshot(initialize=True), submit=True)
                            else:
                                draining = state is not None and opening.has_verifying()
                            publish()
                        commands.reply(command, mode=instance.data["watchMode"])
                    elif action == "scan":
                        fresh = snapshot(track_membership=not active())
                        if active():
                            publish()
                        else:
                            observe(fresh)
                        commands.reply(command, state=fresh)
                    else:
                        commands.reply(
                            command, error="Unsupported command or an opening round is in progress."
                        )
                except (RuntimeEndedError, RuntimeUnavailableError, RuntimeCleanupError) as error:
                    commands.reply(command, error=str(error))
                    raise
                continue

            now = time.monotonic()
            deadline, action = next_read(now)
            if now >= deadline:
                log("scheduled-read", action=action, typingCheck=bool(typing_check))
                if action == "snapshot":
                    observe(
                        snapshot(),
                        submit=active() or args.open_once,
                        verify_only=bool(one_shot) or (draining and not args.open_once),
                    )
                else:
                    request(action)
                    publish()
                    if action == "members":
                        log(
                            "membership",
                            users=len(schedule.users),
                            mode=schedule.mode,
                            trackingState=schedule.tracking_states,
                            discoveryPolling=not schedule.all_tracked,
                        )
                continue
            wait_for_check(max(0, min(1, deadline - now, once_until - now)))
    finally:
        if one_shot:
            commands.reply(
                one_shot, error="The opening round ended before verification. Check logs."
            )
