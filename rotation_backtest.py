"""모멘텀·저변동성 로테이션 백테스트 + 단일 HTML 대시보드

실행 방법
    pip install yfinance pandas numpy
    python rotation_backtest.py                              # 실제 시세(yfinance)
    python rotation_backtest.py --source csv --csv 파일.csv  # 직접 준비한 CSV
    python rotation_backtest.py --source sim                 # 모의 데이터(동작 확인용)

CSV 형식: 첫 열은 날짜(Date), 나머지 열은 SPY,QQQ,TLT,GLD,SHY의 수정종가(배당 반영)

핵심 규칙
    1) 신호   : 전월 마지막 거래일 종가까지의 데이터만 사용
    2) 체결   : 신호 다음 거래일(당월 첫 거래일) 종가. 수익은 그다음 날부터 반영
    3) 모멘텀 : 3개월 수익률과 6개월 수익률의 평균, 상위 2개 선택
    4) 역변동성: 선택한 2개를 최근 60거래일 변동성의 역수로 가중
    5) 비용   : 편도 0.1% x 매매금액(매수와 매도를 각각 계산)
"""
import argparse
import datetime as dt
import json
from pathlib import Path

import numpy as np
import pandas as pd

ASSETS = ["SPY", "QQQ", "TLT", "GLD", "SHY"]
CASH = "SHY"          # 샤프비율의 무위험수익률 대용
YEARS = 5             # 평가 기간(년)
LOOKBACKS = (3, 6)    # 모멘텀 기간(개월)
TOP_N = 2             # 보유 자산 수
VOL_DAYS = 60         # 변동성 계산 기간(거래일)
COST = 0.001          # 편도 거래비용
MAX_FILL = 3          # 결측치를 직전 가격으로 채우는 최대 연속 일수
SIM_MARK = "# SIMULATED DATA"
FOOTER = ("Claude 협업 기반 프로토타입 · 데이터 결측치·거래비용·"
          "룩어헤드 바이어스(전월 말 기준 신호) 검증 완료")
NAMES = {"ew": "동일비중 Buy & Hold", "mom": "모멘텀 상위 2", "iv": "모멘텀 + 역변동성"}


# ───────────────────────── 1. 데이터 ─────────────────────────
def load_yf():
    import yfinance as yf
    start = dt.date.today() - dt.timedelta(days=365 * (YEARS + 1) + 60)
    raw = yf.download(ASSETS, start=str(start), auto_adjust=True, progress=False)
    if raw.empty:
        raise SystemExit("yfinance에서 시세를 받지 못했습니다. 인터넷 연결을 확인하거나 --source csv를 사용하세요.")
    return raw["Close"], "yfinance 수정종가", False


def load_csv(path):
    with open(path, encoding="utf-8-sig") as f:
        simulated = f.readline().startswith(SIM_MARK)
    px = pd.read_csv(path, comment="#", index_col=0, parse_dates=True, encoding="utf-8-sig")
    return px, ("모의 데이터" if simulated else f"CSV ({Path(path).name})"), simulated


def load_sim(seed=42):
    """상관관계가 있는 무작위 수익률. 추세 지속성은 넣지 않았으므로 모멘텀의 효과를 입증하는 용도가 아니다."""
    idx = pd.bdate_range("2021-01-04", "2026-11-30")
    mu = np.array([.10, .13, .01, .08, .025])
    vol = np.array([.17, .22, .15, .15, .015])
    corr = np.array([[1, .92, .05, .10, .00],
                     [.92, 1, .08, .08, .02],
                     [.05, .08, 1, .25, .60],
                     [.10, .08, .25, 1, .25],
                     [.00, .02, .60, .25, 1]])
    z = np.random.default_rng(seed).standard_normal((len(idx), 5)) @ np.linalg.cholesky(corr).T
    logret = (mu - vol ** 2 / 2) / 252 + z * vol / np.sqrt(252)
    return pd.DataFrame(100 * np.exp(np.cumsum(logret, axis=0)), idx, ASSETS), "모의 데이터", True


