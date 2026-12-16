"""Column-aligned output for terminal tables."""

from cli.status import pad, width
from project.diagnostics import clean


def print_table(headers, rows, *, right=()):
    table = [headers]
    table.extend(tuple(clean(cell).replace("|", "¦") for cell in row) for row in rows)
    widths = [max(map(width, column)) for column in zip(*table)]
    for row in table:
        cells = [
            " " * (size - width(cell)) + cell if index in right else pad(cell, size)
            for index, (cell, size) in enumerate(zip(row, widths))
        ]
        print(" | ".join(cells).rstrip())
