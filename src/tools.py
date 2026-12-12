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

# ---------- get_feature_impact ----------

IMPACT_OUTCOMES = ["return_14d", "upgraded"]
MAX_FEATURE_WINDOW_DAYS = 14

# For each outcome: what counts as success and which users are fair to include.
IMPACT_OUTCOME_SQL = {
    "return_14d": {
        "outcome": """EXISTS (SELECT 1 FROM events e
                      WHERE e.user_id = u.user_id
                        AND e.event_name = %(active_event)s::text
                        AND e.event_time::date - u.signup_date >= 14)""",
        "eligible": "TRUE",
    },
    "upgraded": {
        "outcome": "EXISTS (SELECT 1 FROM subscriptions s WHERE s.user_id = u.user_id)",
        # Leave out users who upgraded inside the window. Their upgrade came first.
        "eligible": """NOT EXISTS (SELECT 1 FROM subscriptions s2
                       WHERE s2.user_id = u.user_id
                         AND s2.start_date <= u.signup_date + %(days)s::int)""",
    },
}


def get_feature_impact(feature, outcome, days=7, among_event=None, platform=None,
                       start_date=None, end_date=None):
    """Compare users who used a feature early with users who did not.

    feature: the event name that counts as using the feature, for example
      "reminder_enabled".
    outcome: what to compare.
      "return_14d": share of users who opened the app 14 or more days after signup.
      "upgraded": share of users who upgraded to Pro after the window ended. Users who
          upgraded inside the window are left out.
    days: how many days after signup count as "early" (1 to 14). Default 7.
    among_event: only compare users who also did this event inside the same window.
      Use it when one event needs another first. Reminders can only be turned on after
      setting a goal, so use among_event="goal_created" for a fair comparison. Without
      it, the group that did not use the feature includes users who never got started,
      which makes the feature look much more powerful than it is.
    platform: "iOS" or "Android" to look at one platform only.
    start_date, end_date: "YYYY-MM-DD", only include users who signed up in this range.

    Only users who signed up at least 60 days before the end of the data are included.
    Returns two rows, "used_feature" and "did_not_use", with the number of users
    (users), how many reached the outcome (outcome_count), the rate as a percent
    (rate_pct) and the gap to the other group in percentage points
    (diff_vs_other_pts). This shows association only. It does not prove the feature
    causes the outcome, because users who choose a feature may differ in other ways.
    """
    if outcome not in IMPACT_OUTCOMES:
        raise ValueError(f"outcome must be one of {IMPACT_OUTCOMES}, got {outcome!r}")
    if (not isinstance(days, int) or isinstance(days, bool)
            or not 1 <= days <= MAX_FEATURE_WINDOW_DAYS):
        raise ValueError(
            f"days must be a whole number from 1 to {MAX_FEATURE_WINDOW_DAYS}, got {days!r}"
        )
    if platform is not None and platform not in PLATFORMS:
        raise ValueError(f"platform must be one of {PLATFORMS}, got {platform!r}")

    known = run_query("SELECT DISTINCT event_name FROM events ORDER BY 1")["event_name"].tolist()
    if feature not in known:
        raise ValueError(f"feature must be one of {known}, got {feature!r}")
    if among_event is not None and among_event not in known:
        raise ValueError(f"among_event must be one of {known}, got {among_event!r}")

    last_day = _last_data_day()
    params = {
        "feature": feature,
        "days": days,
        "among": among_event,
        "platform": platform,
        "start_date": start_date,
        "end_date": end_date,
        "active_event": CONFIG["active_event"],
        "cutoff": (last_day - pd.Timedelta(days=RETURN_HISTORY_DAYS)).date(),
    }
    outcome_sql = IMPACT_OUTCOME_SQL[outcome]["outcome"]
    eligible_sql = IMPACT_OUTCOME_SQL[outcome]["eligible"]

    # The inner query labels each user. The outer query counts them by group.
    rows = run_query(f"""
        SELECT used_feature,
               COUNT(*) AS users,
               SUM(CASE WHEN did_outcome THEN 1 ELSE 0 END) AS outcome_count
        FROM (
            SELECT u.user_id,
                   EXISTS (SELECT 1 FROM events f
                           WHERE f.user_id = u.user_id
                             AND f.event_name = %(feature)s::text
                             AND f.event_time::date - u.signup_date <= %(days)s::int
                          ) AS used_feature,
                   {outcome_sql} AS did_outcome
            FROM users u
            WHERE u.signup_date <= %(cutoff)s::date
              AND {eligible_sql}
              AND (%(among)s::text IS NULL OR EXISTS (
                       SELECT 1 FROM events a
                       WHERE a.user_id = u.user_id
                         AND a.event_name = %(among)s::text
                         AND a.event_time::date - u.signup_date <= %(days)s::int))
              AND (%(platform)s::text IS NULL OR u.platform = %(platform)s::text)
              AND (%(start_date)s::date IS NULL OR u.signup_date >= %(start_date)s::date)
              AND (%(end_date)s::date IS NULL OR u.signup_date <= %(end_date)s::date)
        ) t
        GROUP BY used_feature
    """, params)

    columns = ["group", "users", "outcome_count", "rate_pct", "diff_vs_other_pts"]
    if rows.empty:
        return pd.DataFrame(columns=columns)

    rows["users"] = rows["users"].astype(int)
    rows["outcome_count"] = rows["outcome_count"].astype(int)
    rows["group"] = rows["used_feature"].map({True: "used_feature", False: "did_not_use"})
    rows["rate_pct"] = (100 * rows["outcome_count"] / rows["users"]).round(1)
    rows = rows.sort_values("group", ascending=False).reset_index(drop=True)

    rates = dict(zip(rows["group"], rows["rate_pct"]))
    if len(rates) == 2:
        gap = round(rates["used_feature"] - rates["did_not_use"], 1)
        rows["diff_vs_other_pts"] = rows["group"].map(
            {"used_feature": gap, "did_not_use": -gap}
        )
    else:
        # One group is empty, so there is nothing to compare against.
        rows["diff_vs_other_pts"] = float("nan")
    return rows[columns]

