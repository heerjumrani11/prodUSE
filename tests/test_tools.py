from pathlib import Path

from src.tools import classify_feedback, get_feedback_themes

import pandas as pd
import pytest

from src.db import run_query
from src.tools import (
    compare_segments,
    get_feature_impact,
    get_funnel,
    get_metric_trend,
    get_retention,
)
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
        
        # ---------- compare_segments ----------

def test_goal_rate_totals_match_the_funnel():
    result = compare_segments("goal_rate", "platform")
    assert result["population"].sum() == 5000
    assert result["outcome_count"].sum() == 2405


def test_upgrade_rate_matches_independent_sql():
    result = compare_segments("upgrade_rate", "country")
    check = run_query("SELECT COUNT(DISTINCT user_id) AS n FROM subscriptions")
    assert result["outcome_count"].sum() == int(check["n"].iloc[0])


def test_pro_cancel_rate_finds_the_android_issue():
    result = compare_segments(
        "pro_cancel_rate", "platform", start_date="2026-04-15", end_date="2026-05-15"
    )
    rows = result.set_index("segment")
    # These match the hand checked SQL from Step 11.
    assert rows.loc["Android", "population"] == 85
    assert rows.loc["iOS", "population"] == 89
    assert 47.5 <= rows.loc["Android", "rate_pct"] <= 48.5
    assert 18.5 <= rows.loc["iOS", "rate_pct"] <= 19.5


def test_signup_month_groups_add_up_to_everyone():
    result = compare_segments("goal_rate", "signup_month")
    assert result["population"].sum() == 5000


def test_return_rate_only_counts_users_with_enough_history():
    result = compare_segments("return_rate", "platform")
    check = run_query(
        """
        SELECT COUNT(*) AS n FROM users
        WHERE signup_date <= (SELECT MAX(event_time)::date FROM events) - 60
        """
    )
    assert result["population"].sum() == int(check["n"].iloc[0])
    assert result["population"].sum() < 5000


def test_compare_segments_platform_filter():
    android_users = get_funnel(platform="Android")["users"].iloc[0]
    result = compare_segments("goal_rate", "country", platform="Android")
    assert result["population"].sum() == android_users


def test_compare_segments_rejects_bad_inputs():
    with pytest.raises(ValueError):
        compare_segments("magic_score", "platform")
    with pytest.raises(ValueError):
        compare_segments("goal_rate", "favorite_color")
    with pytest.raises(ValueError):
        compare_segments("goal_rate", "platform", platform="Windows")
    with pytest.raises(ValueError):
        compare_segments("pro_cancel_rate", "platform")
    with pytest.raises(ValueError):
        compare_segments(
            "pro_cancel_rate", "platform", start_date="2026-06-01", end_date="2026-12-31"
        )
        
        # ---------- get_feature_impact ----------

def test_feature_impact_population_matches_independent_sql():
    result = get_feature_impact("reminder_enabled", "return_14d", among_event="goal_created")
    check = run_query(
        """
        SELECT COUNT(*) AS n
        FROM users u
        WHERE u.signup_date <= (SELECT MAX(event_time)::date FROM events) - 60
          AND EXISTS (SELECT 1 FROM events e
                      WHERE e.user_id = u.user_id
                        AND e.event_name = 'goal_created'
                        AND e.event_time::date - u.signup_date <= 7)
        """
    )
    assert result["users"].sum() == int(check["n"].iloc[0])


def test_feature_impact_finds_the_reminder_effect():
    result = get_feature_impact("reminder_enabled", "return_14d", among_event="goal_created")
    rows = result.set_index("group")
    gap = rows.loc["used_feature", "diff_vs_other_pts"]
    # The planted gap is about 8 points.
    assert rows.loc["used_feature", "rate_pct"] > rows.loc["did_not_use", "rate_pct"]
    assert 3 <= gap <= 14


def test_feature_impact_without_among_event_overstates_the_effect():
    fair = get_feature_impact("reminder_enabled", "return_14d", among_event="goal_created")
    unfair = get_feature_impact("reminder_enabled", "return_14d")
    fair_gap = fair.set_index("group").loc["used_feature", "diff_vs_other_pts"]
    unfair_gap = unfair.set_index("group").loc["used_feature", "diff_vs_other_pts"]
    assert unfair_gap > fair_gap + 15


def test_feature_impact_upgrade_outcome():
    result = get_feature_impact("reminder_enabled", "upgraded", among_event="goal_created")
    rows = result.set_index("group")
    assert rows.loc["used_feature", "diff_vs_other_pts"] > 4


