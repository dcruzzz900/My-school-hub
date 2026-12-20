"""One definition of "the order classes are listed in", shared by every chart and table.

Why this exists: sorting classes by name alphabetically puts "SS1 Art 1" before "SS1 Science 1" and "SS1 Commercial" before both.
Schools expect their own order: by level, then by stream (Science, Art, Commercial), then by arm number. The key below produces
exactly this sequence for a senior-secondary school:

    SS1 Science 1, SS1 Science 2, SS1 Art 1, SS1 Art 2, SS1 Commercial,
    SS2 Science 1, SS2 Science 2, SS2 Art 1, SS2 Art 2, SS2 Commercial,
    SS3 Science 1, SS3 Science 2, SS3 Art 1, SS3 Art 2, SS3 Commercial

It is deliberately generic so every tenant benefits (this is a multi-school system): nursery < primary < JSS < SS, then the level
number, then stream, then the arm (a number such as "Science 2" or a letter such as "A"). Names it cannot read sort last, naturally.
Nothing here reads the database or invents classes; it only orders the rows the caller already has.
"""
import re

# stage = the part of the level that is letters ("JSS", "SS", "SSS", "Primary" ...)
_STAGES = (
    (("creche", "nursery", "nur", "kg", "kindergarten", "reception", "pre"), 0),
    (("primary", "pry", "basic", "grade", "p"), 1),
    (("jss", "js", "junior", "jhs"), 2),
    (("sss", "ss", "senior", "shs"), 3),
)
_STAGE_RANK = {alias: rank for aliases, rank in _STAGES for alias in aliases}

# stream = the first word after the level ("Science", "Art", "Commercial" ...)
_STREAM_RANK = {
    "science": 0, "sciences": 0, "sci": 0,
    "art": 1, "arts": 1,
    "commercial": 2, "commerce": 2, "business": 2,
}

_LEVEL_RE = re.compile(r"^\s*([A-Za-z]+?)\s*[-_.]?\s*(\d+)\s*(.*)$")
_WORD_RE = re.compile(r"^[\s\-_/.]*([A-Za-z]+)?[\s\-_/.]*(\d+)?\s*(.*)$")


def _natural(text):
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", text or "")]


def class_sort_key(name, level=None, arm=None):
    """Sort key for a class. `name` is the full class name (the only field every class has); level/arm are accepted for callers that
    hold them but the name is authoritative because admins create classes as "<level> <arm>"."""
    raw = (name or "").strip()
    m = _LEVEL_RE.match(raw)
    if not m:
        return (9, 0, 9, 0, _natural(raw))             # unreadable names go last, in natural order
    letters, number, rest = m.group(1).lower(), int(m.group(2)), m.group(3).strip()
    stage = _STAGE_RANK.get(letters, 8)
    w = _WORD_RE.match(rest)
    word = (w.group(1) or "").lower() if w else ""
    arm_no = int(w.group(2)) if (w and w.group(2)) else 0
    tail = (w.group(3) if w else rest) or ""
    if word in _STREAM_RANK:
        return (stage, number, _STREAM_RANK[word], arm_no, _natural(tail))
    # plain arms: "A", "B", "Gold" ... (no stream word) -> after named streams, alphabetical/natural
    return (stage, number, 3, 0, _natural(rest))


def sort_classes(rows, name_key="name"):
    """Return `rows` (dicts / sqlite rows with a name) in school order. Stable, never drops or adds a row."""
    return sorted(rows, key=lambda r: class_sort_key(r[name_key]))


def level_label(name):
    """The level part of a class name for grouping ("SS1 Science 2" -> "SS1"; "JSS 2 A" -> "JSS2"); falls back to the name."""
    m = _LEVEL_RE.match((name or "").strip())
    return f"{m.group(1).upper()}{int(m.group(2))}" if m else (name or "").strip()
