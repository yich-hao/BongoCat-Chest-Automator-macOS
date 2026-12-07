"""Display persisted player stats without talking to the game."""

import time
from contextlib import closing

from chests.database import Players
from cli.status import duration
from project.diagnostics import clean


def show_statistics(root, all_users=False):
    if not Players.path(root).exists():
        print("Friends seen: 0")
        return
    with closing(Players(root, read_only=True)) as store:
        total, rows = store.statistics(-1 if all_users else 11)
    print(f"Friends seen: {total}")
    now = time.time()
    shown_friends = 0
    for name, identity, role, visits, opened_1, due_1, opened_2, due_2 in rows:
        if not all_users and role == "friend" and shown_friends == 10:
            break
        shown_friends += role == "friend"
        chests = []
        for kind, (opened, due) in enumerate(((opened_1, due_1), (opened_2, due_2)), 1):
            estimate = f"~{duration(due - now)}" if due is not None and due > now else "--"
            chests.append(f"Chest {kind}: {estimate} / CNT={opened}")
        label = "Self" if role == "self" else f"Visits={visits}"
        print(f"{clean(name)} [{identity}] | {label} | {' | '.join(chests)}")
    if total > shown_friends:
        print(f"{total - shown_friends} more. Use stats --all.")