def test_feature_impact_upgrade_leaves_out_early_upgraders():
    result = get_feature_impact("reminder_enabled", "upgraded", among_event="goal_created")
    check = run_query(
        """
        SELECT COUNT(*) AS n
        FROM users u
        WHERE u.signup_date <= (SELECT MAX(event_time)::date FROM events) - 60
          AND EXISTS (SELECT 1 FROM events e
                      WHERE e.user_id = u.user_id
                        AND e.event_name = 'goal_created'
                        AND e.event_time::date - u.signup_date <= 7)
          AND NOT EXISTS (SELECT 1 FROM subscriptions s
                          WHERE s.user_id = u.user_id
                            AND s.start_date <= u.signup_date + 7)
        """
    )
    assert result["users"].sum() == int(check["n"].iloc[0])


def test_feature_impact_platform_filter_splits_users():
    ios = get_feature_impact("reminder_enabled", "return_14d", platform="iOS")
    android = get_feature_impact("reminder_enabled", "return_14d", platform="Android")
    everyone = get_feature_impact("reminder_enabled", "return_14d")
    assert ios["users"].sum() + android["users"].sum() == everyone["users"].sum()


def test_feature_impact_rejects_bad_inputs():
    with pytest.raises(ValueError):
        get_feature_impact("teleported", "return_14d")
    with pytest.raises(ValueError):
        get_feature_impact("reminder_enabled", "happiness")
    with pytest.raises(ValueError):
        get_feature_impact("reminder_enabled", "return_14d", days=0)
    with pytest.raises(ValueError):
        get_feature_impact("reminder_enabled", "return_14d", days=15)
    with pytest.raises(ValueError):
        get_feature_impact("reminder_enabled", "return_14d", platform="Windows")
    with pytest.raises(ValueError):
        get_feature_impact("reminder_enabled", "return_14d", among_event="teleported")
        
        # ---------- get_metric_trend ----------

def test_trend_signups_add_up_to_everyone():
    for period in ["day", "week", "month"]:
        assert get_metric_trend("signups", period)["value"].sum() == 5000


def test_trend_active_users_matches_independent_sql():
    result = get_metric_trend("active_users", "month")
    march = result[result["period_start"] == pd.Timestamp("2026-03-01")]["value"].iloc[0]
    check = run_query(
        """
        SELECT COUNT(DISTINCT user_id) AS n FROM events
        WHERE event_name = 'app_opened'
          AND event_time::date BETWEEN DATE '2026-03-01' AND DATE '2026-03-31'
        """
    )
    assert march == int(check["n"].iloc[0])


def test_trend_upgrades_and_cancellations_match_subscription_counts():
    upgrades = get_metric_trend("upgrades", "month")["value"].sum()
    cancellations = get_metric_trend("cancellations", "month")["value"].sum()
       # One subscription in the fake data starts after the last day of data, so the
    # trend correctly leaves it out. Count only subscriptions inside the data window.
    total = run_query(
        """
        SELECT COUNT(*) AS n FROM subscriptions
        WHERE start_date <= (SELECT MAX(event_time)::date FROM events)
        """
    )["n"].iloc[0]
    cancelled = run_query(
        "SELECT COUNT(*) AS n FROM subscriptions WHERE end_date IS NOT NULL"
    )["n"].iloc[0]
    assert upgrades == int(total)
    assert cancellations == int(cancelled)


def test_trend_platform_filter_splits_values():
    ios = get_metric_trend("signups", "week", platform="iOS")["value"].sum()
    android = get_metric_trend("signups", "week", platform="Android")["value"].sum()
    assert ios + android == 5000


def test_trend_fills_empty_periods_with_zero_and_respects_dates():
    result = get_metric_trend(
        "signups", "day", start_date="2026-01-01", end_date="2026-01-10"
    )
    assert len(result) == 10
    check = run_query(
        """
        SELECT COUNT(*) AS n FROM users
        WHERE signup_date BETWEEN DATE '2026-01-01' AND DATE '2026-01-10'
        """
    )
    assert result["value"].sum() == int(check["n"].iloc[0])
    # Almost nobody cancels in the first days, so this must still return 10 rows.
    cancels = get_metric_trend(
        "cancellations", "day", start_date="2026-01-01", end_date="2026-01-10"
    )
    assert len(cancels) == 10
    assert (cancels["value"] >= 0).all()


