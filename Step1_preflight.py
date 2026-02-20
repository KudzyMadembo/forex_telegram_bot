"""
Step 1: Pre-flight (Bootstrapping)
- Load .env
- Validate config
- Connect to MT5 + verify account/trading permission
- Resolve broker symbol names + build Telegram->MT5 symbol map
- Load processed message IDs store (idempotency)

Run:
  pip install python-dotenv MetaTrader5
  python step1_preflight.py
"""

import os
import sys
import json
import logging
from typing import Dict, List, Optional, Tuple

from dotenv import load_dotenv
import MetaTrader5 as mt5


# =========================
# Logging
# =========================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("preflight")


# =========================
# Env helpers
# =========================
def env_required(name: str) -> str:
    v = os.getenv(name)
    if v is None or str(v).strip() == "":
        raise ValueError(f"Missing required env var: {name}")
    return str(v).strip()


def env_float(name: str, default: Optional[float] = None) -> float:
    v = os.getenv(name)
    if v is None or v.strip() == "":
        if default is None:
            raise ValueError(f"Missing required env var: {name}")
        return float(default)
    try:
        return float(v.strip())
    except ValueError:
        raise ValueError(f"Env var {name} must be a float. Got: {v!r}")


def env_int(name: str, default: Optional[int] = None) -> int:
    v = os.getenv(name)
    if v is None or v.strip() == "":
        if default is None:
            raise ValueError(f"Missing required env var: {name}")
        return int(default)
    try:
        return int(v.strip())
    except ValueError:
        raise ValueError(f"Env var {name} must be an int. Got: {v!r}")


def parse_symbols_list(raw: str) -> List[str]:
    syms = [s.strip().upper() for s in raw.split(",") if s.strip()]
    if not syms:
        raise ValueError("SYMBOLS is empty after parsing.")
    return syms


# =========================
# Persistence (idempotency)
# =========================
def load_processed_ids(path: str) -> set:
    if not os.path.exists(path):
        return set()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return set(data.get("processed_ids", []))
    except Exception:
        return set()


# =========================
# MT5 connection
# =========================
def mt5_initialize_login() -> None:
    login = env_int("MT5_LOGIN")
    password = env_required("MT5_PASSWORD")
    server = env_required("MT5_SERVER")
    path = os.getenv("MT5_PATH", "").strip() or None

    ok = mt5.initialize(path) if path else mt5.initialize()
    if not ok:
        raise RuntimeError(f"mt5.initialize() failed: {mt5.last_error()}")

    if not mt5.login(login=login, password=password, server=server):
        raise RuntimeError(f"mt5.login() failed: {mt5.last_error()}")

    acc = mt5.account_info()
    if acc is None:
        raise RuntimeError("mt5.account_info() returned None after login.")

    # Not all brokers populate the same flags, but these are common:
    trade_allowed = getattr(acc, "trade_allowed", None)
    trade_expert = getattr(acc, "trade_expert", None)

    log.info(
        "✅ MT5 connected | login=%s | server=%s | balance=%.2f | equity=%.2f | trade_allowed=%s | trade_expert=%s",
        acc.login,
        server,
        float(acc.balance),
        float(acc.equity),
        str(trade_allowed),
        str(trade_expert),
    )


# =========================
# Symbol resolution
# =========================
def symbol_info_exists(symbol: str) -> bool:
    info = mt5.symbol_info(symbol)
    return info is not None


def ensure_symbol_visible(symbol: str) -> bool:
    info = mt5.symbol_info(symbol)
    if info is None:
        return False
    if not info.visible:
        return bool(mt5.symbol_select(symbol, True))
    return True


def symbols_search_contains(needle: str, limit: int = 50) -> List[str]:
    """
    Search broker symbols via mt5.symbols_get and return names containing needle (case-insensitive).
    """
    needle_u = needle.upper()
    all_syms = mt5.symbols_get()
    if not all_syms:
        return []
    matches = []
    for s in all_syms:
        name = getattr(s, "name", "")
        if needle_u in name.upper():
            matches.append(name)
            if len(matches) >= limit:
                break
    return matches


def build_alias_candidates(base: str) -> List[str]:
    """
    Known alias candidates for common Telegram names vs broker names.
    Customize this for your broker as you learn the exact Market Watch names.
    """
    base = base.upper()

    alias_map = {
        # NAS/US100 style
        "NAS100": ["NAS100", "US100", "US TECH 100", "NAS", "TECH100", "NASDAQ"],
        "US100": ["US100", "NAS100", "US TECH 100", "NAS", "TECH100", "NASDAQ"],

        # US30 / DJ30 style
        "US30": ["US30", "DJ30", "US30IDX", "WALL STREET 30", "USIND30", "DOW", "DJI"],
        # US500 / SPX500 style
        "US500": ["US500", "SPX500", "USSPX500", "S&P500", "US SP 500", "SPX"],

        # UK100 / FTSE100 style
        "UK100": ["UK 100", "FTSE100", "UKFTSE", "FTSE"],

        # Gold and BTC are often same, but keep a few
        "XAUUSD": ["XAUUSD", "XAUUSD.", "GOLD", "XAU/USD"],
        "BTCUSD": ["BTCUSD", "BTCUSD.", "BTC/USD", "BITCOIN"],

        # If you trade NAS100 only, you can add more here later
    }

    # Default: try the base itself, then a cleaned version
    candidates = alias_map.get(base, [base])
    # Deduplicate while preserving order
    seen = set()
    out = []
    for c in candidates:
        cu = c.upper()
        if cu not in seen:
            seen.add(cu)
            out.append(cu)
    return out


