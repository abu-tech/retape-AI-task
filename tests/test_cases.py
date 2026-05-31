"""Test suite for evaluate_offer.

Covers the minimum bar (four provided cases) plus targeted tests for:
exact-sum, same-day ordering, balance-hits-zero, token pays, tier floors,
max_segments cap, horizon limit, fee timing, and Part 2 minima.
"""

from __future__ import annotations

from datetime import date

import pytest

from feasibility.engine import evaluate_offer
from feasibility.models import (
    Client,
    CreditorRules,
    LedgerEntry,
    Offer,
    load_case,
    offer_total_cents,
    program_fee_cents,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _run(case: str):
    client, offer, rules = load_case(f"cases/{case}")
    return evaluate_offer(client, offer, rules)


def _make(
    *,
    draft_amount: int = 20000,
    draft_day: int = 1,
    first_draft: str = "2026-01-01",
    last_draft: str = "2026-06-01",
    as_of: str = "2025-12-31",
    balance: int = 0,
    ledger: list[dict] | None = None,
    creditor_balance: int = 100000,
    original_balance: int = 100000,
    settlement_pct: float = 0.5,
    first_payment: str | None = None,
    max_terms: int = 6,
    max_payments: int = 6,
    min_payment: int = 2500,
    max_token_pays: int = 6,
    tiers: list | None = None,
    even_pays: bool = False,
    balloon: bool = False,
    max_segments: int = 2,
    bank_fee: int = 0,
    program_fee_pct: float = 0.0,
):
    def _d(s):
        return date.fromisoformat(s)

    if ledger is None:
        # Build default ledger: one credit per month from first_draft to last_draft
        entries = []
        d = _d(first_draft)
        last = _d(last_draft)
        while d <= last:
            entries.append(LedgerEntry(d, draft_amount, "credit"))
            from feasibility.models import add_months
            d = add_months(d, 1)
        ledger = entries
    else:
        ledger = [LedgerEntry(_d(e["date"]), e["amount_cents"], e["type"]) for e in ledger]

    client = Client(
        draft_amount_cents=draft_amount,
        draft_day=draft_day,
        first_draft_date=_d(first_draft),
        last_draft_date=_d(last_draft),
        as_of_date=_d(as_of),
        current_balance_cents=balance,
        ledger=ledger,
    )
    offer = Offer(
        creditor="TestCo",
        current_balance_cents=creditor_balance,
        original_balance_cents=original_balance,
        settlement_pct=settlement_pct,
        first_payment_date=_d(first_payment) if first_payment else None,
    )
    rules = CreditorRules(
        max_terms=max_terms,
        max_payments=max_payments,
        min_payment_cents=min_payment,
        max_token_pays=max_token_pays,
        min_payment_tiers=tiers or [],
        even_pays=even_pays,
        is_ballooning_allowed=balloon,
        max_segments=max_segments,
        bank_fee_cents=bank_fee,
        program_fee_pct=program_fee_pct,
    )
    return client, offer, rules


# ---------------------------------------------------------------------------
# Four provided cases (minimum bar)
# ---------------------------------------------------------------------------

def test_case1_feasible_even():
    r = _run("case1_feasible_even")
    assert r.feasible is True
    assert r.pay_shape_used == "even"
    assert r.schedule is not None
    assert all(row.balance_cents >= 0 for row in r.schedule)


def test_case2_infeasible_minima():
    r = _run("case2_infeasible_minima")
    assert r.feasible is False
    af = r.additional_funds
    assert af is not None
    assert af.lump_sum.amount_cents == 10000
    assert af.lump_sum.within_guardrail is True
    assert af.monthly_increment.amount_cents == 2500
    assert af.monthly_increment.num_drafts == 5
    assert af.monthly_increment.within_guardrail is True


def test_case3_requires_balloon():
    r = _run("case3_balloon")
    assert r.feasible is True
    assert r.pay_shape_used == "balloon"


def test_case4_tiered_minimums():
    r = _run("case4_tiers")
    assert r.feasible is True
    assert r.pay_shape_used == "staircase"
    payments = [row.creditor_payment_cents for row in r.schedule if row.creditor_payment_cents > 0]
    assert all(p >= 5000 for p in payments[6:])


# ---------------------------------------------------------------------------
# Exact sum: creditor payments must sum exactly to offer_total
# ---------------------------------------------------------------------------

def test_exact_sum_even():
    client, offer, rules = _make(even_pays=True, settlement_pct=0.5, creditor_balance=100000)
    r = evaluate_offer(client, offer, rules)
    assert r.feasible is True
    total = sum(row.creditor_payment_cents for row in r.schedule)
    assert total == offer_total_cents(offer)


def test_exact_sum_staircase():
    client, offer, rules = _make(settlement_pct=0.4, creditor_balance=60000, max_segments=2)
    r = evaluate_offer(client, offer, rules)
    if r.feasible:
        total = sum(row.creditor_payment_cents for row in r.schedule)
        assert total == offer_total_cents(offer)


def test_exact_sum_balloon():
    client, offer, rules = _make(
        balloon=True, settlement_pct=0.3, creditor_balance=60000,
        last_draft="2026-06-01",
    )
    r = evaluate_offer(client, offer, rules)
    if r.feasible:
        total = sum(row.creditor_payment_cents for row in r.schedule)
        assert total == offer_total_cents(offer)


# ---------------------------------------------------------------------------
# Same-day ordering: credit lands before debit on the same date
# ---------------------------------------------------------------------------

def test_same_day_credit_before_debit():
    """Draft lands on Jan 1 and fee is paid Jan 1 — balance must not go negative."""
    # Single draft on Jan1, single payment also on Jan1 (mid-month first_payment_date)
    client, offer, rules = _make(
        draft_amount=10000,
        first_draft="2026-01-01",
        last_draft="2026-01-01",
        creditor_balance=10000,
        settlement_pct=1.0,  # offer_total=10000
        first_payment="2026-01-01",
        max_terms=1,
        max_payments=1,
        min_payment=10000,
        max_token_pays=1,
        bank_fee=0,
        program_fee_pct=0.0,
        max_segments=1,
        even_pays=True,
    )
    r = evaluate_offer(client, offer, rules)
    assert r.feasible is True
    assert all(row.balance_cents >= 0 for row in r.schedule)


def test_balance_hits_exactly_zero():
    """The running balance should be able to land exactly at 0 (not fail as negative)."""
    r = _run("case1_feasible_even")
    assert r.feasible is True
    balances = [row.balance_cents for row in r.schedule]
    assert 0 in balances  # at least one row lands at exactly $0


# ---------------------------------------------------------------------------
# Token pays: at most max_token_pays payments may equal min_payment_cents
# ---------------------------------------------------------------------------

def test_token_pay_limit_respected():
    """With max_token_pays=2, only the first 2 payments can sit at min_payment_cents."""
    client, offer, rules = _make(
        draft_amount=20000,
        first_draft="2026-01-01",
        last_draft="2026-06-01",
        creditor_balance=100000,
        settlement_pct=0.4,  # offer_total=40000
        max_terms=6,
        max_payments=6,
        min_payment=2500,
        max_token_pays=2,
        max_segments=3,
        bank_fee=0,
        program_fee_pct=0.0,
    )
    r = evaluate_offer(client, offer, rules)
    if r.feasible:
        payments = [row.creditor_payment_cents for row in r.schedule if row.creditor_payment_cents > 0]
        at_min = sum(1 for p in payments if p == rules.min_payment_cents)
        assert at_min <= rules.max_token_pays


# ---------------------------------------------------------------------------
# Tier floors: payments at position >= tier threshold must meet tier minimum
# ---------------------------------------------------------------------------

def test_tier_floor_enforced():
    r = _run("case4_tiers")
    payments = [row.creditor_payment_cents for row in r.schedule if row.creditor_payment_cents > 0]
    # tier: from position 7, min = 5000
    for i, p in enumerate(payments):
        if i >= 6:  # 0-indexed position 6 = 1-based position 7
            assert p >= 5000, f"Payment {i+1} ({p}) below tier floor 5000"


def test_tier_floor_lower_positions_unaffected():
    """Positions before the tier threshold may use the base minimum."""
    r = _run("case4_tiers")
    payments = [row.creditor_payment_cents for row in r.schedule if row.creditor_payment_cents > 0]
    # positions 1-6 may be at 2500 (base min)
    for i, p in enumerate(payments[:6]):
        assert p >= 2500


# ---------------------------------------------------------------------------
# max_segments cap: staircase must not exceed max_segments distinct levels
# ---------------------------------------------------------------------------

def test_max_segments_cap():
    r = _run("case4_tiers")
    assert r.feasible is True
    payments = [row.creditor_payment_cents for row in r.schedule if row.creditor_payment_cents > 0]
    distinct = len(set(payments))
    client, offer, rules = load_case("cases/case4_tiers")
    assert distinct <= rules.max_segments


def test_max_segments_one_is_flat():
    """max_segments=1 forces a flat (single-level) payment schedule."""
    client, offer, rules = _make(
        draft_amount=20000,
        first_draft="2026-01-01",
        last_draft="2026-06-01",
        creditor_balance=120000,
        settlement_pct=0.5,  # offer_total=60000 = 6*10000
        even_pays=False,
        max_segments=1,
        max_terms=6,
        max_payments=6,
        min_payment=2500,
        max_token_pays=6,
        bank_fee=0,
        program_fee_pct=0.0,
    )
    r = evaluate_offer(client, offer, rules)
    if r.feasible:
        payments = [row.creditor_payment_cents for row in r.schedule if row.creditor_payment_cents > 0]
        assert len(set(payments)) == 1


# ---------------------------------------------------------------------------
# Horizon: nothing scheduled past last_draft_date
# ---------------------------------------------------------------------------

def test_horizon_respected():
    """All schedule rows must have date <= last_draft_date."""
    for case in ("case1_feasible_even", "case3_balloon", "case4_tiers"):
        client, offer, rules = load_case(f"cases/{case}")
        r = evaluate_offer(client, offer, rules)
        assert r.feasible is True
        for row in r.schedule:
            assert row.date <= client.last_draft_date, (
                f"{case}: row {row.date} past horizon {client.last_draft_date}"
            )


# ---------------------------------------------------------------------------
# Fee timing: program fee collected only on/after first_payment_date
# ---------------------------------------------------------------------------

def test_no_fee_before_first_payment():
    r = _run("case1_feasible_even")
    assert r.feasible is True
    client, offer, rules = load_case("cases/case1_feasible_even")
    first_pay = offer.first_payment_date
    for row in r.schedule:
        if row.date < first_pay:
            assert row.program_fee_cents == 0, (
                f"Fee of {row.program_fee_cents} collected before first payment date {first_pay}"
            )


def test_fee_fully_collected():
    """Total program fee in the schedule must equal program_fee_cents."""
    for case in ("case1_feasible_even", "case4_tiers"):
        client, offer, rules = load_case(f"cases/{case}")
        r = evaluate_offer(client, offer, rules)
        assert r.feasible is True
        total_fee = sum(row.program_fee_cents for row in r.schedule)
        expected = program_fee_cents(offer, rules)
        assert total_fee == expected, f"{case}: collected {total_fee}, expected {expected}"


# ---------------------------------------------------------------------------
# Non-decreasing payments
# ---------------------------------------------------------------------------

def test_payments_non_decreasing():
    for case in ("case1_feasible_even", "case3_balloon", "case4_tiers"):
        client, offer, rules = load_case(f"cases/{case}")
        r = evaluate_offer(client, offer, rules)
        assert r.feasible is True
        payments = [row.creditor_payment_cents for row in r.schedule if row.creditor_payment_cents > 0]
        for i in range(1, len(payments)):
            assert payments[i] >= payments[i - 1], (
                f"{case}: payment {i} ({payments[i]}) < payment {i-1} ({payments[i-1]})"
            )


# ---------------------------------------------------------------------------
# Bank fee: charged exactly on creditor-payment dates, not fee-only dates
# ---------------------------------------------------------------------------

def test_bank_fee_only_on_payment_dates():
    r = _run("case1_feasible_even")
    assert r.feasible is True
    client, offer, rules = load_case("cases/case1_feasible_even")
    for row in r.schedule:
        if row.creditor_payment_cents == 0:
            assert row.bank_fee_cents == 0, "Bank fee on fee-only date"
        if row.creditor_payment_cents > 0:
            assert row.bank_fee_cents == rules.bank_fee_cents


def test_bank_fee_on_all_creditor_payment_rows():
    r = _run("case4_tiers")
    client, offer, rules = load_case("cases/case4_tiers")
    for row in r.schedule:
        if row.creditor_payment_cents > 0:
            assert row.bank_fee_cents == rules.bank_fee_cents


# ---------------------------------------------------------------------------
# Part 2 guardrails
# ---------------------------------------------------------------------------

def test_lump_sum_within_guardrail_case2():
    r = _run("case2_infeasible_minima")
    client, offer, rules = load_case("cases/case2_infeasible_minima")
    guardrail = round(0.65 * offer_total_cents(offer))
    af = r.additional_funds
    assert af.lump_sum.amount_cents <= guardrail
    assert af.lump_sum.within_guardrail is True


def test_monthly_increment_within_guardrail_case2():
    r = _run("case2_infeasible_minima")
    client, offer, rules = load_case("cases/case2_infeasible_minima")
    af = r.additional_funds
    guardrail = max(10000, round(0.40 * client.draft_amount_cents))
    assert af.monthly_increment.amount_cents <= guardrail
    assert af.monthly_increment.within_guardrail is True


def test_lump_sum_makes_it_feasible():
    """Applying the reported lump sum should make the offer feasible."""
    from feasibility.models import load_case, LedgerEntry
    client, offer, rules = load_case("cases/case2_infeasible_minima")
    r = evaluate_offer(client, offer, rules)
    af = r.additional_funds
    lump = af.lump_sum

    # Inject the lump sum into the ledger as an extra credit
    new_entry = LedgerEntry(lump.date, lump.amount_cents, "credit")
    new_ledger = client.ledger + [new_entry]
    from dataclasses import replace
    client2 = Client(
        draft_amount_cents=client.draft_amount_cents,
        draft_day=client.draft_day,
        first_draft_date=client.first_draft_date,
        last_draft_date=client.last_draft_date,
        as_of_date=client.as_of_date,
        current_balance_cents=client.current_balance_cents,
        ledger=new_ledger,
    )
    r2 = evaluate_offer(client2, offer, rules)
    assert r2.feasible is True, "Lump sum reported but does not make offer feasible"


# ---------------------------------------------------------------------------
# Even pays: all payments must be equal (within the +1 remainder distribution)
# ---------------------------------------------------------------------------

def test_even_pays_all_equal_or_off_by_one():
    r = _run("case1_feasible_even")
    assert r.feasible is True
    payments = [row.creditor_payment_cents for row in r.schedule if row.creditor_payment_cents > 0]
    assert len(set(payments)) <= 2, "even_pays produced more than 2 distinct values"
    if len(set(payments)) == 2:
        lo, hi = min(payments), max(payments)
        assert hi - lo == 1, "even_pays: payments differ by more than 1"
        # higher amounts must come last (non-decreasing)
        seen_hi = False
        for p in payments:
            if p == hi:
                seen_hi = True
            if seen_hi:
                assert p == hi, "even_pays: lower payment after higher payment"


# ---------------------------------------------------------------------------
# Balloon: final payment absorbs remainder (largest payment is last)
# ---------------------------------------------------------------------------

def test_balloon_last_payment_is_largest():
    r = _run("case3_balloon")
    assert r.feasible is True
    payments = [row.creditor_payment_cents for row in r.schedule if row.creditor_payment_cents > 0]
    assert payments[-1] == max(payments), "Balloon: final payment is not the largest"


def test_balloon_earlier_payments_at_or_near_floor():
    """In a balloon schedule, all but the last should be near the floor minimum."""
    r = _run("case3_balloon")
    client, offer, rules = load_case("cases/case3_balloon")
    payments = [row.creditor_payment_cents for row in r.schedule if row.creditor_payment_cents > 0]
    # All non-balloon payments must satisfy floor constraints
    for i, p in enumerate(payments[:-1]):
        assert p >= rules.min_payment_cents, f"Pre-balloon payment {i+1} below min"