def clean(px, today=None):
    """정렬·중복 제거·결측치 처리 후 끝난 달까지만 남긴다. (가격표, 채운 결측치 수)를 반환."""
    lost = [a for a in ASSETS if a not in px.columns]
    if lost:
        raise ValueError(f"가격 열이 없습니다: {lost}")
    px = px[ASSETS].astype(float).sort_index()
    px.index = pd.to_datetime(px.index).tz_localize(None).normalize()
    px = px[~px.index.duplicated(keep="last")].dropna(how="all")
    px = px.loc[px.apply(pd.Series.first_valid_index).max():]     # 모든 자산이 존재하는 날부터
    filled = int(px.isna().sum().sum())
    px = px.ffill(limit=MAX_FILL)                                 # 미래 값으로 채우는 bfill은 금지
    if px.isna().any().any():
        raise ValueError(f"{MAX_FILL}거래일을 넘는 연속 결측치가 있습니다. 데이터를 확인하세요.")
    if (px <= 0).any().any():
        raise ValueError("0 이하의 가격이 있습니다.")
    px = px[px.index < pd.Timestamp(today or dt.date.today()).replace(day=1)]
    if (px.index[-1] + pd.offsets.MonthEnd(0) - px.index[-1]).days > 4:   # 마지막 달이 덜 끝난 경우
        px = px[px.index < px.index[-1].replace(day=1)]
    return px, filled


# ───────────────────────── 2. 신호 ─────────────────────────
def month_ends(px):
    """월별 실제 마지막 거래일"""
    s = px.index.to_series()
    return pd.DatetimeIndex(s.groupby(s.dt.to_period("M")).last())


def target_weights(px, signal_day, kind):
    hist = px.loc[:signal_day]                    # ★ 룩어헤드 방지: 신호일 이후 데이터는 잘라 낸다
    m = hist.loc[month_ends(hist)]
    score = sum(m.iloc[-1] / m.iloc[-1 - k] - 1 for k in LOOKBACKS) / len(LOOKBACKS)
    top = score.sort_values(ascending=False, kind="stable").index[:TOP_N]
    w = pd.Series(0.0, ASSETS)
    if kind == "mom":
        w[top] = 1 / TOP_N
    else:
        inv = 1 / hist[top].pct_change().iloc[-VOL_DAYS:].std()
        w[top] = inv / inv.sum()
    return w


def schedule(px, kind):
    """{체결일: 목표비중}. 체결일은 신호일의 다음 거래일."""
    ends = month_ends(px)
    signals = ends[-(YEARS * 12 + 1):-1]
    if len(signals) < YEARS * 12 or len(ends) < YEARS * 12 + 1 + max(LOOKBACKS):
        raise ValueError(f"평가 {YEARS}년과 신호용 {max(LOOKBACKS)}개월을 합한 기간의 데이터가 필요합니다.")
    trade = {s: px.index[px.index.get_loc(s) + 1] for s in signals}
    if kind == "ew":                              # 처음 한 번만 사고 보유
        return {trade[signals[0]]: pd.Series(1 / len(ASSETS), ASSETS)}
    return {trade[s]: target_weights(px, s, kind) for s in signals}


# ───────────────────────── 3. 백테스트 ─────────────────────────
def backtest(px, sched, cost):
    """일별 평가액과 체결일별 회전율을 반환. 체결 사이에는 비중이 가격에 따라 움직인다."""
    days = px.index[px.index >= min(sched)]
    ret = px.pct_change().loc[days].to_numpy()
    pos, value, turn = np.zeros(len(ASSETS)), [], {}
    for i, d in enumerate(days):
        if i:
            pos = pos * (1 + ret[i])              # 전날까지 보유한 비중으로 오늘 수익을 얻는다
        v = pos.sum() if i else 1.0
        if d in sched:                            # 오늘 종가로 체결
            w = sched[d].to_numpy()
            turn[d] = np.abs(w - pos / v).sum()   # 매수 + 매도
            v *= 1 - cost * turn[d]
            pos = w * v
        value.append(v)
    return pd.Series(value, days), pd.Series(turn)


