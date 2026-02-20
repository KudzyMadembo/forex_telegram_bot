"""
Step 3: Parse Telegram messages into structured trade signals (NO trading)

Input:
  data/raw_messages.jsonl  (created by Step 2)

Output:
  data/parsed_signals.jsonl
  logs/parser.log

Install:
  pip install python-dotenv
"""

import os
import re
import json
import logging
from typing import Optional, List, Dict, Tuple
from dataclasses import dataclass, asdict
from datetime import datetime


# =========================
# Logging
# =========================
os.makedirs("logs", exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    handlers=[logging.FileHandler("logs/parser.log"), logging.StreamHandler()],
)
log = logging.getLogger("signal_parser")


# =========================
# Data model
# =========================
@dataclass
class ParsedSignal:
    status: str                 # VALID | INCOMPLETE | NOT_A_SIGNAL
    reason: str                 # why it's classified that way
    message_id: int
    date_utc: Optional[str]
    channel: str
    raw_text: str

    # extracted fields (may be None)
    side: Optional[str] = None          # BUY / SELL
    tg_symbol: Optional[str] = None
    mt5_symbol: Optional[str] = None
    entry_type: Optional[str] = None    # MARKET / LIMIT / RANGE / UNKNOWN
    entry: Optional[float] = None       # single entry price
    entry_low: Optional[float] = None   # range low
    entry_high: Optional[float] = None  # range high
    sl: Optional[float] = None
    tps: Optional[List[float]] = None   # list of take profits


# =========================
# Regex patterns (channel-agnostic, best-effort)
# =========================
SIDE_RE = re.compile(r"\b(BUY|SELL)\b", re.IGNORECASE)

# Symbols like XAUUSD, BTCUSD, NAS100, US30, UK100, US500, US100
SYMBOL_RE = re.compile(r"\b([A-Z]{2,10}\d{0,3})\b", re.IGNORECASE)

FLOAT_RE = r"(\d+(?:\.\d+)?)"

# Entry patterns
ENTRY_SINGLE_PATTERNS = [
    re.compile(rf"(?:\b(?:ENTRY|ENTR|PRICE|AT)\b|@)\s*[:\-]?\s*{FLOAT_RE}\b", re.IGNORECASE),
    re.compile(rf"\b(?:OPEN)\s*[:\-]?\s*{FLOAT_RE}\b", re.IGNORECASE),
]
ENTRY_RANGE_PATTERNS = [
    re.compile(rf"\b(?:ENTRY|ZONE|RANGE)\s*[:\-]?\s*{FLOAT_RE}\s*(?:\-|to|TO)\s*{FLOAT_RE}\b", re.IGNORECASE),
]

SL_RE = re.compile(rf"\b(?:SL|STOP\s*LOSS)\s*[:\-]?\s*{FLOAT_RE}\b", re.IGNORECASE)

ABS_TP_RE_LIST = [
    re.compile(rf"\bTP\s*1\s*[:\-]?\s*{FLOAT_RE}\b(?!\s*(?:pips?|pts?|points?))", re.IGNORECASE),
    re.compile(rf"\bTP\s*2\s*[:\-]?\s*{FLOAT_RE}\b(?!\s*(?:pips?|pts?|points?))", re.IGNORECASE),
    re.compile(rf"\bTP\s*3\s*[:\-]?\s*{FLOAT_RE}\b(?!\s*(?:pips?|pts?|points?))", re.IGNORECASE),
    re.compile(rf"\bTP\s*[:\-]?\s*{FLOAT_RE}\b(?!\s*(?:pips?|pts?|points?))", re.IGNORECASE),  # generic TP
    re.compile(rf"\bTAKE\s*PROFIT\s*[:\-]?\s*{FLOAT_RE}\b(?!\s*(?:pips?|pts?|points?))", re.IGNORECASE),
]

REL_TP_RE_LIST = [
    re.compile(rf"\bTP\s*1\s*[:\-]?\s*([+\-]?)\s*{FLOAT_RE}\s*(pips?|pts?|points?)?\b", re.IGNORECASE),
    re.compile(rf"\bTP\s*2\s*[:\-]?\s*([+\-]?)\s*{FLOAT_RE}\s*(pips?|pts?|points?)?\b", re.IGNORECASE),
    re.compile(rf"\bTP\s*3\s*[:\-]?\s*([+\-]?)\s*{FLOAT_RE}\s*(pips?|pts?|points?)?\b", re.IGNORECASE),
    re.compile(rf"\bTP\s*[:\-]?\s*([+\-]?)\s*{FLOAT_RE}\s*(pips?|pts?|points?)?\b", re.IGNORECASE),
    re.compile(rf"\bTAKE\s*PROFIT\s*[:\-]?\s*([+\-]?)\s*{FLOAT_RE}\s*(pips?|pts?|points?)?\b", re.IGNORECASE),
]


# =========================
# IO helpers
# =========================
def read_jsonl(path: str) -> List[dict]:
    if not os.path.exists(path):
        raise FileNotFoundError(f"Missing input file: {path}")
    out = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            out.append(json.loads(line))
    return out


def append_jsonl(path: str, obj: dict):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def load_symbol_map(path: str) -> Dict[str, str]:
    """
    Reuses Step 1 output idea: a stored map TG->MT5.
    If you don't have it persisted yet, it falls back to identity mapping.
    """
    if not os.path.exists(path):
        log.warning("No symbol_map.json found at %s. Using identity mapping.", path)
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


# =========================
# Parsing logic
# =========================
def normalize_text(text: str) -> str:
    return " ".join((text or "").replace("\n", " ").split())


def extract_symbol(text: str, allowed_symbols: set) -> Optional[str]:
    candidates = [m.group(1).upper() for m in SYMBOL_RE.finditer(text)]
    for c in candidates:
        if c in allowed_symbols:
            return c
    return None


