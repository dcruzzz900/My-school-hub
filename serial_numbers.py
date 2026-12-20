"""Serial numbers (S/N) for class lists and reports.

An S/N is a presentation value: it is worked out from the final, ordered list that is about to be shown, exported or printed,
and is never stored (no column, no migration, no IndexedDB/offline record). Use these helpers everywhere so screens,
CSV/Excel/PDF exports and print pages number rows the same way.
"""


def serial_start(page=1, page_size=None):
    """Number before the first row of ``page`` (0 when the list is not paginated)."""
    try:
        page, size = int(page or 1), int(page_size or 0)
    except (TypeError, ValueError):
        return 0
    return (max(page, 1) - 1) * size if size > 0 else 0


def _as_dict(record):
    if isinstance(record, dict):
        return dict(record)
    try:
        return dict(record)                      # sqlite3.Row and the PostgreSQL row wrapper both expose keys()
    except (TypeError, ValueError):
        return {k: record[k] for k in record.keys()}


def add_serial_numbers(records, page=1, page_size=None):
    """Copies of ``records`` (dicts or DB rows) in the same order, each with ``sn`` = its position in the displayed list."""
    start = serial_start(page, page_size)
    return [{**_as_dict(r), "sn": start + i + 1} for i, r in enumerate(records)]


def with_serial_column(headers, rows, page=1, page_size=None):
    """Export helper: returns (["S/N", *headers], [[n, *row], ...]) numbering ``rows`` in the order given."""
    start = serial_start(page, page_size)
    return ["S/N"] + list(headers), [[start + i + 1] + list(r) for i, r in enumerate(rows)]
