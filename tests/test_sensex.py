"""Sensex brain / backtest / live-engine tests with synthetic and fake-Kite data."""
import datetime as dt
import os
import random
import tempfile

os.environ.setdefault("COCKPIT_DATA_DIR", tempfile.mkdtemp())

from app.sensex import backtest as bt  # noqa: E402
from app.sensex.brain import Brain  # noqa: E402

LV = {"pdh": 80600.0, "pdl": 79800.0, "pdc": 80000.0}


def mins(start="09:15", n=375):
    h, m = map(int, start.split(":"))
    out = []
    for i in range(n):
        t = h * 60 + m + i
        out.append(f"{t // 60:02d}:{t % 60:02d}")
    return out


def path_bars(points):
    """points: list of (time, price) anchors -> 1-min bars moving linearly between anchors."""
    bars = []
    for (t0, p0), (t1, p1) in zip(points, points[1:]):
        a = int(t0[:2]) * 60 + int(t0[3:])
        b = int(t1[:2]) * 60 + int(t1[3:])
        for k in range(a, b):
            x0 = p0 + (p1 - p0) * (k - a) / (b - a)
            x1 = p0 + (p1 - p0) * (k + 1 - a) / (b - a)
            bars.append({"t": f"{k // 60:02d}:{k % 60:02d}", "o": x0, "h": max(x0, x1) + 3, "l": min(x0, x1) - 3, "c": x1})
    return bars


def run_day(points, nifty=0.4, seed=None):
    br = Brain(LV, seed or [79900.0] * 60)
    evs = []
    for b in path_bars(points):
        evs += br.on_bar(b, nifty_chg=nifty)
    return br, evs


BULL_DAY = [("09:15", 80050), ("09:22", 80150), ("09:29", 80060), ("09:30", 80100), ("09:40", 80230),
            ("09:44", 80250), ("09:50", 80165), ("09:55", 80175), ("10:00", 80240), ("10:30", 80420),
            ("11:00", 80560), ("15:30", 80500)]


def test_bull_day_signal_targets():
    br, evs = run_day(BULL_DAY)
    kinds = [e["kind"] for e in evs]
    assert "SETUP" in kinds and "SIGNAL" in kinds
    sig = next(e for e in evs if e["kind"] == "SIGNAL")
    assert sig["side"] == "BULL" and sig["spot_sl"] < sig["spot_entry"] < sig["spot_t1"] < sig["spot_t2"]
    assert "09:45" <= sig["t"] <= "13:30"
    assert any(e["kind"] == "T1" for e in evs)
    ex = [e for e in evs if e["kind"] == "EXIT"]
    assert ex and ex[0]["result_r"] > 0
    # never a signal before the opening range is complete
    assert all(e["t"] >= "09:30" for e in evs if e["kind"] in ("SETUP", "SIGNAL"))


def test_sideways_day_says_wait_no_trade():
    pts = [("09:15", 80000), ("09:29", 80080), ("10:30", 79990), ("12:00", 80060), ("15:30", 80010)]
    br, evs = run_day(pts)
    assert not any(e["kind"] == "SIGNAL" for e in evs)
    st = [e for e in evs if e["kind"] == "STATUS"]
    assert st and any("wait" in e["text"].lower() or "vaddu" in e["text"] for e in st)


def test_nifty_disagree_blocks_bull():
    br, evs = run_day(BULL_DAY, nifty=-0.3)
    assert not any(e["kind"] == "SIGNAL" for e in evs)


def test_stop_after_loss_and_max_trades():
    # breakout, pullback, trigger, then collapse through SL -> no more trades that day
    pts = [("09:15", 80050), ("09:22", 80150), ("09:29", 80060), ("09:30", 80100), ("09:40", 80230),
           ("09:44", 80250), ("09:50", 80165), ("09:55", 80175), ("10:00", 80240), ("10:10", 80050),
           ("10:40", 80300), ("10:50", 80240), ("11:00", 80320), ("15:30", 80300)]
    br, evs = run_day(pts)
    exits = [e for e in evs if e["kind"] == "EXIT"]
    assert exits and exits[0]["why"] == "SL" and exits[0]["result_r"] == -1.0
    assert sum(1 for e in evs if e["kind"] == "SIGNAL") == 1
    assert br.losses == 1