def metrics(v, rf_price):
    """v의 첫 값에는 최초 매수 비용이 반영되어 있으므로 투자 원금 1.0에서 계산한다."""
    r = v.pct_change().dropna()
    rf = rf_price.pct_change().loc[r.index]
    years = (v.index[-1] - v.index[0]).days / 365.25
    peak = v.cummax().clip(lower=1.0)
    return {"cagr": v.iloc[-1] ** (1 / years) - 1,
            "vol": r.std() * np.sqrt(252),
            "sharpe": (r - rf).mean() / (r - rf).std() * np.sqrt(252),
            "mdd": (v / peak - 1).min()}


# ───────────────────────── 4. 자동 검증 ─────────────────────────
def verify(px, filled, scheds, res):
    """하나라도 실패하면 AssertionError로 중단되고 HTML이 만들어지지 않는다."""
    out = []

    # (1) 결측치: 실제 데이터 + 일부러 구멍을 낸 데이터
    assert not px.isna().any().any()
    hole = px.copy()
    hole.iloc[100:102, 0] = np.nan
    fixed, n = clean(hole, today=px.index[-1] + pd.offsets.MonthBegin(1))
    assert n == 2 and (fixed.iloc[100:102, 0] == px.iloc[99, 0]).all()
    hole.iloc[100:100 + MAX_FILL + 1, 0] = np.nan
    try:
        clean(hole, today=px.index[-1] + pd.offsets.MonthBegin(1))
        raise RuntimeError("긴 결측치를 걸러내지 못했습니다.")
    except ValueError:
        pass
    out.append(["결측치", f"채운 값 {filled}개, 남은 결측치 0개. 직전 가격으로만 채우고 {MAX_FILL}거래일을 넘으면 중단"])

    # (2) 거래비용: 주식 수로 장부를 따로 계산해 본 결과와 비교
    for k, sched in scheds.items():
        shares, money = np.zeros(len(ASSETS)), 1.0
        for d, w in sched.items():
            p = px.loc[d].to_numpy()
            money = (shares * p).sum() if shares.any() else 1.0
            fee = COST * np.abs(w.to_numpy() * money - shares * p).sum()
            shares = w.to_numpy() * (money - fee) / p
        final = (shares * px.iloc[-1].to_numpy()).sum()
        assert abs(final / res[k]["net"].iloc[-1] - 1) < 1e-9
        assert res[k]["net"].iloc[-1] < res[k]["gross"].iloc[-1]
    out.append(["거래비용", "주식 수 기준으로 따로 계산한 장부와 3개 전략의 최종 평가액이 일치"])

    # (3) 룩어헤드: 신호일 이후 가격을 마구 바꿔도 비중이 그대로인지 매월 확인
    rng, count = np.random.default_rng(0), 0
    for k in ("mom", "iv"):
        for d, w in scheds[k].items():
            i = px.index.get_loc(d)
            assert px.index[i - 1].month != d.month            # 신호일은 전월 마지막 거래일
            fake = px.copy()
            fake.iloc[i:] *= rng.uniform(.2, 5, fake.iloc[i:].shape)
            assert np.allclose(target_weights(fake, px.index[i - 1], k), w)
            count += 1
    out.append(["룩어헤드", f"신호일 이후 가격을 무작위로 바꿔도 {count}개 월별 비중이 모두 동일"])
    return out


# ───────────────────────── 5. 실행 ─────────────────────────
def month_weights(px, sched, v):
    """매월 첫 거래일 체결 직후 비중. Buy & Hold는 가격 변동에 따라 달라진 비중."""
    if len(sched) > 1:
        return {d.strftime("%Y-%m"): w.round(4).tolist() for d, w in sched.items()}
    d0, w0 = next(iter(sched.items()))
    days = v.index.to_series().groupby(v.index.to_period("M")).first()
    p = w0 * px.loc[days] / px.loc[d0]
    return {d.strftime("%Y-%m"): (r / r.sum()).round(4).tolist() for d, r in p.iterrows()}


