import json

import numpy as np
import pandas as pd

from ftbot.backtest import run_backtest
from ftbot.indicator import compute, rma, warmup_bars
from ftbot.strategy import StrategyParams, decide, size_for_risk


def synthetic(n=3000, seed=1):
    """상승 -> 하락 -> 횡보 -> 상승 구간이 있는 가짜 4시간봉."""
    rng = np.random.default_rng(seed)
    drift = np.concatenate([np.full(n // 4, 0.002), np.full(n // 4, -0.002),
                            np.zeros(n // 4), np.full(n - 3 * (n // 4), 0.0015)])
    ret = drift + rng.normal(0, 0.012, n)
    close = 10 * np.exp(np.cumsum(ret))
    open_ = np.r_[close[0], close[:-1]]
    spread = np.abs(rng.normal(0, 0.006, n)) * close
    high = np.maximum(open_, close) + spread
    low = np.minimum(open_, close) - spread
    ts = 1_600_000_000_000 + np.arange(n) * 4 * 3600 * 1000
    return pd.DataFrame({"ts": ts, "open": open_, "high": high, "low": low, "close": close})


def test_rma_matches_pine_definition():
    x = np.arange(1, 11, dtype=float)
    r = rma(x, 3)
    assert np.isnan(r[1]) and r[2] == 2.0
    assert abs(r[3] - (4 / 3 + 2 * 2 / 3)) < 1e-12


def test_indicator_direction_follows_trend():
    df = synthetic()
    ind = compute(df)
    w = warmup_bars(200, 7)
    assert (ind["direction"].iloc[:w - 1] == 0).all()
    assert set(ind["direction"].iloc[w:].unique()) <= {1, -1}
    # 강한 상승 구간 끝에서는 상승, 하락 구간 끝에서는 하락
    assert ind["direction"].iloc[740] == 1
    assert ind["direction"].iloc[1490] == -1
    assert ind["flip"].sum() >= 2
    # 신호는 추세 방향과 일치
    assert (ind.loc[ind.bull_signal, "direction"] == 1).all()
    assert (ind.loc[ind.bear_signal, "direction"] == -1).all()


def test_decide_rules():
    p = StrategyParams(pyramid_max=1)
    row = {"direction": 1, "flip": True, "bull_signal": False, "bear_signal": False}
    assert decide(row, 0, 0, p).action == "open"
    assert decide(row, -1, 0, p).action == "reverse"
    row = {"direction": 1, "flip": False, "bull_signal": True, "bear_signal": False}
    assert decide(row, 1, 0, p).action == "add"
    assert decide(row, 1, 1, p).action == "none"       # 피라미딩 한도
    row = {"direction": -1, "flip": True, "bull_signal": False, "bear_signal": False}
    assert decide(row, 1, 0, StrategyParams(allow_short=False)).action == "close"


def test_size_for_risk_caps_leverage():
    p = StrategyParams(risk_per_trade=0.01, max_leverage=3)
    assert abs(size_for_risk(1000, 100, 90, 0, p) - 1.0) < 1e-9     # 10 위험 / 10 거리
    assert size_for_risk(1000, 100, 99.99, 0, p) == 30.0            # 3배 상한
    assert size_for_risk(1000, 100, 90, 3000, p) == 0.0


def test_backtest_runs_and_is_consistent():
    df = synthetic()
    r = run_backtest(df, StrategyParams(), "SYN")
    s = r.stats()
    assert s["trades"] > 0
    pnl_sum = sum(t["pnl"] for t in r.trades)
    assert abs((r.equity_curve.iloc[-1] - 1000) - pnl_sum) < 1e-6   # 장부 일치


def test_paper_bot_cycle(tmp_path, monkeypatch):
    from ftbot import bot as botmod

    df = synthetic()
    monkeypatch.chdir(tmp_path)

    class FakeMD:
        def klines(self, sym, interval, limit):
            return df.iloc[:self.upto].reset_index(drop=True)
        def instrument(self, sym):
            return {"qty_step": "0.1", "min_qty": 0.1, "min_notional": 5, "tick": "0.001"}
        def round_qty(self, sym, q):
            return float(int(q * 10) / 10)
        def top_symbols(self, n, ex):
            return ["SYNUSDT"]

    fake = FakeMD()
    monkeypatch.setattr(botmod, "MarketData", lambda *a, **k: fake)
    b = botmod.Bot({"mode": "paper", "paper_equity": 1000})
    ind = compute(df)
    flips = ind.index[ind.flip]
    fake.upto = int(flips[0]) + 1          # 첫 추세전환 봉까지
    b.cycle()
    side, qty = b.broker.position("SYNUSDT")
    assert side == int(ind.direction.iloc[flips[0]]) and qty > 0
    fake.upto = int(flips[1]) + 1          # 다음 전환 -> 리버스
    b.cycle()
    side2, _ = b.broker.position("SYNUSDT")
    assert side2 == -side
    assert json.loads((tmp_path / "state.json").read_text())["last_bar"]