# ---------- get_metric_trend ----------

TREND_PERIODS = ["day", "week", "month"]

# Where each metric comes from, which date it is grouped by and what is counted.
# These are fixed on purpose, so nothing typed in can become part of the query text.
TREND_METRICS = {
    "signups": {
        "source": "users u",
        "date": "u.signup_date",
        "count": "COUNT(*)",
        "where": "TRUE",
    },
    "active_users": {
        "source": "events e JOIN users u ON u.user_id = e.user_id",
        "date": "e.event_time::date",
        "count": "COUNT(DISTINCT e.user_id)",
        "where": "e.event_name = %(active_event)s::text",
    },
    "upgrades": {
        "source": "subscriptions s JOIN users u ON u.user_id = s.user_id",
        "date": "s.start_date",
        "count": "COUNT(*)",
        "where": "TRUE",
    },
    "cancellations": {
        "source": "subscriptions s JOIN users u ON u.user_id = s.user_id",
        "date": "s.end_date",
        "count": "COUNT(*)",
        "where": "s.end_date IS NOT NULL",
    },
}


def _first_data_day():
    """The first day that has any event in the database."""
    day = run_query("SELECT MIN(event_time)::date AS d FROM events")["d"].iloc[0]
    return pd.Timestamp(day)


def _period_start(day, period):
    """The first day of the day, week (Monday) or month that contains this day."""
    day = day.normalize()
    if period == "week":
        return day - pd.Timedelta(days=day.weekday())
    if period == "month":
        return day.replace(day=1)
    return day


def _period_end(starts, period):
    """The last day of each period, given a list of period start days."""
    if period == "week":
        return starts + pd.Timedelta(days=6)
    if period == "month":
        return starts + pd.offsets.MonthEnd(0)
    return starts


