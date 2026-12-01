"""Live "best stocks" commentary engine (same Brain / confirmation rules as Sensex).

Flow per day:
  * Universe = top 50 F&O stocks by 20-day turnover (Kite daily candles, cached per day).
  * Every poll: one quote call for the 50 stocks (+ NIFTY, sector indices, option chains of stocks in play).
  * From 09:30 every 5 min: "stocks in play" = strongest movers (|change| >= 0.8%, volume pace >= 1.5x,
    beyond / near yesterday's high or low, not banned / no results). Max 5 at a time.
  * Each stock in play gets its own Brain (replayed from 09:15 with Kite 1-min candles), fed every minute
    with exact Kite candles and stock-specific confirmations: NIFTY + sector, VWAP, option OI flow.
  * Max 2 stock positions a day (all stocks together), stop for the day after the first loss.
"""
from __future__ import annotations

import datetime as dt
import logging
import threading
import time
import traceback

from .. import options
from ..engine import store
from ..engine.sectors import sector_of
from .brain import Brain, fmt, hm

log = logging.getLogger("cockpit.stocks")
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
NIFTY = "NSE:NIFTY 50"

STOCK_RULES = {"confirm_mode": True, "quiet": True, "market_label": "NIFTY + Sector", "vwap_label": "VWAP",
               "min_sl_pct": 0.30, "max_sl_pct": 1.20, "touch_pct": 0.15, "sl_buffer_pct": 0.05,
               "last_entry": "14:30", "max_trades": 1}


def ist_now():
    return dt.datetime.now(IST)


