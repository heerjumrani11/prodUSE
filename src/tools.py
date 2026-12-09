import json
from pathlib import Path

import pandas as pd

from src.db import run_query

# Load the company settings from the config file.
CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "streakly.json"
CONFIG = json.loads(CONFIG_PATH.read_text())

PLATFORMS = ["iOS", "Android"]
COHORT_PERIODS = ["week", "month"]
MAX_WEEKS = 26


def get_funnel(steps=None, platform=None, start_date=None, end_date=None):
    """Count how many users reach each step and how many drop off between steps.

    steps: list of event names in order. Defaults to the funnel in the config file.
    platform: "iOS" or "Android" to look at one platform only.
    start_date, end_date: only include users who signed up in this range ("YYYY-MM-DD").
    """
    steps = steps or CONFIG["funnel_steps"]
    if platform is not None and platform not in PLATFORMS:
        raise ValueError(f"platform must be one of {PLATFORMS}, got {platform!r}")

    # The "IS NULL" parts mean "skip this filter if no value was given".
    sql = """
        SELECT e.event_name AS step, COUNT(DISTINCT e.user_id) AS users
        FROM events e
        JOIN users u ON u.user_id = e.user_id
        WHERE e.event_name = ANY(%(steps)s)
          AND (%(platform)s::text IS NULL OR u.platform = %(platform)s::text)
          AND (%(start_date)s::date IS NULL OR u.signup_date >= %(start_date)s::date)
          AND (%(end_date)s::date IS NULL OR u.signup_date <= %(end_date)s::date)
        GROUP BY e.event_name
    """
    params = {
        "steps": steps,
        "platform": platform,
        "start_date": start_date,
        "end_date": end_date,
    }
    funnel = run_query(sql, params)

    # Put the steps in funnel order and show 0 for any step nobody reached.
    funnel = funnel.set_index("step").reindex(steps, fill_value=0).reset_index()
    funnel["users"] = funnel["users"].astype(int)

    first = funnel["users"].iloc[0]
    previous = funnel["users"].shift(1)
    funnel["pct_of_first"] = (100 * funnel["users"] / first).round(1) if first else 0.0
    funnel["pct_of_previous"] = (100 * funnel["users"] / previous).round(1).fillna(100.0)
    funnel["lost_from_previous"] = (previous - funnel["users"]).fillna(0).astype(int)
    return funnel


# The same user filters are used by both queries inside get_retention.
RETENTION_FILTERS = """
    (%(platform)s::text IS NULL OR u.platform = %(platform)s::text)
    AND (%(start_date)s::date IS NULL OR u.signup_date >= %(start_date)s::date)
    AND (%(end_date)s::date IS NULL OR u.signup_date <= %(end_date)s::date)
"""


def get_retention(period="week", weeks=8, platform=None, start_date=None, end_date=None):
    """Show what share of each signup cohort came back in each week after signing up.

    period: group users into cohorts by signup "week" or "month".
    weeks: how many weeks after signup to measure (1 to 26).
    platform: "iOS" or "Android" to look at one platform only.
    start_date, end_date: only include users who signed up in this range ("YYYY-MM-DD").

    Week 0 is the signup week and is always 100%. Week 1 means days 7 to 13 after
    signup, week 2 means days 14 to 20 and so on. A user is retained in a week if
    they opened the app at least once in it. Weeks that are not fully over yet in the
    data are left out, so new cohorts do not look like they all quit.
    """
    if period not in COHORT_PERIODS:
        raise ValueError(f"period must be one of {COHORT_PERIODS}, got {period!r}")
    if not isinstance(weeks, int) or not 1 <= weeks <= MAX_WEEKS:
        raise ValueError(f"weeks must be a whole number from 1 to {MAX_WEEKS}, got {weeks!r}")
    if platform is not None and platform not in PLATFORMS:
        raise ValueError(f"platform must be one of {PLATFORMS}, got {platform!r}")

    params = {
        "period": period,
        "active_event": CONFIG["active_event"],
        "weeks": weeks,
        "platform": platform,
        "start_date": start_date,
        "end_date": end_date,
    }

    # Query 1: how big is each cohort and when did its last user sign up?
    cohorts = run_query(f"""
        SELECT date_trunc(%(period)s::text, u.signup_date::timestamp)::date AS cohort,
               COUNT(*) AS cohort_size,
               MAX(u.signup_date) AS last_signup
        FROM users u
        WHERE {RETENTION_FILTERS}
        GROUP BY 1
        ORDER BY 1
    """, params)

    # Query 2: how many users in each cohort were active in each week after signup?
    active = run_query(f"""
        SELECT date_trunc(%(period)s::text, u.signup_date::timestamp)::date AS cohort,
               (e.event_time::date - u.signup_date) / 7 AS weeks_since_signup,
               COUNT(DISTINCT u.user_id) AS retained
        FROM users u
        JOIN events e ON e.user_id = u.user_id
        WHERE e.event_name = %(active_event)s::text
          AND (e.event_time::date - u.signup_date) / 7 BETWEEN 1 AND %(weeks)s::int
          AND {RETENTION_FILTERS}
        GROUP BY 1, 2
    """, params)

    # The last day we have any data for.
    data_end = pd.Timestamp(run_query("SELECT MAX(event_time)::date AS d FROM events")["d"].iloc[0])

    found = {(r.cohort, r.weeks_since_signup): r.retained for r in active.itertuples()}

    rows = []
    for c in cohorts.itertuples():
        size = int(c.cohort_size)
        rows.append((c.cohort, size, 0, size))
        for n in range(1, weeks + 1):
            # Stop once the week is not fully over for the cohort's last signup.
            window_end = pd.Timestamp(c.last_signup) + pd.Timedelta(days=7 * n + 6)
            if window_end > data_end:
                break
            rows.append((c.cohort, size, n, int(found.get((c.cohort, n), 0))))

    result = pd.DataFrame(
        rows, columns=["cohort", "cohort_size", "weeks_since_signup", "retained"]
    )
    result["retention_pct"] = (100 * result["retained"] / result["cohort_size"]).round(1)
    return result