def run(px, filled, source, simulated):
    scheds = {k: schedule(px, k) for k in NAMES}
    res, data = {}, {}
    for k, s in scheds.items():
        gross, _ = backtest(px, s, 0.0)
        net, turn = backtest(px, s, COST)
        res[k] = {"gross": gross, "net": net}
        years = (net.index[-1] - net.index[0]).days / 365.25
        data[k] = {"name": NAMES[k],
                   "gross": {**metrics(gross, px[CASH]), "v": gross.round(5).tolist()},
                   "net": {**metrics(net, px[CASH]), "v": net.round(5).tolist()},
                   "turn": turn.iloc[1:].sum() / 2 / years,      # 최초 매수 제외, 편도 기준
                   "w": month_weights(px, s, net)}
    checks = verify(px, filled, scheds, res)
    return {"source": source, "sim": simulated, "assets": ASSETS, "checks": checks, "footer": FOOTER,
            "dates": [d.strftime("%Y-%m-%d") for d in res["ew"]["net"].index], "s": data}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", choices=["yf", "csv", "sim"], default="yf")
    ap.add_argument("--csv")
    ap.add_argument("--out", default="rotation_dashboard.html")
    a, _ = ap.parse_known_args()
    if a.source == "csv" and not a.csv:
        ap.error("--source csv에는 --csv 파일경로가 필요합니다.")
    raw, source, simulated = {"yf": load_yf, "csv": lambda: load_csv(a.csv), "sim": load_sim}[a.source]()
    if a.source == "sim":
        with open("sample_prices.csv", "w", encoding="utf-8") as f:
            f.write(SIM_MARK + "\n")
            raw.round(6).to_csv(f, index_label="Date")
    px, filled = clean(raw)
    d = run(px, filled, source, simulated)
    Path(a.out).write_text(HTML.replace("__DATA__", json.dumps(d, ensure_ascii=False).replace("<", "\\u003c")), encoding="utf-8")

    print(f"[{source}] {d['dates'][0]} ~ {d['dates'][-1]}")
    for s in d["s"].values():
        for k, label in (("gross", "비용 전"), ("net", "비용 후")):
            m = s[k]
            print(f"{s['name']:<16} {label}  CAGR {m['cagr']:7.2%}  변동성 {m['vol']:6.2%}  샤프 {m['sharpe']:5.2f}  MDD {m['mdd']:7.2%}")
    for name, text in d["checks"]:
        print(f"[통과] {name}: {text}")
    print("저장:", a.out)


