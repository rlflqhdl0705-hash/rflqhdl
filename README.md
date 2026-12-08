# Fibonacci Trend 알트 자동매매 (Bybit USDT 무기한)

AlgoAlpha 의 *Fibonacci Trend Continuation Signals* 지표(`fibonacci_trend_continuation_signals.pine`)를
파이썬으로 옮기고, "추세를 끝까지 먹는" 규칙으로 Bybit 선물 알트코인을 자동매매하는 봇입니다.

> ⚠️ 실제 돈이 걸린 프로그램입니다. 수익을 보장하지 않으며, 레버리지 선물은 원금 이상의 손실 위험이 있습니다.
> 반드시 **백테스트 → paper → demo** 순서로 충분히 확인한 뒤에 live 를 쓰세요.

## 매매 규칙

| 항목 | 규칙 |
|---|---|
| 추세 | 종가가 상단 밴드(EMA200 + 변동성×3) 위면 상승, 하단 밴드 아래면 하락. 그 사이에선 이전 추세 유지 |
| 진입 | ① 추세전환 봉 마감 시 진입 ② 무포지션이면 ▲/▼(피보 되돌림 후 재돌파) 신호에 진입 |
| 추가진입 | 같은 추세에서 ▲/▼ 신호가 나올 때마다 추가 (최대 `pyramid_max` 회) |
| 청산 | **반대 방향 추세전환 때만** 청산하고 바로 반대 진입. 익절 없음 → 추세를 끝까지 탐 |
| 안전손절 | 거래소에 반대 밴드 바깥(0.3%)으로 손절 주문, 봉마다 밴드를 따라 갱신 |
| 수량 | 진입 1회당 자산의 `risk_per_trade`(1%) 만 잃도록 손절 거리로 계산, 심볼당 `max_leverage` 배 상한 |
| 대상 | 24h 거래대금 상위 N 개 USDT 무기한 (BTC/ETH 제외), 동시 보유 `max_positions` 개 |
| 보호장치 | 최고 자산 대비 `halt_drawdown` 이상 하락 시 신규 진입 중지 |

모든 판단은 **봉 마감 확정 후** 하므로 지표가 다시 그려지는(리페인트) 문제가 없습니다.

## 설치

```bash
python -m venv .venv && source .venv/bin/activate   # 윈도우: .venv\Scripts\activate
pip install -r requirements.txt
cp config.example.yaml config.yaml
cp .env.example .env
```

## 1단계: 백테스트 (API 키 필요 없음)

```bash
python -m ftbot.backtest --top 20 --interval 240 --days 1095       # 상위 20개 알트, 4시간봉, 3년
python -m ftbot.backtest --symbols SOLUSDT,DOGEUSDT --trades        # 개별 거래 내역까지
```

봉 마감 신호 → 다음 봉 시가 체결, 테이커 수수료·슬리피지 반영, **펀딩비 미반영**,
심볼별로 따로 1000 USDT 로 계산합니다. 현재 상위 종목으로 고르기 때문에 생존 편향이 있습니다.
`config.yaml` 의 `strategy` 값을 바꿔가며 비교해 보세요 (봉 단위, `band_width`, `pyramid_max` 등).

## 2단계: paper 모드 (주문 없이 가상 매매)

```bash
python -m ftbot.bot            # mode: paper (기본)
```

`logs/bot.log` 와 `paper_state.json` 에 기록됩니다.

## 3단계: demo / testnet

Bybit 에서 데모 트레이딩 계정 API 키를 만들어 `.env` 에 넣고 `mode: demo` 로 실행합니다.
실제 시세로 실제 주문 흐름(레버리지 설정, 손절 주문)을 확인할 수 있습니다.

## 4단계: live

- `mode: live`, `i_understand_live_risk: true`
- API 키 권한: **계약 주문/포지션만**, 출금 권한 OFF, IP 제한 설정
- 계정: 통합거래계정(UTA), **단방향(One-Way) 포지션 모드**
- 서버(VPS)에서 `nohup python -m ftbot.bot &` 또는 systemd 로 상시 실행
- 봇이 연 포지션을 수동으로 건드리면 상태가 어긋날 수 있습니다

## 파일

| 파일 | 내용 |
|---|---|
| `ftbot/indicator.py` | Pine 지표 이식 (밴드, 추세, 피보 레벨, ▲/▼, 전환) |
| `ftbot/strategy.py` | 진입/추가/청산 규칙과 수량 계산 (백테스트·실매매 공용) |
| `ftbot/backtest.py` | 백테스트 |
| `ftbot/exchange.py` | Bybit v5 연결, paper 브로커 |
| `ftbot/bot.py` | 실시간 루프 |
| `tests/` | `python -m pytest tests` |