def test_levels_and_snapshot():
    br, _ = run_day(BULL_DAY[:6])
    s = br.snapshot()
    names = [l["name"] for l in s["levels"]]
    assert "Ninnati high" in names and "Opening range high" in names and "R1" in names
    assert s["levels"] == sorted(s["levels"], key=lambda l: -l["value"])
    assert abs(br.lv["pivot"] - (80600 + 79800 + 80000) / 3) < 1e-6


def test_backtest_replay():
    rnd = random.Random(3)
    sx, nf = {}, {}
    d = dt.date(2026, 6, 1)
    px = 80000.0
    for i in range(60):
        while d.weekday() >= 5:
            d += dt.timedelta(days=1)
        drift = rnd.choice([-1, 1]) * rnd.uniform(0.0, 0.6)
        bars, nbars = [], []
        for t in mins():
            o = px
            px *= 1 + rnd.gauss(drift / 375 / 100, 0.0006)
            bars.append({"t": t, "o": o, "h": max(o, px) + 5, "l": min(o, px) - 5, "c": px})
            nbars.append({"t": t, "o": px / 3.2, "h": px / 3.2, "l": px / 3.2, "c": px / 3.2})
        sx[d.isoformat()], nf[d.isoformat()] = bars, nbars
        d += dt.timedelta(days=1)
    res = bt.run(sx, nf, 40)
    assert res["ok"] and res["days"] == 40
    st = res["stats"]
    assert st["trades"] == 0 or (0 <= st["win_pct"] <= 100 and st["max_dd_r"] <= 0)
    assert all(t["r"] >= -1.01 for t in res["trades"])   # loss never bigger than 1R (gap-free data)
    assert len(res["by_month"]) >= 2


# ------------------------------------------------------------------ live engine with a fake Kite
class FakeKite:
    def __init__(self):
        self.calls = []

    def quote(self, keys):
        self.calls.append(("quote", len(keys)))
        out = {}
        for k in keys:
            if k == "BSE:SENSEX":
                out[k] = {"instrument_token": 265, "last_price": 80120.0, "ohlc": {"close": 80000.0}}
            elif k == "NSE:NIFTY 50":
                out[k] = {"instrument_token": 256265, "last_price": 24600.0, "ohlc": {"close": 24500.0}}
            elif k == "NSE:NIFTY BANK":
                out[k] = {"instrument_token": 260105, "last_price": 55500.0, "ohlc": {"close": 55300.0}}
            elif k.startswith("NFO:"):
                out[k] = {"last_price": 24650.0, "average_price": 24600.0}
            elif k == "NSE:INDIA VIX":
                out[k] = {"instrument_token": 264969, "last_price": 13.0, "ohlc": {"close": 13.2}}
            else:
                strike = float(k[-7:-2])
                typ = k[-2:]
                intr = max(0.0, 80120 - strike) if typ == "CE" else max(0.0, strike - 80120)
                p = intr + 250
                out[k] = {"last_price": p, "oi": int(100000 + (5 if strike % 500 == 0 else 0) * 10000),
                          "depth": {"buy": [{"price": p - 1}], "sell": [{"price": p + 1}]}}
        return out

    def historical_data(self, token, frm, to, interval, oi=False):
        base = dt.datetime(2026, 11, 25, 9, 15)
        if interval == "day":
            return [{"date": dt.datetime(2026, 11, 25), "open": 79900, "high": 80600, "low": 79800, "close": 80000, "volume": 0}]
        if interval == "5minute":
            return [{"date": base + dt.timedelta(minutes=5 * i), "open": 79950.0, "high": 79990.0, "low": 79910.0,
                     "close": 79950.0} for i in range(60)]
        return []

    def instruments(self, ex):
        if ex == "NFO":
            return [{"name": "NIFTY", "instrument_type": "FUT", "expiry": dt.date(2026, 12, 29), "tradingsymbol": "NIFTY26DECFUT"}]
        out = []
        for k in range(79000, 81300, 100):
            for typ in ("CE", "PE"):
                for exp in (dt.date(2026, 11, 26), dt.date(2026, 12, 3), dt.date(2026, 12, 10)):
                    out.append({"name": "SENSEX", "instrument_type": typ, "expiry": exp, "strike": k,
                                "tradingsymbol": f"SENSEX{exp:%y%m%d}{k}{typ}", "lot_size": 20})
        return out


