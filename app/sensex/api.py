"""/api/sensex/* : live commentary view and the Sensex backtest job."""
from __future__ import annotations

import datetime as dt
import threading

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..engine import store
from . import backtest as bt

router = APIRouter(prefix="/api/sensex", tags=["sensex"])
CTX = {"live": None, "src": None, "stocks": None, "pos": None}
JOB = {"running": False, "stage": None, "error": None}
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


@router.get("/live")
def live(after: int = 0):
    lv = CTX["live"]
    if lv is None:
        raise HTTPException(503, "Sensex engine not running (demo mode or second process)")
    return lv.view(after)


@router.get("/day/{day}")
def day(day: str):
    return {"day": day, "commentary": store.kv_get(f"sensex_comm:{day}") or []}


class BT(BaseModel):
    days: int = 120


@router.get("/backtest")
def backtest_get():
    return {"job": JOB, "result": store.kv_get("sensex_backtest")}


@router.post("/backtest")
def backtest_run(p: BT):
    if JOB["running"]:
        raise HTTPException(409, "backtest already running")
    src = CTX["src"]
    if src is None or not getattr(src, "kite", None) or not src.logged_in():
        raise HTTPException(409, "Kite login kavali (history download ki)")
    days = max(20, min(p.days, 250))

    def work():
        JOB.update(running=True, error=None, stage="starting")
        try:
            kite = src.kite
            q = kite.quote(["BSE:SENSEX", "NSE:NIFTY 50", "NSE:NIFTY BANK"])
            cache = store.DATA / "cache" / "sensex"
            sx = bt.fetch_minutes(kite, q["BSE:SENSEX"]["instrument_token"], days, cache, lambda s: JOB.update(stage=s))
            nf = bt.fetch_minutes(kite, q["NSE:NIFTY 50"]["instrument_token"], days, cache, lambda s: JOB.update(stage=s))
            bn = bt.fetch_minutes(kite, q["NSE:NIFTY BANK"]["instrument_token"], days, cache, lambda s: JOB.update(stage=s))
            JOB["stage"] = "replaying"
            from .live import rules
            res = bt.run(sx, nf, days, rules(), bnf=bn)
            res["rules"] = rules()
            res["created_at"] = dt.datetime.now(IST).isoformat(timespec="seconds")
            store.kv_set("sensex_backtest", res)
            JOB["stage"] = "done"
        except Exception as e:
            JOB.update(error=f"{type(e).__name__}: {e}", stage="failed")
        finally:
            JOB["running"] = False

    threading.Thread(target=work, daemon=True).start()
    return {"started": True, "days": days}


LAB = {"running": False, "stage": None, "error": None}


@router.get("/lab")
def lab_get():
    return {"job": LAB, "result": store.kv_get("sensex_lab"), "results": store.kv_get("sensex_labs") or {},
            "applied_rules": store.kv_get("sensex_rules")}


class LabReq(BaseModel):
    mode: str = "trend"     # "trend" = small loss big win, "winrate" = old grid


@router.post("/lab")
def lab_run(req: LabReq | None = None):
    mode = (req.mode if req else "trend")
    if LAB["running"] or JOB["running"]:
        raise HTTPException(409, "already running")
    src = CTX["src"]
    if src is None or not getattr(src, "kite", None) or not src.logged_in():
        raise HTTPException(409, "Kite login kavali (history download ki)")

    def work():
        LAB.update(running=True, error=None, stage="downloading history")
        try:
            kite = src.kite
            q = kite.quote(["BSE:SENSEX", "NSE:NIFTY 50"])
            cache = store.DATA / "cache" / "sensex"
            sx = bt.fetch_minutes(kite, q["BSE:SENSEX"]["instrument_token"], 120, cache, lambda s: LAB.update(stage=s))
            nf = bt.fetch_minutes(kite, q["NSE:NIFTY 50"]["instrument_token"], 120, cache, lambda s: LAB.update(stage=s))
            fn = {"trend": bt.lab_trend, "quick": bt.lab_quick}.get(mode, bt.lab)
            res = fn(sx, nf, 120, 40, lambda s: LAB.update(stage=s))
            res["created_at"] = dt.datetime.now(IST).isoformat(timespec="seconds")
            allr = store.kv_get("sensex_labs") or {}
            allr[mode] = res
            store.kv_set("sensex_labs", allr)
            store.kv_set("sensex_lab", res)
            LAB["stage"] = "done"
        except Exception as e:
            LAB.update(error=f"{type(e).__name__}: {e}", stage="failed")
        finally:
            LAB["running"] = False

    threading.Thread(target=work, daemon=True).start()
    return {"started": True}


