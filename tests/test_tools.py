import pytest

from src.tools import get_funnel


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