class FakeSrc:
    def __init__(self):
        self.kite = FakeKite()

    def logged_in(self):
        return True


class FakeManager:
    def __init__(self):
        self.emitted, self.triggers, self.updates = [], [], 0

    def emit(self, *a, **k):
        self.emitted.append(a)

    def open_signals(self):
        return []

    def on_trigger(self, ev, sel, plan, expl, now):
        self.triggers.append(plan)
        return {"created": True, "id": 1}

    def update(self, *a, **k):
        self.updates += 1

    def brain_exit(self, *a):
        self.exits = getattr(self, "exits", 0) + 1


def test_live_engine_init_poll_and_contract():
    from app.engine.config import merged
    from app.sensex.live import SensexLive
    cfg = merged({})
    lv = SensexLive(FakeSrc(), FakeManager(), lambda: cfg)
    now = dt.datetime(2026, 11, 26, 9, 10, tzinfo=dt.timezone(dt.timedelta(hours=5, minutes=30)))
    lv._init_day(lv.src.kite, now)
    assert lv.chain["expiry"] == "2026-12-03"            # expiry-day contract avoided
    assert lv.brain.lv["pdh"] == 80600 and lv.comm[0]["kind"] == "INFO"
    lv._poll(lv.src.kite, now)
    v = lv.view()
    assert v["live"]["ltp"] == 80120.0 and v["live"]["chg_pct"] == 0.15
    assert v["oi"]["res"] is not None and v["oi"]["sup"] is not None
    pick = lv.pick_contract("BULL", 80120.0, now)
    sel = pick["selected"]
    assert sel["ts"].endswith("CE") and 0.3 < abs(sel["delta"]) < 0.8
    e = {"t": "10:00", "side": "BULL", "spot_entry": 80120.0, "spot_sl": 80020.0, "spot_t1": 80270.0, "spot_t2": 80370.0,
         "text": "test"}
    lv._make_signal(e, now)
    plan = lv.manager.triggers[0]
    assert plan["sl_premium"] < plan["entry_premium"] < plan["t1_premium"] < plan["t2_premium"]
    assert plan["qty"] == plan["lots"] * 20 and plan["max_loss"] <= cfg["capital"] * cfg["sensex_risk_pct"] / 100 + 1


def test_lab_rules_variants():
    # full exit at T1 + no BE: on the bull day the trade books T1 completely
    br = Brain(LV, [79900.0] * 60, {"t1_exit_frac": 1.0, "t1_r": 1.0})
    evs = []
    for b in path_bars(BULL_DAY):
        evs += br.on_bar(b, nifty_chg=0.4)
    ex = [e for e in evs if e["kind"] == "EXIT"]
    assert ex and ex[0]["why"] == "T1" and ex[0]["result_r"] == 1.0
    # ninnati high filter: entry ~80240 < pdh 80600 -> skipped
    br2 = Brain(LV, [79900.0] * 60, {"require_pd_break": True})
    evs2 = []
    for b in path_bars(BULL_DAY):
        evs2 += br2.on_bar(b, nifty_chg=0.4)
    assert not any(e["kind"] == "SIGNAL" for e in evs2)


