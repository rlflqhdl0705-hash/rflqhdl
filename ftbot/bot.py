"""실시간 자동매매 루프.

  python -m ftbot.bot --config config.yaml          # 계속 실행
  python -m ftbot.bot --config config.yaml --once   # 한 번만 판단하고 종료 (cron 용)

모드 (config.yaml 의 mode)
  paper   : 주문 없이 가상 포지션 (기본값)
  demo    : Bybit 데모 트레이딩 계정 (실시세, 가상 자금)
  testnet : Bybit 테스트넷
  live    : 실계좌. 반드시 paper/demo 로 충분히 확인 후 사용
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import time
from pathlib import Path

import yaml

from .exchange import INTERVAL_MINUTES, BybitBroker, MarketData, PaperBroker
from .indicator import compute, warmup_bars
from .strategy import StrategyParams, decide, size_for_risk, stop_price

log = logging.getLogger("ftbot")


def load_env(path: Path = Path(".env")) -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def setup_logging() -> None:
    Path("logs").mkdir(exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    log.setLevel(logging.INFO)
    for h in (logging.StreamHandler(), logging.FileHandler("logs/bot.log", encoding="utf-8")):
        h.setFormatter(fmt)
        log.addHandler(h)


class Bot:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.p = StrategyParams.from_dict(cfg.get("strategy", {}))
        self.interval = str(cfg.get("interval", "240"))
        self.mode = cfg.get("mode", "paper")
        self.state_path = Path(cfg.get("state_file", "state.json"))
        self.state = json.loads(self.state_path.read_text()) if self.state_path.exists() else {}
        self.state.setdefault("adds", {})
        self.state.setdefault("last_bar", {})
        self.state.setdefault("peak_equity", 0.0)

        if self.mode == "paper":
            self.md = MarketData()
            self.broker = PaperBroker(self.md, float(cfg.get("paper_equity", 1000)),
                                      float(cfg.get("fee", 0.00055)), Path("paper_state.json"))
        else:
            key, secret = os.environ.get("BYBIT_API_KEY"), os.environ.get("BYBIT_API_SECRET")
            if not key or not secret:
                raise SystemExit("BYBIT_API_KEY / BYBIT_API_SECRET 를 .env 에 넣어주세요")
            if self.mode == "live" and not cfg.get("i_understand_live_risk"):
                raise SystemExit("live 모드는 config 에 i_understand_live_risk: true 가 필요합니다")
            self.broker = BybitBroker(key, secret, testnet=self.mode == "testnet", demo=self.mode == "demo")
            self.md = self.broker.md
        self._universe: list[str] = []
        self._universe_ts = 0.0

    # ---------- 대상 심볼 ----------
    def universe(self) -> list[str]:
        if self.cfg.get("symbols"):
            return list(self.cfg["symbols"])
        if time.time() - self._universe_ts > 6 * 3600 or not self._universe:
            self._universe = self.md.top_symbols(int(self.cfg.get("top_n", 20)), self.cfg.get("exclude", []))
            self._universe_ts = time.time()
            log.info("대상 심볼 갱신: %s", ", ".join(self._universe))
        return self._universe

    def _save(self):
        self.state_path.write_text(json.dumps(self.state, indent=2))

    # ---------- 1회 판단 ----------
    def cycle(self) -> None:
        open_pos = self.broker.open_positions()
        symbols = list(dict.fromkeys(self.universe() + list(open_pos)))  # 보유 심볼은 항상 관리
        equity = self.broker.equity()
        self.state["peak_equity"] = max(self.state["peak_equity"], equity)
        halt_dd = float(self.cfg.get("halt_drawdown", 0.3))
        halted = equity < self.state["peak_equity"] * (1 - halt_dd)
        if halted:
            log.warning("계좌 낙폭 %.0f%% 초과 -> 신규 진입 중지 (청산/손절 관리만)", halt_dd * 100)
        max_pos = int(self.cfg.get("max_positions", 5))
        log.info("사이클 시작 | 모드=%s 자산=%.2f 보유=%d", self.mode, equity, len(open_pos))

        for sym in symbols:
            try:
                self._handle(sym, equity, open_pos, max_pos, halted)
            except Exception as e:
                log.exception("%s 처리 실패: %s", sym, e)
            time.sleep(0.2)
        self._save()

    def _handle(self, sym, equity, open_pos, max_pos, halted):
        df = self.md.klines(sym, self.interval, 1000)
        if len(df) < warmup_bars(self.p.midline_length, self.p.pivot_length) + 2:
            return
        ind = compute(df, self.p.midline_length, self.p.pivot_length, self.p.band_width)
        row = ind.iloc[-1]
        bar_ts = int(row["ts"])
        if self.state["last_bar"].get(sym) == bar_ts:
            return  # 이미 처리한 봉

        if isinstance(self.broker, PaperBroker):
            self.broker.check_stops(sym, row)
        side, size = self.broker.position(sym)
        if side == 0:
            self.state["adds"].pop(sym, None)
            open_pos.pop(sym, None)
        adds = int(self.state["adds"].get(sym, 0))
        px = float(row["close"])
        dec = decide(row, side, adds, self.p)

        if dec.action != "none":
            log.info("%s %s | dir=%d close=%s", sym, dec.reason, int(row["direction"]), px)

        if dec.action in ("close", "reverse"):
            self.broker.market(sym, -side, size, reduce_only=True, ref_price=px)
            side, size = 0, 0.0
            open_pos.pop(sym, None)
            self.state["adds"].pop(sym, None)

        if dec.action in ("open", "reverse"):
            if halted:
                log.info("%s 진입 생략 (낙폭 중지)", sym)
            elif len(open_pos) >= max_pos:
                log.info("%s 진입 생략 (최대 보유 %d 개)", sym, max_pos)
            else:
                if self._enter(sym, dec.side, row, equity, 0.0):
                    side = dec.side
                    open_pos[sym] = (side, 0)
                    self.state["adds"][sym] = 0
        elif dec.action == "add" and not halted:
            if self._enter(sym, dec.side, row, equity, size * px):
                self.state["adds"][sym] = adds + 1

        if side != 0:
            self.broker.set_stop(sym, stop_price(row, side, self.p))
        self.state["last_bar"][sym] = bar_ts

    def _enter(self, sym, side, row, equity, cur_notional) -> bool:
        px = float(row["close"])
        sl = stop_price(row, side, self.p)
        qty = self.md.round_qty(sym, size_for_risk(equity, px, sl, cur_notional, self.p))
        inst = self.md.instrument(sym)
        if qty < inst["min_qty"] or qty * px < max(inst["min_notional"], 5.0):
            log.info("%s 수량 부족으로 생략 (qty=%s)", sym, qty)
            return False
        self.broker.set_leverage(sym, self.cfg.get("exchange_leverage", 5))
        self.broker.market(sym, side, qty, ref_price=px)
        log.info("%s %s %s 개 @~%s  손절 %s", sym, "롱" if side == 1 else "숏", qty, px, round(sl, 8))
        return True

    # ---------- 루프 ----------
    def run_forever(self) -> None:
        span = INTERVAL_MINUTES[self.interval] * 60
        delay = int(self.cfg.get("close_delay_sec", 10))
        self.cycle()
        while True:
            now = time.time()
            nxt = (now // span + 1) * span + delay
            log.info("다음 봉 마감까지 대기 %.0f초", nxt - now)
            time.sleep(max(nxt - now, 1))
            try:
                self.cycle()
            except Exception as e:
                log.exception("사이클 오류: %s", e)
                time.sleep(30)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args(argv)
    load_env()
    setup_logging()
    cfg = yaml.safe_load(Path(a.config).read_text())
    bot = Bot(cfg)
    bot.cycle() if a.once else bot.run_forever()


if __name__ == "__main__":
    main()
