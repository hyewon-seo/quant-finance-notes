#!/usr/bin/env python3
"""ETF 최근 1년 수정종가를 SQLite에 upsert하고 HTML 요약 리포트를 만든다.

설치: pip install yfinance
실행: python update_snapshot.py [--db market_data.db] [--out market_snapshot.html]

종료 코드: 0 = 성공, 1 = 수집/검증 실패(이 경우 DB와 HTML은 바뀌지 않는다)
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import yfinance as yf

ASSETS = {
    "SPY": "미국 S&P 500",
    "QQQ": "미국 나스닥 100",
    "SOXX": "미국 반도체",
    "EWY": "한국 주식",
    "MCHI": "중국 주식",
    "TLT": "미국 장기국채 20년+",
    "GLD": "금",
    "SHY": "미국 단기국채 1-3년",
}
TRADING_DAYS = 252
MIN_ROWS = 200  # 1년치(약 250거래일)로 보기에 너무 적으면 실패로 처리
BASE_DIR = Path(__file__).resolve().parent

SCHEMA = """
CREATE TABLE IF NOT EXISTS prices (
    ticker     TEXT NOT NULL,
    date       TEXT NOT NULL,              -- 거래일 YYYY-MM-DD
    adj_close  REAL NOT NULL CHECK (adj_close > 0),
    updated_at TEXT NOT NULL,              -- 마지막 적재 시각(UTC)
    PRIMARY KEY (ticker, date)
)"""
UPSERT = """
INSERT INTO prices (ticker, date, adj_close, updated_at) VALUES (?, ?, ?, ?)
ON CONFLICT (ticker, date) DO UPDATE SET
    adj_close = excluded.adj_close, updated_at = excluded.updated_at"""


# ---------------------------------------------------------------- 수집
def fetch_prices(retries: int = 3) -> pd.DataFrame:
    """날짜 x 티커 수정종가. 한 종목이라도 끝내 못 받으면 예외."""
    got: dict[str, pd.Series] = {}
    for attempt in range(retries):
        missing = [t for t in ASSETS if t not in got]
        if not missing:
            break
        if attempt:
            time.sleep(2**attempt)
        raw = yf.download(missing, period="1y", interval="1d",
                          auto_adjust=False, progress=False)
        if raw is None or raw.empty:
            continue
        for t in missing:
            if ("Adj Close", t) in raw.columns:
                s = raw["Adj Close"][t].dropna()
                if len(s) >= MIN_ROWS:
                    got[t] = s
    missing = [t for t in ASSETS if t not in got]
    if missing:
        raise RuntimeError(f"수집 실패 또는 데이터 부족: {', '.join(missing)}")
    df = pd.DataFrame({t: got[t] for t in ASSETS})
    df.index = pd.to_datetime(df.index).strftime("%Y-%m-%d")
    return df


# ---------------------------------------------------------------- 적재
def upsert_prices(con: sqlite3.Connection, prices: pd.DataFrame) -> dict:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rows = [(t, d, float(v), now)
            for t in prices for d, v in prices[t].dropna().items()]
    count = "SELECT COUNT(*) FROM prices"
    with con:  # 하나의 트랜잭션: 전부 반영되거나 전부 취소
        con.execute(SCHEMA)
        before = con.execute(count).fetchone()[0]
        con.executemany(UPSERT, rows)
        total = con.execute(count).fetchone()[0]
        dups = con.execute(
            "SELECT COUNT(*) FROM (SELECT 1 FROM prices "
            "GROUP BY ticker, date HAVING COUNT(*) > 1)").fetchone()[0]
        if dups:
            raise RuntimeError(f"중복 {dups}건 발견")
    inserted = total - before
    return {"fetched": len(rows), "inserted": inserted,
            "updated": len(rows) - inserted, "total": total, "duplicates": dups}


def load_window(con: sqlite3.Connection, start: str) -> pd.DataFrame:
    """방금 받은 1년 구간만 읽는다.

    수정종가는 배당/분할 때마다 과거 값까지 소급 변경된다. 1년보다 오래된
    행은 갱신되지 않아 기준이 다르므로 지표 계산에 섞지 않는다.
    """
    df = pd.read_sql_query(
        "SELECT ticker, date, adj_close FROM prices WHERE date >= ?",
        con, params=(start,), parse_dates=["date"])
    return df.pivot(index="date", columns="ticker", values="adj_close")[list(ASSETS)]


# ---------------------------------------------------------------- 지표
def compute_metrics(s: pd.Series) -> dict:
    s = s.dropna().sort_index()
    last_date, last = s.index[-1], float(s.iloc[-1])

    def period_return(months: int) -> float:
        # N개월 전 같은 날짜, 휴장일이면 그 직전 거래일 종가 기준
        base = s.asof(last_date - pd.DateOffset(months=months))
        return last / float(base) - 1

    drawdown = s / s.cummax() - 1
    return {
        "last_date": last_date.strftime("%Y-%m-%d"),
        "last": last,
        "r1": period_return(1),
        "r3": period_return(3),
        "r6": period_return(6),
        "vol": float(s.pct_change().std(ddof=1)) * math.sqrt(TRADING_DAYS),
        "mdd": float(drawdown.min()),
        "mdd_date": drawdown.idxmin().strftime("%Y-%m-%d"),
        "dd": float(drawdown.iloc[-1]),
        "high_date": s.idxmax().strftime("%Y-%m-%d"),
    }


# ---------------------------------------------------------------- 리포트
def pct(v: float, sign: bool = False) -> str:
    v = round(v * 100, 2) + 0.0  # -0.00 방지
    return f"{v:+.2f}%" if sign and v else f"{v:.2f}%"


def drawdown_svg(s: pd.Series, floor: float) -> str:
    """현재까지의 낙폭 추이. 모든 행이 같은 세로축(0 ~ floor)을 쓴다."""
    dd = (s / s.cummax() - 1).tolist()
    w, h = 150, 34
    pts = " ".join(f"{i / (len(dd) - 1) * w:.1f},{1 + v / floor * (h - 2):.1f}"
                   for i, v in enumerate(dd))
    return (f'<svg class="spark" viewBox="0 0 {w} {h}" aria-hidden="true">'
            f'<polygon points="0,1 {pts} {w},1"/><polyline points="{pts}"/></svg>')


def build_html(prices: pd.DataFrame, metrics: dict[str, dict], load: dict) -> str:
    floor = min(m["mdd"] for m in metrics.values()) or -0.01
    rows = []
    for t, m in metrics.items():
        def ret(k: str) -> str:
            cls = "up" if m[k] > 0 else "down" if m[k] < 0 else ""
            return f'<td class="{cls}">{pct(m[k], True)}</td>'
        rows.append(
            f'<tr><th scope="row"><b>{t}</b><small>{ASSETS[t]}</small></th>'
            f'<td>{m["last"]:,.2f}</td>{ret("r1")}{ret("r3")}{ret("r6")}'
            f'<td>{pct(m["vol"])}</td>'
            f'<td>{pct(m["mdd"])}<small>{m["mdd_date"]}</small></td>'
            f'<td>{pct(m["dd"])}<small>고점 {m["high_date"]}</small></td>'
            f'<td>{drawdown_svg(prices[t].dropna(), floor)}</td></tr>')
    filled = prices.ffill().bfill()
    indexed = (filled / filled.iloc[0] * 100).round(2)
    chart = {"dates": [d.strftime("%Y-%m-%d") for d in indexed.index],
             "series": [{"name": t, "values": indexed[t].tolist()} for t in indexed]}
    last_dates = sorted({m["last_date"] for m in metrics.values()})
    values = {
        "ASOF": " ~ ".join(last_dates[i] for i in sorted({0, len(last_dates) - 1})),
        "START": prices.index[0].strftime("%Y-%m-%d"),
        "GENERATED": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "ROWS": "\n".join(rows),
        "FLOOR": pct(floor),
        "TOTAL": f'{load["total"]:,}',
        "DUPS": str(load["duplicates"]),
        "DATA": json.dumps(chart, ensure_ascii=False).replace("<", "\\u003c"),
    }
    html = TEMPLATE
    for key, value in values.items():
        html = html.replace(f"@@{key}@@", value)
    return html


TEMPLATE = """<!DOCTYPE html>
<html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>시장 스냅샷 @@ASOF@@</title>
<style>
:root{color-scheme:light;--bg:#fff;--ink:#191919;--mute:#666;--line:#e4e4e4;
--up:#b3261e;--down:#1757ac;--dd:#257de0;
--s0:#257de0;--s1:#f47230;--s2:#00b894;--s3:#f2a600;--s4:#ee7fac;--s5:#008a17;--s6:#6a4ce2;--s7:#ec4647}
@media(prefers-color-scheme:dark){:root{color-scheme:dark;--bg:#191919;--ink:#efefef;--mute:#9c9c9c;--line:#383838;
--up:#ff8a80;--down:#84b9f3;--dd:#338ced;
--s0:#338ced;--s1:#e76624;--s2:#00a888;--s3:#d28e05;--s4:#e24d8b;--s5:#0aac23;--s6:#9887ef;--s7:#eb6263}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,"Apple SD Gothic Neo","Malgun Gothic","Noto Sans KR",sans-serif}
main{max-width:1080px;margin:auto;padding:32px 20px 48px}
h1{font-size:26px;margin:0}h2{font-size:18px;margin:36px 0 4px}
p{margin:4px 0 12px;color:var(--mute)}
.scroll{overflow-x:auto}
table{border-collapse:collapse;width:100%;min-width:900px;font-variant-numeric:tabular-nums}
th,td{padding:9px 10px;text-align:right;border-bottom:1px solid var(--line);white-space:nowrap}
thead th{font-size:13px;font-weight:600;color:var(--mute)}
th:first-child{text-align:left;padding-left:0}tbody th{font-weight:400}
small{display:block;font-size:12px;color:var(--mute)}
.up{color:var(--up)}.down{color:var(--down)}
.spark{width:150px;height:34px;display:inline-block;vertical-align:middle}
.spark polygon{fill:var(--dd);opacity:.18}.spark polyline{fill:none;stroke:var(--dd);stroke-width:1.5}
#legend{display:flex;flex-wrap:wrap;gap:4px 18px;margin:8px 0}
#legend span::before,#tip i{content:"";display:inline-block;width:16px;height:3px;border-radius:2px;background:var(--c);margin-right:6px;vertical-align:middle}
#plot{position:relative}#plot svg{display:block;width:100%;height:360px;touch-action:pan-y}
#plot svg:focus-visible{outline:2px solid var(--dd)}
#plot text{fill:var(--mute);font-size:12px}
#tip{position:absolute;top:8px;display:none;pointer-events:none;background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:8px 10px;font-size:13px;font-variant-numeric:tabular-nums}
#tip div{display:flex;align-items:center;gap:6px}#tip i{margin:0}#tip b{min-width:52px;text-align:right}
footer{margin-top:32px;font-size:13px;color:var(--mute)}
</style></head><body><main>
<h1>시장 스냅샷</h1>
<p>기준일 @@ASOF@@ · 관측 구간 @@START@@부터 · 수정종가(USD) 기준</p>
<div class="scroll"><table>
<thead><tr><th scope="col">자산</th><th scope="col">수정종가</th><th scope="col">1개월</th><th scope="col">3개월</th><th scope="col">6개월</th><th scope="col">연 변동성</th><th scope="col">MDD</th><th scope="col">고점 대비 낙폭</th><th scope="col">낙폭 추이 (0 ~ @@FLOOR@@)</th></tr></thead>
<tbody>
@@ROWS@@
</tbody></table></div>
<h2>1년 가격 추이</h2>
<p>구간 첫 거래일을 100으로 맞춘 수정종가</p>
<div id="legend"></div>
<div id="plot"><svg tabindex="0" role="img" aria-label="8개 ETF 1년 지수화 가격 추이. 좌우 화살표로 날짜별 값을 볼 수 있습니다."></svg><div id="tip"></div></div>
<footer>상승은 빨강, 하락은 파랑. 1·3·6개월 수익률은 기준일에서 해당 개월 수를 뺀 날(휴장일이면 직전 거래일) 대비.
연 변동성은 일간 수익률 표준편차 × √252. MDD와 고점 대비 낙폭은 관측 구간 1년 안의 고점 기준.<br>
출처 Yahoo Finance(yfinance) · DB 누적 @@TOTAL@@건, 중복 @@DUPS@@건 · 생성 @@GENERATED@@</footer>
</main>
<script>
const D=@@DATA@@,N=D.dates.length,NS="http://www.w3.org/2000/svg";
const plot=document.getElementById("plot"),svg=plot.querySelector("svg"),tip=document.getElementById("tip");
const H=360,L=40,R=10,T=10,B=28;let W,cross,cur=null;
const all=D.series.flatMap(s=>s.values),raw=(Math.max(...all)-Math.min(...all))/5;
const step=[5,10,20,25,50,100,200,500].find(v=>v>=raw)||1000;
const lo=Math.floor(Math.min(...all)/step)*step,hi=Math.ceil(Math.max(...all)/step)*step;
const x=i=>L+i/(N-1)*(W-L-R),y=v=>T+(hi-v)/(hi-lo)*(H-T-B);
function el(n,a,t){const e=document.createElementNS(NS,n);for(const k in a)e.setAttribute(k,a[k]);if(t!=null)e.textContent=t;svg.append(e);return e}
D.series.forEach((s,i)=>{const e=document.createElement("span");e.style.setProperty("--c",`var(--s${i})`);e.textContent=s.name;document.getElementById("legend").append(e)});
function draw(){W=plot.clientWidth;svg.setAttribute("viewBox",`0 0 ${W} ${H}`);svg.replaceChildren();
 for(let v=lo;v<=hi;v+=step){el("line",{x1:L,x2:W-R,y1:y(v),y2:y(v),style:`stroke:var(${v===100?"--mute":"--line"})`});el("text",{x:L-6,y:y(v)+4,"text-anchor":"end"},v)}
 let last=-99;D.dates.forEach((d,i)=>{if(i&&d.slice(0,7)!==D.dates[i-1].slice(0,7)&&x(i)-last>64&&x(i)<W-50){el("text",{x:x(i),y:H-8},d.slice(0,7));last=x(i)}});
 D.series.forEach((s,k)=>el("polyline",{points:s.values.map((v,i)=>x(i).toFixed(1)+","+y(v).toFixed(1)).join(" "),fill:"none","stroke-width":2,"stroke-linejoin":"round",style:`stroke:var(--s${k})`}));
 cross=el("line",{y1:T,y2:H-B,style:"stroke:var(--mute);display:none"});if(cur!=null)show(cur)}
function show(i){cur=Math.max(0,Math.min(N-1,i));const px=x(cur);cross.setAttribute("x1",px);cross.setAttribute("x2",px);cross.style.display="";
 tip.replaceChildren();const h=document.createElement("small");h.textContent=D.dates[cur];tip.append(h);
 D.series.map((s,k)=>({n:s.name,v:s.values[cur],k})).sort((a,b)=>b.v-a.v).forEach(r=>{const d=document.createElement("div"),c=document.createElement("i"),b=document.createElement("b"),n=document.createElement("span");c.style.setProperty("--c",`var(--s${r.k})`);b.textContent=r.v.toFixed(1);n.textContent=r.n;d.append(c,b,n);tip.append(d)});
 tip.style.display="block";tip.style.left=(px>W/2?px-tip.offsetWidth-12:px+12)+"px"}
function hide(){cur=null;cross.style.display="none";tip.style.display="none"}
svg.addEventListener("pointermove",e=>show(Math.round((e.clientX-svg.getBoundingClientRect().left-L)/(W-L-R)*(N-1))));
svg.addEventListener("pointerleave",hide);svg.addEventListener("blur",hide);svg.addEventListener("focus",()=>{if(cur==null)show(N-1)});
svg.addEventListener("keydown",e=>{const d={ArrowLeft:-1,ArrowRight:1}[e.key];if(d){e.preventDefault();show((cur??N-1)+d)}});
addEventListener("resize",draw);draw();
</script></body></html>
"""


# ---------------------------------------------------------------- 실행
def main() -> int:
    ap = argparse.ArgumentParser(description="ETF 스냅샷 갱신")
    ap.add_argument("--db", type=Path, default=BASE_DIR / "market_data.db")
    ap.add_argument("--out", type=Path, default=BASE_DIR / "market_snapshot.html")
    args = ap.parse_args()

    try:
        fetched = fetch_prices()
        with closing(sqlite3.connect(args.db)) as con:
            load = upsert_prices(con, fetched)
            prices = load_window(con, fetched.index[0])
        metrics = {t: compute_metrics(prices[t]) for t in ASSETS}
        tmp = args.out.with_name(args.out.name + ".tmp")
        tmp.write_text(build_html(prices, metrics, load), encoding="utf-8")
        os.replace(tmp, args.out)
    except Exception as e:
        print(f"[실패] {type(e).__name__}: {e}", file=sys.stderr)
        return 1

    print(f"[DB] 수집 {load['fetched']:,}건 = 신규 {load['inserted']:,} + 갱신 "
          f"{load['updated']:,} | 누적 {load['total']:,}건 | 중복 {load['duplicates']}건")
    print(f"{'티커':<4} {'기준일':<8} {'1M':>9} {'3M':>9} {'6M':>9} {'변동성':>6} {'MDD':>9} {'낙폭':>7}")
    for t, m in metrics.items():
        print(f"{t:<6} {m['last_date']} {pct(m['r1'], True):>9} {pct(m['r3'], True):>9} "
              f"{pct(m['r6'], True):>9} {pct(m['vol']):>9} {pct(m['mdd']):>9} {pct(m['dd']):>9}")
    print(f"[HTML] {args.out} ({args.out.stat().st_size:,} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
