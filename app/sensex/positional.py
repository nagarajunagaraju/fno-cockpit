"""'Smart Money Quality' positional setup (daily + 15-min), backtest on Kite history.

Setup (CE side; PE is the mirror):
  1. Market: NIFTY close > its 50 DMA.            2. Stock: close > 200 DMA and 50 DMA rising.
  3. Sector index close > its 50 DMA (if mapped). 4. Smart money: futures OI up over the last 10 days.
  5. Liquidity sweep: today's low breaks the lowest low of the previous 20 days and the day closes back
     above that level, in the upper half of its range (stop hunt, then reclaim).
  6. Entry: in the next 3 sessions, a 15-min close above the highest high of the previous 8 15-min bars
     (structure break / CHoCH). Entry = that close.
  7. SL = sweep low - 0.1%. Target = highest high of the last 40 sessions. Only if reward:risk >= min_rr.
  8. Stop to cost at +2R. Exit at target, stop, or after 15 sessions (close).
Portfolio: max 5 new trades per calendar month, max 2 open at a time, taken in time order.
Results in underlying R (1R = entry-SL). Costs of 0.07R per trade removed.
"""
from __future__ import annotations

import datetime as dt
import json
from collections import defaultdict
from pathlib import Path

from ..engine.sectors import sector_of

COST_R = 0.07


def _sma(xs, n, i):
    return sum(xs[i - n + 1:i + 1]) / n if i + 1 >= n else None


def fetch(kite, token, start, end, interval, cache: Path, oi=False, continuous=False, chunk_days=180):
    cache.mkdir(parents=True, exist_ok=True)
    out = []
    d = start
    while d <= end:
        e = min(d + dt.timedelta(days=chunk_days), end)
        f = cache / f"{token}_{interval}_{d}_{e}{'_oi' if oi else ''}{'_c' if continuous else ''}.json"
        if f.exists() and e < end - dt.timedelta(days=1):
            rows = json.loads(f.read_text())
        else:
            kw = {"oi": True} if oi else {}
            if continuous:
                kw["continuous"] = True
            rows = [{"d": c["date"].strftime("%Y-%m-%d"), "t": c["date"].strftime("%H:%M"), "o": c["open"], "h": c["high"],
                     "l": c["low"], "c": c["close"], "v": c.get("volume", 0), "oi": c.get("oi")}
                    for c in kite.historical_data(token, d, e, interval, **kw)]
            f.write_text(json.dumps(rows))
        out += rows
        d = e + dt.timedelta(days=1)
    return out


def setups(daily, fut_oi, nifty, sector, cfg):
    """Daily scan -> list of setup dicts (known at that day's close)."""
    dates = [r["d"] for r in daily]
    c = [r["c"] for r in daily]
    n_by = {r["d"]: r["c"] for r in nifty}
    n_dates = [r["d"] for r in nifty]
    n_c = [r["c"] for r in nifty]
    n_idx = {d: i for i, d in enumerate(n_dates)}
    s_idx = {r["d"]: i for i, r in enumerate(sector or [])}
    s_c = [r["c"] for r in (sector or [])]
    oi_by = {r["d"]: r["oi"] for r in fut_oi if r.get("oi")}
    out = []
    for i in range(210, len(daily)):
        r = daily[i]
        d = r["d"]
        ni = n_idx.get(d)
        if ni is None or ni < 50:
            continue
        n50 = _sma(n_c, 50, ni)
        s200, s50, s50p = _sma(c, 200, i), _sma(c, 50, i), _sma(c, 50, i - 10)
        lb = cfg.get("sweep_lb", 20)
        lows20 = min(x["l"] for x in daily[i - lb:i])
        highs20 = max(x["h"] for x in daily[i - lb:i])
        vm = cfg.get("vol_mult", 0)
        if vm:
            av = sum(x.get("v", 0) for x in daily[i - 20:i]) / 20
            if not av or r.get("v", 0) < vm * av:
                continue
        rng = r["h"] - r["l"] or 1e-9
        clv = ((r["c"] - r["l"]) - (r["h"] - r["c"])) / rng
        si = s_idx.get(d)
        sec_ok = {"BULL": True, "BEAR": True}
        if sector and si is not None and si >= 50:
            s50x = _sma(s_c, 50, si)
            sec_ok = {"BULL": s_c[si] > s50x, "BEAR": s_c[si] < s50x}
        oi_now, oi_then = oi_by.get(d), oi_by.get(dates[i - 10])
        oi_up = (oi_now and oi_then and oi_now > oi_then) if cfg["oi_filter"] else True
        # bull: sweep below 20-day low and reclaim
        if (n_c[ni] > n50 and r["c"] > s200 and s50 > s50p and sec_ok["BULL"] and oi_up
                and r["l"] < lows20 and r["c"] > lows20 and clv > 0):
            tgt = max(x["h"] for x in daily[i - 40:i])
            out.append({"i": i, "d": d, "side": "BULL", "sweep": r["l"], "target": tgt})
        if (n_c[ni] < n50 and r["c"] < s200 and s50 < s50p and sec_ok["BEAR"] and oi_up
                and r["h"] > highs20 and r["c"] < highs20 and clv < 0):
            tgt = min(x["l"] for x in daily[i - 40:i])
            out.append({"i": i, "d": d, "side": "BEAR", "sweep": r["h"], "target": tgt})
    return out


