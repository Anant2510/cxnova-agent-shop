"""A cap in money on what one run spends on model calls.

Tokens are what a provider counts and money is what somebody pays, so a limit people can reason about is a limit in
money. Two caps meet in a run:

  the run's own      `limits.spend_per_run` in a customer's policy, and `llm.spend_per_run` (CAF_SPEND_PER_RUN) for
                     every run on this server; the lower one holds
  the month's rest   what is left of the account's `limits.spend_per_month` when the run starts

The model client asks before every call (`check`), and a call is refused once the run has spent either. What that
means precisely: the call that takes a run past its cap is its last, so a cap is kept to within one call and its
repair attempt (and the calls already under way in parallel steps). A refused call is a failed model call like any
other: an agent that has a method of its own falls back on it and says so, a step that needs the model fails, and
the run's result names the cap as the reason. Nothing is billed for a refused call.

Two things a cap cannot see. A model the price table (`llm.pricing`) does not know has no cost to count, so a run on
it is not capped: its result says `unpriced`. And the figures are this layer's own arithmetic from the tokens a
provider reports, at the prices in the table; the provider's invoice is the provider's.
"""

from __future__ import annotations

from typing import Any

from .pricing import money


class Budget:
    """What one run may still spend, in the price table's currency."""

    def __init__(self, *, per_run: float | None = None, month_left: float | None = None, month_cap: float | None = None,
                 currency: str = "USD", spent_before: float = 0.0) -> None:
        self.per_run = float(per_run) if per_run is not None and float(per_run) > 0 else None
        self.month_left = max(0.0, float(month_left)) if month_left is not None else None
        self.month_cap = float(month_cap) if month_cap is not None else None
        self.currency = currency
        self.spent_before = max(0.0, float(spent_before or 0.0))   # what this run spent before this client took it up (a resumed run)

    @property
    def capped(self) -> bool:
        return self.per_run is not None or self.month_left is not None

    def refusal(self, spent: float) -> str | None:
        """Why the next call is not made, given what this client has spent so far; None when it may be made."""
        spent = max(0.0, float(spent or 0.0))
        run = self.spent_before + spent
        if self.per_run is not None and run >= self.per_run:
            return (f"this run has spent {money(run, self.currency)} on model calls and its cap is {money(self.per_run, self.currency)} "
                    f"(spend_per_run): no further model call is made")
        if self.month_left is not None and spent >= self.month_left:   # the month's rest was taken when this client started
            cap = f" of {money(self.month_cap, self.currency)}" if self.month_cap is not None else ""
            return f"the account's spend cap for this month{cap} is reached (limits.spend_per_month): no further model call is made"
        return None

    def check(self, spent: float) -> None:
        """Raise `SpendCapReached` when the run has spent a cap."""
        why = self.refusal(spent)
        if why:
            from .llm import SpendCapReached   # the client imports nothing from here: no circle

            raise SpendCapReached(why)

    def describe(self) -> dict[str, Any]:
        return {"spend_per_run": self.per_run, "month_left": self.month_left, "month_cap": self.month_cap, "currency": self.currency}


def lowest(*caps: float | None) -> float | None:
    """The lowest of the caps that are set."""
    known = [float(c) for c in caps if c is not None and float(c) > 0]
    return min(known) if known else None


__all__ = ["Budget", "lowest"]
