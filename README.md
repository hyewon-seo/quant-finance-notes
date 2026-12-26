# Quant & Financial Engineering Projects

hyewon-seo의 금융 데이터 검증 및 전략 백테스트 기록입니다.  
모든 프로젝트는 **AI 협업(Claude 등)**을 기반으로 프로토타입을 구현하고, **실제 시장 데이터·단위·가정 검증**을 직접 수행했습니다.

### 폴더 구조
- `01-rotation-backtest/` — 모멘텀·저변동성 로테이션 백테스트
- `02-derivatives-risk/` — 파생상품 변동성 검증 · ELS 꼬리위험 대시보드
- `03-etf-sqlite-pipeline/` — 글로벌 ETF 시세 수집 · SQLite 적재 · 리포트 파이프라인

---

## 1. 모멘텀·저변동성 자산배분 로테이션 백테스트
- **파일**: [01-rotation-backtest/rotation_backtest.py](01-rotation-backtest/rotation_backtest.py), [01-rotation-backtest/rotation_dashboard_real.html](01-rotation-backtest/rotation_dashboard_real.html)
- **데이터**: `yfinance` 수정종가 (SPY, QQQ, TLT, GLD, SHY · `2021-12-01 ~ 2026-11-30`)
- **규칙**: 월간 리밸런싱 / 전월 말 종가 신호 / 익일 종가 체결 / 모멘텀(3·6개월 평균) / 역변동성(60거래일) / 편도 거래비용 `0.1%`

### 자동 무결성 검증 (3/3 통과)
- **결측치 검증**: 채운 값 0개, 남은 결측치 0개 (3거래일 초과 시 중단)
- **거래비용 검증**: 주식 수 기준 별도 장부와 3개 전략 최종 평가액 일치
- **룩어헤드 바이어스 검증**: 신호일 이후 가격 무작위 변경에도 120개 월별 비중 동일

### 실제 시세 백테스트 결과 (비용 후)
| 전략 | CAGR (비용 전) | CAGR (비용 후) | 변동성 (후) | 샤프 (후) | MDD (후) |
| --- | :---: | :---: | :---: | :---: | :---: |
| 동일비중 Buy & Hold | 7.68% | 7.66% | 11.74% | 0.54 | -21.36% |
| 모멘텀 상위 2 | 6.83% | 6.15% | 14.75% | 0.35 | -24.70% |
| 모멘텀 + 역변동성 가중 | 6.87% | 5.97% | 13.10% | 0.36 | **-18.35%** |

### 핵심 인사이트
- 비용 전 우위였던 모멘텀+역변동성(`6.87%` vs `6.83%`)이 편도 `0.1%` 비용 적용 후 연 `-0.89%p`(반올림 전 `-0.893%p`) 비용 잠식으로 순위가 역전됨(`5.97%` vs `6.15%`).
- 동일비중 대비 수익률은 낮았으나 **MDD를 `-21.36% → -18.35%`(약 3.0%p) 방어**해 비용·낙폭 트레이드오프를 확인.

### 개선 실험: 거래비용 잠식 완화 (Before → After)
- **파일**: [01-rotation-backtest/rotation_improvement_dashboard.html](01-rotation-backtest/rotation_improvement_dashboard.html) (결과 HTML), [01-rotation-backtest/rotation_improvement.ipynb](01-rotation-backtest/rotation_improvement.ipynb) (Colab 실행용 소스 노트북)
- **조건**: 동일 데이터·기간(`2021-12-01 ~ 2026-11-30`)·편도 거래비용 `0.1%`, 무결성 검증 3/3 통과(결측치·거래비용·룩어헤드 바이어스)
- **가설**: 신호·목표비중은 그대로 두고 매매 시점만 바꿔 비용 드래그를 줄일 수 있는지 — ① 분기 리밸런싱, ② ±5%p 버퍼(전월 말 비중과 목표비중의 차이가 모든 자산에서 5%p 이하면 매매 생략)