def simulate(sym, daily, m15_by_day, sus, cfg):
    trades = []
    dates = [r["d"] for r in daily]
    busy_until = ""
    for s in sus:
        if s["d"] <= busy_until:
            continue
        up = s["side"] == "BULL"
        sl = s["sweep"] * (0.999 if up else 1.001)
        entry = None
        # entry window: next 3 sessions, 15-min structure break
        for k in range(1, 4):
            if s["i"] + k >= len(daily):
                break
            day = dates[s["i"] + k]
            bars = m15_by_day.get(day) or []
            for j in range(8, len(bars)):
                b = bars[j]
                if (up and b["l"] <= sl) or (not up and b["h"] >= sl):
                    entry = "INVALID"
                    break
                ref = max(x["h"] for x in bars[j - 8:j]) if up else min(x["l"] for x in bars[j - 8:j])
                if (up and b["c"] > ref) or (not up and b["c"] < ref):
                    entry = {"day": day, "t": b["t"], "px": b["c"], "k": s["i"] + k, "j": j}
                    break
            if entry:
                break
        if not entry or entry == "INVALID":
            continue
        px = entry["px"]
        risk = abs(px - sl)
        if risk <= 0:
            continue
        rr = abs(s["target"] - px) / risk
        if rr < cfg["min_rr"] or (up and s["target"] <= px) or (not up and s["target"] >= px):
            continue
        res, exit_d, why = manage(daily, dates, entry["k"], px, sl, risk, s["target"], up, cfg)
        if res is None:
            continue          # still open at the end of data
        busy_until = exit_d
        trades.append({"symbol": sym, "side": s["side"], "setup_day": s["d"], "entry_day": entry["day"],
                       "entry_t": entry["t"], "exit_day": exit_d, "exit": why, "rr": round(rr, 1),
                       "r": round(res - COST_R, 2), "risk_pct": round(risk / px * 100, 2)})
    return trades


def plan_levels(px, sl, target, up):
    """T1 = 2R (book half, SL to cost), T2 = liquidity target."""
    risk = abs(px - sl)
    t1 = px + 2 * risk if up else px - 2 * risk
    if (up and t1 >= target) or (not up and t1 <= target):
        t1 = (px + target) / 2
    return t1


