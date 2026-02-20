"""
Step 4: Validate + Build Trade Plan + Execute 3-leg orders (60/20/20 risk split)

Inputs:
  - data/parsed_signals.jsonl   (Step 3 output)

Outputs:
  - logs/step4.log
  - data/executed_ids.json
  - data/trade_audit.jsonl      (full audit trail per signal)

Install:
  pip install python-dotenv MetaTrader5
"""

import os
import sys
import json
import math
import logging
from typing import Optional, Dict, List, Tuple

from dotenv import load_dotenv
import MetaTrader5 as mt5


# =========================
# Logging
# =========================
os.makedirs("logs", exist_ok=True)
os.makedirs("data", exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    handlers=[logging.FileHandler("logs/step4.log"), logging.StreamHandler()],
)
log = logging.getLogger("step4")


# =========================
# Env helpers
# =========================
def env_required(name: str) -> str:
    v = os.getenv(name)
    if v is None or str(v).strip() == "":
        raise ValueError(f"Missing required env var: {name}")
    return str(v).strip()


def env_float(name: str, default: float) -> float:
    v = os.getenv(name, "").strip()
    if v == "":
        return float(default)
    try:
        return float(v)
    except ValueError:
        raise ValueError(f"{name} must be float. Got: {v!r}")


def env_int(name: str, default: int) -> int:
    v = os.getenv(name, "").strip()
    if v == "":
        return int(default)
    try:
        return int(v)
    except ValueError:
        raise ValueError(f"{name} must be int. Got: {v!r}")


# =========================
# Files
# =========================
PARSED_PATH = os.path.join("data", "parsed_signals.jsonl")
EXECUTED_IDS_PATH = os.path.join("data", "executed_ids.json")
AUDIT_PATH = os.path.join("data", "trade_audit.jsonl")


def read_jsonl(path: str) -> List[dict]:
    if not os.path.exists(path):
        raise FileNotFoundError(f"Missing file: {path}")
    out = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def append_jsonl(path: str, obj: dict) -> None:
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def load_executed_ids(path: str) -> set:
    if not os.path.exists(path):
        return set()
    try:
        with open(path, "r", encoding="utf-8") as f:
            return set(json.load(f).get("executed_message_ids", []))
    except Exception:
        return set()


def save_executed_ids(path: str, ids_set: set) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"executed_message_ids": sorted(list(ids_set))[-10000:]}, f, indent=2)


# =========================
# MT5 setup
# =========================
def mt5_init_login() -> None:
    login = int(env_required("MT5_LOGIN"))
    password = env_required("MT5_PASSWORD")
    server = env_required("MT5_SERVER")
    path = os.getenv("MT5_PATH", "").strip() or None

    ok = mt5.initialize(path) if path else mt5.initialize()
    if not ok:
        raise RuntimeError(f"mt5.initialize failed: {mt5.last_error()}")

    if not mt5.login(login=login, password=password, server=server):
        raise RuntimeError(f"mt5.login failed: {mt5.last_error()}")

    acc = mt5.account_info()
    if acc is None:
        raise RuntimeError("mt5.account_info() returned None")

    log.info("✅ MT5 connected | login=%s | balance=%.2f | equity=%.2f", acc.login, float(acc.balance), float(acc.equity))


def ensure_symbol(symbol: str) -> bool:
    info = mt5.symbol_info(symbol)
    if info is None:
        return False
    if not info.visible:
        return bool(mt5.symbol_select(symbol, True))
    return True


def spread_points(symbol: str) -> Optional[float]:
    info = mt5.symbol_info(symbol)
    tick = mt5.symbol_info_tick(symbol)
    if info is None or tick is None or info.point <= 0:
        return None
    if tick.ask <= 0 or tick.bid <= 0:
        return None
    return (tick.ask - tick.bid) / info.point


# =========================
# Pip sizing (Deriv CFDs)
# =========================
"""
We convert "pips" -> price distance using:
pip_size = point * multiplier

Multipliers below are chosen to match common Deriv-style quoting:
- XAUUSD: if point=0.01, 1 pip = 0.10 => multiplier 10
- Indices (US Tech 100 / US500 / UK100 / Wall Street 30): typically 1 "pip" = 1.0 index point => multiplier 1 if point=1.0
  If your point=0.1, you'd want multiplier 10 (so 1 pip=1.0).
- BTCUSD: typically 1 pip = 1.0 => multiplier 1 if point=1.0; multiplier 100 if point=0.01.
"""

