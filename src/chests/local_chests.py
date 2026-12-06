"""Local Shop state and successful cooldown confirmation."""

import math


def pending(chest):
    return bool(chest.get("pending"))


def cooldown_seconds(chest):
    seconds = chest.get("remainingSeconds")
    if type(seconds) in (int, float) and math.isfinite(seconds) and seconds > 0:
        return seconds
    return None


def confirmed(chest, invocation, before_state=None, after_state=None):
    if before_state is not None and after_state is not None:
        if before_state["localUser"] != after_state["localUser"]:
            return False
    seconds = cooldown_seconds(chest) if chest else None
    # The installed game resets failed exchanges to 60s, successful ones to 1800s.
    return bool(
        chest
        and chest.get("ready") is False
        and chest.get("pending") is False
        and seconds is not None
        and seconds > 60
    )


def verdict(chest, invocation):
    if confirmed(chest, invocation):
        return "SUCCESS"
    if chest and chest.get("ready") is True and chest.get("pending") is False:
        return "RETRY"
    return "OBSERVE"