def manage(daily, dates, k0, px, sl, risk, target, up, cfg):
    """Daily management as the user follows it: SL on a daily CLOSE beyond the stop (exit at that close),
    T1 (2R) touched -> half booked + stop to cost, T2 touched -> rest booked, max_hold sessions then exit at close.
    Returns (R, exit_day, why) or (None, ..) if the data ends first."""
    sgn = 1 if up else -1
    t1 = plan_levels(px, sl, target, up)
    t1_r = abs(t1 - px) / risk
    t2_r = abs(target - px) / risk
    stop, half, booked = sl, False, 0.0
    last_k = min(len(daily) - 1, k0 + cfg["max_hold"] - 1)
    for k in range(k0, last_k + 1):
        b = daily[k]
        if not half and ((b["h"] >= t1) if up else (b["l"] <= t1)):
            half, booked, stop = True, 0.5 * t1_r, px
        if half and ((b["h"] >= target) if up else (b["l"] <= target)):
            return booked + 0.5 * t2_r, dates[k], "T2"
        if (b["c"] < stop) if up else (b["c"] > stop):
            leg = (b["c"] - px) / risk * sgn
            return (booked + 0.5 * leg if half else leg), dates[k], ("COST" if half else "SL")
    if k0 + cfg["max_hold"] - 1 >= len(daily):
        return None, None, None
    leg = (daily[last_k]["c"] - px) / risk * sgn
    return (booked + 0.5 * leg if half else leg), dates[last_k], "TIME"


def portfolio(trades, per_month=5, max_open=2):
    taken = []
    month_n = defaultdict(int)
    for t in sorted(trades, key=lambda x: (x["entry_day"], x["entry_t"])):
        m = t["entry_day"][:7]
        if month_n[m] >= per_month:
            continue
        open_now = [x for x in taken if x["exit_day"] >= t["entry_day"]]
        if len(open_now) >= max_open:
            continue
        taken.append(t)
        month_n[m] += 1
    return taken


def stats(tr):
    if not tr:
        return {"trades": 0}
    r = [t["r"] for t in tr]
    eq = peak = dd = 0.0
    streak = worst = 0
    for x in r:
        eq += x
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
        streak = streak + 1 if x <= 0 else 0
        worst = max(worst, streak)
    wins = [x for x in r if x > 0]
    months = len({t["entry_day"][:7] for t in tr})
    return {"trades": len(r), "win_pct": round(len(wins) / len(r) * 100, 1), "avg_r": round(sum(r) / len(r), 2),
            "total_r": round(sum(r), 1), "avg_win_r": round(sum(wins) / len(wins), 2) if wins else 0,
            "max_dd_r": round(dd, 1), "max_loss_streak": worst,
            "best_r": max(r), "trades_per_month": round(len(r) / max(1, months), 1),
            "exits": {k: sum(1 for t in tr if t["exit"] == k) for k in sorted({t["exit"] for t in tr})}}


GRID = {"sweep_lb": [10, 20], "vol_mult": [0, 1.5], "oi_filter": [True, False], "min_rr": [3, 4, 5],
        "max_hold": [10, 15]}


def combos():
    import itertools
    keys = list(GRID)
    return [dict(zip(keys, v)) for v in itertools.product(*GRID.values())]


def load_stock(kite, u, start, end, m15_start, cache):
    daily = fetch(kite, u["cash"], start, end, "day", cache, chunk_days=1900)
    fut = fetch(kite, u["fut_token"], start, end, "day", cache, oi=True, continuous=True, chunk_days=1900) \
        if u.get("fut_token") else []
    m15 = fetch(kite, u["cash"], m15_start, end, "15minute", cache, chunk_days=190) if m15_start else []
    m15_by = defaultdict(list)
    for b in m15:
        m15_by[b["d"]].append(b)
    return daily, fut, m15_by


def sector_daily(kite, sec, start, end, cache, memo):
    if sec == "UNMAPPED":
        return None
    if sec not in memo:
        try:
            tok = kite.quote([f"NSE:{sec}"])[f"NSE:{sec}"]["instrument_token"]
            memo[sec] = fetch(kite, tok, start, end, "day", cache, chunk_days=1900)
        except Exception:
            memo[sec] = None
    return memo[sec]


