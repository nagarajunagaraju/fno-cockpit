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
        lows20 = min(x["l"] for x in daily[i - 20:i])
        highs20 = max(x["h"] for x in daily[i - 20:i])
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
        stop, be = sl, False
        res, exit_d, why = None, None, None
        k0 = entry["k"]
        for k in range(k0, min(len(daily), k0 + cfg["max_hold"])):
            day = dates[k]
            bars = m15_by_day.get(day) or [{"t": "x", "h": daily[k]["h"], "l": daily[k]["l"], "c": daily[k]["c"]}]
            start = entry["j"] + 1 if k == k0 else 0
            for b in bars[start:]:
                if (up and b["l"] <= stop) or (not up and b["h"] >= stop):
                    res, exit_d, why = ((stop - px) / risk * (1 if up else -1)), day, ("COST" if be else "SL")
                    break
                if (up and b["h"] >= s["target"]) or (not up and b["l"] <= s["target"]):
                    res, exit_d, why = rr, day, "TARGET"
                    break
                if not be and ((b["h"] - px) if up else (px - b["l"])) >= 2 * risk:
                    be, stop = True, px
            if res is not None:
                break
        if res is None:
            last = daily[min(len(daily) - 1, k0 + cfg["max_hold"] - 1)]
            if k0 + cfg["max_hold"] - 1 >= len(daily):
                continue     # still open at the end of data
            res, exit_d, why = (last["c"] - px) / risk * (1 if up else -1), last["d"], "TIME"
        busy_until = exit_d
        trades.append({"symbol": sym, "side": s["side"], "setup_day": s["d"], "entry_day": entry["day"],
                       "entry_t": entry["t"], "exit_day": exit_d, "exit": why, "rr": round(rr, 1),
                       "r": round(res - COST_R, 2), "risk_pct": round(risk / px * 100, 2)})
    return trades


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


VARIANTS = {"RR 1:3": {"min_rr": 3, "oi_filter": True}, "RR 1:4 (main)": {"min_rr": 4, "oi_filter": True},
            "RR 1:5": {"min_rr": 5, "oi_filter": True}, "RR 1:4 no OI filter": {"min_rr": 4, "oi_filter": False}}


def run(kite, universe, cache: Path, years: float = 3.0, progress=None) -> dict:
    """universe: [{"symbol", "cash", "fut_token"}]."""
    end = dt.date.today()
    start = end - dt.timedelta(days=int(365 * years) + 320)       # + warm-up for the 200 DMA
    m15_start = end - dt.timedelta(days=int(365 * years))
    q = kite.quote(["NSE:NIFTY 50"])
    nifty = fetch(kite, q["NSE:NIFTY 50"]["instrument_token"], start, end, "day", cache, chunk_days=1900)
    sectors = {}
    per_variant = {k: [] for k in VARIANTS}
    notes = []
    for n, u in enumerate(universe):
        if progress:
            progress(f"{n + 1}/{len(universe)} {u['symbol']}")
        try:
            daily = fetch(kite, u["cash"], start, end, "day", cache, chunk_days=1900)
            fut = fetch(kite, u["fut_token"], start, end, "day", cache, oi=True, continuous=True, chunk_days=1900) \
                if u.get("fut_token") else []
            m15 = fetch(kite, u["cash"], m15_start, end, "15minute", cache, chunk_days=190)
        except Exception as e:
            notes.append(f"{u['symbol']}: {e}")
            continue
        sec = sector_of(u["symbol"])
        if sec != "UNMAPPED" and sec not in sectors:
            try:
                tok = kite.quote([f"NSE:{sec}"])[f"NSE:{sec}"]["instrument_token"]
                sectors[sec] = fetch(kite, tok, start, end, "day", cache, chunk_days=1900)
            except Exception:
                sectors[sec] = None
        m15_by = defaultdict(list)
        for b in m15:
            m15_by[b["d"]].append(b)
        if not fut:
            notes.append(f"{u['symbol']}: futures OI history ledu - OI filter lekunda")
        for name, vc in VARIANTS.items():
            cfg = {"max_hold": 15, **vc}
            if not fut:
                cfg["oi_filter"] = False
            sus = setups(daily, fut, nifty, sectors.get(sec), cfg)
            sus = [s for s in sus if s["d"] >= m15_start.isoformat()]
            per_variant[name] += simulate(u["symbol"], daily, m15_by, sus, cfg)
    res = {}
    for name, tr in per_variant.items():
        taken = portfolio(tr)
        days = sorted({t["entry_day"] for t in taken})
        split = days[int(len(days) * 2 / 3)] if len(days) >= 6 else (days[-1] if days else "")
        res[name] = {"all": stats(taken), "train": stats([t for t in taken if t["entry_day"] < split]),
                     "test": stats([t for t in taken if t["entry_day"] >= split]), "test_from": split,
                     "signals_before_limits": len(tr), "recent": taken[-25:]}
    main = res["RR 1:4 (main)"]["test"]
    ok = main.get("trades", 0) >= 10 and main.get("avg_r", -1) > 0.3
    verdict = {"label": "QUALITY EDGE" if ok else ("NOT ENOUGH TRADES" if main.get("trades", 0) < 10 else "NO EDGE"),
               "text": ("Last 1 year (verify period) lo kuda profit: avg {:+.2f}R/trade, win {}%. Paper 1 month, tarvata 1 lot."
                        .format(main["avg_r"], main["win_pct"]) if ok else
                        "Verify period lo 10 kanna takkuva trades - inka data/stocks kavali." if main.get("trades", 0) < 10 else
                        "Verify period lo setup profit ivvaledu. Real money vaddu, rules marchi malli test cheddam.")}
    return {"ok": True, "stocks": len(universe), "years": years, "variants": res, "verdict": verdict,
            "notes": ["R = stock lo SL distance. Monthly ITM option (delta ~0.7) lo sumaru 0.7x move vastundi; theta valla inka takkuva.",
                      "Results dates history ledu - live lo results unna stocks skip chestam.",
                      "Universe = ippati top liquid stocks (survivorship bias).",
                      "Max 5 trades/month, 2 open at a time - live laane."] + notes[:5]}
