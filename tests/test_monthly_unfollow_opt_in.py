"""v3.5.42: monthly unfollow-back review asks Yes/No first. Yes runs the review; No skips it and logs the month."""
import datetime as dt
import json
import sqlite3

import pytest

import socket
import urllib.request
from pathlib import Path

from src import memory as mem, new_user, unfollow_back as ub

ROOT = Path(__file__).resolve().parents[1]
A, B = "demo_a", "demo_b"


@pytest.fixture
def root(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "templates").mkdir()
    for f in ("config/default_user_config.json", "templates/follower_finder_book.md", "templates/memory_schema.sql",
              "templates/records_schema.sql"):
        (tmp_path / f).write_text((ROOT / f).read_text())
    for uk in (A, B):
        new_user.create_user(uk, "@" + uk, daily_cap=10, scan_time="09:00", root=tmp_path)
    return tmp_path


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network call attempted")
    monkeypatch.setattr(socket, "create_connection", boom)
    monkeypatch.setattr(urllib.request, "urlopen", boom)


class X:
    """Mocked X adapter: only the follower and following reads the monthly review makes."""
    def __init__(self, followers=(), following=None, fail=False):
        self.followers, self.following, self.fail, self.calls = [str(i) for i in followers], following, fail, []

    def call(self, tool, args):
        self.calls.append(tool)
        if tool == "get_users_me_followers":
            if self.fail:
                raise RuntimeError("x down")
            return {"data": [{"id": i} for i in self.followers]}
        if tool == "get_users_me_following":
            return {"data": [{"id": i} for i in (self.following or [])]}
        raise AssertionError(f"unexpected {tool}")


NOW = dt.datetime(2026, 11, 28, 10, 0)
PROMPT = "Want to review the accounts you followed that haven't followed you back?"


def _track(root, user_key, ids):
    for i in ids:
        ub.record_follow(user_key, str(i), f"t{i}", source="follow_back", root=root)


def _skips(root, user_key):
    c = mem.connect(user_key, root)
    return [(e, json.loads(d)) for e, d in c.execute(
        "SELECT event, detail FROM unfollow_back_log WHERE event=? ORDER BY id", (ub.MONTHLY_SKIP_EVENT,))]


def test_monthly_opt_in_card_wording():
    card = ub.MONTHLY_OPT_IN_CARD
    assert card["multi_select"] is False
    assert card["type"] == "single_select"
    assert card["prompt"] == PROMPT
    assert card["question"] == PROMPT
    assert card["options"] == ["Yes, review them", "No, skip this month"]
    assert card["choices"] == card["options"]
    assert len(card["options"]) <= 6


def test_yes_runs_monthly_review(root):
    _track(root, A, [1, 2])
    x = X(followers=["1"], following=["1", "2"])
    out = ub.record_monthly_opt_in(A, "Yes, review them", x, now=NOW, root=root)
    assert out["opted_in"] is True and out["skipped"] is False and out["month"] == "2026-11"
    assert out["event"] is None
    assert [r["user_id"] for r in out["review"]["unfollowed"]] == ["2"]
    assert out["review"]["cards"] and out["review"]["report"]["lines"][0] == "@t2: https://x.com/t2"
    assert "get_users_me_followers" in x.calls
    assert _skips(root, A) == []
    assert set(out["review"]) >= {"run_id", "unfollowed", "still_following", "not_available", "owner_unfollowed",
                                  "source", "report", "cards"}


def test_yes_on_another_day_does_not_run(root):
    _track(root, A, [1])
    x = X(following=["1"])
    out = ub.record_monthly_opt_in(A, ub.MONTHLY_OPT_IN_YES, x, now=dt.datetime(2026, 11, 27, 10, 0), root=root)
    assert out["opted_in"] is True and out["review"] is None and x.calls == []
    assert _skips(root, A) == []


def test_no_skips_review_and_logs_append_only(root):
    _track(root, A, [1])
    before = ub.tracked(A, root)[0]
    x = X(followers=[], following=["1"])
    out = ub.record_monthly_opt_in(A, "No, skip this month", x, now=NOW, root=root)
    assert out == {"opted_in": False, "skipped": True, "month": "2026-11", "review": None,
                   "event": ub.MONTHLY_SKIP_EVENT}
    assert x.calls == []
    row = ub.tracked(A, root)[0]
    assert row["last_checked"] == before["last_checked"] and row["status"] == "tracking"
    assert _skips(root, A) == [(ub.MONTHLY_SKIP_EVENT, {"month": "2026-11", "answer": "No, skip this month"})]
    later = ub.record_monthly_opt_in(A, ub.MONTHLY_OPT_IN_NO, x, now=dt.datetime(2026, 12, 28, 10, 0), root=root)
    assert later["month"] == "2026-12" and x.calls == []
    assert [d["month"] for _, d in _skips(root, A)] == ["2026-11", "2026-12"]
    c = mem.connect(A, root)
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("UPDATE unfollow_back_log SET detail='{}' WHERE event=?", (ub.MONTHLY_SKIP_EVENT,))
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("DELETE FROM unfollow_back_log WHERE event=?", (ub.MONTHLY_SKIP_EVENT,))


def test_skip_is_per_user(root):
    _track(root, A, [1])
    _track(root, B, [2])
    xa, xb = X(followers=[], following=["1"]), X(followers=[], following=["2"])
    no = ub.record_monthly_opt_in(A, ub.MONTHLY_OPT_IN_NO, xa, now=NOW, root=root)
    yes = ub.record_monthly_opt_in(B, ub.MONTHLY_OPT_IN_YES, xb, now=NOW, root=root)
    assert no["skipped"] is True and xa.calls == []
    assert yes["opted_in"] is True and [r["user_id"] for r in yes["review"]["unfollowed"]] == ["2"]
    assert xb.calls
    assert mem.db_path(A, root) != mem.db_path(B, root)
    assert [d["month"] for _, d in _skips(root, A)] == ["2026-11"]
    assert _skips(root, B) == []
    assert ub.tracked(A, root)[0]["last_checked"] is None
    assert ub.tracked(B, root)[0]["last_checked"]
    assert ub.tracked(B, root)[0]["status"] == "unfollowed_user"


def test_bad_answer_writes_nothing(root):
    _track(root, A, [1])
    x = X(following=["1"])
    with pytest.raises(ValueError):
        ub.record_monthly_opt_in(A, "maybe later", x, now=NOW, root=root)
    assert x.calls == []
    c = mem.connect(A, root)
    assert c.execute("SELECT COUNT(*) FROM unfollow_back_log WHERE event=?", (ub.MONTHLY_SKIP_EVENT,)).fetchone()[0] == 0
    assert ub.tracked(A, root)[0]["last_checked"] is None