def test_trail_mode_lets_winner_run():
    cfg = {"exit_mode": "trail", "time_stop_min": 0, "trail_bars": 2, "partial_frac": 0.33}
    br = Brain(LV, [79900.0] * 60, cfg)
    evs = []
    for b in path_bars(BULL_DAY):
        evs += br.on_bar(b, nifty_chg=0.4)
    ex = [e for e in evs if e["kind"] == "EXIT"]
    assert ex and ex[0]["result_r"] > 1.0          # trend day: more than the old fixed T1
    assert any(e["kind"] == "TRAIL" for e in evs)
    # losing day: loss limited to 1R
    pts = [("09:15", 80050), ("09:22", 80150), ("09:29", 80060), ("09:30", 80100), ("09:40", 80230),
           ("09:44", 80250), ("09:50", 80165), ("09:55", 80175), ("10:00", 80240), ("10:10", 80050), ("15:30", 80000)]
    br2 = Brain(LV, [79900.0] * 60, cfg)
    ev2 = []
    for b in path_bars(pts):
        ev2 += br2.on_bar(b, nifty_chg=0.4)
    assert [e["result_r"] for e in ev2 if e["kind"] == "EXIT"] == [-1.0]


def test_week_cap_and_lab_trend_runs():
    br = Brain(dict(LV, week_r=-3.5), [79900.0] * 60, {"week_loss_cap_r": 3.0})
    evs = []
    for b in path_bars(BULL_DAY):
        evs += br.on_bar(b, nifty_chg=0.4)
    assert not any(e["kind"] == "SIGNAL" for e in evs)
    rnd = random.Random(5)
    sx, nf, d, px = {}, {}, dt.date(2026, 6, 1), 80000.0
    for i in range(70):
        while d.weekday() >= 5:
            d += dt.timedelta(days=1)
        drift = rnd.choice([-1, 1]) * rnd.uniform(0, 0.6)
        bars, nb = [], []
        for t in mins():
            o = px
            px *= 1 + rnd.gauss(drift / 375 / 100, 0.0006)
            bars.append({"t": t, "o": o, "h": max(o, px) + 5, "l": min(o, px) - 5, "c": px})
            nb.append({"t": t, "o": 1, "h": 1, "l": 1, "c": px / 3.2})
        sx[d.isoformat()], nf[d.isoformat()] = bars, nb
        d += dt.timedelta(days=1)
    res = bt.lab_trend(sx, nf, 60, 20)
    assert res["ok"] and res["combos"] == 96 and res["verdict"]["label"] in ("FOUND", "NOT FOUND")


def test_quick_runner_mode():
    cfg = {"exit_mode": "trail", "time_stop_min": 0, "partial_r": 0.6, "partial_frac": 0.7, "be_at_r": 0.6}
    br = Brain(LV, [79900.0] * 60, cfg)
    evs = []
    for b in path_bars(BULL_DAY):
        evs += br.on_bar(b, nifty_chg=0.4)
    ex = [e for e in evs if e["kind"] == "EXIT"]
    assert ex and ex[0]["result_r"] > 0.42      # 70% booked at 0.6R + runner


def test_confirm_mode_needs_all_checks():
    cfg = {"confirm_mode": True}
    good = {"nifty_or": {"BULL": True, "BEAR": False}, "bnf_or": {"BULL": True, "BEAR": False}, "vwap": "ABOVE",
            "oi_flow": {"BULL": True, "BEAR": False}, "oi_text": "ok"}
    # bull day crossing ninnati high 80600 with retest
    pts = [("09:15", 80450), ("09:22", 80550), ("09:29", 80480), ("09:30", 80500), ("09:40", 80680),
           ("09:44", 80700), ("09:50", 80615), ("09:55", 80625), ("10:00", 80700), ("11:00", 81200), ("15:30", 81100)]
    lv = dict(LV, pdh=80600.0)
    br = Brain(lv, [80400.0] * 60, cfg)
    evs = []
    for b in path_bars(pts):
        evs += br.on_bar(b, nifty_chg=0.4, ctx=good if b["t"] >= "09:30" else {})
    assert any(e["kind"] == "SIGNAL" for e in evs)
    ex = [e for e in evs if e["kind"] == "EXIT"]
    assert ex and ex[0]["result_r"] > 1.0                 # no quick target: trailing runner
    # same day, OI not confirming -> NOT CONFIRMED, no signal
    bad = dict(good, oi_flow={"BULL": False, "BEAR": False})
    br2 = Brain(lv, [80400.0] * 60, cfg)
    ev2 = []
    for b in path_bars(pts):
        ev2 += br2.on_bar(b, nifty_chg=0.4, ctx=bad if b["t"] >= "09:30" else {})
    assert not any(e["kind"] == "SIGNAL" for e in ev2)
    assert any("NOT CONFIRMED" in e["text"] and "Option OI" in e["text"] for e in ev2)
    cl = br2.snapshot()["checklist"]["BULL"]
    assert len(cl) == 7 and {c["name"] for c in cl} >= {"Structure", "Option OI", "Room 2R"}


