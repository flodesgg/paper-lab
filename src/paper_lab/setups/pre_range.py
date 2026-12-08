"""Pre-session range breakout (e.g. the Asian range broken at the London open).

Rules (pre-registered in EXP-002 before any result was seen):
  * Range = high/low of the bars that START between ``range_start`` (session time zone, on the
    session day) and the session open. For London 00:00-08:00 Europe/London is 01:00-09:00 in
    Denmark: the Asian session. If ``range_start`` is after the open time, the range starts on
    the previous calendar day.
  * Completeness: at least ``min_range_coverage`` of the expected bars must be present,
    otherwise the day is skipped (fail safe: a range built from holes is not the real range).
  * Day filter: range height / ATR (``atr_days`` complete daily bars before today) inside
    ``[min_range_atr, max_range_atr]``, both inclusive.
  * Breakout = a session bar CLOSES strictly above the range high (long) or strictly below the
    range low (short). Touching the level or a wick through it is not a breakout.
  * Entry: market at the open of the next bar. Stop: range high minus ``stop_fraction`` x range
    height for longs (1.0 = the opposite side), mirrored for shorts. Target = k x risk.
  * After an accepted signal the setup is disarmed until a bar closes back inside the range.
  * The range uses only bars that started before the session open (``DayContext.history``),
    so it is fully known before the first session bar: no look-ahead.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
from pydantic import Field, model_validator

from paper_lab.data.bars import interval_minutes
from paper_lab.data.daily import atr_before
from paper_lab.setups.base import (
    DayContext,
    DayState,
    Reject,
    Setup,
    SetupParams,
    Side,
    Signal,
    Skip,
)
from paper_lab.setups.registry import register

RATIO_TOL = 1e-9


class PreRangeParams(SetupParams):
    range_start: time  # session time zone
    min_range_coverage: float = Field(gt=0, le=1.0)
    stop_fraction: float = Field(gt=0, le=2.0)
    min_range_atr: float = Field(ge=0)
    max_range_atr: float = Field(gt=0)
    atr_days: int = Field(ge=2, le=100)

    @model_validator(mode="after")
    def _ranges(self) -> PreRangeParams:
        if self.min_range_atr > self.max_range_atr:
            raise ValueError("min_range_atr must be <= max_range_atr")
        return self


@dataclass
class PreRangeState(DayState):
    atr: float = 0.0
    high: float = 0.0
    low: float = 0.0
    armed: bool = True


@register
class PreSessionRangeBreakout(Setup[PreRangeState]):
    name = "pre_range"
    params_model = PreRangeParams
    params: PreRangeParams

    def range_window(self, ctx: DayContext) -> tuple[pd.Timestamp, pd.Timestamp]:
        """[start, open) in UTC."""
        tz = ZoneInfo(ctx.tz)
        open_local = ctx.window.open_utc.tz_convert(tz)
        start_day = (
            ctx.day if self.params.range_start < open_local.time() else ctx.day - timedelta(1)
        )
        start = pd.Timestamp(datetime.combine(start_day, self.params.range_start, tzinfo=tz))
        return start.tz_convert("UTC"), ctx.window.open_utc

    def start_day(self, ctx: DayContext) -> PreRangeState | Skip:
        p = self.params
        atr = atr_before(ctx.daily, ctx.day, p.atr_days)
        if atr is None or atr <= 0:
            return Skip(f"insufficient daily history for ATR({p.atr_days})")
        start, end = self.range_window(ctx)
        h = ctx.history
        rng = h[(h.index >= start) & (h.index < end)]
        expected = int((end - start) / pd.Timedelta(minutes=interval_minutes(self.interval)))
        coverage = len(rng) / expected if expected else 0.0
        if coverage + RATIO_TOL < p.min_range_coverage:
            return Skip(f"incomplete pre-session range: {len(rng)}/{expected} bars")
        hi, lo = float(rng["high"].max()), float(rng["low"].min())
        ratio = (hi - lo) / atr
        info = {
            "atr": atr,
            "range_high": hi,
            "range_low": lo,
            "range": hi - lo,
            "range_atr": ratio,
            "coverage": coverage,
        }
        if ratio < p.min_range_atr - RATIO_TOL:
            return Skip(f"range too narrow: {ratio:.3f} ATR < {p.min_range_atr}")
        if ratio > p.max_range_atr + RATIO_TOL:
            return Skip(f"range too wide: {ratio:.3f} ATR > {p.max_range_atr}")
        return PreRangeState(atr=atr, high=hi, low=lo, info=info)

    def on_bar(
        self, ctx: DayContext, state: PreRangeState, seen: pd.DataFrame
    ) -> Signal | Reject | Skip | None:
        p = self.params
        close = float(seen["close"].iloc[-1])
        hi, lo = state.high, state.low
        if not state.armed:
            if lo <= close <= hi:
                state.armed = True
            return None
        side: Side
        if close > hi:
            side, stop = "long", hi - p.stop_fraction * (hi - lo)
        elif close < lo:
            side, stop = "short", lo + p.stop_fraction * (hi - lo)
        else:
            return None
        info = {
            "range_high": hi,
            "range_low": lo,
            "range_atr": state.info["range_atr"],
            "atr": state.atr,
        }
        return self.make_signal(
            ctx, seen, side, stop, f"close beyond pre-session range ({side})", info
        )

    def on_accept(self, state: PreRangeState, signal: Signal) -> None:
        state.armed = False
