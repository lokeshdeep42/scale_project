"""Hard spending cap for paid external calls (Sarvam clause reading and the Hindi reader).

The live demo takes uploads from anyone, so the cap sits in front of every paid call and is kept in SQLite: a restart, a
second worker or a burst of uploads cannot get past it.  When it is reached the call is simply not made; the claim still
finishes, because nothing that decides an amount depends on these services.
"""
from __future__ import annotations

import time

from .store import Store

SAFETY = 2.0      # every call is counted at twice the list price: covers GST and a price rise (intro prices end in Dec 2026)


class CapReached(Exception):
    pass


class SpendCap:
    def __init__(self, store: Store, daily_inr: float, total_inr: float):
        self.store, self.daily, self.total = store, daily_inr, total_inr

    @staticmethod
    def _day() -> str:
        return time.strftime("%Y-%m-%d", time.gmtime())

    def reserve(self, list_inr: float) -> None:
        """Book the worst-case price before the call, or raise.  A call that then fails stays booked (it may be billed)."""
        if not self.store.reserve_spend(self._day(), list_inr * SAFETY, self.daily, self.total):
            raise CapReached("spending cap reached")

    def settle(self, reserved_inr: float, actual_inr: float) -> None:
        """Replace the worst case by what the call really used."""
        self.store.adjust_spend(self._day(), (actual_inr - reserved_inr) * SAFETY)

    def summary(self) -> dict:
        today, total, calls = self.store.spend(self._day())
        return {"today_inr": round(today, 3), "total_inr": round(total, 3), "calls": calls, "daily_cap_inr": self.daily,
                "total_cap_inr": self.total, "counted_at": f"{SAFETY:g}x list price"}
