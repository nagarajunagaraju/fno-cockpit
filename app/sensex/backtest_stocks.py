"""Stocks backtest: same Brain + in-play selection, replayed on Kite 1-min history, one stock at a time.

Uses only data known at each minute. Checks available historically: structure, NIFTY opening range,
sector index direction, VWAP (from minute volume), retest, room, time. Option OI flow has no history,
so it is skipped here (live requires it). Portfolio rules are applied afterwards in time order:
max 2 stock trades a day, stop for the day after the first loss.
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict

from ..engine.sectors import sector_of
from .backtest import COST_R, fetch_minutes, idx_or, side_of, stats, by_month
from .brain import Brain
from .stocks import STOCK_RULES


def _day_stats(bars):
    return {"h": max(b["h"] for b in bars), "l": min(b["l"] for b in bars), "c": bars[-1]["c"],
            "v": sum(b.get("v", 0) for b in bars)}


def run_stock(sym: str, bars_by_day: dict, nifty: dict, sector: dict | None, days: list[str]) -> list[dict]:
    dates = sorted(bars_by_day)
    out = []
    for d in days:
        if d not in bars_by_day:
            continue
        i = dates.index(d)
        if i < 21:
            continue
        prevs = [_day_stats(bars_by_day[x]) for x in dates[i - 20:i]]
        p = prevs[-1]
        avg_v = sum(x["v"] for x in prevs) / len(prevs)
        if not avg_v:
            continue
        bars = [b for b in bars_by_day[d] if "09:15" <= b["t"] <= "15:29"]
        n_or = idx_or(nifty.get(d))
        nmap = {b["t"]: b["c"] for b in nifty.get(d, [])}
        smap = {b["t"]: b["c"] for b in (sector or {}).get(d, [])}
        sprev = (sector or {}).get(dates[i - 1]) if sector else None
        spc = sprev[-1]["c"] if sprev else None
        seed = [b["c"] for x in dates[i - 3:i] for b in bars_by_day[x] if int(b["t"][3:]) % 5 == 4]
        br = Brain({"pdh": p["h"], "pdl": p["l"], "pdc": p["c"]}, seed,
                   {**STOCK_RULES, "name": sym, "confirm_strict": False, "max_trades": 2})
        cum_v, cum_pv, in_play_from = 0.0, 0.0, None
        for k, b in enumerate(bars):
            cum_v += b.get("v", 0)
            cum_pv += (b["h"] + b["l"] + b["c"]) / 3 * b.get("v", 0)
            vw = cum_pv / cum_v if cum_v else None
            ctx = {}
            if b["t"] >= "09:30":
                sc = smap.get(b["t"])
                ctx = {"nifty_or": side_of(n_or, nmap.get(b["t"])),
                       "bnf_or": ({"BULL": sc > spc, "BEAR": sc < spc} if sc and spc else None),
                       "vwap": None if not vw else ("ABOVE" if b["c"] > vw else "BELOW"), "oi_flow": None}
            if in_play_from is None and "09:30" <= b["t"] <= "14:30" and int(b["t"][3:]) % 5 == 4:
                frac = max(0.05, (k + 1) / 375)
                chg = (b["c"] - p["c"]) / p["c"] * 100
                pace = cum_v / (avg_v * frac)
                if abs(chg) >= 0.8 and pace >= 1.5 and ((chg > 0 and b["c"] >= p["h"] * 0.997) or (chg < 0 and b["c"] <= p["l"] * 1.003)):
                    in_play_from = b["t"]
                    br.events, br.trades, br.trade = [], [], None
                    br.state = {"BULL": "IDLE", "BEAR": "IDLE"}
            br.on_bar(b, ctx=ctx)
            if in_play_from is None:          # not in play yet: the brain only tracks levels/EMA
                br.trades, br.trade = [], None
        for tr in br.trades:
            if "exit" not in tr:
                tr["r"] = (bars[-1]["c"] - tr["entry"]) / tr["risk"] * (1 if tr["side"] == "BULL" else -1)
                tr["exit"] = "EOD"
            out.append({"day": d, "symbol": sym, "side": tr["side"], "time": tr["t"], "exit_t": tr.get("exit_t", "15:29"),
                        "r": round(tr["r"] - COST_R, 3), "exit": tr["exit"], "risk_pct": round(tr["risk"] / tr["entry"] * 100, 2)})
    return out


def portfolio(trades: list[dict], max_trades=2, max_losses=1) -> list[dict]:
    by_day = defaultdict(list)
    for t in trades:
        by_day[t["day"]].append(t)
    taken = []
    for d in sorted(by_day):
        n = losses = 0
        for t in sorted(by_day[d], key=lambda x: x["time"]):
            if n >= max_trades or losses >= max_losses:
                break
            taken.append(t)
            n += 1
            if t["r"] < 0:
                losses += 1
    return taken


def run(kite, universe: list[dict], days: int, cache, progress=None) -> dict:
    """universe: [{"symbol", "cash"}] already ranked (top 50)."""
    q = kite.quote(["NSE:NIFTY 50"])
    nifty = fetch_minutes(kite, q["NSE:NIFTY 50"]["instrument_token"], days + 30, cache, None)
    test_days = sorted(nifty)[-days:]
    sectors: dict[str, dict] = {}
    all_trades, notes = [], []
    for k, u in enumerate(universe):
        if progress:
            progress(f"stock {k + 1}/{len(universe)} {u['symbol']}")
        try:
            raw = fetch_minutes(kite, u["cash"], days + 30, cache, None, with_volume=True)
        except Exception as e:
            notes.append(f"{u['symbol']}: {e}")
            continue
        sec = sector_of(u["symbol"])
        if sec != "UNMAPPED" and sec not in sectors:
            try:
                tok = kite.quote([f"NSE:{sec}"])[f"NSE:{sec}"]["instrument_token"]
                sectors[sec] = fetch_minutes(kite, tok, days + 30, cache, None)
            except Exception as e:
                sectors[sec] = None
                notes.append(f"sector {sec}: {e}")
        all_trades += run_stock(u["symbol"], raw, nifty, sectors.get(sec), test_days)
    taken = portfolio(all_trades)
    return {"ok": True, "days": len(test_days), "from": test_days[0], "to": test_days[-1], "stocks": len(universe),
            "stats": stats(taken), "by_month": by_month(taken),
            "signals_before_daily_limits": len(all_trades), "trades": taken[-60:],
            "top_symbols": sorted(((s, round(sum(t["r"] for t in taken if t["symbol"] == s), 2))
                                   for s in {t["symbol"] for t in taken}), key=lambda x: -x[1])[:10],
            "notes": ["R = stock SL distance; option P&L differs. Costs 0.07R/trade already removed.",
                      "Option OI flow ki history ledu - backtest lo skip, live lo compulsory.",
                      "Max 2 stock trades/day, first loss tarvata aa roju stop - live laane.",
                      "Universe = today's top liquid stocks (survivorship bias)."] + notes[:5]}