def extract_entry(text: str) -> Tuple[Optional[str], Optional[float], Optional[float], Optional[float]]:
    # Range first
    for pat in ENTRY_RANGE_PATTERNS:
        m = pat.search(text)
        if m:
            low = float(m.group(1))
            high = float(m.group(2))
            if low > high:
                low, high = high, low
            return "RANGE", None, low, high

    # Single
    for pat in ENTRY_SINGLE_PATTERNS:
        m = pat.search(text)
        if m:
            return "SINGLE", float(m.group(1)), None, None

    return None, None, None, None


def extract_sl(text: str) -> Optional[float]:
    m = SL_RE.search(text)
    return float(m.group(1)) if m else None


def extract_tps(text: str, entry: Optional[float], side: Optional[str]) -> List[float]:
    found = []
    seen = set()

    def add_tp(val: float):
        if val not in seen:
            seen.add(val)
            found.append(val)

    for pat in ABS_TP_RE_LIST:
        for m in pat.finditer(text):
            val = float(m.group(1))
            add_tp(val)

    for pat in REL_TP_RE_LIST:
        for m in pat.finditer(text):
            sign = m.group(1) or ""
            val = float(m.group(2))
            unit = m.group(3)
            if not sign and not unit:
                continue
            if entry is None or not side:
                continue
            if sign == "-":
                val = -val
            if side.upper() == "BUY":
                tp_val = entry + val
            else:
                tp_val = entry - val
            add_tp(tp_val)
    found.sort()
    return found


def parse_message(
    msg: dict,
    allowed_symbols: set,
    symbol_map: Dict[str, str],
) -> ParsedSignal:
    text = normalize_text(msg.get("text", ""))

    base = ParsedSignal(
        status="NOT_A_SIGNAL",
        reason="No BUY/SELL keyword found",
        message_id=int(msg.get("message_id")),
        date_utc=msg.get("date_utc"),
        channel=msg.get("channel", ""),
        raw_text=text,
        tps=[],
    )

    # Must contain BUY/SELL to be a signal candidate
    m_side = SIDE_RE.search(text)
    if not m_side:
        return base

    side = m_side.group(1).upper()

    # Symbol must be in allowed list
    tg_symbol = extract_symbol(text, allowed_symbols)
    if not tg_symbol:
        base.reason = "BUY/SELL found, but no allowed symbol found"
        base.side = side
        return base

    mt5_symbol = symbol_map.get(tg_symbol, tg_symbol)

    # Entry
    entry_kind, entry, entry_low, entry_high = extract_entry(text)

    # SL/TP
    sl = extract_sl(text)
    tps = extract_tps(text, entry, side)

    # Classify completeness
    # For your risk-based trading, SL is typically REQUIRED (we enforce that later in Step 4/5),
    # but for parsing we simply label INCOMPLETE if missing.
    status = "VALID"
    reasons = []

    if entry_kind is None:
        # Many channels use "BUY XAUUSD" as market order without explicit entry
        entry_type = "MARKET"
    else:
        entry_type = "RANGE" if entry_kind == "RANGE" else "LIMIT"

    if sl is None:
        status = "INCOMPLETE"
        reasons.append("Missing SL")

    if not tps:
        # Not strictly required for placing trades, but useful.
        reasons.append("No TP found")

    if status == "VALID":
        reason = "Parsed successfully"
    else:
        reason = "; ".join(reasons) if reasons else "Incomplete"

    return ParsedSignal(
        status=status,
        reason=reason,
        message_id=base.message_id,
        date_utc=base.date_utc,
        channel=base.channel,
        raw_text=text,
        side=side,
        tg_symbol=tg_symbol,
        mt5_symbol=mt5_symbol,
        entry_type=entry_type,
        entry=entry,
        entry_low=entry_low,
        entry_high=entry_high,
        sl=sl,
        tps=tps,
    )


# =========================
# Runner
# =========================
def main():
    raw_path = os.path.join("data", "raw_messages.jsonl")
    out_path = os.path.join("data", "parsed_signals.jsonl")
    symmap_path = os.path.join("data", "symbol_map.json")  # you can save this from Step 1

    # Load allowed symbols from env-like file if you want; for now, define here:
    # Better: read from your .env SYMBOLS, but keeping parser standalone.
    from dotenv import load_dotenv
    load_dotenv()
    allowed_symbols = set(s.strip().upper() for s in os.getenv("SYMBOLS", "").split(",") if s.strip())
    if not allowed_symbols:
        raise RuntimeError("SYMBOLS not found in .env or empty. Parser needs allowed symbols.")

    symbol_map = load_symbol_map(symmap_path)

    msgs = read_jsonl(raw_path)

    # Avoid re-parsing the same raw messages repeatedly: store seen parsed IDs
    parsed_seen = set()
    if os.path.exists(out_path):
        for row in read_jsonl(out_path):
            parsed_seen.add(int(row.get("message_id")))

    new_count = 0
    valid = 0
    incomplete = 0
    notsig = 0

    for msg in msgs:
        mid = int(msg.get("message_id"))
        if mid in parsed_seen:
            continue

        ps = parse_message(msg, allowed_symbols, symbol_map)
        append_jsonl(out_path, asdict(ps))

        new_count += 1
        if ps.status == "VALID":
            valid += 1
        elif ps.status == "INCOMPLETE":
            incomplete += 1
        else:
            notsig += 1

    log.info("✅ Step 3 complete | new=%d | VALID=%d | INCOMPLETE=%d | NOT_A_SIGNAL=%d",
             new_count, valid, incomplete, notsig)
    log.info("Output: %s", out_path)


if __name__ == "__main__":
    main()
