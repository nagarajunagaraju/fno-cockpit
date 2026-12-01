"""Replay the Sensex brain on Kite 1-minute history (same code as live, no look-ahead).

Limits (reported in the result): results are in Sensex points / R on the underlying - option P&L
differs (premium, theta, IV). Option-OI levels and VIX are not available historically, so they are
not used in the backtest.
"""
from __future__ import annotations

import datetime as dt
import json
from collections import defaultdict
from pathlib import Path

from .brain import Brain

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


def fetch_minutes(kite, token: int, days: int, cache: Path, progress=None, with_volume: bool = False) -> dict[str, list[dict]]:
    """{date: [{"t","o","h","l","c"}...]} for the last `days` trading days (+ warm-up), cached per chunk."""
    cache.mkdir(parents=True, exist_ok=True)
    end = dt.datetime.now(IST).date() - dt.timedelta(days=1)
    start = end - dt.timedelta(days=int(days * 1.5) + 20)
    out: dict[str, list] = defaultdict(list)
    d = start
    while d <= end:
        e = min(d + dt.timedelta(days=55), end)
        f = cache / f"{token}_{d}_{e}{'_v' if with_volume else ''}.json"
        if f.exists() and e < end:
            rows = json.loads(f.read_text())
        else:
            if progress:
                progress(f"downloading {token} {d}..{e}")
            rows = [{"d": c["date"].strftime("%Y-%m-%d"), "t": c["date"].strftime("%H:%M"), "o": c["open"],
                     "h": c["high"], "l": c["low"], "c": c["close"], "v": c.get("volume", 0)}
                    for c in kite.historical_data(token, d, e + dt.timedelta(days=1), "minute")]
            f.write_text(json.dumps(rows))
        for r in rows:
            out[r["d"]].append({k: r.get(k, 0) for k in (("t", "o", "h", "l", "c", "v") if with_volume else ("t", "o", "h", "l", "c"))})
        d = e + dt.timedelta(days=1)
    return {k: sorted(v, key=lambda b: b["t"]) for k, v in sorted(out.items()) if len(v) >= 300}


def idx_or(bars):
    if not bars:
        return None
    o = [b for b in bars if "09:15" <= b["t"] < "09:30"]
    return (max(b["h"] for b in o), min(b["l"] for b in o)) if len(o) >= 10 else None


def side_of(o, px):
    if not o or px is None:
        return None
    return {"BULL": px > o[0], "BEAR": px < o[1]}


def or_pct(bars):
    o = [b for b in bars if "09:15" <= b["t"] < "09:30"]
    if len(o) < 10:
        return None
    return (max(b["h"] for b in o) - min(b["l"] for b in o)) / o[-1]["c"] * 100


def five_min_closes(bars):
    return [b["c"] for b in bars if int(b["t"][3:]) % 5 == 4]