def test_trend_marks_partial_periods():
    result = get_metric_trend("signups", "week")
    complete = result["is_complete_period"]
    assert not complete.iloc[0]   # the first week starts before the data does
    assert not complete.iloc[-1]  # the last week is cut off by the end of the data
    assert complete.iloc[1:-1].all()
    assert pd.isna(result["change_pct"].iloc[0])
    assert pd.isna(result["change_pct"].iloc[-1])


def test_trend_rejects_bad_inputs():
    with pytest.raises(ValueError):
        get_metric_trend("happiness", "week")
    with pytest.raises(ValueError):
        get_metric_trend("signups", "year")
    with pytest.raises(ValueError):
        get_metric_trend("signups", "week", platform="Windows")
    with pytest.raises(ValueError):
        get_metric_trend("signups", "week", start_date="2026-06-01", end_date="2026-01-01")
    with pytest.raises(ValueError):
        get_metric_trend("signups", "week", start_date="2030-01-01")
    with pytest.raises(ValueError):
        get_metric_trend("signups", "week", start_date="banana")
        
        # ---------- get_feedback_themes ----------

ANSWER_KEY = Path(__file__).resolve().parent.parent / "answer_key" / "feedback_themes.csv"


def test_theme_rules_agree_with_the_answer_key():
    # Only tests may read the answer key. The tools must never use it.
    key = pd.read_csv(ANSWER_KEY)
    feedback = run_query("SELECT feedback_id, text FROM feedback")
    merged = feedback.merge(key, on="feedback_id")
    assert len(merged) == len(feedback) == 591
    merged["guess"] = merged["text"].map(classify_feedback)
    accuracy = (merged["guess"] == merged["theme"]).mean()
    assert accuracy >= 0.95


def test_themes_before_cancelling_finds_the_pricing_issue():
    near = get_feedback_themes(before_cancel_days=14).set_index("theme")
    everything = get_feedback_themes().set_index("theme")
    # Hand checked in Step 11: 177 messages in the 14 days before cancelling.
    assert near["messages"].sum() == 177
    assert everything["messages"].sum() == 591
    assert 58 <= near.loc["pricing", "share_pct"] <= 62
    assert 18 <= everything.loc["pricing", "share_pct"] <= 24
    assert near.loc["pricing", "share_pct"] > 2 * everything.loc["pricing", "share_pct"]


def test_themes_message_counts_match_independent_sql():
    result = get_feedback_themes(platform="Android")
    check = run_query(
        """
        SELECT COUNT(*) AS n
        FROM feedback f JOIN users u ON u.user_id = f.user_id
        WHERE u.platform = 'Android'
        """
    )
    assert result["messages"].sum() == int(check["n"].iloc[0])


def test_themes_churned_only_matches_independent_sql():
    result = get_feedback_themes(churned_only=True)
    check = run_query(
        """
        SELECT COUNT(*) AS n FROM feedback f
        WHERE f.user_id IN (SELECT user_id FROM subscriptions WHERE end_date IS NOT NULL)
        """
    )
    assert result["messages"].sum() == int(check["n"].iloc[0])
    assert result["messages"].sum() < 591


def test_themes_android_crash_complaints_after_the_update():
    android = get_feedback_themes(platform="Android", start_date="2026-04-15")
    ios = get_feedback_themes(platform="iOS", start_date="2026-04-15")
    android_share = android.set_index("theme")["share_pct"].get("app_crashes", 0)
    ios_share = ios.set_index("theme")["share_pct"].get("app_crashes", 0)
    assert android_share > ios_share + 10


def test_themes_empty_range_returns_empty_table():
    result = get_feedback_themes(start_date="2030-01-01")
    assert result.empty
    assert list(result.columns) == [
        "theme", "messages", "share_pct", "avg_rating", "example_comment"
    ]


def test_themes_rejects_bad_inputs():
    with pytest.raises(ValueError):
        get_feedback_themes(churned_only="yes")
    with pytest.raises(ValueError):
        get_feedback_themes(before_cancel_days=0)
    with pytest.raises(ValueError):
        get_feedback_themes(before_cancel_days=61)
    with pytest.raises(ValueError):
        get_feedback_themes(before_cancel_days=7.5)
    with pytest.raises(ValueError):
        get_feedback_themes(before_cancel_days=True)
    with pytest.raises(ValueError):
        get_feedback_themes(platform="Windows")
    with pytest.raises(ValueError):
        get_feedback_themes(start_date="2026-06-01", end_date="2026-01-01")
    with pytest.raises(ValueError):
        get_feedback_themes(start_date="banana")