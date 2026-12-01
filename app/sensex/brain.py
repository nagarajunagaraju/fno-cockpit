"""Sensex live commentary + trade-signal brain (pure logic, used by both live and backtest).

Input: completed 1-minute Sensex bars (time, o, h, l, c) + optional NIFTY % change, VIX % change and
option-OI levels. Output: commentary events. Every statement is derived from those numbers only.

Strategy (index has no volume, so no VWAP):
  1. 09:15-09:30 opening range (OR).
  2. Breakout: a 5-min close beyond the OR, on the right side of EMA20 (5-min), with NIFTY agreeing.
  3. Pullback: price comes back near the breakout level / EMA20 but does not close through EMA20.
  4. Trigger: a 5-min close beyond the previous 5-min bar's high (low for bear).
  SL = pullback extreme + buffer (0.12%-0.45% of price), T1 = 1.5R (half), T2 = 2.5R, stop to cost
  after T1, time stop 30 min, square-off 15:15. Max 2 trades a day; stop for the day after a loss.
"""
from __future__ import annotations

DEFAULTS = {
    "or_end": "09:30", "first_entry": "09:45", "last_entry": "14:30", "square_off": "15:15",
    "ema_len": 20, "touch_pct": 0.10, "ema_break_pct": 0.05, "sl_buffer_pct": 0.03,
    "min_sl_pct": 0.12, "max_sl_pct": 0.45, "t1_r": 1.5, "t2_r": 2.5, "min_room_r": 1.0,
    "max_trades": 2, "stop_after_loss": True, "time_stop_min": 30, "time_stop_r": 0.5,
    "vix_spike_pct": 8.0, "level_near_pct": 0.08,
    # strategy-lab knobs (defaults = original rules)
    "t1_exit_frac": 0.5,      # part booked at T1 (1.0 = full exit at T1)
    "be_after_t1": True,      # move SL to cost after T1
    "sl_mult": 1.0,           # SL distance multiplier (wider SL)
    "require_pd_break": False,  # CE only above ninnati high, PE only below ninnati low
    # "small loss, big win" mode
    "exit_mode": "targets",   # "targets" (T1/T2) or "trail" (BE at +1R, partial, trailing stop, 15:15)
    "be_at_r": 1.0, "partial_r": 2.0, "partial_frac": 0.33, "trail_bars": 2,
    "or_narrow_ratio": 0.0,   # >0: trade only if today's opening range <= ratio x avg of last 10 days
    "max_losses_day": 1,
    "week_loss_cap_r": 0.0,   # >0: stop for the week after this many R lost (live + backtest)
    # "confirmed trade" mode: 7 checks must all pass
    "confirm_mode": False,
    "confirm_strict": True,
    "market_label": "NIFTY + BANKNIFTY", "vwap_label": "NIFTY fut VWAP",
    "quiet": False,           # stocks: no 5-min STATUS lines, only important level breaks
    "name": "Sensex",   # a check whose data is missing counts as NOT passed (live). Backtest sets False.
}

CONFIRM_PRESET = {"require_pd_break": True, "min_room_r": 2.0, "exit_mode": "trail", "partial_frac": 0.0,
                  "be_at_r": 1.0, "time_stop_min": 0, "max_trades": 2, "max_losses_day": 1, "trail_bars": 3,
                  "week_loss_cap_r": 3.0}


def hm(t: str) -> int:
    h, m = t.split(":")
    return int(h) * 60 + int(m)


def fmt(x: float) -> str:
    return f"{x:,.0f}" if abs(x) >= 5000 else f"{x:,.2f}"