PIP_MULTIPLIER_BY_TG_SYMBOL: Dict[str, int] = {
    "XAUUSD": 10,
    "BTCUSD": 1,
    "US100": 1,
    "NAS100": 1,
    "US500": 1,
    "UK100": 1,
    "US30": 1,
}


def pip_size(symbol: str, tg_symbol: str) -> float:
    info = mt5.symbol_info(symbol)
    if info is None or info.point <= 0:
        raise RuntimeError(f"Cannot compute pip size (missing symbol_info) for {symbol}")

    mult = PIP_MULTIPLIER_BY_TG_SYMBOL.get(tg_symbol.upper(), 1)
    ps = info.point * float(mult)

    # If broker uses 0.1-point indices and user intends 1.0 "pip",
    # set multiplier=10 for that tg_symbol.
    return ps


# =========================
# Risk & volume computation
# =========================
def clamp_volume(symbol: str, vol: float) -> float:
    info = mt5.symbol_info(symbol)
    if info is None:
        return 0.0
    vmin, vmax, step = info.volume_min, info.volume_max, info.volume_step
    if step <= 0:
        step = 0.01
    vol = max(vmin, min(vmax, vol))
    steps = math.floor(vol / step)
    return round(steps * step, 8)


def value_per_point_per_lot(symbol: str) -> Optional[float]:
    """
    Account-currency value for a 1-point move at 1.0 lot.
    Derived from trade_tick_value and trade_tick_size.
    """
    info = mt5.symbol_info(symbol)
    if info is None or info.point <= 0:
        return None

    tick_val = info.trade_tick_value
    tick_size = info.trade_tick_size
    if tick_val is None or tick_size is None or tick_size <= 0:
        return None

    # value per point = value per tick * (point / tick_size)
    return float(tick_val) * (float(info.point) / float(tick_size))


def compute_volume_for_risk(symbol: str, entry: float, sl: float, risk_amount: float) -> float:
    info = mt5.symbol_info(symbol)
    if info is None or info.point <= 0:
        return 0.0

    sl_points = abs(entry - sl) / info.point
    if sl_points <= 0:
        return 0.0

    vpp = value_per_point_per_lot(symbol)
    if vpp is None or vpp <= 0:
        # If MT5 metadata isn't available, safest fallback is min volume
        return info.volume_min

    raw = risk_amount / (sl_points * vpp)
    return clamp_volume(symbol, raw)


# =========================
# Stops validation
# =========================
def min_stop_distance_price(symbol: str) -> float:
    info = mt5.symbol_info(symbol)
    if info is None:
        return 0.0
    # trade_stops_level is in points
    return float(getattr(info, "trade_stops_level", 0)) * float(info.point)


def validate_sl_tp(side: str, entry: float, sl: float, tp: float) -> Tuple[bool, str]:
    if side == "BUY":
        if sl >= entry:
            return False, "BUY must have SL below entry"
        if tp <= entry:
            return False, "BUY must have TP above entry"
    else:
        if sl <= entry:
            return False, "SELL must have SL above entry"
        if tp >= entry:
            return False, "SELL must have TP below entry"
    return True, "ok"


# =========================
# Order execution
# =========================
def send_market_order(symbol: str, side: str, volume: float, sl: float, tp: float, comment: str, deviation: int = 20) -> Tuple[bool, dict]:
    tick = mt5.symbol_info_tick(symbol)
    if tick is None:
        return False, {"error": "No tick"}

    order_type = mt5.ORDER_TYPE_BUY if side == "BUY" else mt5.ORDER_TYPE_SELL
    price = tick.ask if side == "BUY" else tick.bid

    request = {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": symbol,
        "volume": float(volume),
        "type": order_type,
        "price": float(price),
        "sl": float(sl),
        "tp": float(tp),
        "deviation": int(deviation),
        "magic": 20260127,
        "comment": comment,
        "type_time": mt5.ORDER_TIME_GTC,
        "type_filling": mt5.ORDER_FILLING_FOK,
    }

    result = mt5.order_send(request)
    if result is None:
        return False, {"error": f"order_send None: {mt5.last_error()}"}

    ok = result.retcode == mt5.TRADE_RETCODE_DONE
    payload = {
        "retcode": result.retcode,
        "comment": result.comment,
        "order": getattr(result, "order", None),
        "deal": getattr(result, "deal", None),
        "price": price,
        "request": request,
    }
    return ok, payload