def run(sensex: dict, nifty: dict | None, days: int, cfg: dict | None = None, keep_all: bool = False,
        bnf: dict | None = None) -> dict:
    dates = sorted(sensex)
    if len(dates) < 25:
        return {"ok": False, "error": f"only {len(dates)} days of Sensex minute data"}
    test = dates[-days:] if len(dates) > days + 5 else dates[5:]
    trades, day_rows = [], []
    week_r: dict = {}
    for d in test:
        i = dates.index(d)
        prev = sensex[dates[i - 1]]
        levels = {"pdh": max(b["h"] for b in prev), "pdl": min(b["l"] for b in prev), "pdc": prev[-1]["c"]}
        ors = [or_pct(sensex[x]) for x in dates[max(0, i - 10):i]]
        ors = [x for x in ors if x]
        if ors:
            levels["avg_or_pct"] = sum(ors) / len(ors)
        wk = dt.date.fromisoformat(d).isocalendar()[:2]
        levels["week_r"] = week_r.get(wk, 0.0)
        seed = []
        for pd_ in dates[max(0, i - 5):i]:
            seed += five_min_closes(sensex[pd_])
        bcfg = dict(cfg or {})
        if bcfg.get("confirm_mode"):
            bcfg["confirm_strict"] = False      # VWAP / OI history not available: those checks are skipped
        br = Brain(levels, seed, bcfg)
        nb = {b["t"]: b["c"] for b in (nifty or {}).get(d, [])}
        bb = {b["t"]: b["c"] for b in (bnf or {}).get(d, [])}
        n_or, b_or = idx_or((nifty or {}).get(d)), idx_or((bnf or {}).get(d))
        nprev = (nifty or {}).get(dates[i - 1])
        npc = nprev[-1]["c"] if nprev else None
        for b in sensex[d]:
            if b["t"] < "09:15" or b["t"] > "15:29":
                continue
            nc = nb.get(b["t"])
            ctx = {}
            if b["t"] >= "09:30":
                bc = bb.get(b["t"])
                ctx = {"nifty_or": side_of(n_or, nc), "bnf_or": side_of(b_or, bc), "vwap": None, "oi_flow": None}
            br.on_bar(b, nifty_chg=((nc - npc) / npc * 100) if (nc and npc) else None, ctx=ctx)
        for tr in br.trades:
            if "exit" not in tr:   # still open at data end: close at last price
                last = sensex[d][-1]["c"]
                tr["r"] = (last - tr["entry"]) / tr["risk"] * (1 if tr["side"] == "BULL" else -1)
                tr["exit"] = "EOD"
            trades.append({"day": d, "side": tr["side"], "time": tr["t"], "entry": round(tr["entry"], 1),
                           "sl": round(tr["sl"], 1), "r": round(tr["r"], 2), "exit": tr["exit"],
                           "risk_pts": round(tr["risk"], 1)})
        day_rows.append({"day": d, "trades": len(br.trades), "r": round(sum(t["r"] for t in br.trades), 2)})
        week_r[wk] = week_r.get(wk, 0.0) + sum(t["r"] for t in br.trades)
    if keep_all:
        return {"ok": True, "all_days": test, "all_trades": trades}
    return {"ok": True, "days": len(test), "from": test[0], "to": test[-1], "stats": stats(trades),
            "by_month": by_month(trades), "by_side": {s: stats([t for t in trades if t["side"] == s]) for s in ("BULL", "BEAR")},
            "trades": trades[-60:], "no_trade_days": sum(1 for r in day_rows if r["trades"] == 0),
            "notes": ["Result Sensex points lo R ga (1R = SL distance). Option P&L veru untundi (premium, theta, IV).",
                      "Option OI, NIFTY futures VWAP, VIX history ledu kabatti aa checks backtest lo skip (live lo compulsory).",
                      "Entry = trigger 5-min candle close; SL/target 1-min high/low tho check. Same minute lo rendu aithe SL first.",
                      "Gata performance future guarantee kaadu."]}


def stats(trades):
    if not trades:
        return {"trades": 0}
    r = [t["r"] for t in trades]
    eq, peak, dd = 0.0, 0.0, 0.0
    for x in r:
        eq += x
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    wins = [x for x in r if x > 0]
    losses = [x for x in r if x <= 0]
    return {"trades": len(r), "win_pct": round(len(wins) / len(r) * 100, 1), "avg_r": round(sum(r) / len(r), 3),
            "total_r": round(sum(r), 2), "avg_win_r": round(sum(wins) / len(wins), 2) if wins else 0,
            "avg_loss_r": round(sum(losses) / len(losses), 2) if losses else 0,
            "profit_factor": round(sum(wins) / -sum(losses), 2) if losses and sum(losses) < 0 else None,
            "max_dd_r": round(dd, 2),
            "exits": {k: sum(1 for t in trades if t["exit"] == k) for k in sorted({t["exit"] for t in trades})}}


def by_month(trades):
    m = defaultdict(list)
    for t in trades:
        m[t["day"][:7]].append(t)
    return [{"month": k, **{x: stats(v)[x] for x in ("trades", "win_pct", "total_r")}} for k, v in sorted(m.items())]


# ------------------------------------------------------------------ strategy lab
import itertools  # noqa: E402

COST_R = 0.07   # options charges + spread per round trip, approx in R (conservative)


def _net(trades):
    return [dict(t, r=round(t["r"] - COST_R, 3)) for t in trades]


TREND_GRID = {"exit_mode": ["trail"], "time_stop_min": [0], "max_trades": [2], "week_loss_cap_r": [3.0],
              "or_narrow_ratio": [0.0, 0.8, 1.0], "require_pd_break": [False, True], "sl_mult": [0.7, 1.0],
              "trail_bars": [2, 3], "max_losses_day": [1, 2], "partial_frac": [0.0, 0.33]}


QUICK_GRID = {"exit_mode": ["trail"], "time_stop_min": [0], "max_trades": [2], "week_loss_cap_r": [3.0],
              "partial_r": [0.5, 0.6, 0.75, 1.0], "partial_frac": [0.5, 0.7], "or_narrow_ratio": [0.0, 0.8],
              "require_pd_break": [False, True], "sl_mult": [1.0, 1.3], "trail_bars": [2], "max_losses_day": [1, 2]}


