"""백테스트.

사용 예
  python -m ftbot.backtest --symbols SOLUSDT,DOGEUSDT --interval 240 --days 1095
  python -m ftbot.backtest --top 20 --interval 240 --days 730
  python -m ftbot.backtest --csv data/SOLUSDT_240.csv

규칙: 봉 마감 시 신호 판단 -> 다음 봉 시가에 체결. 안전손절은 봉 중간 고가/저가로 체결.
수수료(테이커)와 슬리피지는 반영, 펀딩비는 미반영.
"""
from __future__ import annotations

import argparse
import math
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from .indicator import compute, warmup_bars
from .strategy import StrategyParams, decide, size_for_risk, stop_price


@dataclass
class Result:
    symbol: str
    equity_curve: pd.Series
    trades: list = field(default_factory=list)

    def stats(self) -> dict:
        eq = self.equity_curve
        if eq.empty:
            return {"symbol": self.symbol}
        ret = eq.iloc[-1] / eq.iloc[0] - 1
        dd = (eq / eq.cummax() - 1).min()
        pnl = np.array([t["pnl"] for t in self.trades]) if self.trades else np.array([])
        wins, losses = pnl[pnl > 0], pnl[pnl <= 0]
        pf = wins.sum() / -losses.sum() if losses.sum() < 0 else math.inf
        return {
            "symbol": self.symbol,
            "return_%": round(ret * 100, 1),
            "max_dd_%": round(dd * 100, 1),
            "trades": len(pnl),
            "win_%": round(len(wins) / len(pnl) * 100, 1) if len(pnl) else 0,
            "profit_factor": round(pf, 2) if pf != math.inf else "inf",
            "avg_win/avg_loss": round(wins.mean() / -losses.mean(), 2) if len(wins) and len(losses) else "-",
            "best_trade": round(pnl.max(), 1) if len(pnl) else 0,
        }


def run_backtest(df: pd.DataFrame, p: StrategyParams, symbol: str = "?", start_equity: float = 1000.0,
                 fee: float = 0.00055, slippage: float = 0.0005) -> Result:
    ind = compute(df, p.midline_length, p.pivot_length, p.band_width)
    o, h, l, c = (ind[k].to_numpy(float) for k in ("open", "high", "low", "close"))
    ts = pd.to_datetime(ind["ts"], unit="ms") if "ts" in ind else ind.index
    n = len(ind)
    start = warmup_bars(p.midline_length, p.pivot_length)

    cash = start_equity
    side, qty, avg, adds, sl = 0, 0.0, 0.0, 0, None
    entry_time, entry_reason, trade_fees = None, "", 0.0
    trades, curve = [], []

    def close_pos(px, t, why):
        nonlocal cash, side, qty, avg, adds, sl, trade_fees
        fill = px * (1 - slippage * side)
        f = fill * qty * fee
        gross = (fill - avg) * qty * side
        cash += gross - f
        trades.append({"entry_time": entry_time, "exit_time": t, "side": side, "entry": avg,
                       "exit": fill, "qty": qty, "adds": adds, "pnl": gross - f - trade_fees,
                       "entry_reason": entry_reason, "exit_reason": why})
        side, qty, avg, adds, sl, trade_fees = 0, 0.0, 0.0, 0, None, 0.0

    def open_add(px, s, stop, t, why, is_add):
        nonlocal cash, side, qty, avg, adds, entry_time, entry_reason, trade_fees
        fill = px * (1 + slippage * s)
        q = size_for_risk(cash, fill, stop, qty * fill, p)
        if q <= 0:
            return
        f = fill * q * fee
        cash -= f
        if side == 0:
            side, avg, qty, entry_time, entry_reason, trade_fees = s, fill, q, t, why, f
        else:
            avg = (avg * qty + fill * q) / (qty + q)
            qty += q
            adds += 1
            trade_fees += f

    for i in range(start, n):
        # 1) 안전손절 (직전 봉 마감 때 걸어둔 가격)
        if side != 0 and sl is not None:
            if side == 1 and l[i] <= sl:
                close_pos(min(o[i], sl), ts[i], "안전손절")
            elif side == -1 and h[i] >= sl:
                close_pos(max(o[i], sl), ts[i], "안전손절")

        curve.append(cash + ((c[i] - avg) * qty * side if side else 0.0))
        if i == n - 1:
            break

        # 2) 봉 마감 신호 -> 다음 봉 시가 체결
        row = ind.iloc[i]
        dec = decide(row, side, adds, p)
        nxt_open, nxt_t = o[i + 1], ts[i + 1]
        if dec.action in ("close", "reverse"):
            close_pos(nxt_open, nxt_t, "추세전환")
        if dec.action in ("open", "reverse"):
            open_add(nxt_open, dec.side, stop_price(row, dec.side, p), nxt_t, dec.reason, False)
        elif dec.action == "add":
            open_add(nxt_open, dec.side, stop_price(row, dec.side, p), nxt_t, dec.reason, True)
        if side != 0:
            sl = stop_price(row, side, p)

    if side != 0:  # 마지막은 종가로 평가청산
        close_pos(c[-1], ts[n - 1], "백테스트 종료")
        curve[-1] = cash
    return Result(symbol, pd.Series(curve, index=ts[start:start + len(curve)]), trades)


