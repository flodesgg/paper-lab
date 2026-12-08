"""Pre-session range breakout (EXP-002): hand-built London days with known outcomes.

Day 2026-10-15 (Thu). London session 08:00-11:00 Europe/London; range 00:00-08:00 London.
ATR = 10.0. Range bars flat at 100 +/- 1 -> high 101, low 99, height 2 = 0.20 ATR.
Params pinned here (not read from the config) so a registered change cannot silently move them.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
from conftest import REPO
from scenario import daily

from paper_lab.calendar.sessions import session_window, trading_days
from paper_lab.config import SetupConfig, load_config
from paper_lab.data.bars import INDEX_NAME
from paper_lab.execution.fills import simulate_trade
from paper_lab.setups.base import DayContext
from paper_lab.setups.registry import build_setup

LDN = ZoneInfo("Europe/London")
DAY = date(2026, 10, 15)
CFG, _ = load_config(REPO / "configs" / "london.yaml")
P = {
    "range_start": "00:00",
    "min_range_coverage": 0.9,
    "k": 2.0,
    "stop_fraction": 1.0,
    "min_range_atr": 0.15,
    "max_range_atr": 0.80,
    "atr_days": 14,
    "last_entry": "10:30",
    "max_signals_per_day": 1,
}


def ts(day: date, hhmm: str) -> pd.Timestamp:
    h, m = map(int, hhmm.split(":"))
    return pd.Timestamp(datetime.combine(day, time(h, m), tzinfo=LDN)).tz_convert("UTC")


def frame(rows: list[tuple[pd.Timestamp, float, float, float, float]]) -> pd.DataFrame:
    df = pd.DataFrame(
        {
            "open": [r[1] for r in rows],
            "high": [r[2] for r in rows],
            "low": [r[3] for r in rows],
            "close": [r[4] for r in rows],
            "volume": 100,
        },
        index=pd.DatetimeIndex([r[0] for r in rows], name=INDEX_NAME),
    )
    df["volume"] = df["volume"].astype("int64")
    return df


def asian_range(day: date = DAY, skip_every: int = 0) -> list:
    rows, t = [], ts(day, "00:00")
    i = 0
    while t < ts(day, "08:00"):
        if not (skip_every and i % skip_every == 0):
            rows.append((t, 100.0, 101.0, 99.0, 100.0))
        t += pd.Timedelta(minutes=5)
        i += 1
    return rows


def session(rows: list[tuple[str, float, float, float, float]], day: date = DAY) -> list:
    return [(ts(day, r[0]), *r[1:]) for r in rows]


def ctx(hist: pd.DataFrame, atr: float = 10.0) -> DayContext:
    w = session_window(CFG.session, DAY)
    assert w is not None
    prior = trading_days(CFG.session.exchange_calendar, DAY - timedelta(120), DAY - timedelta(1))
    return DayContext(
        "TEST", DAY, CFG.session.timezone, "5m", w, hist, daily(DAY, 20, atr), tuple(prior)
    )


def setup(**kw: object):  # type: ignore[no-untyped-def]
    return build_setup("pre_range", SetupConfig(enabled=True, interval="5m", params=P | kw))


def run(pre: list, sess: list, atr: float = 10.0, **kw: object):  # type: ignore[no-untyped-def]
    allbars = frame(pre + sess)
    c = ctx(allbars[allbars.index < ts(DAY, "08:00")], atr)
    return setup(**kw).run_day(c, allbars, None), allbars


def test_config_matches_pinned_params() -> None:
    assert dict(CFG.setups["pre_range"].params) == P
    assert CFG.setups["pre_range"].enabled and not CFG.setups["orb"].enabled


def test_long_breakout_of_asian_range_hits_target() -> None:
    r, b = run(
        asian_range(),
        session(
            [
                ("08:00", 100.0, 100.8, 99.5, 100.5),
                ("08:05", 100.5, 101.6, 100.4, 101.5),  # close 101.5 > 101 -> long
                ("08:10", 101.6, 103.0, 101.5, 102.8),  # entry at this open 101.6, stop 99
                ("08:15", 102.8, 107.0, 102.7, 106.9),  # target 101.6 + 2 x 2.6 = 106.8 -> hit
            ]
        ),
    )
    assert r.status == "scanned" and len(r.signals) == 1
    s = r.signals[0]
    assert s.side == "long" and s.stop == 99.0 and s.signal_bar_ts == ts(DAY, "08:05")
    w = session_window(CFG.session, DAY)
    assert w is not None
    out = simulate_trade(s, b, w.close_utc, "5m")
    assert out.exit_reason == "target"


def test_short_breakout_and_wick_is_not_a_break() -> None:
    r, _ = run(
        asian_range(),
        session(
            [
                ("08:00", 100.0, 101.5, 99.5, 100.9),  # wick above 101, close inside -> nothing
                ("08:05", 100.0, 100.2, 98.5, 98.8),  # close 98.8 < 99 -> short
            ]
        ),
    )
    assert [s.side for s in r.signals] == ["short"] and r.signals[0].stop == 101.0
    assert r.signals[0].signal_bar_ts == ts(DAY, "08:05")


def test_range_filters_and_coverage() -> None:
    r, _ = run(asian_range(), session([("08:00", 100.0, 102.0, 99.5, 101.5)]), atr=1.0)
    assert r.status == "skipped" and "too wide" in r.reason
    r, _ = run(asian_range(), session([("08:00", 100.0, 102.0, 99.5, 101.5)]), min_range_atr=0.5)
    assert r.status == "skipped" and "too narrow" in r.reason
    r, _ = run(asian_range(skip_every=5), session([("08:00", 100.0, 102.0, 99.5, 101.5)]))
    assert r.status == "skipped" and "incomplete" in r.reason


def test_range_is_known_before_the_open_no_lookahead() -> None:
    """Session bars (even extreme ones) never change the range: it is built from history only."""
    sess = session([("08:00", 100.0, 150.0, 50.0, 100.5), ("08:05", 100.5, 101.7, 100.4, 101.6)])
    r, _ = run(asian_range(), sess)
    assert r.info["range_high"] == 101.0 and r.info["range_low"] == 99.0
    assert [s.side for s in r.signals] == ["long"]


def test_no_signal_after_last_entry() -> None:
    r, _ = run(asian_range(), session([("10:30", 100.0, 101.7, 100.0, 101.6)]))
    assert r.signals == ()
