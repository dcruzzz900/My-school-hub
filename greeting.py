"""Personalised greetings (V155) - pure functions, no Flask import, so app, templates, JS-parity tests and unit tests share ONE rule.

    Morning   05:00-11:59  "Welcome, James! Good Morning"
    Afternoon 12:00-16:59  "Welcome, James! Good Afternoon"
    Evening   17:00-20:59  "Welcome, James! Good Evening"
    Night     21:00-04:59  "Welcome, James! Good Night"

The server renders the greeting in the SCHOOL's timezone so the page is right with JavaScript off; the browser (static/js/shell-ui.js, same
bands) then switches it to the person's own device-local time, offline included.  The first name always comes from the signed-in account.
"""
import re

MORNING_FROM, AFTERNOON_FROM, EVENING_FROM, NIGHT_FROM = 5, 12, 17, 21          # hour boundaries (24h clock); keep in step with static/js/shell-ui.js

# Honorifics that may stand in front of a full name ("Mrs Magdaline Boniface" -> "Magdaline").
TITLES = {"mr", "mrs", "ms", "miss", "mx", "dr", "prof", "professor", "engr", "engineer", "barr", "chief", "sir", "madam", "mallam",
          "malam", "alhaji", "alhaja", "hajia", "pastor", "rev", "reverend", "imam", "evang", "elder", "hon", "arc", "pharm", "dcn", "deacon"}


def part_of_day(hour):
    """'morning' | 'afternoon' | 'evening' | 'night' for an hour 0-23."""
    h = int(hour) % 24
    if MORNING_FROM <= h < AFTERNOON_FROM:
        return "morning"
    if AFTERNOON_FROM <= h < EVENING_FROM:
        return "afternoon"
    if EVENING_FROM <= h < NIGHT_FROM:
        return "evening"
    return "night"


def greeting_for_hour(hour):
    """'Good Morning' / 'Good Afternoon' / 'Good Evening' / 'Good Night' (capitalised, no full stop)."""
    return "Good " + part_of_day(hour).capitalize()


def welcome_line(name, hour):
    """The exact text shown: 'Welcome, James! Good Morning'."""
    return "Welcome, %s! %s" % (first_name(name), greeting_for_hour(hour))


def first_name(full_name, fallback=""):
    """First given name of an account holder, skipping titles. 'Mr. James Augustine Enemona' -> 'James'. Never raises."""
    parts = [p for p in re.split(r"\s+", str(full_name or "").strip()) if p]
    for p in parts:
        if p.rstrip(".,").lower() in TITLES:
            continue
        cleaned = p.strip(" ,.;:")
        if cleaned:
            return cleaned
    return fallback
