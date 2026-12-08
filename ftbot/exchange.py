"""Bybit v5 (USDT 무기한, 단방향 모드) 연결 + 페이퍼 트레이딩 브로커."""
from __future__ import annotations

import json
import logging
import time
from decimal import ROUND_DOWN, Decimal
from pathlib import Path

import pandas as pd
from pybit.unified_trading import HTTP

log = logging.getLogger("ftbot")

INTERVAL_MINUTES = {
    "1": 1, "3": 3, "5": 5, "15": 15, "30": 30, "60": 60, "120": 120,
    "240": 240, "360": 360, "720": 720, "D": 1440, "W": 10080,
}


def _floor_step(x: float, step: str) -> Decimal:
    s = Decimal(step)
    return (Decimal(str(x)) / s).to_integral_value(rounding=ROUND_DOWN) * s


def _klines_to_df(rows: list) -> pd.DataFrame:
    df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume", "turnover"])
    df = df.astype({"ts": "int64", "open": float, "high": float, "low": float,
                    "close": float, "volume": float, "turnover": float})
    return df.drop_duplicates("ts").sort_values("ts").reset_index(drop=True)


def drop_unclosed(df: pd.DataFrame, interval: str, now_ms: int | None = None) -> pd.DataFrame:
    """아직 마감되지 않은 마지막 봉 제거 (Pine 의 확정봉 기준과 맞춤)."""
    now_ms = now_ms or int(time.time() * 1000)
    span = INTERVAL_MINUTES[interval] * 60_000
    return df[df["ts"] + span <= now_ms].reset_index(drop=True)


class MarketData:
    """공개 API (키 불필요)."""

    def __init__(self, session: HTTP | None = None, testnet: bool = False):
        self.s = session or HTTP(testnet=testnet)
        self._inst: dict[str, dict] = {}

    def klines(self, symbol: str, interval: str, limit: int = 1000) -> pd.DataFrame:
        r = self.s.get_kline(category="linear", symbol=symbol, interval=interval, limit=limit)
        return drop_unclosed(_klines_to_df(r["result"]["list"]), interval)

    def history(self, symbol: str, interval: str, start_ms: int, end_ms: int | None = None) -> pd.DataFrame:
        """긴 구간 캔들 (백테스트용). 1000개씩 과거로 페이지네이션."""
        end = end_ms or int(time.time() * 1000)
        chunks = []
        while True:
            r = self.s.get_kline(category="linear", symbol=symbol, interval=interval,
                                 start=start_ms, end=end, limit=1000)
            rows = r["result"]["list"]
            if not rows:
                break
            chunks.extend(rows)
            oldest = min(int(x[0]) for x in rows)
            if oldest <= start_ms or len(rows) < 1000:
                break
            end = oldest - 1
            time.sleep(0.12)
        if not chunks:
            return pd.DataFrame(columns=["ts", "open", "high", "low", "close", "volume", "turnover"])
        return drop_unclosed(_klines_to_df(chunks), interval)

    def instrument(self, symbol: str) -> dict:
        if symbol not in self._inst:
            r = self.s.get_instruments_info(category="linear", symbol=symbol)
            it = r["result"]["list"][0]
            self._inst[symbol] = {
                "qty_step": it["lotSizeFilter"]["qtyStep"],
                "min_qty": float(it["lotSizeFilter"]["minOrderQty"]),
                "min_notional": float(it["lotSizeFilter"].get("minNotionalValue", 0) or 0),
                "tick": it["priceFilter"]["tickSize"],
            }
        return self._inst[symbol]

    def top_symbols(self, n: int, exclude: list[str]) -> list[str]:
        r = self.s.get_tickers(category="linear")
        rows = [t for t in r["result"]["list"]
                if t["symbol"].endswith("USDT") and t["symbol"] not in exclude]
        rows.sort(key=lambda t: float(t.get("turnover24h") or 0), reverse=True)
        return [t["symbol"] for t in rows[:n]]

    def round_qty(self, symbol: str, qty: float) -> float:
        return float(_floor_step(qty, self.instrument(symbol)["qty_step"]))

    def round_price(self, symbol: str, px: float) -> float:
        return float(_floor_step(px, self.instrument(symbol)["tick"]))


