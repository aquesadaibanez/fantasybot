"""Spending limits, enforced in the API client so every path goes through them.

- Nothing writes to the game unless FANTASYBOT_ALLOW_WRITES=1.
- A bid or buyout may never leave the balance, counting bids still pending,
  below FANTASYBOT_MIN_BALANCE (10,000,000 by default).
"""

import os

DEFAULT_MIN_BALANCE = 10_000_000


class LimitError(Exception):
    pass


def writes_allowed() -> bool:
    return os.environ.get("FANTASYBOT_ALLOW_WRITES") == "1"


def min_balance() -> int:
    raw = os.environ.get("FANTASYBOT_MIN_BALANCE")
    if not raw:
        return DEFAULT_MIN_BALANCE
    try:
        return int(raw.replace("_", ""))
    except ValueError:
        raise LimitError(f"FANTASYBOT_MIN_BALANCE is not a number: {raw!r}")


def pending_money(market, ignore_market_id=None) -> int:
    """Money already committed in live bids/offers. Fails closed on unknown shapes."""
    total = 0
    for el in market:
        if ignore_market_id is not None and str(el.get("id")) == str(ignore_market_id):
            continue
        for key in ("bid", "offer"):
            pending = el.get(key)
            if not pending:
                continue
            money = pending.get("money") if isinstance(pending, dict) else None
            if not isinstance(money, (int, float)):
                raise LimitError("Can't read the amount of a pending bid; not spending.")
            total += int(money)
    return total


def check_spend(amount, balance, pending):
    left = balance - pending - amount
    if left < min_balance():
        raise LimitError(
            f"Blocked: spending {amount:,} would leave {left:,} (pending bids "
            f"{pending:,}); the minimum balance is {min_balance():,}.")
