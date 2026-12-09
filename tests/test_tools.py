import pytest

from src.db import run_query
from src.tools import get_funnel, get_retention


# ---------- get_funnel ----------

def test_funnel_matches_hand_checked_sql():
    funnel = get_funnel()
    counts = dict(zip(funnel["step"], funnel["users"]))
    assert counts["signed_up"] == 5000
    assert counts["category_chosen"] == 4510
    assert counts["goal_created"] == 2405
    assert counts["checkin_completed"] == 1917


def test_funnel_never_grows():
    funnel = get_funnel()
    assert funnel["users"].is_monotonic_decreasing


def test_platform_filter_splits_users():
    ios = get_funnel(platform="iOS")["users"].iloc[0]
    android = get_funnel(platform="Android")["users"].iloc[0]
    assert ios + android == 5000


def test_bad_platform_raises_error():
    with pytest.raises(ValueError):
        get_funnel(platform="Windows")


def test_unknown_step_gets_zero():
    funnel = get_funnel(steps=["signed_up", "teleported"])
    assert funnel["users"].tolist() == [5000, 0]


# ---------- get_retention ----------

def test_retention_week_zero_is_everyone():
    result = get_retention()
    week0 = result[result["weeks_since_signup"] == 0]
    assert (week0["retention_pct"] == 100.0).all()
    assert week0["cohort_size"].sum() == 5000


def test_retention_declines_over_time():
    result = get_retention(weeks=8)
    average = result.groupby("weeks_since_signup")["retention_pct"].mean()
    assert average[0] > average[1] > average[4] > average[8]


def test_retention_matches_independent_sql():
    # Check one cohort with a separately written query.
    result = get_retention(weeks=1)
    row = result[result["weeks_since_signup"] == 1].iloc[0]
    check = run_query(
        """
        SELECT COUNT(DISTINCT u.user_id) AS n
        FROM users u
        JOIN events e ON e.user_id = u.user_id
        WHERE e.event_name = 'app_opened'
          AND date_trunc('week', u.signup_date::timestamp)::date = %(cohort)s::date
          AND e.event_time::date - u.signup_date BETWEEN 7 AND 13
        """,
        {"cohort": row["cohort"]},
    )
    assert int(row["retained"]) == int(check["n"].iloc[0])


def test_retention_platform_filter_splits_users():
    ios = get_retention(platform="iOS")
    android = get_retention(platform="Android")
    ios_users = ios[ios["weeks_since_signup"] == 0]["cohort_size"].sum()
    android_users = android[android["weeks_since_signup"] == 0]["cohort_size"].sum()
    assert ios_users + android_users == 5000


def test_retention_skips_weeks_that_are_not_over_yet():
    result = get_retention(weeks=20)
    latest = result[result["cohort"] == result["cohort"].max()]
    assert latest["weeks_since_signup"].tolist() == [0]


def test_retention_rejects_bad_inputs():
    with pytest.raises(ValueError):
        get_retention(period="year")
    with pytest.raises(ValueError):
        get_retention(weeks=0)
    with pytest.raises(ValueError):
        get_retention(platform="Windows")