def resolve_symbol_for_broker(tg_symbol: str) -> Tuple[Optional[str], str]:
    """
    Resolve a Telegram symbol to an MT5 broker symbol.
    Returns (resolved_symbol, resolution_method).
    """
    tg_symbol = tg_symbol.upper()

    # 1) Direct match
    if symbol_info_exists(tg_symbol):
        return tg_symbol, "direct"

    # 2) Alias candidates (exact matches)
    for cand in build_alias_candidates(tg_symbol):
        if symbol_info_exists(cand):
            return cand, f"alias_exact:{cand}"

    # 3) Contains search (best-effort)
    # Use a short needle like "TECH", "NAS", "FTSE", etc from alias list
    for needle in build_alias_candidates(tg_symbol):
        # skip long needles that are unlikely to appear as substring
        if len(needle) < 3:
            continue
        matches = symbols_search_contains(needle, limit=20)
        if matches:
            # pick first match that has symbol_info (should) and can be selected
            for m in matches:
                if symbol_info_exists(m):
                    return m, f"contains_search:{needle}->{m}"

    return None, "unresolved"


def build_symbol_map(allowed_tg_symbols: List[str], fail_on_unresolved: bool = True) -> Dict[str, str]:
    mapping: Dict[str, str] = {}
    unresolved: List[str] = []

    for tg in allowed_tg_symbols:
        resolved, method = resolve_symbol_for_broker(tg)
        if resolved is None:
            unresolved.append(tg)
            log.warning("⚠️ Could not resolve TG symbol '%s' to a broker symbol (%s).", tg, method)
            continue

        # Ensure visible/selectable
        if not ensure_symbol_visible(resolved):
            unresolved.append(tg)
            log.warning("⚠️ Resolved '%s' -> '%s' but could not select/enable it in Market Watch.", tg, resolved)
            continue

        mapping[tg] = resolved
        log.info("✅ Symbol resolved: %s -> %s (%s)", tg, resolved, method)

    if unresolved and fail_on_unresolved:
        raise RuntimeError(
            "Unresolved symbols (fix broker names / Market Watch / alias map): "
            + ", ".join(unresolved)
        )

    return mapping


# =========================
# Main Step 1
# =========================
def main():
    load_dotenv()

    # ---- Read & validate env ----
    # Telegram (we just validate presence in Step 1)
    _ = env_int("API_ID")
    _ = env_required("API_HASH")
    _ = env_required("PHONE_NUMBER")
    _ = env_required("CHANNEL_USERNAME")

    # MT5
    _ = env_int("MT5_LOGIN")
    _ = env_required("MT5_PASSWORD")
    _ = env_required("MT5_SERVER")

    # Rules
    dry_run = os.getenv("DRY_RUN", "1").strip()
    if dry_run not in ("0", "1"):
        raise ValueError(f"DRY_RUN must be 0 or 1. Got: {dry_run!r}")

    total_risk_pct = env_float("TOTAL_RISK_PCT", default=0.01)
    if not (0.0 < total_risk_pct <= 1.0):
        raise ValueError(f"TOTAL_RISK_PCT must be in (0,1]. Got: {total_risk_pct}")

    spread_max_points = env_float("SPREAD_MAX_POINTS", default=30)
    if spread_max_points <= 0:
        raise ValueError(f"SPREAD_MAX_POINTS must be > 0. Got: {spread_max_points}")

    symbols = parse_symbols_list(env_required("SYMBOLS"))

    log.info("✅ .env loaded & validated.")
    log.info("DRY_RUN=%s | TOTAL_RISK_PCT=%.4f | SPREAD_MAX_POINTS=%.2f", dry_run, total_risk_pct, spread_max_points)
    log.info("Telegram channel hint: %s", os.getenv("CHANNEL_USERNAME"))

    # ---- MT5 connect ----
    mt5_initialize_login()

    # ---- Resolve symbols / mapping ----
    log.info("🔎 Resolving broker symbols for: %s", symbols)
    symbol_map = build_symbol_map(symbols, fail_on_unresolved=True)
    log.info("✅ Final TG->MT5 symbol map: %s", symbol_map)

    # ---- Load processed IDs store ----
    processed_path = "processed_ids.json"
    processed = load_processed_ids(processed_path)
    log.info("✅ Processed IDs loaded: %d (%s)", len(processed), processed_path)

    # ---- Safety banner ----
    if dry_run == "0":
        log.warning("🚨 LIVE TRADING ENABLED (DRY_RUN=0). Double-check account + symbols before Step 2.")
    else:
        log.info("🧪 DRY RUN mode (DRY_RUN=1). No trades will be placed in later steps.")

    log.info("✅ Step 1 complete. Ready for Step 2 (Telegram listener).")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log.error("❌ Preflight failed: %s", e)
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