| 전략 | CAGR (비용 후) | 샤프 (후) | MDD (후) | 매매 횟수 | 연평균 회전율 | 연평균 비용 드래그 | 판정 |
| --- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| 동일비중 Buy & Hold | 7.66% | 0.54 | -21.36% | 1회 | 0.00 | 0.02%p | 기준 |
| Before 월간 | 5.97% | 0.36 | -18.35% | 60회 | 4.09 | 0.89%p | Before |
| After 1 분기 | **8.75%** | **0.53** | -21.12% | 21회 | 1.78 | 0.41%p | **지지** |
| After 2 버퍼 ±5%p | 5.82% | 0.35 | -18.21% | 36회 | 4.03 | 0.88%p | **기각** |

- **동일비중 대비**: After 1(분기)은 비용 후 CAGR이 Before 월간 대비 `5.97% → 8.75%`로 개선됐지만, 샤프(`0.53`)는 동일비중 Buy & Hold(`7.66%`, 샤프 `0.54`)를 넘지 못했다.
- **인사이트**: 버퍼 ±5%p는 매매 횟수를 60→36회(-40%) 줄였으나 회전율(4.09→4.03)·비용드래그(0.89→0.88%p)는 거의 줄지 않아 기각됨(큰 종목 교체가 비용 대부분 차지).
- **해석 주의**: 분기 전략의 `5.97% → 8.75%` 상승 중 비용 절감은 `+0.48%p`이고, 나머지 `+2.29%p`는 매매 시점 차이에 따른 수익률 변화(운이 섞인 부분)라 개선 효과로 보기 어렵다. 기존 비용 문제를 확인한 같은 5년 구간에서 실험했으므로 표본 외 검증은 아니다.

---

## 2. 파생상품 변동성 검증 & ELS 꼬리위험(VaR·ES) 대시보드
- **파일**: [02-derivatives-risk/derivatives_vol_tail_risk_dashboard.html](02-derivatives-risk/derivatives_vol_tail_risk_dashboard.html)
- **주요 내용**
  - **10주차 (변동성 곡면 데이터 검증)**: 풋콜패리티 선도가격 적용으로 콜·풋 IV 괴리 `385~396bp → 4~19bp`, 만기 간 차익거래 위반 `153건 → 0건`
  - **11주차 (변동성 가정 비교)**: ELS 가격 공시 `9,794.24원` / 단일변동성 `9,797.05원` / 로컬변동성 `9,614.57원` (`-182.48원`, `-1.86%`)
  - **13주차 (꼬리 위험 비교)**: worst-of ELS 손실상환 확률 `14.7% vs 3.3%`, VaR 95% `8,350 vs -501`, ES 95% `8,904 vs 4,743`

> 기술 수위 안내: Python 코드는 AI 협업(Claude) 기반으로 제공 코드의 구조를 이해·수정하고, 수치·단위·가정 오류를 검증하는 수준으로 참여했습니다.

---

## 3. 글로벌 ETF 시세 자동 수집 · SQLite 적재 · 리포트 파이프라인
- **파일**: [03-etf-sqlite-pipeline/update_snapshot.py](03-etf-sqlite-pipeline/update_snapshot.py), [03-etf-sqlite-pipeline/market_snapshot.html](03-etf-sqlite-pipeline/market_snapshot.html)
- **구현 도구**: Claude Code (CLI) 활용
- **유니버스 (8개 ETF)**: SPY, QQQ, SOXX, EWY, MCHI, TLT, GLD, SHY (`2025-12-26 ~ 2026-12-24`, `yfinance` 수정종가)
- **파이프라인**
  - `PRIMARY KEY (ticker, date)` 기반 중복 방지 `upsert`
  - `adj_close > 0` 검증
  - 수집/검증 실패 시 기존 DB·HTML 미변경(`exit 1`)
  - 1·3·6개월 수익률·연 변동성·MDD·Drawdown HTML 리포트 자동 생성
- **실행 검증**: SQLite DB 누적 `2,008건`, 중복 `0건` 확인

---

## Contact
- Email: `hw20041127@gmail.com`