class Brain:
    def __init__(self, levels: dict, ema_seed: list[float], cfg: dict | None = None, oi_levels: dict | None = None):
        """levels: pdh, pdl, pdc (previous day high/low/close) - pivots are derived here.
        ema_seed: previous sessions' 5-min closes (oldest first) so EMA20 is ready at the open."""
        user = cfg or {}
        self.cfg = {**DEFAULTS, **(CONFIRM_PRESET if user.get("confirm_mode") else {}), **user}
        self.ctx: dict = {}
        self.lv = dict(levels)
        p = (levels["pdh"] + levels["pdl"] + levels["pdc"]) / 3
        rng = levels["pdh"] - levels["pdl"]
        self.lv.update(pivot=p, r1=2 * p - levels["pdl"], s1=2 * p - levels["pdh"], r2=p + rng, s2=p - rng)
        self.oi = oi_levels or {}
        self.k = 2 / (self.cfg["ema_len"] + 1)
        self.ema = None
        for c in ema_seed[-200:]:
            self.ema = c if self.ema is None else self.ema + self.k * (c - self.ema)
        self.bars1: list[dict] = []
        self.bars5: list[dict] = []
        self.cur5: dict | None = None
        self.open = self.orh = self.orl = None
        self.hi = self.lo = None
        self.state = {"BULL": "IDLE", "BEAR": "IDLE"}
        self.pb_ext = {"BULL": None, "BEAR": None}
        self.trades: list[dict] = []
        self.trade: dict | None = None
        self.losses = 0
        self.events: list[dict] = []
        self.broken: set[str] = set()
        self.nifty_chg = None
        self.vix_chg = None
        self.last = None
        self.narrow = None
        self.or_pct = None

    # ------------------------------------------------------------------ helpers
    def _ev(self, t, kind, text, important=False, **data):
        if self.cfg["quiet"] and (kind == "STATUS" or (kind == "LEVEL" and not important) or
                                  (kind == "INFO" and not important)):
            return None
        e = {"t": t, "kind": kind, "text": text, "important": important, **data}
        self.events.append(e)
        return e

    def level_map(self) -> list[tuple[str, float]]:
        L = [("Ninnati high", self.lv["pdh"]), ("Ninnati low", self.lv["pdl"]), ("Ninnati close", self.lv["pdc"]),
             ("Pivot", self.lv["pivot"]), ("R1", self.lv["r1"]), ("S1", self.lv["s1"]), ("R2", self.lv["r2"]),
             ("S2", self.lv["s2"])]
        if self.orh is not None:
            L += [("Opening range high", self.orh), ("Opening range low", self.orl)]
        if self.oi.get("res"):
            L.append((f"Max CE OI {fmt(self.oi['res'])}", self.oi["res"]))
        if self.oi.get("sup"):
            L.append((f"Max PE OI {fmt(self.oi['sup'])}", self.oi["sup"]))
        return L

    def nearest(self, px: float) -> tuple[tuple | None, tuple | None]:
        above = sorted([x for x in self.level_map() if x[1] > px], key=lambda x: x[1])
        below = sorted([x for x in self.level_map() if x[1] < px], key=lambda x: -x[1])
        return (above[0] if above else None), (below[0] if below else None)

    def bias(self) -> str:
        if self.orh is None or self.ema is None or self.last is None:
            return "WAIT"
        c = self.last
        if c > self.orh and c > self.ema:
            return "BULLISH"
        if c < self.orl and c < self.ema:
            return "BEARISH"
        return "SIDEWAYS"

    # ------------------------------------------------------------------ main entry
    def on_bar(self, b: dict, nifty_chg: float | None = None, vix_chg: float | None = None,
               oi_levels: dict | None = None, ctx: dict | None = None) -> list[dict]:
        """b = {"t": "HH:MM", "o", "h", "l", "c"} one completed 1-minute bar.
        ctx (confirm mode): {"nifty_or": {"BULL": bool, "BEAR": bool}, "bnf_or": {...}, "vwap": "ABOVE"/"BELOW",
                             "oi_flow": {"BULL": bool, "BEAR": bool}, "oi_text": str}"""
        n0 = len(self.events)
        if ctx is not None:
            self.ctx = ctx
        if oi_levels:
            self.oi = oi_levels
        self.nifty_chg, self.vix_chg = nifty_chg, vix_chg
        t = hm(b["t"])
        self.bars1.append(b)
        self.last = b["c"]
        if self.open is None:
            self.open = b["o"]
            self.hi, self.lo = b["h"], b["l"]
            gap = (b["o"] - self.lv["pdc"]) / self.lv["pdc"] * 100
            self._ev(b["t"], "INFO",
                     f"{self.cfg['name']} {fmt(b['o'])} lo open ({gap:+.2f}% vs ninnati close {fmt(self.lv['pdc'])}). "
                     f"Resistance: ninnati high {fmt(self.lv['pdh'])}, R1 {fmt(self.lv['r1'])}. "
                     f"Support: ninnati low {fmt(self.lv['pdl'])}, S1 {fmt(self.lv['s1'])}. "
                     f"First 15 min range form avvanivvu - ippude konaku.", True)
        self.hi, self.lo = max(self.hi, b["h"]), min(self.lo, b["l"])
        if t < hm(self.cfg["or_end"]):
            self.orh = b["h"] if self.orh is None else max(self.orh, b["h"])
            self.orl = b["l"] if self.orl is None else min(self.orl, b["l"])
            self._orw = True
        self._manage_trade(b, t)
        self._level_breaks(b)
        # 5-min aggregation (bars 09:15-09:19 -> 09:15 bucket)
        bucket = (t // 5) * 5
        if self.cur5 is None or self.cur5["m"] != bucket:
            self.cur5 = {"m": bucket, "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"], "n": 0}
        cb = self.cur5
        cb["h"], cb["l"], cb["c"], cb["n"] = max(cb["h"], b["h"]), min(cb["l"], b["l"]), b["c"], cb["n"] + 1
        if t % 5 == 4:   # last minute of the 5-min bucket -> bar complete
            end = bucket + 5   # label 5-min events with the time they are known (bar close)
            done = dict(cb, t=f"{end // 60:02d}:{end % 60:02d}")
            self.bars5.append(done)
            self.ema = done["c"] if self.ema is None else self.ema + self.k * (done["c"] - self.ema)
            self._on_5m(done, t)
        return self.events[n0:]

    # ------------------------------------------------------------------ level breaks (1-min closes)
    def _level_breaks(self, b):
        if len(self.bars1) < 2:
            return
        prev = self.bars1[-2]["c"]
        for name, lvl in self.level_map():
            key_up, key_dn = f"up:{name}", f"dn:{name}"
            if prev <= lvl < b["c"] and key_up not in self.broken:
                self.broken.add(key_up)
                self.broken.discard(key_dn)
                self._ev(b["t"], "LEVEL", f"{name} {fmt(lvl)} paina ki vachindi (1-min close {fmt(b['c'])}). "
                                          f"5-min close confirm ayye varaku wait.", name.startswith(("Ninnati", "Opening")))
            elif prev >= lvl > b["c"] and key_dn not in self.broken:
                self.broken.add(key_dn)
                self.broken.discard(key_up)
                self._ev(b["t"], "LEVEL", f"{name} {fmt(lvl)} kinda ki padindi (1-min close {fmt(b['c'])}). "
                                          f"5-min close confirm ayye varaku wait.", name.startswith(("Ninnati", "Opening")))

    # ------------------------------------------------------------------ 5-min logic
    def _on_5m(self, bar, t):
        cfg = self.cfg
        c = bar["c"]
        if t + 1 == hm(cfg["or_end"]):
            w = (self.orh - self.orl) / c * 100
            avg = self.lv.get("avg_or_pct")
            self.or_pct = w
            self.narrow = None if not avg else w <= cfg["or_narrow_ratio"] * avg if cfg["or_narrow_ratio"] > 0 else None
            extra = ""
            if avg:
                extra = (f" Gata 10 rojula avg range {avg:.2f}%. " +
                         ("Ivala range CHINNADI - pedda move chance ekkuva ✅" if w <= avg * 0.8 else
                          "Ivala range PEDDADI - move ippatike ayyindi, jagratta." if w >= avg * 1.3 else "Normal range."))
            self._ev(bar["t"], "INFO", f"Opening range ready: {fmt(self.orl)} - {fmt(self.orh)} ({w:.2f}%).{extra} "
                                       f"Paina 5-min close aithe CE side, kinda close aithe PE side chustam. Madhyalo unte wait.", True)
            return
        self._trail(bar)
        if self.orh is None or t + 1 < hm(cfg["or_end"]):
            return
        near = self.cfg["touch_pct"] / 100
        brk = self.cfg["ema_break_pct"] / 100
        n_ok_bull = self.nifty_chg is None or self.nifty_chg > 0
        n_ok_bear = self.nifty_chg is None or self.nifty_chg < 0
        vix_bad = self.vix_chg is not None and self.vix_chg >= cfg["vix_spike_pct"]
        in_window = hm(cfg["first_entry"]) <= t + 1 <= hm(cfg["last_entry"])
        max_l = cfg["max_losses_day"] if cfg["stop_after_loss"] else 99
        week_stop = cfg["week_loss_cap_r"] > 0 and self.lv.get("week_r", 0) <= -cfg["week_loss_cap_r"]
        done_day = (len(self.trades) >= cfg["max_trades"]) or self.losses >= max_l or week_stop
        prev = self.bars5[-2] if len(self.bars5) >= 2 else None
        msgs = []
        for side in ("BULL", "BEAR"):
            up = side == "BULL"
            st = self.state[side]
            pdb = cfg["require_pd_break"]
            if pdb:
                lvl = max(self.orh, self.lv["pdh"]) if up else min(self.orl, self.lv["pdl"])
            else:
                lvl = max(self.orh, self.ema) if up else min(self.orl, self.ema)
            beyond_or = (c > lvl if pdb else c > self.orh) if up else (c < lvl if pdb else c < self.orl)
            right_ema = c > self.ema if up else c < self.ema
            nifty_ok = n_ok_bull if up else n_ok_bear
            fail = c < self.ema * (1 - brk) if up else c > self.ema * (1 + brk)
            if st == "IDLE":
                if beyond_or and right_ema and nifty_ok:
                    self.state[side] = "BROKEN"
                    msgs.append(("SETUP", f"{'Opening range high' if up else 'Opening range low'} "
                                 f"{fmt(self.orh if up else self.orl)} {'paina' if up else 'kinda'} 5-min close {fmt(c)} ✅ "
                                 f"EMA20 {fmt(self.ema)} {'paina' if up else 'kinda'}"
                                 + (f", NIFTY {self.nifty_chg:+.2f}%" if self.nifty_chg is not None else "")
                                 + f". Chase cheyaku - {fmt(lvl)} daggara pullback kosam wait ({'CE' if up else 'PE'} side).", True))
            elif st in ("BROKEN", "PULLBACK"):
                if fail:
                    self.state[side], self.pb_ext[side] = "IDLE", None
                    msgs.append(("WAIT", f"{'Paiki' if up else 'Kindiki'} move fail: 5-min close {fmt(c)} EMA20 {fmt(self.ema)} "
                                 f"{'kinda' if up else 'paina'}. {'CE' if up else 'PE'} setup cancel.", True))
                    continue
                touched = bar["l"] <= lvl * (1 + near) if up else bar["h"] >= lvl * (1 - near)
                if st == "BROKEN" and touched:
                    self.state[side] = "PULLBACK"
                    self.pb_ext[side] = bar["l"] if up else bar["h"]
                    msgs.append(("SETUP", f"Pullback {fmt(bar['l'] if up else bar['h'])} varaku vachindi, {fmt(lvl)} "
                                 f"{'support' if up else 'resistance'} hold avutundi. Next 5-min candle "
                                 f"{fmt(bar['h'] if up else bar['l'])} {'paina' if up else 'kinda'} close aithe "
                                 f"{'CE' if up else 'PE'} entry.", True))
                    continue
                if st == "PULLBACK":
                    self.pb_ext[side] = min(self.pb_ext[side], bar["l"]) if up else max(self.pb_ext[side], bar["h"])
                    trig = prev and ((c > prev["h"]) if up else (c < prev["l"]))
                    if trig and right_ema:
                        wide = cfg["or_narrow_ratio"] > 0 and self.narrow is False
                        if not in_window or done_day or self.trade is not None or vix_bad or not nifty_ok or wide:
                            why = ("entry time ayipoyindi (14:30 tarvata)" if not in_window else
                                   ("week loss limit reached" if week_stop else "ivala trades limit / loss stop") if done_day else
                                   "opening range pedda di - big move chance takkuva" if wide else
                                   "already oka trade lo unnam" if self.trade else
                                   f"VIX {self.vix_chg:+.1f}% spike - risky" if vix_bad else "NIFTY agree avvatledu")
                            msgs.append(("WAIT", f"{'CE' if up else 'PE'} trigger vachindi kani skip: {why}.", False))
                            self.state[side] = "IDLE"
                            continue
                        if cfg["confirm_mode"]:
                            cl = self.checklist(side, bar)
                            bad = [x for x in cl if x["ok"] is False or (x["ok"] is None and cfg["confirm_strict"])]
                            if bad:
                                msgs.append(("WAIT", f"{'CE' if up else 'PE'} setup {7 - len(bad)}/7 matrame - NOT CONFIRMED. "
                                             f"Fail: " + "; ".join(f"{x['name']} ({x['detail']})" for x in bad) + ". Skip.", True))
                                self.state[side] = "IDLE"
                                continue
                        self._signal(bar, side)
                        self.state[side] = "IDLE"
                        continue
        for kind, text, imp in msgs:
            self._ev(bar["t"], kind, text, imp)
        if not msgs and self.trade is None:
            self._status(bar, done_day, in_window)

    def checklist(self, side: str, bar: dict | None = None) -> list[dict]:
        """The 7 confirmations for CE (BULL) or PE (BEAR) at the current moment."""
        up = side == "BULL"
        cx = self.ctx or {}
        c = (bar or {}).get("c", self.last)
        L = []

        def add(name, ok, detail):
            L.append({"name": name, "ok": ok, "detail": detail})
        lvl = self.lv["pdh"] if up else self.lv["pdl"]
        last5 = self.bars5[-1]["c"] if self.bars5 else None
        add("Structure", None if last5 is None else (last5 > lvl if up else last5 < lvl),
            f"5-min close {fmt(last5) if last5 else '-'} vs ninnati {'high' if up else 'low'} {fmt(lvl)}")
        n, bn = (cx.get("nifty_or") or {}).get(side), (cx.get("bnf_or") or {}).get(side)
        ml = self.cfg["market_label"]
        n2 = ml.split(" + ")[-1]
        add(ml, None if n is None or bn is None else (n and bn),
            f"NIFTY {'✓' if n else '✗' if n is False else '?'} {n2} {'✓' if bn else '✗' if bn is False else '?'}")
        v = cx.get("vwap")
        add(self.cfg["vwap_label"], None if v is None else (v == ("ABOVE" if up else "BELOW")), f"price {v or 'data ledu'} VWAP")
        o = (cx.get("oi_flow") or {}).get(side)
        add("Option OI", o, cx.get("oi_text") or "OI data ledu")
        st = self.state[side]
        add("Retest hold", st == "PULLBACK", {"IDLE": "break inka ledu", "BROKEN": "retest kosam wait",
                                              "PULLBACK": "retest hold ✓"}.get(st, st))
        if c and self.ema:
            res, sup = self.nearest(c)
            block = res if up else sup
            ext = self.pb_ext[side]
            risk = abs(c - ext) if ext else c * self.cfg["min_sl_pct"] / 100
            risk = max(risk, c * self.cfg["min_sl_pct"] / 100)
            room = abs(block[1] - c) / risk if block else 99
            add("Room 2R", room >= self.cfg["min_room_r"], f"next {'resistance' if up else 'support'} "
                f"{(block[0] + ' ' + fmt(block[1])) if block else 'ledu'} = {room:.1f}R")
        else:
            add("Room 2R", None, "data ledu")
        t = hm(bar["t"]) if bar else (hm(self.bars1[-1]["t"]) if self.bars1 else 0)
        in_w = hm(self.cfg["first_entry"]) <= t <= hm(self.cfg["last_entry"])
        vix_bad = self.vix_chg is not None and self.vix_chg >= self.cfg["vix_spike_pct"]
        add("Time + VIX", in_w and not vix_bad, ("09:45-13:30 ✓" if in_w else "entry time kaadu")
            + (f", VIX {self.vix_chg:+.1f}%" if self.vix_chg is not None else ""))
        return L

    def _status(self, bar, done_day, in_window):
        c = bar["c"]
        res, sup = self.nearest(c)
        b = self.bias()
        rs = f"Resistance {res[0]} {fmt(res[1])}" if res else "Resistance ledu (day high zone)"
        ss = f"support {sup[0]} {fmt(sup[1])}" if sup else "support ledu"
        tail = ("Ivala trading aapu." if done_day else
                "Entry time ayipoyindi - kotha trade vaddu." if not in_window and hm(bar["t"]) > hm(self.cfg["last_entry"]) else
                {"BULLISH": "Trend paiki - pullback vaste CE chudu, ippude chase cheyaku.",
                 "BEARISH": "Trend kindiki - pullback vaste PE chudu, ippude chase cheyaku.",
                 "SIDEWAYS": "Range lo undi - trade vaddu, wait.", "WAIT": "Wait."}[b])
        self._ev(bar["t"], "STATUS", f"{fmt(c)} | {b} | {rs}, {ss}. EMA20 {fmt(self.ema)}. {tail}")

    # ------------------------------------------------------------------ signals + trade management (spot)
    def _signal(self, bar, side):
        cfg = self.cfg
        up = side == "BULL"
        entry = bar["c"]
        buf = cfg["sl_buffer_pct"] / 100
        sl = self.pb_ext[side] * (1 - buf) if up else self.pb_ext[side] * (1 + buf)
        risk = abs(entry - sl)
        rp = risk / entry * 100
        if rp > cfg["max_sl_pct"]:
            self._ev(bar["t"], "WAIT", f"{'CE' if up else 'PE'} trigger kani SL {rp:.2f}% chala wide (max {cfg['max_sl_pct']}%). Skip.", True)
            return
        if rp < cfg["min_sl_pct"]:
            risk = entry * cfg["min_sl_pct"] / 100
        if cfg["sl_mult"] != 1.0:
            risk *= cfg["sl_mult"]
        sl = entry - risk if up else entry + risk
        if cfg["require_pd_break"] and ((up and entry <= self.lv["pdh"]) or (not up and entry >= self.lv["pdl"])):
            self._ev(bar["t"], "WAIT", f"{'CE' if up else 'PE'} trigger kani ninnati {'high' if up else 'low'} "
                                       f"{fmt(self.lv['pdh'] if up else self.lv['pdl'])} cross avvaledu. Skip.", False)
            return
        res, sup = self.nearest(entry)
        block = res if up else sup
        if block and abs(block[1] - entry) < cfg["min_room_r"] * risk:
            self._ev(bar["t"], "WAIT", f"{'CE' if up else 'PE'} trigger kani {block[0]} {fmt(block[1])} chala daggara "
                                       f"({fmt(abs(block[1] - entry))} pts, risk {fmt(risk)} pts). Room ledu - skip.", True)
            return
        t1r = cfg["partial_r"] if cfg["exit_mode"] == "trail" else cfg["t1_r"]
        t1 = entry + t1r * risk if up else entry - t1r * risk
        t2 = entry + cfg["t2_r"] * risk if up else entry - cfg["t2_r"] * risk
        self.trade = {"side": side, "entry": entry, "sl": sl, "stop": sl, "t1": t1, "t2": t2, "risk": risk,
                      "t": bar["t"], "m": hm(bar["t"]) - 1, "half": False, "r": 0.0,
                      "be": False, "partial": False, "realized": 0.0, "remaining": 1.0}
        self.trades.append(self.trade)
        self._ev(bar["t"], "SIGNAL",
                 f"🔥 {'BUY CE' if up else 'BUY PE'} - pullback tarvata {'paiki' if up else 'kindiki'} turn. "
                 + (f"{self.cfg['name']} entry {fmt(entry)}, SL {fmt(sl)} ({fmt(risk)} pts). +1R ({fmt(entry + risk if up else entry - risk)}) "
                  f"vachaka SL cost ki, 2R ({fmt(t1)}) daggara 1/3 book, migatadi trailing." if cfg["exit_mode"] == "trail" else
                  f"{self.cfg['name']} entry {fmt(entry)}, SL {fmt(sl)} ({fmt(risk)} pts), T1 {fmt(t1)}, T2 {fmt(t2)}."), True,
                 side=side, spot_entry=entry, spot_sl=sl, spot_t1=t1, spot_t2=t2)

    def _manage_trade(self, b, t):
        tr = self.trade
        if tr is None or t <= tr["m"]:
            return
        up = tr["side"] == "BULL"
        cfg = self.cfg
        if cfg["exit_mode"] == "trail":
            return self._manage_trail(b, t, tr, up, cfg)
        f = cfg["t1_exit_frac"]
        rest = 1.0 - f
        hit_sl = b["l"] <= tr["stop"] if up else b["h"] >= tr["stop"]
        if hit_sl:
            if tr["half"]:
                tr["r"] += rest * ((tr["stop"] - tr["entry"]) / tr["risk"] * (1 if up else -1))
                self._close(b["t"], "COST" if cfg["be_after_t1"] else "SL_AFTER_T1",
                            f"T1 tarvata migata position exit at {fmt(tr['stop'])}.")
            else:
                tr["r"] = -1.0
                self.losses += 1
                self._close(b["t"], "SL", f"SL hit at {fmt(tr['stop'])}. "
                            + ("Ivala inka trades vaddu." if cfg["stop_after_loss"] else ""))
            return
        if not tr["half"] and (b["h"] >= tr["t1"] if up else b["l"] <= tr["t1"]):
            tr["r"] = cfg["t1_r"] * f
            if rest <= 1e-9:
                self._close(b["t"], "T1", f"🎯 T1 {fmt(tr['t1'])} vachindi. Motham book chey.")
                return
            tr["half"] = True
            if cfg["be_after_t1"]:
                tr["stop"] = tr["entry"]
            self._ev(b["t"], "T1", f"🎯 T1 {fmt(tr['t1'])} vachindi. {int(f * 100)}% book chey"
                     + (f", migata daniki SL cost ({fmt(tr['entry'])}) ki marchu." if cfg["be_after_t1"] else "."), True)
        if tr["half"] and (b["h"] >= tr["t2"] if up else b["l"] <= tr["t2"]):
            tr["r"] += cfg["t2_r"] * rest
            self._close(b["t"], "T2", f"🎯🎯 T2 {fmt(tr['t2'])} vachindi. Motham book chey.")
            return
        if cfg["time_stop_min"] and not tr["half"] and t - tr["m"] >= cfg["time_stop_min"]:
            move = (b["c"] - tr["entry"]) / tr["risk"] * (1 if up else -1)
            if move < cfg["time_stop_r"]:
                tr["r"] = move
                self._close(b["t"], "TIME", f"{cfg['time_stop_min']} min lo move raaledu ({move:+.2f}R). Exit at {fmt(b['c'])} - premium theta lo potundi.")
                if move < 0:
                    self.losses += 1
                return
        if t >= hm(cfg["square_off"]):
            move = (b["c"] - tr["entry"]) / tr["risk"] * (1 if up else -1)
            tr["r"] = (tr["r"] + rest * move) if tr["half"] else move
            if not tr["half"] and move < 0:
                self.losses += 1
            self._close(b["t"], "SQUARE_OFF", f"15:15 - position close chey at {fmt(b['c'])}.")

    def _manage_trail(self, b, t, tr, up, cfg):
        sgn = 1 if up else -1
        if (b["l"] <= tr["stop"]) if up else (b["h"] >= tr["stop"]):
            leg = (tr["stop"] - tr["entry"]) / tr["risk"] * sgn
            tr["r"] = tr["realized"] + tr["remaining"] * leg
            loss = tr["r"] < 0
            if loss:
                self.losses += 1
            why = "SL" if not tr["be"] else ("TRAIL" if leg > 0.01 else "COST")
            self._close(b["t"], why, {"SL": f"SL hit at {fmt(tr['stop'])} - chinna loss, plan prakaram.",
                                      "COST": f"Cost daggara exit ({fmt(tr['stop'])}) - loss ledu.",
                                      "TRAIL": f"Trailing SL {fmt(tr['stop'])} hit - profit book."}[why])
            return
        best = (b["h"] - tr["entry"]) / tr["risk"] * sgn if up else (tr["entry"] - b["l"]) / tr["risk"]
        if not tr["be"] and best >= cfg["be_at_r"]:
            tr["be"], tr["stop"], tr["half"] = True, tr["entry"], True
            self._ev(b["t"], "T1", f"+{cfg['be_at_r']:g}R vachindi ✅ SL ni cost ({fmt(tr['entry'])}) ki marchu - ika loss ledu.", True)
        if cfg["partial_frac"] > 0 and not tr["partial"] and best >= cfg["partial_r"]:
            tr["partial"] = True
            tr["realized"] += cfg["partial_frac"] * cfg["partial_r"]
            tr["remaining"] -= cfg["partial_frac"]
            self._ev(b["t"], "T1", f"🎯 +{cfg['partial_r']:g}R ({fmt(tr['t1'])}) - {int(cfg['partial_frac'] * 100)}% book chey. "
                                   f"Migatadi trailing tho run avvanivvu.", True)
        if t >= hm(cfg["square_off"]):
            move = (b["c"] - tr["entry"]) / tr["risk"] * sgn
            tr["r"] = tr["realized"] + tr["remaining"] * move
            if tr["r"] < 0:
                self.losses += 1
            self._close(b["t"], "SQUARE_OFF", f"15:15 - motham close chey at {fmt(b['c'])}.")

    def _trail(self, bar):
        """On each completed 5-min bar: after breakeven, trail SL under the last N 5-min lows (above highs for PE)."""
        tr = self.trade
        if tr is None or self.cfg["exit_mode"] != "trail" or not tr["be"]:
            return
        n = self.cfg["trail_bars"]
        last = self.bars5[-n:]
        if len(last) < n:
            return
        up = tr["side"] == "BULL"
        new = min(x["l"] for x in last) if up else max(x["h"] for x in last)
        if (up and new > tr["stop"]) or (not up and new < tr["stop"]):
            tr["stop"] = new
            self._ev(bar["t"], "TRAIL", f"Trailing SL {fmt(new)} ki penchu (last {n} candles {'low' if up else 'high'}).", False)

    def _close(self, t, why, text):
        tr = self.trade
        tr["exit"], tr["exit_t"] = why, t
        self.trade = None
        self._ev(t, "EXIT", f"{text} Trade result {tr['r']:+.2f}R.", True, result_r=round(tr["r"], 2), why=why)

    def snapshot(self) -> dict:
        c = self.last
        res, sup = self.nearest(c) if c else (None, None)
        ladder = sorted(self.level_map(), key=lambda x: -x[1])
        return {"last": c, "open": self.open, "day_high": self.hi, "day_low": self.lo, "orh": self.orh, "orl": self.orl,
                "ema20_5m": round(self.ema, 2) if self.ema else None, "bias": self.bias(),
                "resistance": res, "support": sup, "levels": [{"name": n, "value": round(v, 2)} for n, v in ladder],
                "state": self.state, "trades_today": len(self.trades), "losses": self.losses,
                "open_trade": self.trade, "nifty_chg": self.nifty_chg, "vix_chg": self.vix_chg,
                "confirm_mode": self.cfg["confirm_mode"],
                "checklist": {"BULL": self.checklist("BULL"), "BEAR": self.checklist("BEAR")} if self.bars1 else None}