def get_metric_trend(metric, period="week", platform=None, start_date=None, end_date=None):
    """Show how one metric changes over time, one row per day, week or month.

    metric: what to count.
      "signups": new users.
      "active_users": distinct users who opened the app at least once in the period.
          With day, week and month this is DAU, WAU and MAU.
      "upgrades": new Pro subscriptions.
      "cancellations": Pro subscriptions that ended.
    period: "day", "week" (weeks start on Monday) or "month". Default "week".
    platform: "iOS" or "Android" to look at one platform only.
    start_date, end_date: "YYYY-MM-DD". Limit the trend to activity on these dates.
      Without them the trend covers all the data.

    Returns one row per period with period_start, value, change_pct (change from the
    previous period in percent) and is_complete_period. Periods with no activity show 0.
    The first or last period is often partial, for example when the data ends mid week.
    A partial period is marked is_complete_period = False and its change_pct is left
    empty, so a short period is never reported as a real drop. This shows what happened
    and when. It does not explain why.
    """
    if metric not in TREND_METRICS:
        raise ValueError(f"metric must be one of {list(TREND_METRICS)}, got {metric!r}")
    if period not in TREND_PERIODS:
        raise ValueError(f"period must be one of {TREND_PERIODS}, got {period!r}")
    if platform is not None and platform not in PLATFORMS:
        raise ValueError(f"platform must be one of {PLATFORMS}, got {platform!r}")

    try:
        start = pd.Timestamp(start_date) if start_date else None
        end = pd.Timestamp(end_date) if end_date else None
    except ValueError:
        raise ValueError("start_date and end_date must look like YYYY-MM-DD")
    if start is not None and end is not None and start > end:
        raise ValueError("start_date must not be after end_date")

    # Work out which days the trend covers and which periods that makes.
    first_day = _first_data_day()
    last_day = _last_data_day()
    range_start = max(first_day, start) if start is not None else first_day
    range_end = min(last_day, end) if end is not None else last_day
    if range_start > range_end:
        raise ValueError(
            f"no data in that date range. The data covers {first_day.date()} to {last_day.date()}"
        )
    freq = {"day": "D", "week": "7D", "month": "MS"}[period]
    periods = pd.date_range(
        _period_start(range_start, period), _period_start(range_end, period), freq=freq
    )

    spec = TREND_METRICS[metric]
    params = {
        "period": period,
        "platform": platform,
        "start_date": start.date() if start is not None else None,
        "end_date": end.date() if end is not None else None,
        "active_event": CONFIG["active_event"],
    }
    counts = run_query(f"""
        SELECT date_trunc(%(period)s::text, {spec["date"]}::timestamp)::date AS period_start,
               {spec["count"]} AS value
        FROM {spec["source"]}
        WHERE {spec["where"]}
          AND (%(platform)s::text IS NULL OR u.platform = %(platform)s::text)
          AND (%(start_date)s::date IS NULL OR {spec["date"]} >= %(start_date)s::date)
          AND (%(end_date)s::date IS NULL OR {spec["date"]} <= %(end_date)s::date)
        GROUP BY 1
        ORDER BY 1
    """, params)

    # Periods with no activity are missing from the query result, so fill them with 0.
    found = {r.period_start: int(r.value) for r in counts.itertuples()}
    values = [found.get(p.date(), 0) for p in periods]

    result = pd.DataFrame({"period_start": periods, "value": values})
    ends = _period_end(periods, period)
    result["is_complete_period"] = (periods >= range_start) & (ends <= range_end)

    # Only compare two periods that are both complete.
    previous = result["value"].shift(1)
    both_complete = result["is_complete_period"] & result["is_complete_period"].shift(
        1, fill_value=False
    )
    change = (100 * (result["value"] / previous - 1)).round(1)
    result["change_pct"] = change.where(both_complete & (previous > 0))
    return result[["period_start", "value", "change_pct", "is_complete_period"]]

# ---------- get_feedback_themes ----------

# Each theme and the words that signal it. Rules are checked from top to bottom and
# the first theme with a matching word wins. A message with no match is "other".
THEME_RULES = [
    ("pricing", ["expensive", "pric", "cost", "paying", "afford"]),
    ("app_crashes", ["crash", "freez", "froze", "broke", "bug"]),
    ("onboarding_confusing", ["confus", "overwhelm", "too many steps", "understand", "gave up"]),
    ("love_reminders", ["reminder"]),
    (
        "feature_request",
        ["please add", "would love", "can you add", "needs a way", "widget", "dark mode"],
    ),
    ("general_positive", ["nice", "great", "easy", "simple", "clean design"]),
]
FEEDBACK_THEMES = [name for name, _ in THEME_RULES] + ["other"]
MAX_BEFORE_CANCEL_DAYS = 60


def classify_feedback(text):
    """Return the theme of one feedback message using the keyword rules."""
    lowered = text.lower()
    for theme, keywords in THEME_RULES:
        if any(word in lowered for word in keywords):
            return theme
    return "other"