class StockLive:
    TOP_N, MAX_IN_PLAY, MAX_TRADES, MAX_LOSSES = 50, 5, 2, 1

    def __init__(self, src, manager, cfg_getter):
        self.src, self.manager, self.cfg = src, manager, cfg_getter
        self.day = None
        self.status = {"stage": "waiting for Kite login", "error": None, "updated": None}
        self.uni: dict[str, dict] = {}       # symbol -> {cash, fut, lot, pdh, pdl, pdc, avg_vol, turnover}
        self.quotes: dict = {}
        self.brains: dict[str, Brain] = {}
        self.cur: dict[str, dict] = {}
        self.in_play: list[dict] = []
        self.oi_base: dict[str, dict] = {}
        self.sec_prev: dict[str, float] = {}
        self.nifty_or = None
        self.comm: list[dict] = []
        self.lock = threading.Lock()
        self._fails = 0
        self._last_pick = None
        self.trades_today = 0
        self.losses_today = 0
        self.sig: dict = {}

    def start(self):
        threading.Thread(target=self._loop, daemon=True, name="stocks").start()

    def _loop(self):
        while True:
            try:
                self.tick()
                self._fails = 0
                time.sleep(5)
            except Exception as e:
                self._fails = min(self._fails + 1, 6)
                self.status["error"] = f"{type(e).__name__}: {e}"
                log.warning("stocks tick: %s\n%s", e, traceback.format_exc()[-800:])
                time.sleep(10 * self._fails)

    def tick(self):
        now = ist_now()
        if not self.cfg().get("stocks_enabled", True):
            self.status["stage"] = "stocks off in settings"
            return
        if now.weekday() >= 5:
            self.status["stage"] = "weekend - market closed"
            return
        kite = getattr(self.src, "kite", None)
        if not kite or not self.src.logged_in():
            self.status["stage"] = "waiting for Kite login"
            return
        t = now.hour * 60 + now.minute
        if t < hm("09:05") or t > hm("15:35"):
            self.status["stage"] = "market closed"
            return
        if not getattr(self.src, "universe", None):
            self.status["stage"] = "waiting for F&O instrument list"
            return
        if self.day != now.date().isoformat():
            self._init_day(kite, now)
        self._poll(kite, now)

    # ------------------------------------------------------------------ day setup
    def _init_day(self, kite, now):
        today = now.date()
        cache = store.kv_get("stocks_universe")
        if cache and cache.get("day") == today.isoformat():
            uni = cache["uni"]
        else:
            uni = {}
            src_uni = self.src.universe
            for i, u in enumerate(src_uni):
                self.status["stage"] = f"ranking stocks by turnover {i + 1}/{len(src_uni)}"
                try:
                    cs = [c for c in kite.historical_data(u["cash_token"], today - dt.timedelta(days=35), today, "day")
                          if c["date"].date() < today]
                except Exception as e:
                    self.status["error"] = f"{u['symbol']}: {e}"
                    continue
                if len(cs) < 15:
                    continue
                last = cs[-20:]
                uni[u["symbol"]] = {"cash": u["cash_token"], "fut": u["fut"], "lot": u["lot_size"],
                                    "pdh": cs[-1]["high"], "pdl": cs[-1]["low"], "pdc": cs[-1]["close"],
                                    "avg_vol": sum(c["volume"] for c in last) / len(last),
                                    "turnover": sum(c["volume"] * c["close"] for c in last) / len(last)}
            top = sorted(uni.items(), key=lambda kv: -kv[1]["turnover"])[:self.TOP_N]
            uni = dict(top)
            store.kv_set("stocks_universe", {"day": today.isoformat(), "uni": uni})
        rep = store.kv_get("eod_report") or {}
        ban = set(rep.get("ban") or []) if rep.get("for_date") == today.isoformat() else set()
        res = set((rep.get("results") or {}).keys()) if rep.get("for_date") == today.isoformat() else set()
        for s in ban | res:
            uni.pop(s, None)
        with self.lock:
            self.uni, self.brains, self.cur, self.in_play, self.oi_base = uni, {}, {}, [], {}
            self.comm, self.trades_today, self.losses_today, self.sig = [], 0, 0, {}
            self.nifty_or, self._last_pick = None, None
            self.day = today.isoformat()
        secs = sorted({sector_of(s) for s in uni} - {"UNMAPPED"})
        q = kite.quote([NIFTY] + [f"NSE:{x}" for x in secs])
        self.sec_prev = {k: (v.get("ohlc") or {}).get("close") for k, v in q.items()}
        self.tokens = {k: v["instrument_token"] for k, v in q.items()}
        self._add({"t": now.strftime("%H:%M"), "kind": "INFO", "important": False, "symbol": None,
                   "text": f"Ivala top {len(uni)} liquid F&O stocks scan chestunna"
                           + (f" ({len(ban | res)} ban/results stocks skip)" if ban | res else "")
                           + ". 09:30 tarvata strong movers ni 'stocks in play' ga chupistanu."})

    # ------------------------------------------------------------------ polling
    def _poll(self, kite, now):
        play_syms = [p["symbol"] for p in self.in_play]
        open_ts = [r["plan"]["tradingsymbol"] for r in self.manager.open_signals() if r["symbol"] in self.uni]
        keys = [NIFTY] + [f"NSE:{s}" for s in self.uni] + [k for k in self.sec_prev if k != NIFTY]
        chain_keys = []
        for s in play_syms:
            chain_keys += [f"NFO:{ts}" for ts in self._chain_window(s)]
        keys += list(dict.fromkeys(chain_keys + [f"NFO:{t}" for t in open_ts]))
        q = {}
        for i in range(0, len(keys), 450):
            q.update(kite.quote(keys[i:i + 450]))
        self.quotes = q
        self.status.update(stage="live", updated=now.isoformat(timespec="seconds"), error=None)
        hhmm = now.strftime("%H:%M")
        if hhmm >= "09:30" and self.nifty_or is None:
            self._load_nifty_or(kite, now)
        for s in play_syms:
            if s not in self.oi_base and hhmm >= "09:30":
                self.oi_base[s] = self._oi_map(s)
        # minute bars for stocks in play
        for s in play_syms:
            ltp = (q.get(f"NSE:{s}") or {}).get("last_price")
            if not ltp:
                continue
            cur = self.cur.get(s)
            if cur and cur["t"] != hhmm:
                self._finish_minute(kite, s, cur["t"], now)
            if not cur or cur["t"] != hhmm:
                self.cur[s] = {"t": hhmm}
        if hhmm >= "09:30" and hhmm <= "14:30" and (self._last_pick is None or now.timestamp() - self._last_pick > 300):
            self._last_pick = now.timestamp()
            self._pick(kite, now)
        self._paper_update(now)

    def _load_nifty_or(self, kite, now):
        a = now.replace(hour=9, minute=15, second=0, microsecond=0, tzinfo=None)
        tok = self.tokens.get(NIFTY)
        if tok:
            cs = [c for c in kite.historical_data(tok, a, a + dt.timedelta(minutes=15), "minute") if c["date"].strftime("%H:%M") < "09:30"]
            if len(cs) >= 10:
                self.nifty_or = (max(c["high"] for c in cs), min(c["low"] for c in cs))

    # ------------------------------------------------------------------ stocks in play
    def _pick(self, kite, now):
        frac = max(0.05, min(1.0, (now.hour * 60 + now.minute - hm("09:15")) / 375))
        cands = []
        for s, u in self.uni.items():
            v = self.quotes.get(f"NSE:{s}") or {}
            lp, vol = v.get("last_price"), v.get("volume") or v.get("volume_traded") or 0
            if not lp or not u["pdc"]:
                continue
            chg = (lp - u["pdc"]) / u["pdc"] * 100
            pace = vol / (u["avg_vol"] * frac) if u["avg_vol"] else 0
            near_hi = lp >= u["pdh"] * 0.997
            near_lo = lp <= u["pdl"] * 1.003
            if abs(chg) >= 0.8 and pace >= 1.5 and ((chg > 0 and near_hi) or (chg < 0 and near_lo)):
                cands.append({"symbol": s, "chg": round(chg, 2), "pace": round(pace, 1), "side": "BULL" if chg > 0 else "BEAR",
                              "score": abs(chg) * min(pace, 5)})
        cands.sort(key=lambda c: -c["score"])
        keep = [p for p in self.in_play if p["symbol"] in self._busy()]
        new = keep + [c for c in cands if c["symbol"] not in {k["symbol"] for k in keep}]
        new = new[:self.MAX_IN_PLAY]
        added = [c for c in new if c["symbol"] not in self.brains]
        for c in added:
            self._start_brain(kite, c["symbol"], now)
        old = {p["symbol"] for p in self.in_play}
        self.in_play = new
        if {p["symbol"] for p in new} != old and new:
            self._add({"t": now.strftime("%H:%M"), "kind": "INFO", "important": bool(added), "symbol": None,
                       "text": "Stocks in play: " + ", ".join(
                           f"{c['symbol']} ({c['chg']:+.1f}%, vol {c['pace']}x)" for c in new)
                               + ". Veetiki commentary istanu - signal vache varaku position vaddu."})

    def _busy(self):
        return {r["symbol"] for r in self.manager.open_signals()} | {s for s, b in self.brains.items() if b.trade}

    def _start_brain(self, kite, s, now):
        u = self.uni[s]
        levels = {"pdh": u["pdh"], "pdl": u["pdl"], "pdc": u["pdc"]}
        seed = []
        try:
            five = kite.historical_data(u["cash"], now.date() - dt.timedelta(days=8), now.date() - dt.timedelta(days=1), "5minute")
            seed = [c["close"] for c in five]
        except Exception as e:
            self.status["error"] = f"{s} 5-min history: {e}"
        cfg = {**STOCK_RULES, "name": s}
        br = Brain(levels, seed, cfg)
        start = now.replace(hour=9, minute=15, second=0, microsecond=0, tzinfo=None)
        bars = kite.historical_data(u["cash"], start, now.replace(tzinfo=None), "minute")
        done = [c for c in bars if c["date"].strftime("%H:%M") < now.strftime("%H:%M")]
        cum_pv, cum_v = 0.0, 0.0
        for c in done:
            tt = c["date"].strftime("%H:%M")
            cum_pv += (c["high"] + c["low"] + c["close"]) / 3 * c.get("volume", 0)
            cum_v += c.get("volume", 0)
            vw = cum_pv / cum_v if cum_v else None
            ctx = {"nifty_or": None, "bnf_or": self._sector_side(s), "vwap": None if not vw else ("ABOVE" if c["close"] > vw else "BELOW"),
                   "oi_flow": None, "oi_text": "replay - OI history ledu"} if tt >= "09:30" else {}
            br.on_bar({"t": tt, "o": c["open"], "h": c["high"], "l": c["low"], "c": c["close"]}, ctx=ctx)
        br.events = []          # replayed history: no old commentary / signals for a newly picked stock
        br.trades, br.trade = [], None
        br.state = {"BULL": "IDLE", "BEAR": "IDLE"}
        self.brains[s] = br

    # ------------------------------------------------------------------ confirmations
    def _sector_side(self, s):
        sec = sector_of(s)
        k = f"NSE:{sec}"
        lp = (self.quotes.get(k) or {}).get("last_price")
        pc = self.sec_prev.get(k)
        if not lp or not pc:
            return None
        return {"BULL": lp > pc, "BEAR": lp < pc}

    def _nifty_side(self):
        lp = (self.quotes.get(NIFTY) or {}).get("last_price")
        if not self.nifty_or or not lp:
            return None
        return {"BULL": lp > self.nifty_or[0], "BEAR": lp < self.nifty_or[1]}

    def _expiry_legs(self, s):
        exps = (getattr(self.src, "opts", {}) or {}).get(s) or {}
        if not exps:
            return None, []
        keys = sorted(exps)
        exp = keys[0]
        if options.days_to_expiry(exp) <= 7 and len(keys) > 1:
            exp = keys[1]          # less than a week left: next month
        return exp, exps[exp]

    def _chain_window(self, s, n=5):
        exp, legs = self._expiry_legs(s)
        lp = (self.quotes.get(f"NSE:{s}") or {}).get("last_price") or self.uni[s]["pdc"]
        strikes = sorted({float(i["strike"]) for i in legs})
        if not strikes:
            return []
        near = sorted(strikes, key=lambda k: abs(k - lp))[: 2 * n + 1]
        return [i["tradingsymbol"] for i in legs if float(i["strike"]) in near]

    def _oi_map(self, s):
        exp, legs = self._expiry_legs(s)
        out = {}
        for i in legs:
            v = self.quotes.get(f"NFO:{i['tradingsymbol']}")
            if v and v.get("oi") is not None:
                out[(float(i["strike"]), i["instrument_type"])] = v["oi"]
        return out

    def _oi_flow(self, s, spot):
        base = self.oi_base.get(s)
        if not base:
            return None, "09:30 tarvata OI change start avutundi"
        now_oi = self._oi_map(s)
        d_pe = sum(now_oi[k] - base.get(k, now_oi[k]) for k in now_oi if k[1] == "PE" and k[0] <= spot)
        d_ce = sum(now_oi[k] - base.get(k, now_oi[k]) for k in now_oi if k[1] == "CE" and k[0] >= spot)
        return ({"BULL": d_pe > 0 and d_pe > d_ce, "BEAR": d_ce > 0 and d_ce > d_pe},
                f"kinda PE OI {d_pe:+,}, paina CE OI {d_ce:+,}")

    def _ctx(self, s, spot):
        v = self.quotes.get(f"NSE:{s}") or {}
        lp, vw = v.get("last_price"), v.get("average_price")
        flow, txt = self._oi_flow(s, spot)
        return {"nifty_or": self._nifty_side(), "bnf_or": self._sector_side(s),
                "vwap": None if not lp or not vw else ("ABOVE" if lp > vw else "BELOW"), "oi_flow": flow, "oi_text": txt}

    # ------------------------------------------------------------------ minute processing
    def _finish_minute(self, kite, s, t, now):
        if t < "09:15" or t > "15:29":
            return
        u = self.uni[s]
        start = now.replace(hour=int(t[:2]), minute=int(t[3:]), second=0, microsecond=0, tzinfo=None)
        try:
            cs = [c for c in kite.historical_data(u["cash"], start, start + dt.timedelta(minutes=1), "minute")
                  if c["date"].strftime("%H:%M") == t]
        except Exception as e:
            self.status["error"] = f"{s} candle: {e}"
            return
        if not cs:
            return
        c = cs[0]
        br = self.brains.get(s)
        if not br:
            return
        # global limits across all stocks
        allowed = self.MAX_TRADES - self.trades_today
        br.cfg["max_trades"] = len(br.trades) + max(0, allowed)
        if self.losses_today >= self.MAX_LOSSES:
            br.cfg["max_trades"] = len(br.trades)
        evs = br.on_bar({"t": t, "o": c["open"], "h": c["high"], "l": c["low"], "c": c["close"]},
                        ctx=self._ctx(s, c["close"]))
        for e in evs:
            e["symbol"] = s
            if e["kind"] == "SIGNAL":
                self.trades_today += 1
            if e["kind"] == "EXIT" and (e.get("result_r") or 0) < 0:
                self.losses_today += 1
            if e["kind"] == "EXIT" and s in self.sig:
                sid, ts = self.sig.pop(s)
                d = (self.quotes.get(f"NFO:{ts}") or {}).get("depth") or {}
                bid = ((d.get("buy") or [{}])[0] or {}).get("price")
                self.manager.brain_exit(now, sid, bid, e["text"][:120], (e.get("result_r") or 0) > 0)
            if e["kind"] in ("SETUP", "WAIT", "SIGNAL", "T1", "EXIT", "TRAIL", "LEVEL", "INFO"):
                e["text"] = f"{s}: {e['text']}"
                self._add(e)
            if e["kind"] == "SIGNAL":
                self._make_signal(s, e, now)

    def _add(self, e, notify=True):
        e = dict(e)
        with self.lock:
            e["id"] = (self.comm[-1]["id"] + 1) if self.comm else 1
            self.comm.append(e)
            self.comm = self.comm[-500:]
        store.kv_set(f"stocks_comm:{self.day}", self.comm[-300:])
        if notify and e.get("important") and e["kind"] != "SIGNAL":
            self.manager.emit(ist_now(), "SENSEX", f"Stocks {e['t']}: {e['kind']}", e["text"])

    # ------------------------------------------------------------------ contract + paper
    def _make_signal(self, s, e, now):
        cfg = self.cfg()
        side = e["side"]
        spot = e["spot_entry"]
        exp, legs = self._expiry_legs(s)
        typ = "CE" if side == "BULL" else "PE"
        T = options.years_to_expiry(exp, now) if exp else None
        cands = []
        for i in legs:
            if i["instrument_type"] != typ:
                continue
            v = self.quotes.get(f"NFO:{i['tradingsymbol']}")
            if not v:
                continue
            d = v.get("depth") or {}
            bid = ((d.get("buy") or [{}])[0] or {}).get("price") or 0
            ask = ((d.get("sell") or [{}])[0] or {}).get("price") or 0
            if bid <= 0 or ask <= 0:
                continue
            mid = (bid + ask) / 2
            iv = options.implied_vol(mid, spot, float(i["strike"]), T, typ)
            g = options.greeks(spot, float(i["strike"]), T, iv, typ) if iv else {}
            if g.get("delta") is None:
                continue
            cands.append({"ts": i["tradingsymbol"], "strike": float(i["strike"]), "bid": bid, "ask": ask,
                          "spread_pct": round((ask - bid) / mid * 100, 2), "iv": round(iv * 100, 1),
                          "delta": g["delta"], "theta": g["theta"], "oi": v.get("oi"), "lot": int(i["lot_size"])})
        ok = [c for c in cands if c["spread_pct"] <= cfg.get("max_spread_pct", 2.0)]
        if not ok:
            self._add({"t": e["t"], "kind": "WAIT", "important": True, "symbol": s,
                       "text": f"{s}: signal vachindi kani option spread ekkuva / quote ledu - skip."})
            self.trades_today -= 1
            return
        c = min(ok, key=lambda c: abs(abs(c["delta"]) - 0.55))
        dlt = abs(c["delta"])
        risk_pts = abs(spot - e["spot_sl"])
        entry = c["ask"]
        sl = round(max(entry * 0.5, entry - dlt * risk_pts * 1.15), 1)
        t1 = round(entry + dlt * abs(e["spot_t1"] - spot), 1)
        lot = c["lot"]
        per_lot = (entry - sl) * lot
        budget = cfg["capital"] * cfg.get("sensex_risk_pct", 1.0) / 100
        lots = int(budget // per_lot) if per_lot > 0 else 0
        if lots < 1:
            self._add({"t": e["t"], "kind": "WAIT", "important": True, "symbol": s,
                       "text": f"{s}: signal vachindi kani 1 lot risk ₹{per_lot:,.0f} > budget ₹{budget:,.0f}. Skip."})
            self.trades_today -= 1
            return
        qty = lots * lot
        plan = {"symbol": s, "tradingsymbol": c["ts"], "direction": side, "bias": side, "option_type": typ,
                "strike": c["strike"], "expiry": exp, "lot_size": lot, "lots": lots, "qty": qty, "entry_premium": entry,
                "entry_range": [round(entry * 0.98, 1), round(entry * 1.02, 1)], "sl_premium": sl, "t1_premium": t1,
                "t2_premium": round(entry + dlt * 2.5 * risk_pts, 1), "spot_entry": round(spot, 2),
                "spot_sl": round(e["spot_sl"], 2), "spot_t1": round(e["spot_t1"], 2), "spot_t2": round(e["spot_t2"], 2),
                "max_loss": round((entry - sl) * qty), "premium_outlay": round(entry * qty), "per_lot_risk": round(per_lot),
                "delta": c["delta"], "iv": c["iv"], "theta": c["theta"], "spread_pct": c["spread_pct"],
                "dte": options.days_to_expiry(exp), "rr_t1": round((t1 - entry) / (entry - sl), 2),
                "signal_time": now.isoformat(timespec="seconds"), "confidence": "CONFIRMED", "brain_managed": True,
                "why_entry": e["text"], "why_strike": f"{c['strike']:g}{typ} {exp}: delta {dlt:.2f}, spread {c['spread_pct']}%, IV {c['iv']}%",
                "invalidation": f"{s} 1-min close {'below' if side == 'BULL' else 'above'} {fmt(e['spot_sl'])}"}
        title = f"BUY {c['ts']} | {s} {'paiki' if side == 'BULL' else 'kindiki'} | Entry {plan['entry_range'][0]}-{plan['entry_range'][1]}"
        ev = {"symbol": s, "direction": side, "trigger": {"level": spot}, "score": 0, "grade": None, "own_limits": True,
              "title": title}
        res = self.manager.on_trigger(ev, {"candidates": cands, "selected": c, "type": typ, "expiry": exp}, plan,
                                      {"why_stock": "Stocks in play", "why_entry": e["text"], "why_strike": plan["why_strike"]}, now)
        if res.get("created"):
            self.sig[s] = (res["id"], c["ts"])
        txt = (f"👉 {s}: ippude position teesuko - {c['ts']} ₹{plan['entry_range'][0]}-{plan['entry_range'][1]}. "
               f"SL ₹{sl}, +1R tarvata SL cost, migatadi trail. {lots} lot ({qty} qty), max loss ₹{plan['max_loss']:,}.")
        if not res.get("created"):
            txt = f"{s}: plan ready kani risk rule block chesindi: {res.get('reason')}."
        self._add({"t": e["t"], "kind": "PLAN", "important": False, "symbol": s, "text": txt, "signal_id": res.get("id")},
                  notify=False)

    def _paper_update(self, now):
        quotes = {}
        for k, v in self.quotes.items():
            if k.startswith("NFO:"):
                d = v.get("depth") or {}
                quotes[k[4:]] = {"ltp": v.get("last_price"), "bid": ((d.get("buy") or [{}])[0] or {}).get("price") or None,
                                 "ask": ((d.get("sell") or [{}])[0] or {}).get("price") or None}
        spots = {s: (self.quotes.get(f"NSE:{s}") or {}).get("last_price") for s in self.brains}
        if quotes:
            self.manager.update(now, quotes, {k: v for k, v in spots.items() if v}, symbols=set(self.uni))

    def view(self, after: int = 0) -> dict:
        with self.lock:
            comm = [c for c in self.comm if c["id"] > after]
            play = []
            for p in self.in_play:
                br = self.brains.get(p["symbol"])
                v = self.quotes.get(f"NSE:{p['symbol']}") or {}
                play.append({**p, "ltp": v.get("last_price"), "bias": br.bias() if br else None,
                             "state": br.state if br else None, "trade": br.trade if br else None,
                             "pdh": self.uni.get(p["symbol"], {}).get("pdh"), "pdl": self.uni.get(p["symbol"], {}).get("pdl")})
        return {"status": self.status, "day": self.day, "universe": len(self.uni), "in_play": play,
                "trades_today": self.trades_today, "max_trades": self.MAX_TRADES, "losses_today": self.losses_today,
                "commentary": comm[-300:]}
