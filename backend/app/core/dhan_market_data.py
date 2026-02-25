"""
Dhan Market Data Provider
Fetches live quotes via Dhan's REST Market Feed API.
Rate limit: 1 request/second, up to 1000 instruments per request.

Auth strategy:
  1. Use DHAN_ACCESS_TOKEN if set and not expired.
  2. Otherwise perform TOTP login with DHAN_CLIENT_ID + DHAN_PASSWORD + DHAN_TOTP_SECRET.
"""
import os
import json
import time
import logging
import threading
from typing import Dict, List, Optional, Any
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

DHAN_BASE_URL = "https://api.dhan.co/v2"
_RATE_LIMIT_INTERVAL = 1.1  # seconds between requests (1 req/sec + small buffer)


class DhanAuth:
    """Manages Dhan access token lifecycle."""

    def __init__(
        self,
        client_id: str,
        password: str,
        totp_secret: str,
        access_token: str = "",
    ):
        self.client_id = client_id.strip()
        self.password = password.strip()
        self.totp_secret = totp_secret.strip()
        self._access_token = access_token.strip()
        self._token_expiry: Optional[float] = None  # Unix timestamp

        # Pre-parse expiry from the JWT if provided
        if self._access_token:
            self._parse_token_expiry(self._access_token)

    # ─────────────────────────────────────────────────────────
    # Public
    # ─────────────────────────────────────────────────────────

    @property
    def access_token(self) -> str:
        return self._access_token

    def is_token_valid(self) -> bool:
        if not self._access_token:
            return False
        if self._token_expiry is None:
            return True  # Unknown expiry — assume valid
        return time.time() < self._token_expiry - 60  # 60s buffer

    def login(self) -> bool:
        """Ensure we have a valid access token.
        Returns True if a token is ready, False if login failed."""
        if self.is_token_valid():
            logger.info("✅ Dhan: Using existing access token (still valid)")
            return True
        return self._totp_login()

    # ─────────────────────────────────────────────────────────
    # Private
    # ─────────────────────────────────────────────────────────

    def _totp_login(self) -> bool:
        """Authenticate with Dhan using client_id + password + TOTP."""
        try:
            import pyotp
            import requests

            totp = pyotp.TOTP(self.totp_secret).now()
            payload = {
                "clientId": self.client_id,
                "password": self.password,
                "totpToken": totp,
            }
            resp = requests.post(
                "https://api.dhan.co/v2/login",
                json=payload,
                headers={"Content-Type": "application/json"},
                timeout=10,
            )
            data = resp.json()
            if resp.status_code == 200 and data.get("status") == "success":
                token = data.get("data", {}).get("accessToken", "")
                if token:
                    self._access_token = token
                    self._parse_token_expiry(token)
                    logger.info("✅ Dhan: TOTP login successful, token acquired")
                    return True
            logger.error(f"❌ Dhan login failed: {data}")
            return False
        except Exception as e:
            logger.error(f"❌ Dhan TOTP login error: {e}")
            return False

    def _parse_token_expiry(self, token: str):
        """Extract exp claim from JWT payload without a crypto library."""
        try:
            import base64
            parts = token.split(".")
            if len(parts) >= 2:
                # Add padding
                payload_b64 = parts[1] + "=" * (4 - len(parts[1]) % 4)
                payload = json.loads(base64.urlsafe_b64decode(payload_b64))
                self._token_expiry = float(payload.get("exp", 0)) or None
        except Exception:
            self._token_expiry = None


