"""Candidate implementation — evaluate_offer."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date
from typing import Optional

from feasibility.models import (
    Client,
    CreditorRules,
    Offer,
    default_first_payment_date,
    monthly_payment_dates,
    offer_total_cents,
    program_fee_cents,
)


# ---------------------------------------------------------------------------
# Output shapes
# ---------------------------------------------------------------------------

@dataclass
class ScheduleRow:
    date: date
    creditor_payment_cents: int
    program_fee_cents: int
    bank_fee_cents: int
    balance_cents: int


@dataclass
class FundsOption:
    amount_cents: int
    within_guardrail: bool
    reason: str
    date: date | None = None
    num_drafts: int | None = None


@dataclass
class AdditionalFunds:
    lump_sum: FundsOption
    monthly_increment: FundsOption


@dataclass
class Result:
    feasible: bool
    pay_shape_used: str | None = None
    schedule: list[ScheduleRow] | None = None
    additional_funds: AdditionalFunds | None = None

    def to_dict(self) -> dict:
        out: dict = {"feasible": self.feasible, "pay_shape_used": self.pay_shape_used}
        out["schedule"] = (
            [
                {
                    "date": r.date.isoformat(),
                    "creditor_payment_cents": r.creditor_payment_cents,
                    "program_fee_cents": r.program_fee_cents,
                    "bank_fee_cents": r.bank_fee_cents,
                    "balance_cents": r.balance_cents,
                }
                for r in self.schedule
            ]
            if self.schedule is not None
            else None
        )
        if self.additional_funds is None:
            out["additional_funds"] = None
        else:
            def opt(o: FundsOption) -> dict:
                d = {
                    "amount_cents": o.amount_cents,
                    "within_guardrail": o.within_guardrail,
                    "reason": o.reason,
                }
                if o.date is not None:
                    d["date"] = o.date.isoformat()
                if o.num_drafts is not None:
                    d["num_drafts"] = o.num_drafts
                return d

            out["additional_funds"] = {
                "lump_sum": opt(self.additional_funds.lump_sum),
                "monthly_increment": opt(self.additional_funds.monthly_increment),
            }
        return out


# ---------------------------------------------------------------------------
# Money helpers
# ---------------------------------------------------------------------------

def round_half_up(x: float) -> int:
    """Round-half-up (always away from zero on .5)."""
    import math
    if x >= 0:
        return math.floor(x + 0.5)
    else:
        return math.ceil(x - 0.5)


# ---------------------------------------------------------------------------
# Floor per payment position (1-based)
# ---------------------------------------------------------------------------

def payment_floor(pos: int, rules: CreditorRules, token_pays_used: int) -> int:
    """Return the minimum allowed creditor payment at position `pos` (1-based).

    Floor = max(base_min, tier_min).
    If token_pays_used >= max_token_pays, must strictly exceed base min,
    so floor becomes base_min + 1 (unless tier already higher).
    """
    base = rules.min_payment_cents

    # tier step-up
    tier_min = 0
    for (from_pos, min_c) in rules.min_payment_tiers:
        if pos >= from_pos:
            tier_min = max(tier_min, min_c)

    floor = max(base, tier_min)

    # token-pay rule: if we've used up all token pays, must exceed base min
    if token_pays_used >= rules.max_token_pays and floor <= base:
        floor = base + 1

    return floor


# ---------------------------------------------------------------------------
# Ledger simulation
# ---------------------------------------------------------------------------

def simulate(
    client: Client,
    payment_dates: list[date],
    creditor_payments: list[int],
    fee_schedule: list[tuple[date, int]],  # [(date, fee_cents)]
    rules: CreditorRules,
    extra_credits: list[tuple[date, int]] | None = None,
) -> tuple[bool, list[ScheduleRow]]:
    """Simulate the SDA ledger. Returns (feasible, schedule_rows).

    extra_credits: additional (date, amount) credits injected for Part-2 search.
    """
    horizon = client.last_draft_date

    # Build a daily event map: date -> (total_credits, total_debits)
    credits: dict[date, int] = defaultdict(int)
    debits: dict[date, int] = defaultdict(int)

    # Committed ledger entries dated AFTER as_of_date
    for entry in client.ledger:
        if entry.date > client.as_of_date:
            if entry.type == "credit":
                credits[entry.date] += entry.amount_cents
            else:
                debits[entry.date] += entry.amount_cents

    # Extra injected credits (Part 2)
    if extra_credits:
        for (d, amt) in extra_credits:
            credits[d] += amt

    # Fee schedule
    fee_map: dict[date, int] = defaultdict(int)
    for (d, fee) in fee_schedule:
        fee_map[d] += fee

    # Creditor payments + bank fees
    creditor_map: dict[date, int] = defaultdict(int)
    bank_map: dict[date, int] = defaultdict(int)
    for d, amt in zip(payment_dates, creditor_payments):
        creditor_map[d] += amt
        bank_map[d] += rules.bank_fee_cents

    # All relevant dates
    all_dates = sorted(
        set(credits) | set(debits) | set(fee_map) | set(creditor_map)
    )

    balance = client.current_balance_cents
    feasible = True

    # Build schedule rows indexed by payment date
    row_map: dict[date, ScheduleRow] = {}

    for d in all_dates:
        if d > horizon:
            feasible = False
            break
        # credits first, then debits
        balance += credits.get(d, 0)
        cred = creditor_map.get(d, 0)
        fee = fee_map.get(d, 0)
        bank = bank_map.get(d, 0)
        deb = debits.get(d, 0)
        balance -= deb + fee + cred + bank
        if balance < 0:
            feasible = False

        # Only emit rows for cadence dates (where we have creditor payment or fee)
        if cred > 0 or fee > 0:
            row_map[d] = ScheduleRow(
                date=d,
                creditor_payment_cents=cred,
                program_fee_cents=fee,
                bank_fee_cents=bank,
                balance_cents=balance,
            )

    rows = [row_map[d] for d in sorted(row_map)]
    return feasible, rows


# ---------------------------------------------------------------------------
# Payment shape builders
# ---------------------------------------------------------------------------

def build_even_payments(offer_total: int, k: int, rules: CreditorRules) -> list[int] | None:
    """Build k equal payments summing to offer_total.
    Remainder goes to the latest payments (non-decreasing).
    Returns None if any payment would be below floor.
    """
    base = offer_total // k
    remainder = offer_total - base * k
    # last `remainder` payments get base+1
    payments = [base] * k
    for i in range(k - remainder, k):
        payments[i] = base + 1

    # validate floors
    token_used = 0
    for i, p in enumerate(payments):
        pos = i + 1
        fl = payment_floor(pos, rules, token_used)
        if p < fl:
            return None
        if p == rules.min_payment_cents:
            token_used += 1
    return payments


def build_balloon_payments(offer_total: int, k: int, rules: CreditorRules) -> list[int] | None:
    """Balloon: first k-1 payments at floor, last payment absorbs remainder.
    Returns None if any constraint is violated.
    """
    payments = []
    token_used = 0
    running = 0
    for i in range(k - 1):
        pos = i + 1
        fl = payment_floor(pos, rules, token_used)
        payments.append(fl)
        running += fl
        if fl == rules.min_payment_cents:
            token_used += 1

    balloon = offer_total - running
    # balloon must be >= floor at position k and >= last payment (non-decreasing)
    last = payments[-1] if payments else 0
    pos_k = k
    token_at_k = min(token_used, rules.max_token_pays)  # balloon is large, won't be token
    fl_k = payment_floor(pos_k, rules, token_at_k)
    if balloon < max(fl_k, last):
        return None
    payments.append(balloon)
    return payments


def _validate_payments(payments: list[int], rules: CreditorRules) -> bool:
    """Check non-decreasing and floor constraints."""
    if not all(payments[i] <= payments[i + 1] for i in range(len(payments) - 1)):
        return False
    tu = 0
    for i, p in enumerate(payments):
        fl = payment_floor(i + 1, rules, tu)
        if p < fl:
            return False
        if p == rules.min_payment_cents:
            tu += 1
    return True


def build_staircase_payments(offer_total: int, k: int, rules: CreditorRules) -> list[int] | None:
    """Staircase: at most max_segments distinct payment levels.

    Objective: keep early payments as low as possible (front-load fee).
    Strategy: enumerate split points for 2-segment schedules (or 1 if max_segments==1).
    For each split j (j payments in segment 1, k-j in segment 2):
      level1 = max(floors[0..j-1])  — minimum valid for segment 1
      level2 = (offer_total - j*level1) / (k-j)  — solve for segment 2

    Pick the candidate that minimises level1 first, then maximises j (most cheap payments).
    """
    # Compute per-position floors
    floors: list[int] = []
    tu = 0
    for i in range(k):
        fl = payment_floor(i + 1, rules, tu)
        floors.append(fl)
        if fl == rules.min_payment_cents:
            tu += 1

    if sum(floors) > offer_total:
        return None

    best: list[int] | None = None
    best_score: tuple | None = None  # (level1, -j) — minimise level1, maximise j

    for j in range(k, 0, -1):
        n2 = k - j

        if n2 == 0:
            # Single segment: all equal
            if offer_total % k != 0:
                continue
            level = offer_total // k
            if level < max(floors):
                continue
            candidate = [level] * k
            if not _validate_payments(candidate, rules):
                continue
            if len(set(candidate)) > rules.max_segments:
                continue
            score = (level, -j)
            if best_score is None or score < best_score:
                best = candidate
                best_score = score
            continue

        level1_min = max(floors[:j])
        level2_min = max(floors[j:])
        level1 = level1_min
        rem = offer_total - j * level1

        if rem <= 0:
            continue

        if rem % n2 == 0:
            level2 = rem // n2
            level2 = max(level2, level2_min, level1)
            # Rebalance level1 given level2
            rem1 = offer_total - n2 * level2
            if rem1 < 0 or rem1 % j != 0:
                continue
            level1 = rem1 // j
            if level1 < level1_min:
                continue
            candidate = [level1] * j + [level2] * n2
        else:
            # Distribute remainder across last payments in segment 2
            level2_base = rem // n2
            r = rem - level2_base * n2  # r payments at level2_base+1
            level2_base = max(level2_base, level2_min, level1)
            candidate = [level1] * j + [level2_base] * (n2 - r) + [level2_base + 1] * r

        if sum(candidate) != offer_total:
            continue
        if not _validate_payments(candidate, rules):
            continue
        if len(set(candidate)) > rules.max_segments:
            continue

        score = (candidate[0], -j)
        if best_score is None or score < best_score:
            best = candidate
            best_score = score

    return best


# ---------------------------------------------------------------------------
# Fee distribution (front-loaded)
# ---------------------------------------------------------------------------

def distribute_fee_frontloaded(
    total_fee: int,
    payment_dates: list[date],
    cadence_dates: list[date],  # all cadence dates (payment + fee-only)
    first_payment_date: date,
    horizon: date,
    initial_balance: int,
    credits_by_date: dict[date, int],
    debits_by_date: dict[date, int],
    creditor_by_date: dict[date, int],
    bank_by_date: dict[date, int],
) -> dict[date, int]:
    """Distribute program fee across cadence dates, as front-loaded as possible.

    Constraint: no fee before first_payment_date; fully collected by horizon.
    Strategy: on each cadence date, collect as much fee as the balance allows
    (after creditor payment and bank fee, leaving balance >= 0).
    """
    fee_collected: dict[date, int] = defaultdict(int)
    remaining_fee = total_fee
    balance = initial_balance

    all_dates = sorted(set(credits_by_date) | set(debits_by_date) | set(creditor_by_date) | set(cadence_dates))

    for d in all_dates:
        if d > horizon:
            break
        balance += credits_by_date.get(d, 0)
        balance -= debits_by_date.get(d, 0)
        balance -= creditor_by_date.get(d, 0)
        balance -= bank_by_date.get(d, 0)

        if d >= first_payment_date and remaining_fee > 0 and d in set(cadence_dates):
            collectible = min(remaining_fee, balance)
            if collectible > 0:
                fee_collected[d] = collectible
                balance -= collectible
                remaining_fee -= collectible

    return fee_collected


# ---------------------------------------------------------------------------
# Core feasibility check
# ---------------------------------------------------------------------------

def _future_drafts(client: Client) -> list[tuple[date, int]]:
    """Return all draft credits dated after as_of_date."""
    result = []
    for entry in client.ledger:
        if entry.date > client.as_of_date and entry.type == "credit":
            result.append((entry.date, entry.amount_cents))
    return sorted(result)


def _try_schedule(
    client: Client,
    offer: Offer,
    rules: CreditorRules,
    payments: list[int],
    pay_dates: list[date],
    shape: str,
    extra_credits: list[tuple[date, int]] | None = None,
) -> Result | None:
    """Try to build a feasible schedule with the given payments.
    Returns Result if feasible, None otherwise.
    """
    horizon = client.last_draft_date
    total_fee = program_fee_cents(offer, rules)
    first_pay_date = pay_dates[0]

    # Build event maps from ledger (future entries only)
    credits_map: dict[date, int] = defaultdict(int)
    debits_map: dict[date, int] = defaultdict(int)
    for entry in client.ledger:
        if entry.date > client.as_of_date:
            if entry.type == "credit":
                credits_map[entry.date] += entry.amount_cents
            else:
                debits_map[entry.date] += entry.amount_cents

    if extra_credits:
        for (d, amt) in extra_credits:
            credits_map[d] += amt

    creditor_map: dict[date, int] = defaultdict(int)
    bank_map: dict[date, int] = defaultdict(int)
    for d, amt in zip(pay_dates, payments):
        creditor_map[d] += amt
        bank_map[d] += rules.bank_fee_cents

    # Cadence dates: all payment dates (fee-only dates are handled separately)
    # We need to figure out which cadence dates exist for fee collection.
    # Fee can be on payment dates and also on extra cadence dates up to horizon.
    # We'll use only payment dates for fee collection (simplest valid approach).
    cadence_dates = list(pay_dates)

    # Distribute fee front-loaded
    fee_map = distribute_fee_frontloaded(
        total_fee=total_fee,
        payment_dates=pay_dates,
        cadence_dates=cadence_dates,
        first_payment_date=first_pay_date,
        horizon=horizon,
        initial_balance=client.current_balance_cents,
        credits_by_date=credits_map,
        debits_by_date=debits_map,
        creditor_by_date=creditor_map,
        bank_by_date=bank_map,
    )

    if sum(fee_map.values()) < total_fee:
        # Can't collect full fee — infeasible
        return None

    # Now simulate full ledger
    feasible, rows = simulate(
        client=client,
        payment_dates=pay_dates,
        creditor_payments=payments,
        fee_schedule=list(fee_map.items()),
        rules=rules,
        extra_credits=extra_credits,
    )

    if not feasible:
        return None

    return Result(feasible=True, pay_shape_used=shape, schedule=rows)


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def evaluate_offer(client: Client, offer: Offer, rules: CreditorRules) -> Result:
    """Evaluate a single offer. See ASSIGNMENT.md for full spec."""

    horizon = client.last_draft_date
    first_pay = offer.first_payment_date or default_first_payment_date(client)
    total = offer_total_cents(offer)
    max_k = min(rules.max_payments, rules.max_terms)

    # Determine shape
    if rules.even_pays:
        shape = "even"
        result = _try_even(client, offer, rules, first_pay, horizon, total, max_k)
    elif rules.is_ballooning_allowed:
        shape = "balloon"
        result = _try_balloon(client, offer, rules, first_pay, horizon, total, max_k)
    else:
        shape = "staircase"
        result = _try_staircase(client, offer, rules, first_pay, horizon, total, max_k)

    if result is not None:
        return result

    # Infeasible — compute Part 2 minima
    return _compute_infeasible(client, offer, rules, first_pay, horizon, total, max_k, shape)


def _try_even(client, offer, rules, first_pay, horizon, total, max_k):
    # Try each k from max down to 1 (more k = more drafts = more likely feasible,
    # but objective wants fee front-loaded — more terms = more room early).
    # Actually for even pays, try all k and return first feasible.
    for k in range(max_k, 0, -1):
        dates = monthly_payment_dates(first_pay, k)
        if dates[-1] > horizon:
            continue
        payments = build_even_payments(total, k, rules)
        if payments is None:
            continue
        r = _try_schedule(client, offer, rules, payments, dates, "even")
        if r is not None:
            return r
    return None


def _try_balloon(client, offer, rules, first_pay, horizon, total, max_k):
    # More terms = more room = better; try from max_k down
    for k in range(max_k, 0, -1):
        dates = monthly_payment_dates(first_pay, k)
        if dates[-1] > horizon:
            continue
        payments = build_balloon_payments(total, k, rules)
        if payments is None:
            continue
        r = _try_schedule(client, offer, rules, payments, dates, "balloon")
        if r is not None:
            return r
    return None


def _try_staircase(client, offer, rules, first_pay, horizon, total, max_k):
    for k in range(max_k, 0, -1):
        dates = monthly_payment_dates(first_pay, k)
        if dates[-1] > horizon:
            continue
        payments = build_staircase_payments(total, k, rules)
        if payments is None:
            continue
        r = _try_schedule(client, offer, rules, payments, dates, "staircase")
        if r is not None:
            return r
    return None


# ---------------------------------------------------------------------------
# Part 2 — infeasibility minima
# ---------------------------------------------------------------------------

def _feasible_with_extra(
    client, offer, rules, first_pay, horizon, total, max_k, shape,
    extra_credits: list[tuple[date, int]],
) -> bool:
    if rules.even_pays:
        fn = _try_even
    elif rules.is_ballooning_allowed:
        fn = _try_balloon
    else:
        fn = _try_staircase

    # Temporarily inject extra credits by passing them through _try_schedule
    # We need to patch each shape builder to accept extra_credits.
    # Simplest: duplicate shape logic passing extra_credits.
    for k in range(max_k, 0, -1):
        dates = monthly_payment_dates(first_pay, k)
        if dates[-1] > horizon:
            continue
        if rules.even_pays:
            payments = build_even_payments(total, k, rules)
        elif rules.is_ballooning_allowed:
            payments = build_balloon_payments(total, k, rules)
        else:
            payments = build_staircase_payments(total, k, rules)
        if payments is None:
            continue
        r = _try_schedule(client, offer, rules, payments, dates, shape, extra_credits=extra_credits)
        if r is not None:
            return True
    return False


def _compute_infeasible(client, offer, rules, first_pay, horizon, total, max_k, shape):
    # Future draft dates
    future_drafts = _future_drafts(client)
    n_drafts = len(future_drafts)

    # --- Lump sum ---
    # Earliest useful date: first draft date after as_of_date (or first_pay)
    lump_date = future_drafts[0][0] if future_drafts else first_pay

    lo, hi = 0, total * 2
    while lo < hi:
        mid = (lo + hi) // 2
        if mid == 0:
            lo = 1
            continue
        if _feasible_with_extra(client, offer, rules, first_pay, horizon, total, max_k, shape,
                                  [(lump_date, mid)]):
            hi = mid
        else:
            lo = mid + 1

    lump_amount = hi
    lump_guardrail_max = round_half_up(0.65 * total)
    lump_within = lump_amount <= lump_guardrail_max
    lump_reason = "" if lump_within else f"Exceeds 65% of offer total ({lump_guardrail_max})"

    lump = FundsOption(
        amount_cents=lump_amount,
        within_guardrail=lump_within,
        reason=lump_reason,
        date=lump_date,
    )

    # --- Monthly increment ---
    if n_drafts == 0:
        inc_amount = 0
        inc_within = True
        inc_reason = "No future drafts"
    else:
        lo2, hi2 = 0, total * 2
        while lo2 < hi2:
            mid2 = (lo2 + hi2) // 2
            extra = [(d, mid2) for (d, _) in future_drafts]
            if _feasible_with_extra(client, offer, rules, first_pay, horizon, total, max_k, shape, extra):
                hi2 = mid2
            else:
                lo2 = mid2 + 1
        inc_amount = hi2
        inc_guardrail_max = max(10000, round_half_up(0.40 * client.draft_amount_cents))
        inc_within = inc_amount <= inc_guardrail_max
        inc_reason = "" if inc_within else f"Exceeds guardrail max ({inc_guardrail_max})"

    monthly = FundsOption(
        amount_cents=inc_amount,
        within_guardrail=inc_within,
        reason=inc_reason,
        num_drafts=n_drafts,
    )

    return Result(
        feasible=False,
        pay_shape_used=None,
        schedule=None,
        additional_funds=AdditionalFunds(lump_sum=lump, monthly_increment=monthly),
    )