def test_next_week_expiry_on_any_weekday():
    from app.engine.config import merged
    from app.sensex.live import SensexLive
    lv = SensexLive(FakeSrc(), FakeManager(), lambda: merged({}))
    lv._load_chain(lv.src.kite, dt.date(2026, 11, 30))     # Monday: this week's 3 Dec skipped
    assert lv.chain["expiry"] == "2026-12-10"
    lv._load_chain(lv.src.kite, dt.date(2026, 12, 3))      # Thursday (expiry day): next week too
    assert lv.chain["expiry"] == "2026-12-10"


# ------------------------------------------------------------------ stocks engine
class FakeKiteStocks:
    def quote(self, keys):
        out = {}
        for k in keys:
            if k == "NSE:NIFTY 50":
                out[k] = {"instrument_token": 256265, "last_price": 24700.0, "ohlc": {"close": 24500.0}}
            elif k.startswith("NSE:NIFTY"):
                out[k] = {"instrument_token": 1, "last_price": 101.0, "ohlc": {"close": 100.0}}
            elif k.startswith("NSE:"):
                sym = k[4:]
                lp = 1030.0 if sym == "AAA" else 1001.0
                out[k] = {"last_price": lp, "volume": 3_000_000 if sym == "AAA" else 100_000, "average_price": 1015.0}
            elif k.startswith("NFO:"):
                strike = float(k[-8:-2])
                typ = k[-2:]
                intr = max(0.0, 1030 - strike) if typ == "CE" else max(0.0, strike - 1030)
                p = intr + 20
                out[k] = {"last_price": p, "oi": 50000, "depth": {"buy": [{"price": p - 0.1}], "sell": [{"price": p + 0.1}]}}
        return out

    def historical_data(self, token, frm, to, interval, oi=False):
        if interval == "day":
            d0 = dt.datetime(2026, 11, 1)
            return [{"date": d0 + dt.timedelta(days=i), "open": 990, "high": 1010, "low": 985, "close": 1000,
                     "volume": 2_000_000} for i in range(25)]
        if interval == "5minute":
            return [{"date": dt.datetime(2026, 11, 30, 9, 15), "close": 1000.0}] * 40
        base = dt.datetime(2026, 12, 2, 9, 15)
        return [{"date": base + dt.timedelta(minutes=i), "open": 1000 + i * 0.5, "high": 1001 + i * 0.5,
                 "low": 999 + i * 0.5, "close": 1000.5 + i * 0.5, "volume": 10000} for i in range(60)]


class FakeSrcStocks:
    def __init__(self):
        self.kite = FakeKiteStocks()
        self.universe = [{"symbol": s, "fut": f"{s}26DECFUT", "fut_token": 1, "cash_token": i + 10, "lot_size": 500,
                          "expiry": "2026-12-29"} for i, s in enumerate(["AAA", "BBB", "CCC"])]
        legs = [{"tradingsymbol": f"AAA26DEC{k:06d}{t}", "strike": k, "instrument_type": t, "lot_size": 500}
                for k in range(1000, 1060, 10) for t in ("CE", "PE")]
        self.opts = {"AAA": {"2026-12-29": legs}}

    def logged_in(self):
        return True


