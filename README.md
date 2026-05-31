# Settlement Feasibility & Fee Engine — Take-home

Welcome, and thanks for taking the time. The full problem is in
[`ASSIGNMENT.md`](./ASSIGNMENT.md). This README is just orientation.

## The task in one line

Given a client's escrow account, a settlement offer, and a creditor's rules,
decide whether the offer is affordable (and schedule it, collecting our fee as
early as allowed) or — if not — compute the minimum extra funding needed.

## Setup

```bash
# 1. Clone the repo and enter the directory
git clone <repo-url>
cd retape_ai_takehome

# 2. Create and activate a virtual environment
python3 -m venv venv
source venv/bin/activate        # macOS / Linux
# venv\Scripts\activate         # Windows

# 3. Install dependencies
pip install -r requirements.txt
```

> Requires **Python 3.9+**. No external dependencies beyond `pytest`.

## Layout

```
retape_ai_takehome/
├── ASSIGNMENT.md            # full specification
├── feasibility/
│   ├── models.py            # data models, JSON loaders, date helpers
│   └── engine.py            # evaluate_offer implementation
├── cases/                   # four example cases
│   ├── case1_feasible_even
│   ├── case2_infeasible_minima
│   ├── case3_balloon
│   └── case4_tiers
├── tests/
│   ├── test_smoke.py        # scaffolding sanity tests
│   └── test_cases.py        # full test suite (32 tests)
├── run.py                   # CLI runner
└── requirements.txt
```

## Run

```bash
# Make sure the virtual environment is active first:
source venv/bin/activate

# Evaluate a single case (prints the Result as JSON)
python3 run.py cases/case1_feasible_even
python3 run.py cases/case2_infeasible_minima
python3 run.py cases/case3_balloon
python3 run.py cases/case4_tiers

# Run all tests
pytest -q                    # summary
pytest -v                    # verbose (shows each test name)
```

All 32 tests should pass.

---

## Implementation notes

### Approach

The engine is in `feasibility/engine.py`. High-level flow:

1. **Determine shape** from creditor flags (`even_pays`, `is_ballooning_allowed`).
2. **Build a candidate payment array** using the shape builder for each `k` from `max_k` down to 1.
3. **Distribute the program fee front-loaded**: on each cadence date (in order), collect as much fee as the remaining balance allows after the creditor payment and bank fee, subject to `fee >= 0` and `date >= first_payment_date`.
4. **Simulate the full ledger** date-by-date (credits before debits on the same day) and check that the running balance never goes negative.
5. If no `k` produces a feasible schedule, declare infeasible and binary-search for Part 2 minima.

### Payment shape interpretation

**Even (`even_pays = true`):** All payments are as equal as possible. `offer_total // k` goes to the first payments; the remainder (at most `k-1` cents) is distributed to the **last** payments, keeping the sequence non-decreasing. Chosen `k` is the largest that fits within the horizon and satisfies all floor constraints.

**Balloon (`is_ballooning_allowed = true`):** Payments 1 through `k-1` are set to their per-position floor (base min capped by tier and token-pay rules). The final payment absorbs the remaining balance. This minimises early creditor outflows, maximising the window for front-loading the program fee. `k` is chosen as the largest that keeps all dates within the horizon.

**Staircase (neither flag set):** The schedule uses at most `max_segments` distinct payment levels. The builder enumerates every possible 2-segment split point `j` (j payments at level₁, `k-j` at level₂) and picks the candidate that (a) minimises `level₁` (to leave the most room for early fee collection) and then (b) maximises `j` (more cheap payments early). For a given split, `level₁ = max(floors[0..j-1])` and `level₂` is solved from the exact-sum constraint. When `offer_total` is not evenly divisible by `k-j`, the remainder is distributed as `+1` onto the last few payments in segment 2 (still non-decreasing). Candidates violating `max_segments`, non-decreasing, or floor constraints are discarded. The pattern naturally produces staircases that step up once, consistent with the front-loading objective.

**Token pays / tiers interaction with balloon:** In the balloon shape, the pre-balloon payments sit at their per-position floors. If the first `max_token_pays` positions all have floor equal to `min_payment_cents`, they are token pays. A tier that activates at position `p` raises the floor for that and all later positions — including the pre-balloon positions if they fall on or after `p`. The balloon payment itself is typically far above `min_payment_cents`, so it never counts as a token pay and the token-pay rule does not constrain it.

### Assumptions

- **`current_balance_cents` on the client** is taken as the SDA balance as of `as_of_date`. Ledger entries dated strictly after `as_of_date` are the modifiable future.
- **Program fee is distributed only across creditor-payment dates** (not on fee-only dates), because the worked micro-example in the spec shows fee collected on the same dates as creditor payments. Adding separate fee-only dates would increase the implementation surface without a clear benefit given the objective.
- **`k` selection**: for even and balloon shapes, `k = max_k` (largest allowed) is tried first; a larger `k` means more cadence dates and more total drafts available, making feasibility more likely.
- **Lump sum placement**: the earliest future draft date is used, since an earlier credit is weakly more useful than a later one for any given amount.
- **Offer field name**: the offer JSON field is `current_balance_cents` (per the provided loader). The spec renamed it to `creditor_balance_cents` but the loader uses `current_balance_cents`; no change was made to the loader.

### Known edge cases / limitations

- **Non-divisible staircase with `max_segments > 2`**: the current builder only explicitly tries 2-segment splits. For `max_segments >= 3`, a 2-segment schedule will always satisfy `max_segments`, so no 3-segment schedule is attempted. This is conservative but correct per the spec ("at most `max_segments` distinct levels").
- **Multiple valid schedules**: the spec says "many schedules can be valid." The engine returns the first feasible one it finds (largest `k` first, lowest `level₁` staircase). A different valid schedule may exist; the tests check properties, not the specific schedule.
- **Binary search upper bound for Part 2**: the upper bound is `2 × offer_total`, which is always sufficient (adding more than the offer total as a lump sum or increment would trivially make the offer affordable).
- **Fee-only dates**: the engine does not currently schedule standalone fee-only cadence dates beyond the creditor payment dates. If the program fee cannot be fully collected within the creditor-payment cadence (e.g., because each payment month leaves no surplus), the schedule is declared infeasible. In practice, any feasible schedule has surplus to collect fee from.
