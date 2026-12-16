"""Display persisted player stats without talking to the game."""

import time
from contextlib import closing

from chests.database import Players
from cli.status import duration
from cli.table import print_table


def show_statistics(root, all_users=False):
    if not Players.path(root).exists():
        print("Friends seen: 0")
        return
    with closing(Players(root, read_only=True)) as store:
        total, rows = store.statistics(-1 if all_users else 11)
    print(f"Friends seen: {total}")
    now = time.time()
    shown_friends = 0
    table_rows = []
    for name, identity, role, visits, opened_1, due_1, opened_2, due_2 in rows:
        if not all_users and role == "friend" and shown_friends == 10:
            break
        shown_friends += role == "friend"
        player, visit_count = (f"{name} (self)", "--") if role == "self" else (name, visits)
        eta_1, eta_2 = (
            f"~{duration(due - now)}" if due is not None and due > now else "--"
            for due in (due_1, due_2)
        )
        table_rows.append((player, identity, visit_count, eta_1, opened_1, eta_2, opened_2))
    if table_rows:
        print_table(
            ("Player", "Steam ID", "Visits", "Chest 1 ETA", "Opened 1", "Chest 2 ETA", "Opened 2"),
            table_rows,
            right=(2, 4, 6),
        )
    if total > shown_friends:
        print(f"{total - shown_friends} more. Use stats --all.")