def test_stocks_engine_picks_in_play_and_makes_plan():
    from app.engine.config import merged
    from app.engine import store
    from app.sensex.stocks import StockLive
    store.kv_set("stocks_universe", None)
    cfg = merged({})
    st = StockLive(FakeSrcStocks(), FakeManager(), lambda: cfg)
    now = dt.datetime(2026, 12, 2, 10, 15, tzinfo=dt.timezone(dt.timedelta(hours=5, minutes=30)))
    st._init_day(st.src.kite, now)
    assert set(st.uni) == {"AAA", "BBB", "CCC"}
    st._poll(st.src.kite, now)
    v = st.view()
    assert [p["symbol"] for p in v["in_play"]] == ["AAA"]       # +3% with 1.5x+ volume, above yesterday high
    assert "AAA" in st.brains and v["universe"] == 3
    e = {"t": "10:15", "side": "BULL", "spot_entry": 1030.0, "spot_sl": 1024.0, "spot_t1": 1039.0, "spot_t2": 1045.0,
         "text": "AAA test"}
    st._poll(st.src.kite, now)                    # next poll also fetches AAA's option chain
    st.trades_today = 1
    st._make_signal("AAA", e, now)
    plan = st.manager.triggers[0]
    assert plan["brain_managed"] and plan["tradingsymbol"].endswith("CE") and plan["lots"] >= 1
    assert plan["sl_premium"] < plan["entry_premium"]


def test_stocks_backtest_replay():
    from app.sensex import backtest_stocks as bs
    rnd = random.Random(9)
    stock, nifty = {}, {}
    d = dt.date(2026, 6, 1)
    px = 1000.0
    for i in range(45):
        while d.weekday() >= 5:
            d += dt.timedelta(days=1)
        drift = rnd.choice([-1, 1]) * rnd.uniform(0.5, 2.5)
        bars, nb = [], []
        for t in mins():
            o = px
            px *= 1 + rnd.gauss(drift / 375 / 100, 0.001)
            bars.append({"t": t, "o": o, "h": max(o, px) + 0.3, "l": min(o, px) - 0.3, "c": px,
                         "v": rnd.randint(5000, 20000) * (3 if abs(drift) > 1.5 else 1)})
            nb.append({"t": t, "o": 1, "h": 1, "l": 1, "c": 24500 + (px - 1000)})
        stock[d.isoformat()], nifty[d.isoformat()] = bars, nb
        d += dt.timedelta(days=1)
    days = sorted(stock)[-20:]
    tr = bs.run_stock("AAA", stock, nifty, None, days)
    assert all(t["r"] >= -1.1 for t in tr)
    taken = bs.portfolio(tr + [dict(t, symbol="BBB", time="09:50") for t in tr])
    per_day = defaultdict(int) if False else {}
    for t in taken:
        per_day[t["day"]] = per_day.get(t["day"], 0) + 1
    assert all(v <= 2 for v in per_day.values())