# =========================
# Step 4: Build + execute plan
# =========================
def resolve_entry_price(side: str, symbol: str, signal_entry: Optional[float]) -> float:
    tick = mt5.symbol_info_tick(symbol)
    if tick is None:
        raise RuntimeError("No tick for entry price resolution")
    if signal_entry is not None:
        return float(signal_entry)
    return float(tick.ask if side == "BUY" else tick.bid)


def default_sl_from_entry(side: str, entry: float, sl_pips: float, ps: float) -> float:
    dist = sl_pips * ps
    return entry - dist if side == "BUY" else entry + dist


def tp_from_entry(side: str, entry: float, tp_pips: float, ps: float) -> float:
    dist = tp_pips * ps
    return entry + dist if side == "BUY" else entry - dist


def pick_final_tp_from_signal(tps: Optional[List[float]]) -> Optional[float]:
    if not tps:
        return None
    # Use the last TP as "final TP"
    # (Your signals: TP : 192.27 -> will be a single-item list anyway)
    return float(tps[-1])


def execute_signal(signal: dict, dry_run: bool, risk_pct: float, spread_max: float, sl_default_pips: float, tp1_pips: float, tp2_pips: float) -> dict:
    """
    Returns an audit dict for this signal.
    """
    mid = int(signal["message_id"])
    status = signal.get("status")
    if status not in ("VALID", "INCOMPLETE"):
        return {"message_id": mid, "skipped": True, "reason": f"status={status}"}

    side = (signal.get("side") or "").upper()
    tg_symbol = (signal.get("tg_symbol") or "").upper()
    mt5_symbol = signal.get("mt5_symbol") or tg_symbol

    if side not in ("BUY", "SELL"):
        return {"message_id": mid, "skipped": True, "reason": "Missing/invalid side"}

    if not ensure_symbol(mt5_symbol):
        return {"message_id": mid, "skipped": True, "reason": f"Symbol not available: {mt5_symbol}"}

    sp = spread_points(mt5_symbol)
    if sp is None:
        return {"message_id": mid, "skipped": True, "reason": "Spread unavailable"}
    if sp > spread_max:
        return {"message_id": mid, "skipped": True, "reason": f"Spread too high: {sp:.2f} > {spread_max}"}

    # Entry: signal.entry else market
    entry = resolve_entry_price(side, mt5_symbol, signal.get("entry"))

    # Pip size derived from symbol point + multiplier
    ps = pip_size(mt5_symbol, tg_symbol)

    # SL: signal.sl else default 30 pips
    sl = float(signal["sl"]) if signal.get("sl") is not None else default_sl_from_entry(side, entry, sl_default_pips, ps)

    # TPs:
    tp1 = tp_from_entry(side, entry, tp1_pips, ps)
    tp2 = tp_from_entry(side, entry, tp2_pips, ps)
    final_tp = pick_final_tp_from_signal(signal.get("tps"))

    if final_tp is None:
        # You said final TP will be in signal as a price; if it isn't, skip leg C
        leg_c_enabled = False
    else:
        leg_c_enabled = True

    # Stops level validation
    min_stop = min_stop_distance_price(mt5_symbol)

    def ok_stop_distance(a: float, b: float) -> bool:
        return abs(a - b) >= min_stop

    legs = []
    legs.append({"name": "A", "risk_share": 0.60, "tp": tp1})
    legs.append({"name": "B", "risk_share": 0.20, "tp": tp2})
    if leg_c_enabled:
        legs.append({"name": "C", "risk_share": 0.20, "tp": final_tp})

    # Validate SL and each TP vs entry and stop distance
    errors = []
    if not ok_stop_distance(entry, sl):
        errors.append(f"SL too close (min_stop={min_stop})")
    for leg in legs:
        tp = float(leg["tp"])
        ok, msg = validate_sl_tp(side, entry, sl, tp)
        if not ok:
            errors.append(f"Leg {leg['name']}: {msg}")
        if not ok_stop_distance(entry, tp):
            errors.append(f"Leg {leg['name']}: TP too close (min_stop={min_stop})")

    if errors:
        return {
            "message_id": mid,
            "skipped": True,
            "reason": " | ".join(errors),
            "side": side,
            "tg_symbol": tg_symbol,
            "mt5_symbol": mt5_symbol,
            "entry": entry,
            "sl": sl,
            "tp1": tp1,
            "tp2": tp2,
            "final_tp": final_tp,
            "pip_size": ps,
            "spread_points": sp,
        }

    acc = mt5.account_info()
    if acc is None:
        return {"message_id": mid, "skipped": True, "reason": "Account info unavailable"}
    balance = float(acc.balance)
    total_risk_amt = balance * risk_pct

    # Build orders with risk-based volumes
    audit_orders = []
    for leg in legs:
        risk_amt = total_risk_amt * float(leg["risk_share"])
        vol = compute_volume_for_risk(mt5_symbol, entry, sl, risk_amt)
        leg["risk_amount"] = risk_amt
        leg["volume"] = vol

        order_record = {
            "leg": leg["name"],
            "risk_share": leg["risk_share"],
            "risk_amount": risk_amt,
            "volume": vol,
            "tp": float(leg["tp"]),
        }
        audit_orders.append(order_record)

    audit = {
        "message_id": mid,
        "date_utc": signal.get("date_utc"),
        "channel": signal.get("channel"),
        "raw_text": signal.get("raw_text"),
        "side": side,
        "tg_symbol": tg_symbol,
        "mt5_symbol": mt5_symbol,
        "entry_used": entry,
        "sl_used": sl,
        "pip_size_used": ps,
        "spread_points": sp,
        "total_risk_pct": risk_pct,
        "total_risk_amount": total_risk_amt,
        "orders": audit_orders,
        "dry_run": dry_run,
        "placed": [],
        "skipped": False,
    }

    if dry_run:
        audit["placed"] = [{"leg": o["leg"], "status": "DRY_RUN", "details": o} for o in audit_orders]
        return audit

    # Execute orders
    for o in audit_orders:
        comment = f"tg:{mid}|leg:{o['leg']}"
        ok, payload = send_market_order(
            symbol=mt5_symbol,
            side=side,
            volume=float(o["volume"]),
            sl=float(sl),
            tp=float(o["tp"]),
            comment=comment,
        )
        audit["placed"].append({
            "leg": o["leg"],
            "ok": ok,
            "result": payload,
        })

    return audit


