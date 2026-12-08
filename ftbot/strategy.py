"""백테스트와 실매매가 공유하는 매매 규칙.

'추세를 끝까지 먹는다' 설계
  - 진입: 추세전환(밴드 돌파) 봉 종가  [entry_on_flip]
          또는 포지션 없을 때 추세방향 피보 재돌파(▲/▼) 신호  [entry_on_continuation]
  - 추가진입(피라미딩): 같은 방향 ▲/▼ 신호마다 1회, 최대 pyramid_max 회
  - 청산: 반대 방향 추세전환(종가가 반대 밴드 이탈) 때만. 익절 없음.
          반대 전환이 곧 반대 방향 신규진입이 된다(스탑 앤 리버스).
  - 안전 손절: 거래소에 반대 밴드 ± stop_buffer 위치로 손절 주문을 걸어두고 봉마다 갱신
  - 수량: 계좌의 risk_per_trade 비율을 (진입가 - 손절가) 거리로 나눔, 레버리지 상한으로 캡
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class StrategyParams:
    midline_length: int = 200
    pivot_length: int = 7
    band_width: float = 3.0
    entry_on_flip: bool = True
    entry_on_continuation: bool = True
    pyramid_max: int = 2
    risk_per_trade: float = 0.01      # 1회 진입당 계좌 대비 위험 비율
    max_leverage: float = 3.0         # 심볼당 명목가치 / 계좌 상한
    stop_buffer: float = 0.003        # 반대 밴드에서 추가 여유 (0.3%)
    allow_short: bool = True

    @classmethod
    def from_dict(cls, d: dict) -> "StrategyParams":
        known = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        return cls(**known)


@dataclass
class Decision:
    action: str          # "none" | "open" | "add" | "close" | "reverse"
    side: int = 0        # 새로 잡을 방향 (1 롱, -1 숏)
    reason: str = ""


def stop_price(row, side: int, p: StrategyParams) -> float:
    """해당 방향 포지션의 안전 손절가 (반대 밴드 바깥)."""
    if side == 1:
        return row["b2"] * (1 - p.stop_buffer)
    return row["b1"] * (1 + p.stop_buffer)


def decide(row, pos_side: int, adds_done: int, p: StrategyParams) -> Decision:
    """확정된 마지막 봉(row)의 지표값과 현재 포지션으로 할 일을 결정."""
    d = int(row["direction"])
    if d == 0:
        return Decision("none")
    flip = bool(row["flip"])
    cont = bool(row["bull_signal"]) if d == 1 else bool(row["bear_signal"])
    can_take = d == 1 or p.allow_short

    # 1) 보유 중인데 추세가 반대로 바뀜 -> 청산(+리버스)
    if pos_side != 0 and pos_side != d:
        if can_take and p.entry_on_flip:
            return Decision("reverse", d, "추세전환 -> 청산 후 반대진입")
        return Decision("close", 0, "추세전환 -> 청산")

    # 2) 무포지션
    if pos_side == 0:
        if not can_take:
            return Decision("none")
        if flip and p.entry_on_flip:
            return Decision("open", d, "추세전환 진입")
        if cont and p.entry_on_continuation:
            return Decision("open", d, "피보 되돌림 재돌파 진입")
        return Decision("none")

    # 3) 같은 방향 보유 중 -> 피라미딩
    if cont and adds_done < p.pyramid_max:
        return Decision("add", d, f"피라미딩 {adds_done + 1}/{p.pyramid_max}")
    return Decision("none")


def size_for_risk(equity: float, entry: float, stop: float, current_notional: float,
                  p: StrategyParams) -> float:
    """위험 기반 수량 (코인 수량). 레버리지 상한을 넘지 않게 자른다."""
    dist = abs(entry - stop)
    if dist <= 0 or entry <= 0 or equity <= 0:
        return 0.0
    qty = equity * p.risk_per_trade / dist
    room = max(equity * p.max_leverage - current_notional, 0.0)
    return min(qty, room / entry)