def test_positional_sweep_setup_and_trade():
    from app.sensex import positional as P
    d0 = dt.date(2025, 1, 1)
    daily, nifty, fut = [], [], []
    px = 100.0
    days = []
    d = d0
    while len(days) < 300:
        if d.weekday() < 5:
            days.append(d.isoformat())
        d += dt.timedelta(days=1)
    for i, ds in enumerate(days):
        px *= 1.002                                    # steady uptrend
        lo, hi = px * 0.99, px * 1.01
        if i == 255:                                   # an older swing high = liquidity target
            hi = px * 1.15
        if i == 280:                                   # stop hunt below 20-day low, close back up
            lo = min(r["l"] for r in daily[-20:]) * 0.98
        daily.append({"d": ds, "o": px, "h": hi, "l": lo, "c": px * 1.005 if i == 280 else px})
        nifty.append({"d": ds, "c": 20000 + i})
        fut.append({"d": ds, "oi": 1000 + i * 10})
    cfg = {"min_rr": 1.0, "oi_filter": True, "max_hold": 15}
    sus = P.setups(daily, fut, nifty, None, cfg)
    assert any(s["d"] == days[280] and s["side"] == "BULL" for s in sus)
    # 15-min bars for the next day: dip then break above the last 8 highs, then rally
    m15 = {}
    base = daily[281]["o"]
    bars = []
    for j in range(25):
        p = base * (1 - 0.002 * j) if j < 10 else base * (0.98 + 0.004 * (j - 10))
        bars.append({"t": f"{9 + (15 + 15 * j) // 60:02d}:{(15 + 15 * j) % 60:02d}", "h": p * 1.001, "l": p * 0.999, "c": p})
    m15[days[281]] = bars
    sus = [s for s in sus if s["d"] == days[280]]
    tr = P.simulate("AAA", daily, m15, sus, cfg)
    assert tr and tr[0]["entry_day"] == days[281] and tr[0]["r"] > -1.1
    st = P.stats(tr)
    assert st["trades"] == 1 and "max_loss_streak" in st


def test_positional_manage_daily_close_rules():
    from app.sensex import positional as P
    days = [f"2026-11-{d:02d}" for d in range(2, 30)]
    # entry 100, SL 98 (risk 2) -> T1 104, T2 110
    path = [(101, 99, 100.5), (104.5, 100, 103), (106, 102, 105), (111, 105, 110)]
    daily = [{"d": days[i], "h": h, "l": l, "c": c} for i, (h, l, c) in enumerate(path)]
    r, d, why = P.manage(daily, days, 0, 100, 98, 2, 110, True, {"max_hold": 10})
    assert why == "T2" and abs(r - (0.5 * 2 + 0.5 * 5)) < 1e-9
    # close below SL on day 2 -> exit at close (loss can be a bit more than 1R)
    path2 = [(101, 99, 100.5), (100, 96, 97)]
    daily2 = [{"d": days[i], "h": h, "l": l, "c": c} for i, (h, l, c) in enumerate(path2)]
    r2, d2, why2 = P.manage(daily2, days, 0, 100, 98, 2, 110, True, {"max_hold": 10})
    assert why2 == "SL" and r2 == -1.5
    # intraday dip below SL but close above -> still holding (daily-close stop)
    path3 = [(101, 97, 99)] + [(100, 99, 99.5)] * 9
    daily3 = [{"d": days[i], "h": h, "l": l, "c": c} for i, (h, l, c) in enumerate(path3)]
    r3, d3, why3 = P.manage(daily3, days, 0, 100, 98, 2, 110, True, {"max_hold": 10})
    assert why3 == "TIME"


def test_poslive_card_and_review():
    from app.engine.config import merged
    from app.engine import store
    from app.sensex.positional_live import PosLive
    cfg = merged({})
    pl = PosLive(FakeSrcStocks(), FakeManager(), lambda: cfg)
    now = dt.datetime(2026, 12, 2, 11, 0, tzinfo=dt.timezone(dt.timedelta(hours=5, minutes=30)))
    w = {"symbol": "AAA", "side": "BULL", "sweep": 1000.0, "target": 1100.0, "setup_day": "2026-12-01"}
    card = pl._card(pl.src.kite, now, w, 1020.0, 999.0, 3.8, {"max_hold": 10, "min_rr": 3}, {"cash": 10})
    assert card["t1"] == 1062.0 and card["hold_till"] == "2026-12-15" and "AAA26DEC" in card["option"]
    assert pl.manager.emitted and "BUY CE" in pl.manager.emitted[-1][2]
    st = {"watch": [], "positions": [card], "history": []}
    daily = [{"d": "2026-12-03", "h": 1065, "l": 1015, "c": 1050}]
    txt = pl._review(card, daily, dt.date(2026, 12, 3), st)
    assert "Target 1" in txt and card["half"] and card["stop"] == 1020.0
