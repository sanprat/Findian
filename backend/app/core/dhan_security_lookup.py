"""
Dhan Security ID Lookup
Maps NSE/BSE trading symbols to Dhan security IDs using Dhan's security master CSV.

The CSV is downloaded once per day and cached locally at /tmp/dhan_scrip_master.csv.
If the download fails we fall back to the bundled top-50 NSE stock map.
"""
import os
import csv
import logging
import threading
import time
from typing import Dict, List, Optional
from datetime import datetime, date

logger = logging.getLogger(__name__)

_SCRIP_MASTER_URL = "https://images.dhan.co/api-data/api-scrip-master.csv"
_CACHE_PATH = "/tmp/dhan_scrip_master.csv"
_CACHE_MAX_AGE_HOURS = 24

# Thread-safe in-memory map: (symbol_upper, exchange_segment) → security_id_str
_security_cache: Dict[tuple, str] = {}
_cache_lock = threading.Lock()
_last_loaded: Optional[date] = None

# ─────────────────────────────────────────────────────────────
# Bundled fallback for the most common NSE_EQ stocks
# ─────────────────────────────────────────────────────────────
_FALLBACK_NSE_EQ: Dict[str, str] = {
    "RELIANCE": "2885",
    "TCS": "11536",
    "HDFCBANK": "1333",
    "INFY": "1594",
    "ICICIBANK": "4963",
    "HINDUNILVR": "1394",
    "SBIN": "3045",
    "BAJFINANCE": "317",
    "BHARTIARTL": "10604",
    "KOTAKBANK": "1922",
    "LT": "11483",
    "AXISBANK": "5900",
    "ASIANPAINT": "236",
    "MARUTI": "10999",
    "HCLTECH": "7229",
    "SUNPHARMA": "3351",
    "WIPRO": "3787",
    "TATAMOTORS": "3456",
    "ULTRACEMCO": "11532",
    "TITAN": "3506",
    "POWERGRID": "14977",
    "NTPC": "11630",
    "ONGC": "2475",
    "NESTLE": "17963",
    "JSWSTEEL": "11723",
    "TATASTEEL": "3499",
    "ADANIENT": "25",
    "ADANIPORTS": "15083",
    "DIVISLAB": "10940",
    "DRREDDY": "881",
    "CIPLA": "694",
    "COALINDIA": "20374",
    "BPCL": "526",
    "GRASIM": "1232",
    "HINDALCO": "1363",
    "EICHERMOT": "910",
    "HEROMOTOCO": "1348",
    "M&M": "2031",
    "BAJAJFINSV": "16675",
    "BAJAJ-AUTO": "16669",
    "TECHM": "13538",
    "INDUSINDBK": "5258",
    "SBILIFE": "21808",
    "HDFCLIFE": "119",
    "BRITANNIA": "547",
    "TATACONSUM": "3432",
    "UPL": "11287",
    "APOLLOHOSP": "157",
    "SHRIRAMFIN": "3273",
    "LTIM": "17818",
}


# ─────────────────────────────────────────────────────────────
# Public API
# ─────────────────────────────────────────────────────────────

def get_security_ids(symbols: List[str], exchange: str = "NSE") -> Dict[str, str]:
    """
    Return a dict of {symbol: security_id_str} for the requested symbols.
    Symbols not found are omitted from the result.
    """
    _ensure_loaded()
    seg = _exchange_to_segment(exchange)
    result: Dict[str, str] = {}

    for sym in symbols:
        key = (sym.upper().strip(), seg)
        with _cache_lock:
            sid = _security_cache.get(key)
        if sid:
            result[sym] = sid
        elif seg == "NSE_EQ":
            # Try bundled fallback
            sid = _FALLBACK_NSE_EQ.get(sym.upper().strip())
            if sid:
                result[sym] = sid
                logger.debug(f"Dhan security lookup: {sym} → {sid} (fallback)")
            else:
                logger.warning(f"Dhan: No security ID found for {sym} on {exchange}")
        else:
            logger.warning(f"Dhan: No security ID found for {sym} on {exchange}")

    return result


def refresh_security_master() -> bool:
    """Force-download the security master CSV. Returns True on success."""
    return _download_and_parse()


# ─────────────────────────────────────────────────────────────
# Internal
# ─────────────────────────────────────────────────────────────

def _exchange_to_segment(exchange: str) -> str:
    mapping = {
        "NSE": "NSE_EQ",
        "BSE": "BSE_EQ",
        "NFO": "NSE_FNO",
        "BFO": "BSE_FNO",
        "NSE_EQ": "NSE_EQ",
        "BSE_EQ": "BSE_EQ",
    }
    return mapping.get(exchange.upper(), "NSE_EQ")


def _ensure_loaded():
    global _last_loaded
    today = date.today()
    with _cache_lock:
        if _last_loaded == today and _security_cache:
            return

    # Try local cache first if recent enough
    if _is_cache_fresh():
        if _parse_csv(_CACHE_PATH):
            with _cache_lock:
                _last_loaded = today
            return

    # Download fresh copy
    if _download_and_parse():
        with _cache_lock:
            _last_loaded = today
    else:
        # Use whatever is in memory (fallback)
        logger.warning("Dhan: Security master unavailable — falling back to bundled list")


def _is_cache_fresh() -> bool:
    """Return True if local CSV file exists and was modified within the last 24h."""
    if not os.path.exists(_CACHE_PATH):
        return False
    age_hours = (time.time() - os.path.getmtime(_CACHE_PATH)) / 3600
    return age_hours < _CACHE_MAX_AGE_HOURS


def _download_and_parse() -> bool:
    try:
        import requests
        logger.info("📥 Dhan: Downloading security master CSV...")
        resp = requests.get(_SCRIP_MASTER_URL, timeout=30)
        resp.raise_for_status()
        with open(_CACHE_PATH, "w", encoding="utf-8") as f:
            f.write(resp.text)
        logger.info(f"✅ Dhan: Security master saved ({len(resp.text)//1024} KB)")
        return _parse_csv(_CACHE_PATH)
    except Exception as e:
        logger.warning(f"⚠️ Dhan: Could not download security master: {e}")
        return False


def _parse_csv(path: str) -> bool:
    """Parse Dhan scrip master CSV into _security_cache."""
    try:
        loaded = 0
        with _cache_lock:
            _security_cache.clear()

        with open(path, encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                # Column names in Dhan scrip master:
                # SEM_EXM_EXCH_ID, SEM_SEGMENT, SEM_SMST_SECURITY_ID,
                # SEM_TRADING_SYMBOL, SEM_EXPIRY_DATE, ...
                seg = (row.get("SEM_SEGMENT") or "").strip().upper()
                sym = (row.get("SEM_TRADING_SYMBOL") or "").strip().upper()
                sid = (row.get("SEM_SMST_SECURITY_ID") or "").strip()

                if seg and sym and sid:
                    with _cache_lock:
                        _security_cache[(sym, seg)] = sid
                    loaded += 1

        logger.info(f"✅ Dhan: Parsed {loaded} security mappings from scrip master")
        return loaded > 0
    except Exception as e:
        logger.error(f"❌ Dhan: Failed to parse security master CSV: {e}")
        return False
