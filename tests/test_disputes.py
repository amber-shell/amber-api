"""Dispute and arbiter - pure logic without a database (statement limit, reminder stages, opening a dispute, bot texts)."""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app.main import (
    CREATOR_TEXT_ACTIONS,
    DISPUTE_STAGE_OVERDUE, DISPUTE_STAGE_SOON, DISPUTE_TTL, MAX_STATEMENTS, TRANSITIONS,
    dispute_stage, open_dispute, statement_usage,
)
from app.models import Deal


def ev(action, role, **details):
    return SimpleNamespace(action=action, actor_role=role, details=details or None)


def test_statement_usage_empty():
    u = statement_usage([])
    assert u == {"customer": {"used": 0, "limit": MAX_STATEMENTS}, "executor": {"used": 0, "limit": MAX_STATEMENTS}}


def test_statement_usage_counts_and_question_bonus():
    rows = [
        ev("statement", "customer"), ev("statement", "customer"), ev("statement", "executor"),
        ev("ask_question", "arbiter", addressee="executor"),
        ev("ask_question", "arbiter", addressee="both"),
        ev("submit", "executor"),   # not a statement
    ]
    u = statement_usage(rows)
    assert u["customer"] == {"used": 2, "limit": MAX_STATEMENTS + 1}
    assert u["executor"] == {"used": 1, "limit": MAX_STATEMENTS + 2}


def test_statement_by_arbiter_not_counted():
    assert statement_usage([ev("statement", "arbiter")])["customer"]["used"] == 0


@pytest.mark.parametrize("left, stage", [
    (timedelta(days=10), 0),
    (timedelta(days=3, seconds=1), 0),
    (timedelta(days=3), DISPUTE_STAGE_SOON),
    (timedelta(hours=1), DISPUTE_STAGE_SOON),
    (timedelta(0), DISPUTE_STAGE_OVERDUE),
    (-timedelta(days=1), DISPUTE_STAGE_OVERDUE),
])
def test_dispute_stage(left, stage):
    now = datetime(2026, 11, 13, 12, 0)
    assert dispute_stage(now + left, now) == stage


def test_open_dispute_sets_review_period_and_clears_side_timers():
    now = datetime(2026, 11, 13, 12, 0)
    deal = Deal(id="d", status="in_progress", escrow_address=None, arbiter_id="old",
                extension_request_days=3, extension_request_reason="r", extension_requested_at=now,
                refund_deadline=now, dispute_reminder_stage=2)
    asyncio.run(open_dispute(None, deal, now, "executor"))   # without an escrow no database is needed
    assert deal.dispute_opened_at == now
    assert deal.dispute_opened_by == "executor"
    assert deal.dispute_deadline == now + DISPUTE_TTL == now + timedelta(days=30)
    assert deal.dispute_reminder_stage == 0
    assert deal.arbiter_id is None
    assert deal.extension_request_days is None and deal.refund_deadline is None


def test_rules_roles_and_bot_texts_format():
    """The rule text is a bot_texts key (deal.<action>); built in both languages from the deal_action values."""
    from app.bot_texts import Msg, render
    base = dict(title="T", name="N", amount="1", payout="1", ttl_hours=12, side=Msg("side.customer"), reason="r",
                days=1, deadline="d", revision=1, max_revisions=2)
    for action, rule in TRANSITIONS.items():
        assert rule.role in ("customer", "executor", "party", "arbiter", "creator", "invitee"), action
        assert rule.notify in ("customer", "executor", "other", "parties", "none", "creator", "invitee"), action
        if rule.text:
            assert rule.text == f"deal.{action}", action
            keys = [rule.text] + ([f"{rule.text}_x"] if action in CREATOR_TEXT_ACTIONS else [])
            for key in keys:   # GROW-01: a deal from the executor has its own text ("The executor confirmed you...")
                for lang in ("ru", "en"):
                    assert "{" not in render(Msg(key, **base), lang), (key, lang)


def test_pre_deposit_actions_belong_to_creator():
    """GROW-01: the invitee responds, the deal creator confirms/declines/cancels before the deposit."""
    assert TRANSITIONS["request"].role == "invitee" and TRANSITIONS["request"].notify == "creator"
    for action in ("accept", "decline", "cancel"):
        assert TRANSITIONS[action].role == "creator" and TRANSITIONS[action].notify == "invitee"


def test_dispute_open_to_both_sides_from_funded():
    rule = TRANSITIONS["dispute"]
    assert rule.role == "party"
    assert rule.from_statuses == {"funded", "in_progress", "submitted"}
    assert TRANSITIONS["resolve_release"].to_status == "releasing"
    assert TRANSITIONS["resolve_refund"].to_status == "refunding"
