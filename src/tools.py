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

# ---------- compare_segments ----------

# The group_by value must be one of these keys. We choose the fixed SQL ourselves,
# so nothing typed in can ever become part of the query text.
GROUP_COLUMNS = {
    "platform": "u.platform",
    "country": "u.country",
    "acquisition_channel": "u.acquisition_channel",
    "signup_month": "to_char(date_trunc('month', u.signup_date::timestamp), 'YYYY-MM')",
}

# Metrics measured per user. "outcome" is true when the user did the thing.
# "eligible" decides which users are fair to include.
USER_METRICS = {
    "goal_rate": {
        "outcome": """EXISTS (SELECT 1 FROM events e
                      WHERE e.user_id = u.user_id AND e.event_name = %(goal_event)s::text)""",
        "eligible": "TRUE",
    },
    "upgrade_rate": {
        "outcome": "EXISTS (SELECT 1 FROM subscriptions s WHERE s.user_id = u.user_id)",
        "eligible": "TRUE",
    },
    "return_rate": {
        "outcome": """EXISTS (SELECT 1 FROM events e
                      WHERE e.user_id = u.user_id
                        AND e.event_name = %(active_event)s::text
                        AND e.event_time::date - u.signup_date >= 14)""",
        "eligible": "u.signup_date <= %(return_cutoff)s::date",
    },
}
ALL_METRICS = list(USER_METRICS) + ["pro_cancel_rate"]
RETURN_HISTORY_DAYS = 60


def _last_data_day():
    """The last day that has any event in the database."""
    day = run_query("SELECT MAX(event_time)::date AS d FROM events")["d"].iloc[0]
    return pd.Timestamp(day)


def compare_segments(metric, group_by, platform=None, start_date=None, end_date=None):
    """Compare one metric across groups of users, such as iOS against Android.

    metric: what to measure.
      "goal_rate": share of users who set a goal.
      "upgrade_rate": share of users who upgraded to Pro.
      "return_rate": share of users who opened the app 14 or more days after signup.
          Only users who signed up at least 60 days before the end of the data are
          counted, so recent signups do not look like they all quit.
      "pro_cancel_rate": share of Pro subscribers who cancelled during a date window.
          Needs both start_date and end_date. It counts people subscribed on
          start_date and checks who cancelled by end_date.
    group_by: how to split users: "platform", "country", "acquisition_channel" or
      "signup_month".
    platform: "iOS" or "Android" to look at one platform only.
    start_date, end_date: "YYYY-MM-DD". For goal_rate, upgrade_rate and return_rate they
      limit which users are included by signup date. For pro_cancel_rate they are the
      window being watched, and end_date cannot be after the last day of data.

    Returns one row per group with the number of users or subscriptions measured
    (population), how many did the thing (outcome_count), the rate as a percent
    (rate_pct) and how far the group is from the overall rate in percentage points
    (vs_overall_pts). This shows association only. It does not prove cause.
    """
    if metric not in ALL_METRICS:
        raise ValueError(f"metric must be one of {ALL_METRICS}, got {metric!r}")
    if group_by not in GROUP_COLUMNS:
        raise ValueError(f"group_by must be one of {list(GROUP_COLUMNS)}, got {group_by!r}")
    if platform is not None and platform not in PLATFORMS:
        raise ValueError(f"platform must be one of {PLATFORMS}, got {platform!r}")

    last_day = _last_data_day()
    group_sql = GROUP_COLUMNS[group_by]
    params = {
        "platform": platform,
        "start_date": start_date,
        "end_date": end_date,
        "goal_event": CONFIG["goal_event"],
        "active_event": CONFIG["active_event"],
        "return_cutoff": (last_day - pd.Timedelta(days=RETURN_HISTORY_DAYS)).date(),
    }

    if metric == "pro_cancel_rate":
        if start_date is None or end_date is None:
            raise ValueError("pro_cancel_rate needs both start_date and end_date")
        if pd.Timestamp(start_date) >= pd.Timestamp(end_date):
            raise ValueError("start_date must be before end_date")
        if pd.Timestamp(end_date) > last_day:
            raise ValueError(f"end_date is after the last day of data ({last_day.date()})")
        rows = run_query(f"""
            SELECT {group_sql} AS segment,
                   COUNT(*) AS population,
                   SUM(CASE WHEN s.end_date IS NOT NULL
                             AND s.end_date <= %(end_date)s::date
                            THEN 1 ELSE 0 END) AS outcome_count
            FROM subscriptions s
            JOIN users u ON u.user_id = s.user_id
            WHERE s.start_date < %(start_date)s::date
              AND (s.end_date IS NULL OR s.end_date >= %(start_date)s::date)
              AND (%(platform)s::text IS NULL OR u.platform = %(platform)s::text)
            GROUP BY 1
            ORDER BY 1
        """, params)
    else:
        outcome_sql = USER_METRICS[metric]["outcome"]
        eligible_sql = USER_METRICS[metric]["eligible"]
        rows = run_query(f"""
            SELECT {group_sql} AS segment,
                   COUNT(*) AS population,
                   SUM(CASE WHEN {outcome_sql} THEN 1 ELSE 0 END) AS outcome_count
            FROM users u
            WHERE {eligible_sql}
              AND (%(platform)s::text IS NULL OR u.platform = %(platform)s::text)
              AND (%(start_date)s::date IS NULL OR u.signup_date >= %(start_date)s::date)
              AND (%(end_date)s::date IS NULL OR u.signup_date <= %(end_date)s::date)
            GROUP BY 1
            ORDER BY 1
        """, params)

    columns = ["segment", "population", "outcome_count", "rate_pct", "vs_overall_pts"]
    if rows.empty:
        return pd.DataFrame(columns=columns)

    rows["population"] = rows["population"].astype(int)
    rows["outcome_count"] = rows["outcome_count"].astype(int)
    rows["rate_pct"] = (100 * rows["outcome_count"] / rows["population"]).round(1)
    overall = 100 * rows["outcome_count"].sum() / rows["population"].sum()
    rows["vs_overall_pts"] = (rows["rate_pct"] - round(overall, 1)).round(1)
    return rows