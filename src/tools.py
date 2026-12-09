import json
from pathlib import Path

from src.db import run_query

# Load the company settings from the config file.
CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "streakly.json"
CONFIG = json.loads(CONFIG_PATH.read_text())

PLATFORMS = ["iOS", "Android"]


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