class BybitBroker:
    """실계좌 / 테스트넷 / 데모 트레이딩 주문."""

    def __init__(self, api_key: str, api_secret: str, testnet: bool = False, demo: bool = False):
        self.s = HTTP(testnet=testnet, demo=demo, api_key=api_key, api_secret=api_secret)
        # 시세는 데모라도 실거래소 공개 API 를 써도 되지만 같은 세션으로 통일
        self.md = MarketData(self.s)
        self._lev_set: set[str] = set()

    def equity(self) -> float:
        r = self.s.get_wallet_balance(accountType="UNIFIED")
        return float(r["result"]["list"][0]["totalEquity"])

    def open_positions(self) -> dict[str, tuple[int, float]]:
        r = self.s.get_positions(category="linear", settleCoin="USDT", limit=200)
        out = {}
        for p in r["result"]["list"]:
            size = float(p["size"] or 0)
            if size > 0:
                out[p["symbol"]] = (1 if p["side"] == "Buy" else -1, size)
        return out

    def position(self, symbol: str) -> tuple[int, float]:
        r = self.s.get_positions(category="linear", symbol=symbol)
        for p in r["result"]["list"]:
            size = float(p["size"] or 0)
            if size > 0:
                return (1 if p["side"] == "Buy" else -1, size)
        return (0, 0.0)

    def set_leverage(self, symbol: str, lev: float) -> None:
        if symbol in self._lev_set:
            return
        try:
            self.s.set_leverage(category="linear", symbol=symbol,
                                buyLeverage=str(lev), sellLeverage=str(lev))
        except Exception as e:  # 110043 = 이미 같은 레버리지
            if "110043" not in str(e):
                raise
        self._lev_set.add(symbol)

    def market(self, symbol: str, side: int, qty: float, reduce_only: bool = False,
               ref_price: float | None = None) -> None:
        self.s.place_order(category="linear", symbol=symbol, side="Buy" if side == 1 else "Sell",
                           orderType="Market", qty=str(qty), reduceOnly=reduce_only, positionIdx=0)

    def set_stop(self, symbol: str, price: float) -> None:
        px = self.md.round_price(symbol, price)
        try:
            self.s.set_trading_stop(category="linear", symbol=symbol, stopLoss=str(px),
                                    tpslMode="Full", slTriggerBy="LastPrice", positionIdx=0)
        except Exception as e:  # 34040 = 변경 없음
            if "34040" not in str(e):
                raise


class PaperBroker:
    """주문을 보내지 않고 파일에 가상 포지션을 기록 (dry_run)."""

    def __init__(self, md: MarketData, start_equity: float, fee: float, path: Path):
        self.md = md
        self.fee = fee
        self.path = path
        if path.exists():
            self.st = json.loads(path.read_text())
        else:
            self.st = {"cash": start_equity, "pos": {}}

    def _save(self):
        self.path.write_text(json.dumps(self.st, indent=2))

    def equity(self) -> float:
        return self.st["cash"]  # 실현손익 기준

    def open_positions(self):
        return {s: (p["side"], p["qty"]) for s, p in self.st["pos"].items()}

    def position(self, symbol):
        p = self.st["pos"].get(symbol)
        return (p["side"], p["qty"]) if p else (0, 0.0)

    def set_leverage(self, symbol, lev):
        pass

    def market(self, symbol, side, qty, reduce_only=False, ref_price=None):
        px = float(ref_price)
        self.st["cash"] -= qty * px * self.fee
        p = self.st["pos"].get(symbol)
        if reduce_only:
            if p:
                self.st["cash"] += (px - p["avg"]) * p["qty"] * p["side"]
                log.info("[PAPER] %s 청산 pnl=%.2f", symbol, (px - p["avg"]) * p["qty"] * p["side"])
                del self.st["pos"][symbol]
        elif p:
            tot = p["qty"] + qty
            p["avg"] = (p["avg"] * p["qty"] + px * qty) / tot
            p["qty"] = tot
        else:
            self.st["pos"][symbol] = {"side": side, "qty": qty, "avg": px, "sl": None}
        self._save()

    def set_stop(self, symbol, price):
        if symbol in self.st["pos"]:
            self.st["pos"][symbol]["sl"] = price
            self._save()

    def check_stops(self, symbol: str, last_bar) -> None:
        """마지막 확정봉의 고가/저가로 가상 손절 체결 확인."""
        p = self.st["pos"].get(symbol)
        if not p or p.get("sl") is None:
            return
        sl = p["sl"]
        if (p["side"] == 1 and last_bar["low"] <= sl) or (p["side"] == -1 and last_bar["high"] >= sl):
            log.info("[PAPER] %s 안전손절 체결 @ %s", symbol, sl)
            self.market(symbol, -p["side"], p["qty"], reduce_only=True, ref_price=sl)
