"""Live positional engine: evening scan -> watchlist; 15-min entry break -> BUY card; daily review alerts.

Only runs when the backtest found a rule that passed the verify period (kv "pos_rules").
State in kv "pos_state": {"scan_day", "watch": [...], "positions": [...], "history": [...]}.
Card per trade: BUY <option> | entry | SL (daily close) | T1 (2R, half) | T2 (liquidity) | hold till | qty.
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
from . import positional as P
from .brain import fmt, hm

log = logging.getLogger("cockpit.positional")
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


def now_ist():
    return dt.datetime.now(IST)


def add_sessions(d: dt.date, n: int) -> dt.date:
    while n > 0:
        d += dt.timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d


class PosLive:
    def __init__(self, src, manager, cfg_getter):
        self.src, self.manager, self.cfg = src, manager, cfg_getter
        self.status = {"stage": "idle", "error": None}
        self.cache = store.DATA / "cache" / "positional"
        self._last_15 = None
        self.quotes: dict = {}

    def start(self):
        threading.Thread(target=self._loop, daemon=True, name="positional").start()

    def _loop(self):
        while True:
            try:
                self.tick()
            except Exception as e:
                self.status["error"] = f"{type(e).__name__}: {e}"
                log.warning("positional: %s\n%s", e, traceback.format_exc()[-800:])
            time.sleep(30)

    def state(self):
        return store.kv_get("pos_state") or {"watch": [], "positions": [], "history": []}

    def save(self, st):
        store.kv_set("pos_state", st)

    def notify(self, title, body):
        self.manager.emit(now_ist(), "SENSEX", title, body)

    def tick(self):
        rules = store.kv_get("pos_rules")
        if not rules:
            self.status["stage"] = "backtest lo pass ayina rule ledu - positional off"
            return
        kite = getattr(self.src, "kite", None)
        if not kite or not self.src.logged_in():
            self.status["stage"] = "waiting for Kite login"
            return
        now = now_ist()
        if now.weekday() >= 5:
            self.status["stage"] = "weekend"
            return
        t = now.hour * 60 + now.minute
        st = self.state()
        if hm("09:31") <= t <= hm("15:31"):
            slot = now.strftime("%H:") + f"{(now.minute // 15) * 15:02d}"
            if slot != self._last_15 and now.minute % 15 in (0, 1, 2):
                self._last_15 = slot
                self.status["stage"] = f"checking entries {slot}"
                self._check_entries(kite, now, st, rules)
                self.save(st)
        if hm("16:00") <= t <= hm("21:00") and st.get("scan_day") != now.date().isoformat():
            self.status["stage"] = "evening scan"
            self._evening(kite, now, st, rules)
            st["scan_day"] = now.date().isoformat()
            self.save(st)
            self.status["stage"] = "done for today"

    # ------------------------------------------------------------------ evening: review + scan
    def _evening(self, kite, now, st, rules):
        today = now.date()
        uni = (store.kv_get("stocks_universe") or {}).get("uni") or {}
        fut_tok = {u["symbol"]: u.get("fut_token") for u in (getattr(self.src, "universe", None) or [])}
        start = today - dt.timedelta(days=330)
        q = kite.quote(["NSE:NIFTY 50"])
        nifty = P.fetch(kite, q["NSE:NIFTY 50"]["instrument_token"], start, today, "day", self.cache, chunk_days=400)
        memo: dict = {}
        rep = store.kv_get("eod_report") or {}
        skip = set(rep.get("ban") or []) | set((rep.get("results") or {}).keys())
        lines = []
        # 1) review open positions on today's daily candle
        daily_by: dict = {}
        for p in list(st["positions"]):
            u = uni.get(p["symbol"])
            if not u:
                continue
            daily = P.fetch(kite, u["cash"], start, today, "day", self.cache, chunk_days=400)
            daily_by[p["symbol"]] = daily
            lines.append(self._review(p, daily, today, st))
        # expire old watch entries
        st["watch"] = [w for w in st["watch"] if w["valid_till"] >= add_sessions(today, 1).isoformat()]
        # 2) scan for new setups (today's close)
        found = []
        for s, u in uni.items():
            if s in skip or any(p["symbol"] == s for p in st["positions"]):
                continue
            try:
                daily = daily_by.get(s) or P.fetch(kite, u["cash"], start, today, "day", self.cache, chunk_days=400)
                fut = P.fetch(kite, fut_tok[s], start, today, "day", self.cache, oi=True, continuous=True, chunk_days=400) \
                    if fut_tok.get(s) else []
            except Exception as e:
                self.status["error"] = f"{s}: {e}"
                continue
            if not daily or daily[-1]["d"] != today.isoformat():
                continue
            sec = P.sector_daily(kite, sector_of(s), start, today, self.cache, memo)
            cfg = dict(rules)
            if not fut:
                cfg["oi_filter"] = False
            for x in P.setups(daily, fut, nifty, sec, cfg):
                if x["d"] == today.isoformat():
                    found.append({"symbol": s, "side": x["side"], "sweep": x["sweep"], "target": x["target"],
                                  "setup_day": x["d"], "valid_till": add_sessions(today, 3).isoformat(),
                                  "close": daily[-1]["c"]})
        st["watch"] = [w for w in st["watch"] if w["symbol"] not in {f["symbol"] for f in found}] + found
        if found:
            lines.append("Repu watch (entry 15-min break tarvata matrame alert): " + ", ".join(
                f"{f['symbol']} {'CE' if f['side'] == 'BULL' else 'PE'}" for f in found))
        else:
            lines.append("Ivala kotha quality setup ledu.")
        self.notify(f"Positional review {today:%d %b}", "\n".join(x for x in lines if x))

    def _review(self, p, daily, today, st):
        bar = next((b for b in daily if b["d"] == today.isoformat()), None)
        if not bar:
            return ""
        up = p["side"] == "BULL"
        if not p["half"] and ((bar["h"] >= p["t1"]) if up else (bar["l"] <= p["t1"])):
            p["half"], p["stop"] = True, p["entry"]
            msg = f"{p['symbol']}: 🎯 Target 1 ({fmt(p['t1'])}) vachindi - sagam book chey, SL cost ({fmt(p['entry'])}) ki."
        else:
            msg = None
        if p["half"] and ((bar["h"] >= p["t2"]) if up else (bar["l"] <= p["t2"])):
            return self._close(p, st, today, "T2", f"{p['symbol']}: 🎯🎯 Target 2 ({fmt(p['t2'])}) - motham book chey.")
        if (bar["c"] < p["stop"]) if up else (bar["c"] > p["stop"]):
            why = "COST" if p["half"] else "SL"
            return self._close(p, st, today, why, f"{p['symbol']}: close {fmt(bar['c'])} SL {fmt(p['stop'])} daatindi - repu morning exit chey.")
        if today.isoformat() >= p["hold_till"]:
            return self._close(p, st, today, "TIME", f"{p['symbol']}: hold time ayipoyindi - repu morning exit chey.")
        return msg or f"{p['symbol']}: hold chey (close {fmt(bar['c'])}, SL {fmt(p['stop'])}, T1 {fmt(p['t1'])}, T2 {fmt(p['t2'])})."

    def _close(self, p, st, today, why, text):
        st["positions"] = [x for x in st["positions"] if x is not p]
        p.update(exit_day=today.isoformat(), exit=why)
        st["history"] = (st.get("history") or [])[-100:] + [p]
        return text

    # ------------------------------------------------------------------ intraday entries (15-min break)
    def _check_entries(self, kite, now, st, rules):
        if not st["watch"]:
            return
        uni = (store.kv_get("stocks_universe") or {}).get("uni") or {}
        month = now.strftime("%Y-%m")
        n_month = sum(1 for p in (st.get("history") or []) + st["positions"] if p["entry_day"][:7] == month)
        for w in list(st["watch"]):
            if n_month >= 5 or len(st["positions"]) >= 2:
                break
            u = uni.get(w["symbol"])
            if not u:
                continue
            up = w["side"] == "BULL"
            sl = w["sweep"] * (0.999 if up else 1.001)
            bars = P.fetch(kite, u["cash"], now.date() - dt.timedelta(days=8), now.date(), "15minute", self.cache, chunk_days=10)
            cut = (now - dt.timedelta(minutes=15)).strftime("%H:%M")
            allb = [x for x in bars if not (x["d"] == now.date().isoformat() and x["t"] > cut)]   # completed bars only
            after = [x for x in allb if x["d"] > w["setup_day"]]
            if any((x["l"] <= sl) if up else (x["h"] >= sl) for x in after):
                st["watch"].remove(w)
                continue
            if len(allb) < 9 or not after or allb[-1]["d"] != now.date().isoformat():
                continue
            b, prev = allb[-1], allb[-9:-1]
            ref = max(x["h"] for x in prev) if up else min(x["l"] for x in prev)
            if not ((b["c"] > ref) if up else (b["c"] < ref)):
                continue
            px = b["c"]
            risk = abs(px - sl)
            rr = abs(w["target"] - px) / risk if risk else 0
            st["watch"].remove(w)
            if rr < rules["min_rr"] or risk <= 0:
                self.notify(f"{w['symbol']}: setup skip", f"Entry vachindi kani reward:risk {rr:.1f} < {rules['min_rr']}. Skip.")
                continue
            card = self._card(kite, now, w, px, sl, rr, rules, u)
            if card:
                st["positions"].append(card)
                n_month += 1

    def _card(self, kite, now, w, px, sl, rr, rules, u):
        up = w["side"] == "BULL"
        typ = "CE" if up else "PE"
        t1 = P.plan_levels(px, sl, w["target"], up)
        hold_till = add_sessions(now.date(), rules["max_hold"] - 1)
        exps = (getattr(self.src, "opts", {}) or {}).get(w["symbol"]) or {}
        keys = sorted(exps)
        exp = None
        for e in keys:              # option must outlive the hold period by 5+ days
            if dt.date.fromisoformat(e) >= hold_till + dt.timedelta(days=5):
                exp = e
                break
        opt_txt, lots, max_loss = "option chain ledu - stock lo trade / Kite lo ITM chudu", None, None
        if exp:
            legs = [i for i in exps[exp] if i["instrument_type"] == typ]
            itm = sorted([i for i in legs if (float(i["strike"]) <= px if up else float(i["strike"]) >= px)],
                         key=lambda i: abs(float(i["strike"]) - px))[:3]
            if itm:
                qq = kite.quote([f"NFO:{i['tradingsymbol']}" for i in itm])
                best = None
                for i in itm:
                    v = qq.get(f"NFO:{i['tradingsymbol']}") or {}
                    d = v.get("depth") or {}
                    ask = ((d.get("sell") or [{}])[0] or {}).get("price") or v.get("last_price")
                    if ask:
                        best = (i, ask)
                        break
                if best:
                    i, ask = best
                    lot = int(i["lot_size"])
                    dlt = 0.7
                    prem_sl = round(max(0.05, ask - dlt * abs(px - sl)), 1)
                    budget = self.cfg()["capital"] * 0.01
                    per_lot = (ask - prem_sl) * lot
                    lots = max(1, int(budget // per_lot)) if per_lot > 0 else 1
                    max_loss = round(per_lot * lots)
                    opt_txt = (f"{i['tradingsymbol']} ({exp}) ₹{ask:.1f} | option SL ~₹{prem_sl} | "
                               f"T1 ~₹{ask + dlt * abs(t1 - px):.1f} | T2 ~₹{ask + dlt * abs(w['target'] - px):.1f}")
        card = {"symbol": w["symbol"], "side": w["side"], "entry_day": now.date().isoformat(), "entry_t": now.strftime("%H:%M"),
                "entry": round(px, 2), "sl": round(sl, 2), "stop": round(sl, 2), "t1": round(t1, 2), "t2": round(w["target"], 2),
                "rr": round(rr, 1), "hold_till": hold_till.isoformat(), "half": False, "option": opt_txt, "lots": lots,
                "max_loss": max_loss, "setup_day": w["setup_day"]}
        word = "BUY " + typ
        body = (f"{w['symbol']} {'paiki' if up else 'kindiki'} - stop hunt tarvata 15-min break.\n"
                f"Option: {opt_txt}\n"
                f"Stock entry ~{fmt(px)} | SL: daily close {'kinda' if up else 'paina'} {fmt(sl)}\n"
                f"Target 1: {fmt(t1)} (sagam book) | Target 2: {fmt(w['target'])} (RR 1:{rr:.1f})\n"
                f"Hold: max {rules['max_hold']} days ({hold_till:%d %b} varaku)"
                + (f" | {lots} lot, max loss ₹{max_loss:,}" if max_loss else "")
                + (" (1% risk budget kanna ekkuva - nee decision)" if max_loss and max_loss > self.cfg()["capital"] * 0.01 else ""))
        self.notify(f"🟢 {word} {w['symbol']} (positional)" if up else f"🔴 {word} {w['symbol']} (positional)", body)
        card["text"] = body
        return card