class DhanMarketData:
    """
    Live market quote provider using Dhan REST Market Feed API.

    Key facts:
    - Endpoint: POST /marketfeed/ltp (up to 1000 instruments, 1 req/sec)
    - Instrument IDs are Dhan security IDs (not NSE tokens).
    - Symbol → security ID mapping is resolved via DhanSecurityLookup.
    """

    def __init__(self, auth: DhanAuth):
        self.auth = auth
        self._last_request_at: float = 0.0
        self._rate_lock = threading.Lock()

    # ─────────────────────────────────────────────────────────
    # Public
    # ─────────────────────────────────────────────────────────

    def get_ltp(self, symbols: List[str], exchange: str = "NSE") -> Dict[str, float]:
        """
        Fetch last traded prices for a list of symbols.

        Returns a dict of {symbol: ltp_float}. Missing symbols are omitted.
        """
        from app.core.dhan_security_lookup import get_security_ids

        if not self.auth.is_token_valid():
            logger.warning("⚠️ Dhan: Token expired, re-authenticating")
            if not self.auth.login():
                return {}

        # Build request body: {exchange_segment: [security_id, ...]}
        seg = _exchange_to_segment(exchange)
        security_map = get_security_ids(symbols, exchange)  # {symbol: security_id_str}
        if not security_map:
            logger.warning(f"⚠️ Dhan: No security IDs found for {symbols}")
            return {}

        request_body = {seg: [int(sid) for sid in security_map.values()]}

        raw = self._post("/marketfeed/ltp", request_body)
        if not raw or raw.get("status") != "success":
            logger.warning(f"⚠️ Dhan /ltp failed: {raw}")
            return {}

        # Parse response: data.{segment}.{security_id}: {last_price: ...}
        result: Dict[str, float] = {}
        seg_data: Dict[str, Any] = raw.get("data", {}).get(seg, {})
        reverse_map = {v: k for k, v in security_map.items()}  # {sid_str: symbol}

        for sid_str, info in seg_data.items():
            ltp = info.get("last_price")
            if ltp is not None:
                sym = reverse_map.get(str(sid_str))
                if sym:
                    result[sym] = float(ltp)

        return result

    def get_quote(self, symbol: str, exchange: str = "NSE") -> Optional[Dict]:
        """
        Get a single quote dict compatible with MultiProviderMarketDataService format.
        """
        prices = self.get_ltp([symbol], exchange)
        ltp = prices.get(symbol)
        if ltp is None:
            return None
        return {
            "ltp": ltp,
            "symbol": symbol,
            "source": "dhan",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    def get_historical_candles(
        self,
        symbol: str,
        exchange: str = "NSE",
        days: int = 30,
    ) -> List[Dict]:
        """
        Fetch daily OHLCV candles from Dhan's /v2/charts/historical endpoint.

        Returns a list of dicts: [{date, open, high, low, close, volume}, ...]
        sorted oldest → newest. Returns [] on failure.
        """
        from app.core.dhan_security_lookup import get_security_ids
        from datetime import timedelta, date

        if not self.auth.is_token_valid():
            logger.warning("⚠️ Dhan: Token expired, re-authenticating for candles")
            if not self.auth.login():
                return []

        security_map = get_security_ids([symbol], exchange)
        if not security_map:
            logger.warning(f"⚠️ Dhan historical: No security ID for {symbol}")
            return []

        sid = security_map[symbol]
        seg = _exchange_to_segment(exchange)

        today = date.today()
        from_date = (today - timedelta(days=days + 10)).strftime("%Y-%m-%d")  # extra buffer for holidays
        to_date = today.strftime("%Y-%m-%d")

        params = {
            "securityId": str(sid),
            "exchangeSegment": seg,
            "instrument": "EQUITY",
            "expiryCode": 0,
            "fromDate": from_date,
            "toDate": to_date,
        }

        try:
            raw = self._post("/charts/historical", params)
            if not raw:
                return []

            opens   = raw.get("open", [])
            highs   = raw.get("high", [])
            lows    = raw.get("low", [])
            closes  = raw.get("close", [])
            volumes = raw.get("volume", [])
            times   = raw.get("timestamp", [])  # epoch seconds (float)

            if not closes:
                logger.warning(f"⚠️ Dhan historical: Empty response for {symbol}")
                return []

            candles = []
            for i in range(len(closes)):
                ts = times[i] if i < len(times) else 0
                try:
                    dt_str = datetime.fromtimestamp(ts).strftime("%Y-%m-%d") if ts else ""
                except Exception:
                    dt_str = ""
                candles.append({
                    "date":   dt_str,
                    "open":   float(opens[i])   if i < len(opens)   else 0.0,
                    "high":   float(highs[i])   if i < len(highs)   else 0.0,
                    "low":    float(lows[i])    if i < len(lows)    else 0.0,
                    "close":  float(closes[i]),
                    "volume": int(volumes[i])   if i < len(volumes) else 0,
                })

            logger.info(f"✅ Dhan historical: {len(candles)} candles for {symbol}")
            return candles

        except Exception as e:
            logger.warning(f"⚠️ Dhan historical candles failed for {symbol}: {e}")
            return []

    # ─────────────────────────────────────────────────────────
    # Private
    # ─────────────────────────────────────────────────────────

    def _get(self, path: str, params: dict) -> Optional[dict]:
        """Rate-limited GET to Dhan API."""
        try:
            import requests

            with self._rate_lock:
                elapsed = time.monotonic() - self._last_request_at
                if elapsed < _RATE_LIMIT_INTERVAL:
                    time.sleep(_RATE_LIMIT_INTERVAL - elapsed)
                self._last_request_at = time.monotonic()

            headers = {
                "Accept": "application/json",
                "access-token": self.auth.access_token,
                "client-id": self.auth.client_id,
            }
            resp = requests.get(
                f"{DHAN_BASE_URL}{path}",
                params=params,
                headers=headers,
                timeout=10,
            )
            if resp.status_code == 429:
                raise Exception("Dhan rate limited (429)")
            return resp.json()
        except Exception as e:
            logger.debug(f"Dhan GET {path} error: {e}")
            raise

    def _post(self, path: str, body: dict) -> Optional[dict]:
        """Rate-limited POST to Dhan API."""
        try:
            import requests

            # Enforce 1 req/sec rate limit
            with self._rate_lock:
                elapsed = time.monotonic() - self._last_request_at
                if elapsed < _RATE_LIMIT_INTERVAL:
                    time.sleep(_RATE_LIMIT_INTERVAL - elapsed)
                self._last_request_at = time.monotonic()

            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json",
                "access-token": self.auth.access_token,
                "client-id": self.auth.client_id,
            }
            resp = requests.post(
                f"{DHAN_BASE_URL}{path}",
                json=body,
                headers=headers,
                timeout=8,
            )
            if resp.status_code == 429:
                raise Exception("Dhan rate limited (429)")
            return resp.json()
        except Exception as e:
            logger.debug(f"Dhan POST {path} error: {e}")
            raise