class Rules(BaseModel):
    rules: dict | None = None     # None = back to the original rules


ALLOWED = {"confirm_mode", "t1_r", "t2_r", "t1_exit_frac", "sl_mult", "max_trades", "time_stop_min", "require_pd_break",
           "exit_mode", "week_loss_cap_r", "or_narrow_ratio", "trail_bars", "max_losses_day", "partial_frac",
           "be_at_r", "partial_r"}


@router.post("/rules")
def rules_set(r: Rules):
    if r.rules is None:
        store.kv_set("sensex_rules", None)
        return {"ok": True, "rules": None}
    bad = set(r.rules) - ALLOWED
    if bad:
        raise HTTPException(400, f"unknown rule keys {sorted(bad)}")
    store.kv_set("sensex_rules", r.rules)
    return {"ok": True, "rules": r.rules, "note": "Repu morning nunchi (or server restart) live lo apply avutundi"}


@router.get("/stocks")
def stocks_live(after: int = 0):
    st = CTX["stocks"]
    if st is None:
        raise HTTPException(503, "Stocks engine not running")
    return st.view(after)


SJOB = {"running": False, "stage": None, "error": None}


@router.get("/stocks/backtest")
def stocks_bt_get():
    return {"job": SJOB, "result": store.kv_get("stocks_backtest")}


@router.post("/stocks/backtest")
def stocks_bt_run(p: BT):
    if SJOB["running"]:
        raise HTTPException(409, "already running")
    src = CTX["src"]
    if src is None or not getattr(src, "kite", None) or not src.logged_in():
        raise HTTPException(409, "Kite login kavali")
    uni = (store.kv_get("stocks_universe") or {}).get("uni")
    if not uni:
        raise HTTPException(409, "Stocks list inka ready kaaledu (market day lo login tarvata ~5 min)")
    days = max(20, min(p.days, 120))

    def work():
        SJOB.update(running=True, error=None, stage="starting")
        try:
            from . import backtest_stocks
            u = [{"symbol": s, "cash": v["cash"]} for s, v in uni.items()]
            res = backtest_stocks.run(src.kite, u, days, store.DATA / "cache" / "stocks", lambda s: SJOB.update(stage=s))
            res["created_at"] = dt.datetime.now(IST).isoformat(timespec="seconds")
            store.kv_set("stocks_backtest", res)
            SJOB["stage"] = "done"
        except Exception as e:
            SJOB.update(error=f"{type(e).__name__}: {e}", stage="failed")
        finally:
            SJOB["running"] = False

    threading.Thread(target=work, daemon=True).start()
    return {"started": True, "days": days}


PJOB = {"running": False, "stage": None, "error": None}


@router.get("/positional/backtest")
def pos_bt_get():
    return {"job": PJOB, "result": store.kv_get("positional_backtest")}


@router.post("/positional/backtest")
def pos_bt_run():
    if PJOB["running"]:
        raise HTTPException(409, "already running")
    src = CTX["src"]
    if src is None or not getattr(src, "kite", None) or not src.logged_in():
        raise HTTPException(409, "Kite login kavali")
    uni = (store.kv_get("stocks_universe") or {}).get("uni")
    if not uni:
        raise HTTPException(409, "Stocks list inka ready kaaledu (login tarvata ~5 min)")
    fut_tok = {u["symbol"]: u.get("fut_token") for u in (getattr(src, "universe", None) or [])}

    def work():
        PJOB.update(running=True, error=None, stage="starting")
        try:
            from . import positional
            u = [{"symbol": s, "cash": v["cash"], "fut_token": fut_tok.get(s)} for s, v in uni.items()]
            res = positional.run(src.kite, u, store.DATA / "cache" / "positional", 3.0, lambda s: PJOB.update(stage=s))
            res["created_at"] = dt.datetime.now(IST).isoformat(timespec="seconds")
            store.kv_set("positional_backtest", res)
            if res["verdict"]["label"] == "QUALITY EDGE":
                store.kv_set("pos_rules", res["winner"]["rules"])      # live positional scanner uses it
            else:
                store.kv_set("pos_rules", None)
            PJOB["stage"] = "done"
        except Exception as e:
            PJOB.update(error=f"{type(e).__name__}: {e}", stage="failed")
        finally:
            PJOB["running"] = False

    threading.Thread(target=work, daemon=True).start()
    return {"started": True}


@router.get("/positional/live")
def pos_live():
    pl = CTX.get("pos")
    return {"rules": store.kv_get("pos_rules"), "state": store.kv_get("pos_state") or {},
            "status": pl.status if pl else None}