def main():
    load_dotenv()

    # Rules from env
    dry_run = env_int("DRY_RUN", 1) == 1
    risk_pct = env_float("TOTAL_RISK_PCT", 0.10)
    spread_max = env_float("SPREAD_MAX_POINTS", 30)

    sl_default_pips = env_float("SL_DEFAULT_PIPS", 30)
    tp1_pips = env_float("TP1_PIPS", 40)
    tp2_pips = env_float("TP2_PIPS", 100)

    mt5_init_login()

    executed_ids = load_executed_ids(EXECUTED_IDS_PATH)

    signals = read_jsonl(PARSED_PATH)

    # Process newest first (so live signals get executed quickly)
    signals_sorted = sorted(signals, key=lambda x: int(x.get("message_id", 0)), reverse=True)

    processed_now = 0
    placed_now = 0

    for sig in signals_sorted:
        mid = int(sig.get("message_id"))
        if mid in executed_ids:
            continue

        audit = execute_signal(
            signal=sig,
            dry_run=dry_run,
            risk_pct=risk_pct,
            spread_max=spread_max,
            sl_default_pips=sl_default_pips,
            tp1_pips=tp1_pips,
            tp2_pips=tp2_pips,
        )

        append_jsonl(AUDIT_PATH, audit)
        executed_ids.add(mid)
        save_executed_ids(EXECUTED_IDS_PATH, executed_ids)

        processed_now += 1
        if not audit.get("skipped") and audit.get("placed"):
            # placed could still contain failures; count as "attempted"
            placed_now += 1

        # Only handle ONE new signal per run by default (safer)
        # comment this break if you want batch execution
        break

    log.info("✅ Step 4 finished | processed=%d | attempted_trades=%d | dry_run=%s", processed_now, placed_now, dry_run)
    log.info("Audit log: %s", AUDIT_PATH)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log.error("❌ Step 4 failed: %s", e)
        try:
            mt5.shutdown()
        except Exception:
            pass
        sys.exit(1)
    finally:
        try:
            mt5.shutdown()
        except Exception:
            pass