def _exchange_to_segment(exchange: str) -> str:
    """Convert exchange code to Dhan segment string."""
    mapping = {
        "NSE": "NSE_EQ",
        "BSE": "BSE_EQ",
        "NFO": "NSE_FNO",
        "BFO": "BSE_FNO",
    }
    return mapping.get(exchange.upper(), "NSE_EQ")


# ─────────────────────────────────────────────────────────
# Module-level singleton
# ─────────────────────────────────────────────────────────
_dhan_instance: Optional[DhanMarketData] = None


def get_dhan_provider() -> Optional[DhanMarketData]:
    """Return the module-level DhanMarketData singleton (or None if not initialised)."""
    return _dhan_instance


def init_dhan_provider() -> Optional[DhanMarketData]:
    """Initialise and return the module-level DhanMarketData singleton."""
    global _dhan_instance

    client_id = os.getenv("DHAN_CLIENT_ID", "").strip()
    password = os.getenv("DHAN_PASSWORD", "").strip()
    totp_secret = os.getenv("DHAN_TOTP_SECRET", "").strip()
    access_token = os.getenv("DHAN_ACCESS_TOKEN", "").strip()

    if not client_id:
        logger.debug("Dhan: DHAN_CLIENT_ID not set — skipping Dhan provider")
        return None

    if not (password and totp_secret) and not access_token:
        logger.warning("Dhan: Missing credentials (need (password+totp_secret) or access_token)")
        return None

    auth = DhanAuth(
        client_id=client_id,
        password=password,
        totp_secret=totp_secret,
        access_token=access_token,
    )

    if not auth.login():
        logger.error("❌ Dhan: Authentication failed — provider unavailable")
        return None

    _dhan_instance = DhanMarketData(auth)
    logger.info(f"✅ Dhan: Provider ready (client_id={client_id})")
    return _dhan_instance