def get_feedback_themes(churned_only=False, before_cancel_days=None, platform=None,
                        start_date=None, end_date=None):
    """Group user feedback into themes and count how often each theme appears.

    churned_only: True to include only feedback from users who later cancelled Pro.
    before_cancel_days: a whole number from 1 to 60. Include only feedback written
      in that many days before the user's Pro subscription ended. This shows what
      people say right before they leave. It automatically includes only users who
      cancelled.
    platform: "iOS" or "Android" to look at one platform only.
    start_date, end_date: "YYYY-MM-DD". Include only feedback written in this range.

    Each message is sorted into one theme by keyword rules. The themes are pricing,
    app_crashes, onboarding_confusing, love_reminders, feature_request,
    general_positive and other. The rules are simple and can miss unusual wording,
    so treat the counts as a good guide and not as exact numbers.

    Returns one row per theme, biggest first, with the number of messages (messages),
    the share of the included messages as a percent (share_pct), the average star
    rating (avg_rating) and the most common wording (example_comment). Shares are
    out of messages and not out of users, and only some users write feedback. To see
    what stands out, compare a filtered call with an unfiltered one. The unfiltered
    call includes the same messages, so the real gap is a little bigger than it looks.
    This shows what people say and not why they act.
    """
    if not isinstance(churned_only, bool):
        raise ValueError(f"churned_only must be True or False, got {churned_only!r}")
    if before_cancel_days is not None and (
        not isinstance(before_cancel_days, int)
        or isinstance(before_cancel_days, bool)
        or not 1 <= before_cancel_days <= MAX_BEFORE_CANCEL_DAYS
    ):
        raise ValueError(
            f"before_cancel_days must be a whole number from 1 to "
            f"{MAX_BEFORE_CANCEL_DAYS}, got {before_cancel_days!r}"
        )
    if platform is not None and platform not in PLATFORMS:
        raise ValueError(f"platform must be one of {PLATFORMS}, got {platform!r}")

    try:
        start = pd.Timestamp(start_date) if start_date else None
        end = pd.Timestamp(end_date) if end_date else None
    except ValueError:
        raise ValueError("start_date and end_date must look like YYYY-MM-DD")
    if start is not None and end is not None and start > end:
        raise ValueError("start_date must not be after end_date")

    params = {
        "platform": platform,
        "start_date": start.date() if start is not None else None,
        "end_date": end.date() if end is not None else None,
        "churned_only": churned_only,
        "before_days": before_cancel_days,
    }
    rows = run_query("""
        SELECT f.feedback_id, f.rating, f.text
        FROM feedback f
        JOIN users u ON u.user_id = f.user_id
        LEFT JOIN subscriptions s ON s.user_id = f.user_id
        WHERE (%(platform)s::text IS NULL OR u.platform = %(platform)s::text)
          AND (%(start_date)s::date IS NULL OR f.created_at::date >= %(start_date)s::date)
          AND (%(end_date)s::date IS NULL OR f.created_at::date <= %(end_date)s::date)
          AND (%(churned_only)s::boolean = FALSE OR s.end_date IS NOT NULL)
          AND (%(before_days)s::int IS NULL
               OR (s.end_date IS NOT NULL
                   AND s.end_date - f.created_at::date BETWEEN 0 AND %(before_days)s::int))
        ORDER BY f.feedback_id
    """, params)

    columns = ["theme", "messages", "share_pct", "avg_rating", "example_comment"]
    if rows.empty:
        return pd.DataFrame(columns=columns)

    # Sort every message into a theme, then count the messages in each theme.
    rows["theme"] = rows["text"].map(classify_feedback)
    summary = (
        rows.groupby("theme")
        .agg(
            messages=("feedback_id", "count"),
            avg_rating=("rating", "mean"),
            example_comment=("text", lambda s: s.mode().iloc[0]),
        )
        .reset_index()
    )
    summary["share_pct"] = (100 * summary["messages"] / summary["messages"].sum()).round(1)
    summary["avg_rating"] = summary["avg_rating"].round(1)
    summary = summary.sort_values(
        ["messages", "theme"], ascending=[False, True]
    ).reset_index(drop=True)
    return summary[columns]