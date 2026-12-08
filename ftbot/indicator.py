"""Pine Script 'Fibonacci Trend Continuation Signals [AlgoAlpha]' 의 파이썬 이식.

원본: fibonacci_trend_continuation_signals.pine (MPL-2.0, © AlgoAlpha)
입력: open/high/low/close 컬럼을 가진 DataFrame (오래된 봉 -> 최신 봉 순, 확정된 봉만)
"""
from __future__ import annotations

import numpy as np
import pandas as pd

FIB_LEVELS = (0.236, 0.382, 0.5, 0.618, 0.786)


def _seeded_ewm(x: np.ndarray, length: int, alpha: float) -> np.ndarray:
    """SMA 로 시작해서 지수평활 (Pine ta.rma 와 동일한 방식)."""
    out = np.full(len(x), np.nan)
    if len(x) < length:
        return out
    out[length - 1] = x[:length].mean()
    for i in range(length, len(x)):
        out[i] = alpha * x[i] + (1 - alpha) * out[i - 1]
    return out


def rma(x: np.ndarray, length: int) -> np.ndarray:
    return _seeded_ewm(x, length, 1.0 / length)


def ema(x: np.ndarray, length: int) -> np.ndarray:
    # 시작값 처리만 Pine 과 미세하게 다를 수 있음 (수백 봉 뒤에는 차이 소멸)
    return _seeded_ewm(x, length, 2.0 / (length + 1))


def sma(x: np.ndarray, length: int) -> np.ndarray:
    return pd.Series(x).rolling(length, min_periods=length).mean().to_numpy()


def compute(
    df: pd.DataFrame,
    midline_length: int = 200,
    pivot_length: int = 7,
    band_width: float = 3.0,
    levels: tuple[float, ...] = FIB_LEVELS,
) -> pd.DataFrame:
    """지표를 계산해서 컬럼을 추가한 새 DataFrame 을 반환한다.

    추가 컬럼
      v, b1(상단), b2(하단), direction(1/-1/0), flip(추세전환 봉),
      bull_signal / bear_signal (피보 되돌림 후 추세방향 재돌파 = 원본의 ▲/▼)
    """
    out = df.copy()
    close = out["close"].to_numpy(float)
    high = out["high"].to_numpy(float)
    low = out["low"].to_numpy(float)

    volatility = sma(rma(high - low, pivot_length), 200)
    v = ema(close, midline_length)
    b1 = v + volatility * band_width
    b2 = v - volatility * band_width

    n = len(out)
    direction = np.zeros(n, dtype=int)
    prev_dir = np.zeros(n, dtype=int)
    d = 0
    for i in range(n):
        if d == 0 and not np.isnan(b1[i]):
            d = 1 if close[i] >= v[i] else -1
        prev_dir[i] = d
        if close[i] > b1[i]:  # NaN 비교는 False
            d = 1
        elif close[i] < b2[i]:
            d = -1
        direction[i] = d

    flip = (direction != prev_dir) & (prev_dir != 0)

    def cross_over(a, b):
        res = np.zeros(n, dtype=bool)
        res[1:] = (a[1:] > b[1:]) & (a[:-1] <= b[:-1])
        return res

    def cross_under(a, b):
        res = np.zeros(n, dtype=bool)
        res[1:] = (a[1:] < b[1:]) & (a[:-1] >= b[:-1])
        return res

    bull_any = np.zeros(n, dtype=bool)
    bear_any = np.zeros(n, dtype=bool)
    for f in levels:
        bull_lvl = b2 + (v - b2) * f
        bear_lvl = b1 + (v - b1) * f
        out[f"bull_{f}"] = bull_lvl
        out[f"bear_{f}"] = bear_lvl
        bull_any |= cross_over(close, bull_lvl)
        bear_any |= cross_under(close, bear_lvl)

    out["v"] = v
    out["b1"] = b1
    out["b2"] = b2
    out["direction"] = direction
    out["flip"] = flip
    out["bull_signal"] = (direction == 1) & bull_any
    out["bear_signal"] = (direction == -1) & bear_any
    return out


def warmup_bars(midline_length: int, pivot_length: int) -> int:
    """지표가 유효해지기까지 필요한 최소 봉 수."""
    return max(midline_length, pivot_length - 1 + 200)