def lab_quick(sensex: dict, nifty: dict | None, days: int = 120, test_days: int = 40, progress=None) -> dict:
    """'Quick profit + runner' for a ~70% win rate: small first target (book most), SL to cost, runner trails."""
    keys = list(QUICK_GRID)
    combos = []
    for vals in itertools.product(*QUICK_GRID.values()):
        cfg = dict(zip(keys, vals))
        cfg["be_at_r"] = cfg["partial_r"]          # SL to cost exactly when the quick target is booked
        combos.append(cfg)
    rows, split = [], None
    for i, cfg in enumerate(combos):
        if progress and i % 8 == 0:
            progress(f"testing {i + 1}/{len(combos)}")
        res = run(sensex, nifty, days, cfg, keep_all=True)
        if not res.get("ok"):
            return res
        split = res["all_days"][-test_days]
        tr = _net(res["all_trades"])
        rows.append({"rules": cfg, "train": stats([t for t in tr if t["day"] < split]),
                     "test": stats([t for t in tr if t["day"] >= split])})

    def good(s, n_min):
        return (s.get("trades", 0) >= n_min and s.get("win_pct", 0) >= 65 and s.get("avg_r", -1) > 0.03
                and s.get("max_dd_r", -99) >= -6)

    picked = sorted([r for r in rows if good(r["train"], 20)], key=lambda r: (-r["train"]["avg_r"], -r["train"]["win_pct"]))[:10]
    for r in picked:
        r["passed_test"] = good(r["test"], 8)
    winner = next((r for r in picked if r["passed_test"]), None)
    if winner:
        w = winner["test"]
        verdict = ("FOUND", f"70% type rule test period (last {test_days} days) lo pass: win {w['win_pct']}%, "
                            f"avg {w['avg_r']:+.2f}R/trade (charges taruvata). 2 weeks paper, tarvata 1 lot.")
    else:
        verdict = ("NOT FOUND", "Win 65%+ and profit rendu kalipi test period lo pass ayye rule dorakaledu. "
                                "Buying lo 70% ravatledu - credit spread (selling + hedge) chuddam.")
    hi = max(rows, key=lambda r: (r["test"].get("win_pct", 0), r["test"].get("avg_r", -9)))
    return {"ok": True, "mode": "quick", "combos": len(combos), "days": days, "test_from": split,
            "cost_r_per_trade": COST_R, "verdict": {"label": verdict[0], "text": verdict[1]}, "winner": winner,
            "top": picked, "highest_win_rate": hi,
            "criteria": "Train: >=20 trades, win >=65%, avg > +0.03R, DD >= -6R. Test: same with >=8 trades. Costs 0.07R/trade."}


def lab_trend(sensex: dict, nifty: dict | None, days: int = 120, test_days: int = 40, progress=None) -> dict:
    """'Small loss, big win': trailing exits. Pass = positive expectancy and limited drawdown out of sample."""
    keys = list(TREND_GRID)
    combos = list(itertools.product(*TREND_GRID.values()))
    rows, split = [], None
    for i, vals in enumerate(combos):
        cfg = dict(zip(keys, vals))
        if progress and i % 6 == 0:
            progress(f"testing {i + 1}/{len(combos)}")
        res = run(sensex, nifty, days, cfg, keep_all=True)
        if not res.get("ok"):
            return res
        split = res["all_days"][-test_days]
        tr = _net(res["all_trades"])
        rows.append({"rules": cfg, "train": stats([t for t in tr if t["day"] < split]),
                     "test": stats([t for t in tr if t["day"] >= split])})

    def good(s, n_min, exp):
        return s.get("trades", 0) >= n_min and s.get("avg_r", -1) >= exp and s.get("max_dd_r", -99) >= -6

    picked = sorted([r for r in rows if good(r["train"], 20, 0.2)], key=lambda r: -r["train"]["avg_r"])[:10]
    for r in picked:
        r["passed_test"] = good(r["test"], 8, 0.1)
    winner = next((r for r in picked if r["passed_test"]), None)
    if winner:
        w = winner["test"]
        verdict = ("FOUND", f"Small-loss big-win rule test period (last {test_days} days) lo pass: avg {w['avg_r']:+.2f}R/trade, "
                            f"win {w['win_pct']}%, avg win {w['avg_win_r']}R vs avg loss {w['avg_loss_r']}R (charges taruvata). "
                            "2 weeks paper, tarvata 1 lot.")
    else:
        verdict = ("NOT FOUND", "Trailing rules lo kuda test period lo +0.1R/trade pass ayye combination dorakaledu. "
                                "Ee data lo edge ledu - real money vaddu.")
    best_train = max(rows, key=lambda r: r["train"].get("avg_r", -9))
    return {"ok": True, "mode": "trend", "combos": len(combos), "days": days, "test_from": split,
            "cost_r_per_trade": COST_R, "verdict": {"label": verdict[0], "text": verdict[1]}, "winner": winner,
            "top": picked, "best_train_only": best_train,
            "criteria": "Train: >=20 trades, avg >= +0.2R, max DD >= -6R. Test: >=8 trades, avg >= +0.1R, max DD >= -6R. Costs 0.07R/trade."}