def run(kite, universe, cache: Path, years: float = 3.0, progress=None) -> dict:
    """universe: [{"symbol", "cash", "fut_token"}]. Tries every rule combination, picks on the first
    2/3 of the period (train), verifies on the last 1/3 (test)."""
    end = dt.date.today()
    start = end - dt.timedelta(days=int(365 * years) + 320)       # + warm-up for the 200 DMA
    m15_start = end - dt.timedelta(days=int(365 * years))
    split = (m15_start + dt.timedelta(days=int(365 * years * 2 / 3))).isoformat()
    q = kite.quote(["NSE:NIFTY 50"])
    nifty = fetch(kite, q["NSE:NIFTY 50"]["instrument_token"], start, end, "day", cache, chunk_days=1900)
    memo: dict = {}
    cs = combos()
    per = [[] for _ in cs]
    notes = []
    for n, u in enumerate(universe):
        if progress:
            progress(f"{n + 1}/{len(universe)} {u['symbol']}")
        try:
            daily, fut, m15_by = load_stock(kite, u, start, end, m15_start, cache)
        except Exception as e:
            notes.append(f"{u['symbol']}: {e}")
            continue
        sec = sector_daily(kite, sector_of(u["symbol"]), start, end, cache, memo)
        for k, c in enumerate(cs):
            cfg = dict(c)
            if not fut:
                if cfg["oi_filter"]:
                    continue
            sus = [x for x in setups(daily, fut, nifty, sec, cfg) if x["d"] >= m15_start.isoformat()]
            per[k] += simulate(u["symbol"], daily, m15_by, sus, cfg)
    rows = []
    for c, tr in zip(cs, per):
        taken = portfolio(tr)
        rows.append({"rules": c, "all": stats(taken), "train": stats([t for t in taken if t["entry_day"] < split]),
                     "test": stats([t for t in taken if t["entry_day"] >= split]), "recent": taken[-20:]})

    def good_train(s):
        return s.get("trades", 0) >= 15 and s.get("avg_r", -9) >= 0.3 and s.get("max_dd_r", -99) >= -8

    def good_test(s):
        return s.get("trades", 0) >= 6 and s.get("avg_r", -9) >= 0.2 and s.get("max_dd_r", -99) >= -8

    picked = sorted([r for r in rows if good_train(r["train"])], key=lambda r: -r["train"]["total_r"])[:8]
    for r in picked:
        r["passed_test"] = good_test(r["test"])
    winner = next((r for r in picked if r["passed_test"]), None)
    if winner:
        t = winner["test"]
        verdict = {"label": "QUALITY EDGE",
                   "text": f"Best rule verify period (last 1 year) lo kuda pass: avg {t['avg_r']:+.2f}R/trade, win {t['win_pct']}%, "
                           f"{t['trades']} trades. Ee rule live lo automatic ga pettanu - 1 month paper, tarvata 1 lot."}
    elif picked:
        verdict = {"label": "NO EDGE", "text": "Train lo baga unna rules verify period lo fail ayyayi. Live pettaledu."}
    else:
        verdict = {"label": "NO EDGE", "text": "Ye combination kuda train period lo quality criteria pass avvaledu. Live pettaledu."}
    best_all = max(rows, key=lambda r: r["all"].get("total_r", -99))
    return {"ok": True, "stocks": len(universe), "years": years, "combos": len(cs), "split": split,
            "verdict": verdict, "winner": winner, "top": picked, "best_overall": best_all,
            "criteria": "Train: >=15 trades, avg >= +0.3R, DD >= -8R. Verify (last 1y): >=6 trades, avg >= +0.2R. Costs 0.07R/trade.",
            "notes": ["R = stock lo SL distance. Monthly ITM option (delta ~0.7) lo sumaru 0.7x; theta valla konchem takkuva.",
                      "Results dates history ledu - live lo results unna stocks skip.",
                      "Universe = ippati top liquid stocks (survivorship bias).",
                      "Max 5 trades/month, 2 open at a time."] + notes[:5]}