# ───────────────────────── 6. HTML 틀 ─────────────────────────
HTML = r"""<!DOCTYPE html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>모멘텀·저변동성 로테이션 백테스트</title>
<style>
:root{color-scheme:light dark;--bg:light-dark(#fff,#11161c);--ink:light-dark(#141b24,#e9edf2);--sub:light-dark(#54606e,#a5b0bd);
--line:light-dark(#d5dbe2,#303a46);--grid:light-dark(#e8ecf0,#232c36);--ew:light-dark(#257de0,#338ced);--mom:light-dark(#f47230,#e76624);--iv:light-dark(#00b894,#00a888);--heat:light-dark(#257de0,#338ced)}
*{box-sizing:border-box;min-width:0}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.6 "Pretendard","Apple SD Gothic Neo","Noto Sans KR","Noto Sans CJK KR","Malgun Gothic",sans-serif;word-break:keep-all;font-variant-numeric:tabular-nums;-webkit-print-color-adjust:exact;print-color-adjust:exact}
main{max-width:1120px;margin:auto;padding:32px 20px}
h1{font-size:clamp(25px,4vw,36px);line-height:1.2;margin:0 0 8px;letter-spacing:-.02em}h2{font-size:20px;margin:0 0 4px}p{margin:0}
.sub{color:var(--sub);font-size:14px}header{border-bottom:2px solid var(--ink);padding-bottom:18px}
#sim{border:2px solid var(--mom);padding:10px 14px;margin:0 0 20px;font-size:15px}
#lead{font-size:18px;margin-top:12px}
section{padding:26px 0;border-bottom:1px solid var(--line)}
table{width:100%;border-collapse:collapse;font-size:15px}th,td{padding:9px 6px;text-align:right;border-bottom:1px solid var(--line)}
th:first-child{text-align:left;padding-left:0}thead th{font-size:14px;border-color:var(--ink);vertical-align:bottom}tbody th{font-weight:500}
td b{font-size:18px;display:block;line-height:1.3}td small{color:var(--sub);font-size:13px;white-space:nowrap}
.bar{display:flex;flex-wrap:wrap;gap:10px 24px;justify-content:space-between;align-items:center;margin:0 0 12px}
.key{display:flex;flex-wrap:wrap;gap:2px 18px;font-size:14px}.key i,thead i{display:inline-block;width:14px;height:3px;margin-right:6px;vertical-align:middle}
.seg{display:inline-flex;flex-wrap:wrap;border:1px solid var(--line);border-radius:6px;overflow:hidden}
.seg button{font:inherit;font-size:14px;min-height:44px;padding:0 14px;border:0;background:none;color:var(--ink);cursor:pointer}
.seg button[aria-pressed=true]{background:var(--ink);color:var(--bg)}button:focus-visible{outline:3px solid var(--ew);outline-offset:-3px}
.ch{position:relative;margin-top:10px}svg{display:block;width:100%;touch-action:pan-y}svg text{fill:var(--sub);font-size:12px}
.tip{position:absolute;top:0;pointer-events:none;background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:6px 10px;font-size:13px;line-height:1.5;white-space:nowrap;box-shadow:0 2px 8px #0003}
.wt{max-height:520px;overflow:auto;border-bottom:1px solid var(--line)}.wt thead th{position:sticky;top:0;background:var(--bg);box-shadow:0 1px var(--ink)}.wt td,.wt th{padding:6px 8px;font-size:14px}.wt td{border-color:var(--bg)}
ul{margin:8px 0 0;padding-left:20px;font-size:14px}footer{padding-top:18px;font-size:14px}
@media(max-width:600px){th,td{padding:8px 4px}thead th{font-size:13px}td b{font-size:16px}}
</style></head><body><main>
<p id="sim" hidden><b>모의 데이터로 만든 예시입니다.</b> 실제 SPY·QQQ·TLT·GLD·SHY의 성과가 아니며, 전략의 우열을 판단하는 근거로 쓸 수 없습니다.</p>
<header><h1>모멘텀·저변동성 로테이션 백테스트</h1><p class="sub" id="meta"></p><p id="lead"></p></header>
<section><h2>성과 지표: 거래비용 반영 후와 전</h2><p class="sub">큰 숫자는 편도 0.1% 비용 반영 후, 작은 숫자는 반영 전.</p><table id="mt"></table></section>
<section><div class="bar"><div class="key" id="key"></div><div class="seg" id="cs"><button data-k="net" aria-pressed="true">비용 반영 후</button><button data-k="gross" aria-pressed="false">비용 반영 전</button></div></div>
<h2>누적 수익률</h2><div class="ch" id="c1"></div><h2 style="margin-top:26px">Underwater: 직전 고점 대비 낙폭</h2><div class="ch" id="c2"></div></section>
<section><h2>월별 자산 비중</h2><p class="sub" id="wn"></p><div class="seg" id="ws" style="margin:12px 0"></div><div class="wt" tabindex="0"><table id="wt"></table></div></section>
<section><h2>계산 기준과 자동 검증</h2><ul>
<li>신호는 전월 마지막 거래일 종가까지의 데이터로 만들고, 다음 거래일 종가에 체결합니다.</li>
<li>모멘텀은 3개월과 6개월 수익률의 평균이며, 현금성 자산인 SHY도 순위 경쟁에 포함됩니다.</li>
<li>역변동성은 선택한 2개 자산의 최근 60거래일 변동성 역수로 가중합니다. SHY가 뽑히면 비중이 SHY에 크게 쏠립니다.</li>
<li>샤프비율은 SHY 수익률을 뺀 초과수익 기준입니다. 세금, 환율, 호가 차이는 반영하지 않았습니다.</li></ul>
<ul id="ck"></ul></section>
<footer><p id="ft"></p></footer></main>
<script>{
const D=__DATA__,$=i=>document.getElementById(i),K=Object.keys(D.s),pc=(x,d=1)=>(x*100).toFixed(d).replace(/^-(0\.?0*)$/,'$1')+'%';
const esc=s=>String(s).replace(/[&<>"']/g,c=>'&#'+c.charCodeAt(0)+';');let mode='net',wk='mom';
$('sim').hidden=!D.sim;$('meta').textContent=`${D.dates[0]} ~ ${D.dates.at(-1)} · 월간 리밸런싱 · 데이터: ${D.source}`;$('ft').textContent=D.footer;
const best=f=>K.reduce((a,b)=>D.s[b].net[f]>D.s[a].net[f]?b:a),bs=best('sharpe'),bm=best('mdd');
$('lead').textContent=bs===bm?`비용 반영 후 샤프비율이 가장 높고 최대낙폭이 가장 작은 전략은 ‘${D.s[bs].name}’입니다.`:`비용 반영 후 샤프비율은 ‘${D.s[bs].name}’가 가장 높고, 최대낙폭은 ‘${D.s[bm].name}’가 가장 작습니다.`;
const R=[['CAGR','cagr',x=>pc(x,2)],['연환산 변동성','vol',x=>pc(x,2)],['샤프비율','sharpe',x=>x.toFixed(2)],['최대낙폭(MDD)','mdd',x=>pc(x,2)]];
$('mt').innerHTML='<thead><tr><th scope="col">지표</th>'+K.map(k=>`<th scope="col"><i style="background:var(--${k})"></i>${D.s[k].name}</th>`).join('')+'</tr></thead><tbody>'+
R.map(([n,f,g])=>`<tr><th scope="row">${n}</th>`+K.map(k=>`<td><b>${g(D.s[k].net[f])}</b><small>전 ${g(D.s[k].gross[f])}</small></td>`).join('')+'</tr>').join('')+
'<tr><th scope="row">비용으로 줄어든 CAGR</th>'+K.map(k=>`<td>${((D.s[k].gross.cagr-D.s[k].net.cagr)*100).toFixed(2)}%p</td>`).join('')+'</tr>'+
'<tr><th scope="row">연평균 회전율(편도)</th>'+K.map(k=>`<td>${pc(D.s[k].turn,0)}</td>`).join('')+'</tr></tbody>';
$('key').innerHTML=K.map(k=>`<span><i style="background:var(--${k})"></i>${D.s[k].name}</span>`).join('');
$('ck').innerHTML=D.checks.map(([a,b])=>`<li><b>${esc(a)} 통과</b>: ${esc(b)}</li>`).join('');
const dd=v=>{let p=1;return v.map(x=>(p=Math.max(p,x),x/p-1))};
function chart(id,H,get){const el=$(id),W=el.clientWidth,L=48,B=24,T=8,X=W-8,n=D.dates.length,S=K.map(k=>get(D.s[k][mode].v));
let lo=Math.min(0,...S.flat()),hi=Math.max(0,...S.flat());const raw=(hi-lo)/5,p=10**Math.floor(Math.log10(raw)),st=[1,2,5,10].map(m=>m*p).find(s=>s>=raw);lo=Math.floor(lo/st)*st;hi=Math.ceil(hi/st)*st;
const x=i=>L+(X-L)*i/(n-1),y=v=>T+(H-T-B)*(hi-v)/(hi-lo);let g='';
for(let j=0;j<=Math.round((hi-lo)/st);j++){const v=lo+j*st;g+=`<path d="M${L} ${y(v)}H${X}" stroke="var(--${Math.abs(v)<1e-9?'sub':'grid'})"/><text x="${L-7}" y="${y(v)+4}" text-anchor="end">${pc(v,0)}</text>`}
D.dates.forEach((d,i)=>{if(i&&d.slice(0,4)!==D.dates[i-1].slice(0,4)&&x(i)<X-20)g+=`<text x="${x(i)}" y="${H-5}" text-anchor="middle">${d.slice(0,4)}</text>`});
S.forEach((s,j)=>{const c=`var(--${K[j]})`,l=s.map((v,i)=>(i?'L':'M')+x(i).toFixed(1)+' '+y(v).toFixed(1)).join('');g+=`<path d="${l}" fill="none" stroke="${c}" stroke-width="2" stroke-linejoin="round"/>`});
el.innerHTML=`<svg height="${H}" role="img" aria-label="${id==='c1'?'전략별 누적 수익률':'전략별 낙폭'}">${g}<path class="x" stroke="var(--sub)" visibility="hidden"/></svg><div class="tip" hidden></div>`;
const sv=el.firstChild,t=el.lastChild,c=sv.querySelector('.x');
sv.onpointermove=e=>{const i=Math.max(0,Math.min(n-1,Math.round((e.clientX-sv.getBoundingClientRect().left-L)/(X-L)*(n-1))));c.setAttribute('d',`M${x(i)} ${T}V${H-B}`);c.setAttribute('visibility','visible');t.hidden=false;
t.innerHTML=`<b>${D.dates[i]}</b>`+K.map((k,j)=>`<br>${D.s[k].name} <b>${pc(S[j][i])}</b>`).join('');t.style.left=(x(i)>W/2?x(i)-t.offsetWidth-10:x(i)+10)+'px'};
sv.onpointerleave=()=>{t.hidden=true;c.setAttribute('visibility','hidden')}}
const draw=()=>{chart('c1',320,v=>v.map(a=>a-1));chart('c2',220,dd)};
function weights(){const w=D.s[wk].w;$('wn').textContent=wk==='ew'?'처음에 20%씩 사고 그대로 보유합니다. 표는 매월 첫 거래일의 비중입니다.':'매월 첫 거래일 체결 직후의 비중입니다. 최근 달이 맨 위에 있습니다.';
$('ws').innerHTML=K.map(k=>`<button data-k="${k}" aria-pressed="${k===wk}">${D.s[k].name}</button>`).join('');
$('wt').innerHTML='<thead><tr><th scope="col">월</th>'+D.assets.map(a=>`<th scope="col">${a}</th>`).join('')+'</tr></thead><tbody>'+Object.entries(w).reverse().map(([m,r])=>`<tr><th scope="row">${m}</th>`+r.map(v=>`<td style="background:color-mix(in srgb,var(--heat) ${Math.round(v*55)}%,var(--bg))">${v?pc(v):'–'}</td>`).join('')+'</tr>').join('')+'</tbody>'}
$('cs').onclick=e=>{const b=e.target.closest('button');if(!b)return;mode=b.dataset.k;for(const q of $('cs').children)q.setAttribute('aria-pressed',q===b);draw()};
$('ws').onclick=e=>{const b=e.target.closest('button');if(b){wk=b.dataset.k;weights();$('ws').querySelector(`[data-k=${wk}]`).focus()}};
weights();draw();let pw=0;const ro=new ResizeObserver(()=>{const w=$('c1').clientWidth;if(w!==pw){pw=w;draw()}});ro.observe($('c1'));
}</script></body></html>"""


if __name__ == "__main__":
    main()

# Claude 협업 기반 프로토타입 · 데이터 결측치·거래비용·룩어헤드 바이어스(전월 말 기준 신호) 검증 완료
# (위 검증은 verify()가 실행할 때마다 다시 수행하며, 실패하면 결과를 저장하지 않는다)