def lab(sensex: dict, nifty: dict | None, days: int = 120, test_days: int = 40, progress=None) -> dict:
    """Try rule combinations. Pick on the first part (train), then check on the last `test_days` (test)."""
    grid = {"t1_r": [0.75, 1.0, 1.5, 2.0], "t1_exit_frac": [0.5, 1.0], "sl_mult": [0.7, 1.0, 1.5],
            "max_trades": [1, 2], "time_stop_min": [0, 30], "require_pd_break": [False, True]}
    keys = list(grid)
    combos = list(itertools.product(*grid.values()))
    rows = []
    split = None
    for i, vals in enumerate(combos):
        cfg = dict(zip(keys, vals))
        cfg["t2_r"] = cfg["t1_r"] + 1.0
        if progress and i % 8 == 0:
            progress(f"testing {i + 1}/{len(combos)}")
        res = run(sensex, nifty, days, cfg, keep_all=True)
        if not res.get("ok"):
            return res
        all_days = res["all_days"]
        split = all_days[-test_days]
        tr = _net(res["all_trades"])
        a = stats([t for t in tr if t["day"] < split])
        b = stats([t for t in tr if t["day"] >= split])
        rows.append({"rules": cfg, "train": a, "test": b})

    def good(s, n_min):
        return s.get("trades", 0) >= n_min and s.get("win_pct", 0) >= 60 and s.get("avg_r", -1) > 0.05

    picked = sorted([r for r in rows if good(r["train"], 30)], key=lambda r: -r["train"]["avg_r"])[:10]
    for r in picked:
        r["passed_test"] = good(r["test"], 10) and r["test"]["avg_r"] > 0
    winner = next((r for r in picked if r["passed_test"]), None)
    hi_win = max(rows, key=lambda r: (r["train"].get("win_pct", 0), r["train"].get("avg_r", -9)))
    low_sl_hi_t = next(r for r in rows if r["rules"]["sl_mult"] == 0.7 and r["rules"]["t1_r"] == 2.0
                       and r["rules"]["t1_exit_frac"] == 1.0 and r["rules"]["max_trades"] == 2
                       and r["rules"]["time_stop_min"] == 0 and not r["rules"]["require_pd_break"])
    base = next(r for r in rows if r["rules"]["sl_mult"] == 1.0 and r["rules"]["t1_r"] == 1.5
                and r["rules"]["t1_exit_frac"] == 0.5 and r["rules"]["max_trades"] == 2
                and r["rules"]["time_stop_min"] == 30 and not r["rules"]["require_pd_break"])
    if winner:
        verdict = ("FOUND", f"Train lo select chesina rule test period (last {test_days} days) lo kuda pass ayyindi: "
                            f"win {winner['test']['win_pct']}%, avg {winner['test']['avg_r']:+.2f}R (charges taruvata). "
                            "Paper lo 2 weeks chusi, appude real money.")
    else:
        verdict = ("NOT FOUND", "Win rate 60%+ and profit rendu kalipi test period lo pass ayye rule dorakaledu. "
                                "Ee strategy family lo nijamaina edge ledu - real money pettakandi.")
    return {"ok": True, "combos": len(combos), "days": days, "test_from": split, "cost_r_per_trade": COST_R,
            "verdict": {"label": verdict[0], "text": verdict[1]}, "winner": winner, "top": picked,
            "highest_win_rate": hi_win, "low_sl_high_target": low_sl_hi_t, "current_rules": base,
            "criteria": "Train: >=30 trades, win >=60%, avg > +0.05R after costs. Test: >=10 trades, win >=60%, avg > 0."}
