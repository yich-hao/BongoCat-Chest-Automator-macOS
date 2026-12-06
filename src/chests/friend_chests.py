"""Friend invocation payment receipts and paid/unavailable confirmation."""


def pending(chest):
    # The sender's local exchange flag says nothing about the friend's exchange.
    return False


def payment(invocation):
    before = invocation.get("totalSpentBefore")
    after = invocation.get("totalSpentAfter")
    price = invocation.get("price")
    if (
        invocation.get("attempted") is not True
        or any(type(value) is not int for value in (before, after, price))
        or price <= 0
    ):
        return "unknown"
    if after - before == price:
        return "paid"
    if after == before:
        return "not-paid"
    return "unknown"


def confirmed(chest, invocation, before_state=None, after_state=None):
    if before_state is not None and after_state is not None:
        if (before_state["lobby"], before_state["localUser"]) != (
            after_state["lobby"],
            after_state["localUser"],
        ) or after_state.get("localInLobby") is not True:
            return False
    return bool(chest and chest.get("ready") is False and payment(invocation) == "paid")


def verdict(chest, invocation):
    if chest is None:
        return "OBSERVE"
    pair = (payment(invocation), chest.get("ready"))
    if pair == ("paid", False):
        return "SUCCESS"
    if pair == ("not-paid", False):
        return "LEARN"
    if pair == ("not-paid", True):
        return "RETRY"
    # Paid/still-ready or unknown evidence has no safe automatic refund inference.
    return "OBSERVE"