def load_or_fetch(symbol: str, interval: str, days: int, cache_dir: Path) -> pd.DataFrame:
    from .exchange import MarketData
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_dir / f"{symbol}_{interval}_{days}d.csv"
    if path.exists() and time.time() - path.stat().st_mtime < 6 * 3600:
        return pd.read_csv(path)
    start_ms = int((time.time() - days * 86400) * 1000)
    df = MarketData().history(symbol, interval, start_ms)
    df.to_csv(path, index=False)
    return df


def main(argv=None):
    ap = argparse.ArgumentParser(description="Fibonacci Trend 백테스트")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--symbols", help="쉼표 구분. 없으면 --top 사용")
    ap.add_argument("--top", type=int, default=0, help="24h 거래대금 상위 N 개 알트")
    ap.add_argument("--interval", default=None)
    ap.add_argument("--days", type=int, default=1095)
    ap.add_argument("--csv", help="ts,open,high,low,close 컬럼의 CSV 파일로 백테스트")
    ap.add_argument("--equity", type=float, default=1000.0)
    ap.add_argument("--trades", action="store_true", help="개별 거래 내역 출력")
    a = ap.parse_args(argv)

    cfg = yaml.safe_load(Path(a.config).read_text()) if Path(a.config).exists() else {}
    p = StrategyParams.from_dict(cfg.get("strategy", {}))
    interval = a.interval or str(cfg.get("interval", "240"))
    fee = float(cfg.get("fee", 0.00055))

    if a.csv:
        jobs = [(Path(a.csv).stem, pd.read_csv(a.csv))]
    else:
        if a.symbols:
            syms = [s.strip().upper() for s in a.symbols.split(",")]
        else:
            from .exchange import MarketData
            syms = MarketData().top_symbols(a.top or 20, cfg.get("exclude", []))
        jobs = []
        for s in syms:
            try:
                jobs.append((s, load_or_fetch(s, interval, a.days, Path("data"))))
            except Exception as e:
                print(f"{s}: 데이터 실패 {e}")

    rows = []
    for sym, df in jobs:
        if len(df) < warmup_bars(p.midline_length, p.pivot_length) + 50:
            print(f"{sym}: 데이터 부족 ({len(df)} 봉) - 건너뜀")
            continue
        r = run_backtest(df, p, sym, a.equity, fee)
        rows.append(r.stats())
        if a.trades:
            print(pd.DataFrame(r.trades).to_string())
    if not rows:
        return
    table = pd.DataFrame(rows).set_index("symbol")
    pd.set_option("display.width", 200)
    print(table.to_string())
    print("\n심볼 평균 수익률 %.1f%% / 중앙값 %.1f%% / 수익 심볼 %d/%d" % (
        table["return_%"].mean(), table["return_%"].median(),
        (table["return_%"] > 0).sum(), len(table)))


if __name__ == "__main__":
    main()
