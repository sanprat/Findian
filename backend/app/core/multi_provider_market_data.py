"""
Multi-Provider Market Data Service
Uses SmartAPI (WebSocket + REST), Dhan REST, and yfinance as automatic fallback providers.
"""
import os
import logging
import threading
import time
from typing import Optional, Dict, List, Any
from datetime import datetime, time as dt_time, timedelta
try:
    from zoneinfo import ZoneInfo
except ImportError:
    from backports.zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)


class ProviderStatus:
    """Track status of a market data provider"""
    def __init__(self, name: str):
        self.name = name
        self.connected = False
        self.rate_limited = False
        self.last_error = None
        self.request_count = 0
        self.failures = 0
        self.consecutive_successes = 0  # Track consecutive successes
        self.last_success_at: Optional[datetime] = None
        self.cooldown_until: Optional[datetime] = None
        
    def reset(self):
        self.rate_limited = False
        self.failures = 0
        self.last_error = None
        self.cooldown_until = None
        self.consecutive_successes = 0

    def can_use(self) -> bool:
        """Return True if provider is connected and not in active cooldown window."""
        if not self.connected:
            return False

        if self.cooldown_until and datetime.utcnow() < self.cooldown_until:
            return False

        return True

    def mark_success(self):
        now = datetime.utcnow()
        self.last_success_at = now
        self.consecutive_successes += 1
        self.failures = 0

        # Clear cooldown once it has elapsed.
        if self.cooldown_until and now >= self.cooldown_until:
            self.cooldown_until = None

        # If cooldown is no longer active, provider can be considered healthy again.
        if self.rate_limited and self.cooldown_until is None:
            self.rate_limited = False
            logger.debug(f"✅ Provider {self.name}: rate-limit state cleared after successful request")

        self.last_error = None

    def mark_rate_limited(self, cooldown_seconds: int = 300, error: str = ""):
        """Mark provider rate limited and apply cooldown."""
        self.rate_limited = True
        self.last_error = error or self.last_error
        self.consecutive_successes = 0  # Reset consecutive successes
        self.cooldown_until = datetime.utcnow() + timedelta(seconds=cooldown_seconds)
        logger.warning(f"⚠️ Provider {self.name} rate limited for {cooldown_seconds}s: {error}")
        
    def record_failure(self, error: str):
        self.failures += 1
        self.last_error = error
        self.consecutive_successes = 0  # Reset consecutive successes on failure
        # Mark as rate limited after 3 failures
        if self.failures >= 3:
            self.mark_rate_limited(cooldown_seconds=300, error=error)
            logger.warning(f"⚠️ Provider {self.name} rate limited after {self.failures} failures")


class MultiProviderMarketDataService:
    """
    Market data service with multiple providers and automatic fallback.
    Priority: SmartAPI Account 1 → SmartAPI Account 2 → yfinance
    """
    
    def __init__(self):
        self.providers: Dict[str, ProviderStatus] = {}
        self.smartapi_1 = None
        self.smartapi_2 = None
        self.dhan_provider = None  # DhanMarketData instance
        self.is_connected = False
        self.quote_cache: Dict[str, Dict] = {}
        self.quote_cache_ttl_seconds = 20
        self.quote_stale_ttl_seconds = 120
        self.analysis_cache: Dict[str, Dict] = {}
        self.analysis_cache_ttl_seconds = 300
        self.analysis_stale_ttl_seconds = 900
        self.candle_cache: Dict[str, Dict] = {}
        self.candle_cache_ttl_seconds = 180
        self.candle_cache_stale_ttl_seconds = 1200

        # Request coalescing locks to avoid duplicate concurrent calls.
        self._quote_locks: Dict[str, threading.Lock] = {}
        self._quote_locks_mutex = threading.Lock()
        self._analysis_locks: Dict[str, threading.Lock] = {}
        self._analysis_locks_mutex = threading.Lock()
        self._candle_locks: Dict[str, threading.Lock] = {}
        self._candle_locks_mutex = threading.Lock()

        # Endpoint-specific short cooldowns for analysis to avoid poisoning quote path.
        self._analysis_provider_cooldown_until: Dict[str, datetime] = {}
        self._analysis_rate_limit_cooldown_seconds = 120

        self._last_rate_limit: Dict[str, datetime] = {}
        self._rate_limit_cooldown_seconds = 60

        # ── Daily candle store ──────────────────────────────────────────────
        # Stores {symbol: [candle_dict, ...]} loaded once per calendar day.
        # During market hours today's live candle is appended from WebSocket LTP.
        # This means zero SmartAPI REST candle calls during market hours.
        self._daily_candles: Dict[str, List[Dict]] = {}
        self._candle_store_lock = threading.Lock()
        self._candle_store_date: Optional[str] = None  # "YYYY-MM-DD" of last full load
        self._yf_analysis_cache: Dict[str, Dict] = {}  # 24h yfinance fundamentals cache
        
        # Initialize provider status trackers
        self.providers['smartapi_1'] = ProviderStatus('SmartAPI #1')
        self.providers['smartapi_2'] = ProviderStatus('SmartAPI #2')
        self.providers['dhan'] = ProviderStatus('Dhan')
        self.providers['yfinance'] = ProviderStatus('yfinance')

    def _is_rate_limit_error(self, error_msg: str) -> bool:
        msg = (error_msg or "").lower()
        return (
            'rate' in msg
            or '429' in msg
            or 'too many' in msg
            or 'toomany' in msg
            or 'ab1004' in msg
        )

    def _get_quote_lock(self, cache_key: str) -> threading.Lock:
        with self._quote_locks_mutex:
            if cache_key not in self._quote_locks:
                self._quote_locks[cache_key] = threading.Lock()
            return self._quote_locks[cache_key]

    def _get_analysis_lock(self, cache_key: str) -> threading.Lock:
        with self._analysis_locks_mutex:
            if cache_key not in self._analysis_locks:
                self._analysis_locks[cache_key] = threading.Lock()
            return self._analysis_locks[cache_key]

    def _is_analysis_provider_cooling_down(self, provider_name: str) -> bool:
        until = self._analysis_provider_cooldown_until.get(provider_name)
        return bool(until and datetime.utcnow() < until)

    def _normalize_symbol(self, symbol: str, exchange: str = "NSE") -> str:
        """Normalize common aliases to canonical exchange symbols."""
        s = (symbol or "").upper().strip()
        if exchange == "NSE":
            alias_map = {
                # SBI
                "SBI": "SBIN",
                "STATE BANK OF INDIA": "SBIN",
                "STATE BANK": "SBIN",
                # HDFC
                "HDFC BANK": "HDFCBANK",
                "HDFCBK": "HDFCBANK",
                # ICICI
                "ICICI BANK": "ICICIBANK",
                "ICICI": "ICICIBANK",
                # HCL
                "HCL": "HCLTECH",
                "HCL TECH": "HCLTECH",
                "HCL TECHNOLOGIES": "HCLTECH",
                "HCL TECHNOLOGY": "HCLTECH",
                # Bajaj
                "BAJAJ FINANCE": "BAJFINANCE",
                "BAJAJ FINSERV": "BAJAJFINSV",
                "BAJAJ AUTO": "BAJAJ-AUTO",
                # L&T
                "L&T": "LT",
                "L AND T": "LT",
                "LARSEN AND TOUBRO": "LT",
                "LARSEN": "LT",
                # M&M
                "M AND M": "M&M",
                "MAHINDRA": "M&M",
                "MAHINDRA AND MAHINDRA": "M&M",
                # Others
                "WIPRO LTD": "WIPRO",
                "INFOSYS": "INFY",
                "TATA MOTORS": "TATAMOTORS",
                "TATA STEEL": "TATASTEEL",
                "TATA CONSULTANCY": "TCS",
                "TCS LTD": "TCS",
                "AXIS BANK": "AXISBANK",
                "KOTAK BANK": "KOTAKBANK",
                "KOTAK MAHINDRA": "KOTAKBANK",
                "ASIAN PAINTS": "ASIANPAINT",
                "ULTRA CEMCO": "ULTRACEMCO",
                "ULTRATECH": "ULTRACEMCO",
                "ULTRATECH CEMENT": "ULTRACEMCO",
                "SUN PHARMA": "SUNPHARMA",
                "DR REDDY": "DRREDDY",
                "DR REDDYS": "DRREDDY",
                "POWER GRID": "POWERGRID",
                "NTPC LTD": "NTPC",
                "ONGC LTD": "ONGC",
                "RELIANCE IND": "RELIANCE",
                "RELIANCE INDUSTRIES": "RELIANCE",
                "BHARTI AIRTEL": "BHARTIARTL",
                "AIRTEL": "BHARTIARTL",
                "ADANI ENT": "ADANIENT",
                "ADANI ENTERPRISES": "ADANIENT",
                "ADANI PORTS": "ADANIPORTS",
                "DIVI LAB": "DIVISLAB",
                "DIVIS LAB": "DIVISLAB",
                "EICHER MOTORS": "EICHERMOT",
                "HERO MOTO": "HEROMOTOCO",
                "HERO MOTOCORP": "HEROMOTOCO",
                "INDUSIND BANK": "INDUSINDBK",
                "JSPL": "JINDALSTEL",
                "JSW STEEL": "JSWSTEEL",
                "TECH MAHINDRA": "TECHM",
                "TATA CONSUMER": "TATACONSUM",
                "COAL INDIA": "COALINDIA",
                "HINDALCO IND": "HINDALCO",
                "HINDUSTAN UNILEVER": "HINDUNILVR",
                "HUL": "HINDUNILVR",
                "GRASIM IND": "GRASIM",
                "APOLLO HOSPITAL": "APOLLOHOSP",
                "APOLLO HOSPITALS": "APOLLOHOSP",
                "SBI LIFE": "SBILIFE",
                "HDFC LIFE": "HDFCLIFE",
                "LTI MINDTREE": "LTIM",
                "LTIMINDTREE": "LTIM",
                "SHRIRAM FINANCE": "SHRIRAMFIN",
                "SHRIRAM TRANSPORT": "SHRIRAMFIN",
                "NESTLE INDIA": "NESTLE",
                "TITAN COMPANY": "TITAN",
                "CIPLA LTD": "CIPLA",
                "BPCL LTD": "BPCL",
                "UPL LTD": "UPL",
            }
            return alias_map.get(s, s)
        return s
        
    def _get_ist_time(self):
        """Get current time in IST"""
        utc_now = datetime.now(ZoneInfo('UTC'))
        ist = utc_now.astimezone(ZoneInfo('Asia/Kolkata'))
        return ist
    
    def login(self) -> bool:
        """Initialize all available providers"""
        try:
            now = self._get_ist_time()
            is_weekend = now.weekday() >= 5
            market_start = dt_time(9, 15)
            market_end = dt_time(15, 30)
            is_market_hours = market_start <= now.time() <= market_end and not is_weekend

            logger.info(f"🕒 Current IST: {now.strftime('%Y-%m-%d %H:%M:%S')}, Market Open: {is_market_hours}")

            # Always initialize SmartAPI (works even after market hours for historical data)
            logger.info("🔄 Initializing market data providers...")
            providers_connected = 0

            # 1. Try SmartAPI Account 1
            if self._init_smartapi(account=1):
                providers_connected += 1

            # 2. Try SmartAPI Account 2
            if self._init_smartapi(account=2):
                providers_connected += 1

            # 3. Try Dhan REST API (no WebSocket needed, 1 req/sec, 1000 instruments/req)
            if self._init_dhan():
                providers_connected += 1

            # 4. yfinance always available as final fallback
            self.providers['yfinance'].connected = True

            if providers_connected > 0:
                self.is_connected = True
                if is_market_hours:
                    logger.info(f"✅ Market data ready: {providers_connected} provider(s) connected")
                else:
                    logger.info(f"🌙 Market closed: {providers_connected} provider(s) connected for historical data")
                self._log_provider_status()
                # 5. Start background candle pre-loader
                self._start_candle_preloader()
                return True
            else:
                logger.warning("⚠️ No API providers connected, using yfinance only")
                self.is_connected = True
                self._start_candle_preloader()
                return True

        except Exception as e:
            logger.error(f"❌ Market data initialization error: {e}")
            import traceback
            logger.error(traceback.format_exc())
            self.is_connected = True
            self.providers['yfinance'].connected = True
            return True
    
    def _log_provider_status(self):
        """Log current status of all providers"""
        status = []
        for name, provider in self.providers.items():
            if provider.connected:
                emoji = "✅" if not provider.rate_limited else "⚠️"
                status.append(f"{emoji} {provider.name}")
        if status:
            logger.info("📊 Active providers: " + ", ".join(status))
    
    def _init_dhan(self) -> bool:
        """Initialise the Dhan REST market data provider."""
        try:
            from app.core.dhan_market_data import init_dhan_provider
            dhan = init_dhan_provider()
            if dhan:
                self.dhan_provider = dhan
                self.providers['dhan'].connected = True
                logger.info("✅ Dhan: provider connected (REST quote fallback)")
                return True
            return False
        except Exception as e:
            logger.debug(f"Dhan init failed: {e}")
            return False

    # ── Daily candle pre-loader ─────────────────────────────────────────────

    def _start_candle_preloader(self):
        """Launch a daemon thread that keeps _daily_candles populated."""
        t = threading.Thread(target=self._candle_preload_loop, daemon=True, name="candle-preloader")
        t.start()
        logger.info("🗓️ Candle pre-loader started")

    def _candle_preload_loop(self):
        """
        Background loop:
        - Loads candles for all known symbols once per calendar day.
        - Re-fetches after market close (after 15:35 IST) so next day's
          pre-market analysis is ready.
        - Throttles at 2 seconds per symbol to avoid AB1004.
        """
        # Well-known symbols to pre-load (Nifty 50 core + common aliases)
        SYMBOLS = [
            "SBIN", "TCS", "HDFCBANK", "INFY", "ICICIBANK", "HINDUNILVR",
            "RELIANCE", "BAJFINANCE", "BHARTIARTL", "KOTAKBANK", "LT", "AXISBANK",
            "ASIANPAINT", "MARUTI", "HCLTECH", "SUNPHARMA", "WIPRO", "TATAMOTORS",
            "ULTRACEMCO", "TITAN", "POWERGRID", "NTPC", "ONGC", "NESTLE", "JSWSTEEL",
            "TATASTEEL", "ADANIENT", "ADANIPORTS", "DIVISLAB", "DRREDDY", "CIPLA",
            "COALINDIA", "BPCL", "GRASIM", "HINDALCO", "EICHERMOT", "HEROMOTOCO",
            "M&M", "BAJAJFINSV", "BAJAJ-AUTO", "TECHM", "INDUSINDBK", "SBILIFE",
            "HDFCLIFE", "BRITANNIA", "TATACONSUM", "UPL", "APOLLOHOSP", "SHRIRAMFIN", "LTIM",
        ]

        while True:
            try:
                today = self._get_ist_time().strftime("%Y-%m-%d")
                now_ist = self._get_ist_time()
                market_close = now_ist.replace(hour=15, minute=35, second=0, microsecond=0)
                already_loaded = self._candle_store_date == today

                # Load if: not loaded today, AND (after market close OR before market open)
                is_market_open = self._is_market_hours()
                should_load = not already_loaded and (
                    not is_market_open  # before open or after close
                    or not self._daily_candles  # first boot — load immediately regardless
                )

                if should_load and (self.dhan_provider or self.smartapi_1):
                    logger.info(f"📥 Candle pre-loader: fetching {len(SYMBOLS)} symbols via Dhan...")
                    loaded = 0
                    for sym in SYMBOLS:
                        try:
                            candles = []
                            # Prefer Dhan historical API (no SmartAPI rate limit pressure)
                            if self.dhan_provider:
                                candles = self.dhan_provider.get_historical_candles(sym, days=30)
                            # Fallback: SmartAPI REST if Dhan fails
                            if not candles and self.smartapi_1:
                                candles = self._get_smartapi_candles(
                                    self.smartapi_1, sym,
                                    exchange="NSE", days=30,
                                    provider_name="candle_preloader"
                                )
                            if candles and len(candles) >= 5:
                                with self._candle_store_lock:
                                    self._daily_candles[sym] = candles
                                loaded += 1
                        except Exception as e:
                            logger.debug(f"Candle preload failed for {sym}: {e}")
                        time.sleep(1.2)  # 1.2s throttle — Dhan allows 1 req/sec

                    with self._candle_store_lock:
                        self._candle_store_date = today
                    logger.info(f"✅ Candle pre-loader: loaded {loaded}/{len(SYMBOLS)} symbols")

                # Sleep until next check: 5 min normally, 10 s at first-boot
                time.sleep(300 if already_loaded else 10)

            except Exception as e:
                logger.error(f"❌ Candle preload loop error: {e}")
                time.sleep(60)

    def _get_candles_for_analysis(self, symbol: str, exchange: str = "NSE") -> List[Dict]:
        """
        Return candles for analysis.
        Uses the daily cache, topping up today's live candle from WebSocket if available.
        Falls back to direct SmartAPI REST fetch only when cache is cold.
        """
        with self._candle_store_lock:
            cached = list(self._daily_candles.get(symbol, []))

        if cached:
            # Inject today's live candle from WebSocket so analysis reflects current price
            live_ltp = self._get_live_ltp_from_websocket(symbol, exchange)
            if live_ltp:
                now_ist = self._get_ist_time()
                today_date = now_ist.strftime("%Y-%m-%d")
                last_date = cached[-1].get("date", "")[:10] if cached else ""
                today_candle = {
                    "date": today_date,
                    "open": cached[-1].get("close", live_ltp),
                    "high": live_ltp,
                    "low": live_ltp,
                    "close": live_ltp,
                    "volume": 0,
                }
                if last_date == today_date:
                    cached[-1] = today_candle
                else:
                    cached.append(today_candle)
            return cached

        # Cache cold — fetch from Dhan (preferred) or SmartAPI
        if self.dhan_provider:
            candles = self.dhan_provider.get_historical_candles(symbol, exchange=exchange, days=30)
            if candles:
                with self._candle_store_lock:
                    self._daily_candles[symbol] = candles
                return self._get_candles_for_analysis(symbol, exchange)  # inject WS LTP
        if self.smartapi_1:
            candles = self._get_smartapi_candles(
                self.smartapi_1, symbol, exchange=exchange,
                days=30, provider_name="smartapi_1"
            )
            if candles:
                with self._candle_store_lock:
                    self._daily_candles[symbol] = candles
                return self._get_candles_for_analysis(symbol, exchange)
        return []

    def _get_live_ltp_from_websocket(self, symbol: str, exchange: str = "NSE") -> Optional[float]:
        """Return the latest LTP from any active WebSocket without subscribing."""
        try:
            from app.core.symbol_token import get_token_manager
            from app.core.smart_websocket import get_all_websockets
            if not self.smartapi_1:
                return None
            token_manager = get_token_manager(self.smartapi_1.smart_api, account_id="1")
            exch = "NSE" if exchange == "NSE" else "BSE"
            token = token_manager.get_token(symbol, exch)
            if not token:
                return None
            for _, ws in get_all_websockets().items():
                if ws.is_connected:
                    ws_quote = ws.get_quote(token)
                    if ws_quote and ws_quote.get('ltp') is not None:
                        return float(ws_quote['ltp'])
        except Exception:
            pass
        return None

    def _init_smartapi(self, account: int = 1) -> bool:
        """Initialize SmartAPI account with WebSocket"""
        try:
            api_key = os.getenv(f"ANGEL_API_KEY_{account}")
            client_code = os.getenv(f"ANGEL_CLIENT_CODE_{account}")
            pin = os.getenv(f"ANGEL_PIN_{account}")
            totp_secret = os.getenv(f"ANGEL_TOTP_SECRET_{account}")

            if not all([api_key, client_code, pin, totp_secret]):
                logger.debug(f"⚠️ SmartAPI #{account} credentials missing")
                return False

            from app.core.smart_auth import SmartApiAuth

            smart_api = SmartApiAuth(
                api_key=api_key,
                client_code=client_code,
                pin=pin,
                totp_secret=totp_secret
            )

            if smart_api.login():
                if account == 1:
                    self.smartapi_1 = smart_api
                    self.providers['smartapi_1'].connected = True
                    # Initialize WebSocket for real-time data
                    self._init_smartapi_websocket(smart_api, account)
                else:
                    self.smartapi_2 = smart_api
                    self.providers['smartapi_2'].connected = True
                    self._init_smartapi_websocket(smart_api, account)
                logger.info(f"✅ SmartAPI #{account} connected")
                return True
            return False

        except Exception as e:
            logger.debug(f"SmartAPI #{account} init failed: {e}")
            return False

    def _init_smartapi_websocket(self, smart_api, account: int):
        """Initialize WebSocket V2 for SmartAPI account"""
        try:
            from app.core.smart_websocket import create_websocket, get_websocket
            
            # Only initialize WebSocket during market hours
            if not self._is_market_hours():
                logger.info(f"🌙 Market closed - WebSocket not needed for SmartAPI #{account}")
                return
            
            auth_token = smart_api.auth_token  # JWT token
            feed_token = smart_api.feed_token
            api_key = smart_api.api_key
            client_code = smart_api.client_code
            
            if all([auth_token, feed_token, api_key, client_code]):
                # Check if we already have a connection
                existing_ws = get_websocket(str(account))
                if existing_ws and existing_ws.is_connected:
                    logger.info(f"📡 SmartAPI #{account} WebSocket already connected")
                    return
                
                # Create new WebSocket connection
                ws = create_websocket(
                    auth_token=auth_token,
                    api_key=api_key,
                    client_code=client_code,
                    feed_token=feed_token,
                    account_id=str(account)
                )
                
                if ws.connect():
                    logger.info(f"📡 SmartAPI #{account} WebSocket V2 ready (bypasses REST rate limits)")
                else:
                    logger.warning(f"⚠️ SmartAPI #{account} WebSocket V2 connection failed - will use REST API")
            else:
                logger.warning(f"⚠️ SmartAPI #{account}: Missing tokens for WebSocket")
        except Exception as e:
            logger.debug(f"WebSocket V2 init failed for SmartAPI #{account}: {e}")
    
    def _is_market_hours(self) -> bool:
        """Check if current time is within market hours (9:15 AM - 3:30 PM IST, weekdays only)"""
        now = self._get_ist_time()
        is_weekend = now.weekday() >= 5
        
        market_start = now.replace(hour=9, minute=15, second=0, microsecond=0)
        market_end = now.replace(hour=15, minute=30, second=0, microsecond=0)
        
        return market_start <= now <= market_end and not is_weekend

    def _get_candle_lock(self, cache_key: str) -> threading.Lock:
        with self._candle_locks_mutex:
            if cache_key not in self._candle_locks:
                self._candle_locks[cache_key] = threading.Lock()
            return self._candle_locks[cache_key]
    
    def get_quote(self, symbol: str, exchange: str = "NSE") -> Optional[Dict]:
        """
        Get quote with automatic provider fallback.
        Tries providers in priority order until one succeeds.
        """
        symbol = self._normalize_symbol(symbol, exchange)
        cache_key = f"{exchange}:{symbol}"
        now = datetime.utcnow()

        stale_quote = None
        cached = self.quote_cache.get(cache_key)
        if cached:
            age_seconds = (now - cached["timestamp"]).total_seconds()
            if age_seconds <= self.quote_cache_ttl_seconds:
                return cached["quote"]
            if age_seconds <= self.quote_stale_ttl_seconds:
                stale_quote = cached["quote"]

        # Coalesce concurrent requests for same symbol.
        lock = self._get_quote_lock(cache_key)
        if not lock.acquire(timeout=1.0):
            cached_after = self.quote_cache.get(cache_key)
            if cached_after:
                age_seconds = (datetime.utcnow() - cached_after["timestamp"]).total_seconds()
                if age_seconds <= self.quote_stale_ttl_seconds:
                    return cached_after["quote"]
            return stale_quote

        try:
            # Re-check cache after acquiring lock (another caller may have filled it).
            now = datetime.utcnow()
            cached = self.quote_cache.get(cache_key)
            if cached:
                age_seconds = (now - cached["timestamp"]).total_seconds()
                if age_seconds <= self.quote_cache_ttl_seconds:
                    return cached["quote"]
                if age_seconds <= self.quote_stale_ttl_seconds:
                    stale_quote = cached["quote"]

            provider_order = ['smartapi_1', 'smartapi_2', 'dhan', 'yfinance']

            for provider_name in provider_order:
                provider = self.providers[provider_name]

                if not provider.can_use():
                    continue

                try:
                    quote = self._get_quote_from_provider(provider_name, symbol, exchange)

                    if quote and quote.get("ltp") is not None:
                        provider.mark_success()
                        quote.setdefault("symbol", symbol)
                        quote.setdefault("source", provider_name)
                        self.quote_cache[cache_key] = {
                            "quote": quote,
                            "timestamp": datetime.utcnow(),
                        }
                        return quote

                except Exception as e:
                    error_msg = str(e)
                    if self._is_rate_limit_error(error_msg):
                        cooldown_seconds = 900 if provider_name == 'yfinance' else 240
                        provider.mark_rate_limited(cooldown_seconds=cooldown_seconds, error=error_msg)
                        logger.warning(f"⚠️ {provider.name} rate limited for quotes, trying next provider")
                    else:
                        provider.record_failure(error_msg)
                    continue

            if stale_quote:
                logger.warning(f"⚠️ Serving stale quote for {symbol} (all providers failed)")
                return stale_quote

            logger.error(f"❌ All providers failed for {symbol}")
            return None
        finally:
            lock.release()
    
    def _get_quote_from_provider(self, provider_name: str, symbol: str, exchange: str) -> Optional[Dict]:
        """Get quote from specific provider"""
        try:
            if provider_name == 'smartapi_1' and self.smartapi_1:
                return self._get_smartapi_quote(self.smartapi_1, symbol, exchange)

            elif provider_name == 'smartapi_2' and self.smartapi_2:
                return self._get_smartapi_quote(self.smartapi_2, symbol, exchange)

            elif provider_name == 'dhan' and self.dhan_provider:
                return self.dhan_provider.get_quote(symbol, exchange)

            elif provider_name == 'yfinance':
                return self._get_yfinance_quote(symbol)

        except Exception as e:
            logger.debug(f"{provider_name} quote failed for {symbol}: {e}")

        return None

    def get_analysis(self, symbol: str, exchange: str = "NSE") -> Optional[Dict]:
        """
        Get technical analysis with automatic provider fallback.
        Priority: SmartAPI #1 -> SmartAPI #2 -> yfinance
        """
        symbol = self._normalize_symbol(symbol, exchange)
        cache_key = f"{exchange}:{symbol}"
        now = datetime.utcnow()

        stale_analysis = None
        cached = self.analysis_cache.get(cache_key)
        if cached:
            age_seconds = (now - cached["timestamp"]).total_seconds()
            if age_seconds <= self.analysis_cache_ttl_seconds:
                return cached["analysis"]
            if age_seconds <= self.analysis_stale_ttl_seconds:
                stale_analysis = cached["analysis"]

        lock = self._get_analysis_lock(cache_key)
        if not lock.acquire(timeout=1.5):
            cached_after = self.analysis_cache.get(cache_key)
            if cached_after:
                age_seconds = (datetime.utcnow() - cached_after["timestamp"]).total_seconds()
                if age_seconds <= self.analysis_stale_ttl_seconds:
                    return cached_after["analysis"]
            return stale_analysis

        try:
            now = datetime.utcnow()
            cached = self.analysis_cache.get(cache_key)
            if cached:
                age_seconds = (now - cached["timestamp"]).total_seconds()
                if age_seconds <= self.analysis_cache_ttl_seconds:
                    return cached["analysis"]
                if age_seconds <= self.analysis_stale_ttl_seconds:
                    stale_analysis = cached["analysis"]

            provider_order = ['smartapi_1', 'smartapi_2', 'yfinance']

            for provider_name in provider_order:
                provider = self.providers[provider_name]

                # Keep analysis-specific cooldown separate from quote path.
                if self._is_analysis_provider_cooling_down(provider_name):
                    continue

                # For SmartAPI analysis, only require connection (don't block due quote cooldown).
                if provider_name.startswith('smartapi'):
                    if not provider.connected:
                        continue
                else:
                    if not provider.can_use():
                        continue

                try:
                    analysis = self._get_analysis_from_provider(provider_name, symbol, exchange)
                    if analysis:
                        provider.mark_success()
                        analysis.setdefault("symbol", symbol)
                        analysis.setdefault("analysis_source", provider_name)
                        self.analysis_cache[cache_key] = {
                            "analysis": analysis,
                            "timestamp": datetime.utcnow(),
                        }
                        return analysis

                except Exception as e:
                    error_msg = str(e)
                    if self._is_rate_limit_error(error_msg):
                        cooldown_seconds = self._analysis_rate_limit_cooldown_seconds
                        if provider_name == 'yfinance':
                            cooldown_seconds *= 2
                        self._analysis_provider_cooldown_until[provider_name] = datetime.utcnow() + timedelta(seconds=cooldown_seconds)
                        logger.warning(
                            f"⚠️ {provider.name} analysis cooldown {cooldown_seconds}s due to rate-limit: {error_msg}"
                        )
                        if provider_name == 'yfinance':
                            provider.mark_rate_limited(cooldown_seconds=min(900, cooldown_seconds), error=error_msg)
                    else:
                        provider.record_failure(error_msg)
                    continue

            if stale_analysis:
                logger.warning(f"⚠️ Serving stale analysis for {symbol} (all providers failed)")
                return stale_analysis

            logger.error(f"❌ All providers failed analysis for {symbol}")
            return None
        finally:
            lock.release()

    def _get_analysis_from_provider(self, provider_name: str, symbol: str, exchange: str) -> Optional[Dict]:
        """Get technical analysis from a specific provider."""
        logger.debug(f"📊 Getting analysis for {symbol} from {provider_name}")

        if provider_name in ('smartapi_1', 'smartapi_2'):
            if not (self.smartapi_1 or self.smartapi_2):
                return None
            # Use the daily candle cache + live WebSocket LTP (zero REST calls during market hours)
            candles = self._get_candles_for_analysis(symbol, exchange)
            logger.debug(f"  → Got {len(candles) if candles else 0} candles for {symbol} (cache+ws)")
            if candles and len(candles) >= 5:
                return self._build_analysis_from_candles(symbol, candles, source='smartapi_1')

        elif provider_name == 'yfinance':
            logger.debug(f"  → Fetching yfinance analysis for {symbol}")
            analysis = self._get_yfinance_analysis(symbol)
            if analysis and not analysis.get("error"):
                return analysis

        logger.debug(f"  ❌ No analysis available from {provider_name} for {symbol}")
        return None
    
    def _get_smartapi_quote(self, smart_api, symbol: str, exchange: str) -> Optional[Dict]:
        """Get quote from SmartAPI - tries WebSocket first, then REST API"""
        try:
            # First, resolve symbol to token for both WebSocket and REST
            from app.core.symbol_token import get_token_manager

            # Determine which account this instance belongs to (Bug 2 fix)
            account_id = "1" if smart_api is self.smartapi_1 else "2"
            token_manager = get_token_manager(smart_api.smart_api, account_id=account_id)
            exch = "NSE" if exchange == "NSE" else "BSE"
            token = token_manager.get_token(symbol, exch)

            # Fallback token resolution with account #1 when current account is degraded (e.g. AB2000)
            if not token and self.smartapi_1 and getattr(self.smartapi_1, 'smart_api', None):
                try:
                    primary_tm = get_token_manager(self.smartapi_1.smart_api, account_id="1")
                    token = primary_tm.get_token(symbol, exch)
                    if token:
                        logger.info(f"🔁 Token fallback via SmartAPI #1 worked for {symbol}: {token}")
                except Exception as fallback_err:
                    logger.debug(f"Token fallback via SmartAPI #1 failed for {symbol}: {fallback_err}")
            
            if not token:
                logger.debug(f"SmartAPI token missing for {symbol}")
                return None
            
            # Try WebSocket first (no rate limit!) - only during market hours
            if self._is_market_hours():
                from app.core.smart_websocket import get_all_websockets
                import time
                
                ws_instances = get_all_websockets()
                ws_used = False
                for account_id, ws in ws_instances.items():
                    # Check if WebSocket is actually connected and stable
                    if ws.is_connected and ws.ws is not None:
                        try:
                            # Subscribe to the token first to get real-time data
                            # Use NSE_CM = 1 for NSE, BSE_CM = 3 for BSE
                            exchange_type = 1 if exch == "NSE" else 3
                            if token not in ws.subscribed_tokens:
                                ws.subscribe([token], exchange=exchange_type, mode=ws.QUOTE_MODE)
                            
                            # Poll for data with retries (improved reliability)
                            # WebSocket may take a moment to send data after subscription
                            ws_quote = None
                            for attempt in range(3):  # Bug 5 fix: 3 attempts, 0.15s each = 0.45s max
                                time.sleep(0.15)
                                ws_quote = ws.get_quote(token)
                                if ws_quote and ws_quote.get('ltp') is not None:
                                    break
                            
                            if ws_quote and ws_quote.get('ltp') is not None:
                                logger.info(f"📡 WebSocket quote for {symbol}: ₹{ws_quote['ltp']} (token={token}, account={account_id})")
                                ws_used = True
                                return {
                                    "symbol": symbol,
                                    "ltp": ws_quote.get('ltp'),
                                    "close": ws_quote.get('close'),
                                    "volume": ws_quote.get('volume'),
                                    "high": ws_quote.get('high'),
                                    "low": ws_quote.get('low'),
                                    "open": ws_quote.get('open'),
                                    "source": "websocket"
                                }
                            else:
                                logger.debug(f"⚠️ WebSocket no data for {symbol} (token={token}) after 0.8s")
                        except Exception as ws_err:
                            logger.warning(f"⚠️ WebSocket error for {symbol}: {ws_err}")
                            # Continue to try other WebSocket or fall back to REST
                            continue
                    else:
                        logger.debug(f"⚠️ WebSocket for account {account_id} not connected (is_connected={ws.is_connected})")
                
                if not ws_used:
                    logger.debug(f"⚠️ No working WebSocket for {symbol}, handing off to Dhan")
                    # During market hours: return None so Dhan handles the quote.
                    # This keeps SmartAPI REST capacity reserved for candle/analysis calls.
                    return None

            # Outside market hours — WebSocket is inactive, use REST ltpData for reference price
            logger.debug(f"🌙 Market closed: using REST ltpData for {symbol}")

            import time
            time.sleep(0.2)

            quote = smart_api.smart_api.ltpData(
                exchange=exch,
                tradingsymbol=symbol,
                symboltoken=token
            )

            if quote and quote.get('status') == True and quote.get('data'):
                data = quote['data']
                return {
                    "symbol": symbol,
                    "ltp": float(data.get('ltp', 0)),
                    "close": float(data.get('close', 0) or data.get('prevClose', 0)),
                    "volume": int(data.get('volume', 0) or data.get('totTradedQty', 0)),
                    "high": float(data.get('high', 0)),
                    "low": float(data.get('low', 0)),
                    "open": float(data.get('open', 0)),
                    "source": "rest"
                }

        except Exception as e:
            logger.warning(f"⚠️ SmartAPI quote failed for {symbol}: {e}")
            raise Exception(f"SmartAPI quote error: {e}")

        return None

    def _get_smartapi_candles(
        self,
        smart_api,
        symbol: str,
        exchange: str = "NSE",
        days: int = 30,
        provider_name: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch historical candles from SmartAPI and normalize to OHLCV list."""
        try:
            from app.core.symbol_token import get_token_manager

            if not smart_api or not getattr(smart_api, 'smart_api', None):
                logger.debug(f"SmartAPI candles: No smart_api instance for {symbol}")
                return []

            # Bug 2 fix: use per-account token manager
            account_id = "1" if smart_api is self.smartapi_1 else "2"
            token_manager = get_token_manager(smart_api.smart_api, account_id=account_id)
            token = token_manager.get_token(symbol, exchange)
            # Fallback token resolution with account #1 if current account lookup fails
            if not token and self.smartapi_1 and getattr(self.smartapi_1, 'smart_api', None):
                try:
                    primary_tm = get_token_manager(self.smartapi_1.smart_api, account_id="1")
                    token = primary_tm.get_token(symbol, exchange)
                    if token:
                        logger.info(f"🔁 Candle token fallback via SmartAPI #1 worked for {symbol}: {token}")
                except Exception as fallback_err:
                    logger.debug(f"Candle token fallback via SmartAPI #1 failed for {symbol}: {fallback_err}")
            if not token:
                logger.warning(f"⚠️ SmartAPI candles: No token found for {symbol} on {exchange}")
                return []

            # Bug 3 fix: use a separate rate-limit key for candles so that a quote
            # rate-limit on "smartapi_1" does NOT block candle fetches for analysis.
            pname = provider_name or getattr(smart_api, 'client_code', 'unknown')
            provider_key = pname  # kept for backward compat
            candle_rl_key = f"{pname}:candle"  # separate cooldown namespace
            candle_cache_key = f"{provider_key}:{exchange}:{symbol}:{days}"

            cached_candles = self.candle_cache.get(candle_cache_key)
            if cached_candles:
                age_seconds = (datetime.utcnow() - cached_candles["timestamp"]).total_seconds()
                if age_seconds <= self.candle_cache_ttl_seconds:
                    return cached_candles["candles"]
                if age_seconds <= self.candle_cache_stale_ttl_seconds:
                    # Keep stale around as emergency fallback during active rate-limits.
                    stale_candles = cached_candles["candles"]
                else:
                    stale_candles = []
            else:
                stale_candles = []

            last_rl = self._last_rate_limit.get(candle_rl_key)
            if last_rl and (datetime.utcnow() - last_rl).total_seconds() < self._rate_limit_cooldown_seconds:
                logger.debug(f"⏳ Skipping SmartAPI candles for {symbol}: candle cooldown active")
                return stale_candles

            lock_key = f"{provider_key}:{exchange}:{symbol}:{days}"
            lock = self._get_candle_lock(lock_key)
            if not lock.acquire(timeout=2.0):
                logger.debug(f"⏳ Candle fetch lock busy for {symbol}, skipping duplicate request")
                return stale_candles
            try:
                cached_candles = self.candle_cache.get(candle_cache_key)
                if cached_candles:
                    age_seconds = (datetime.utcnow() - cached_candles["timestamp"]).total_seconds()
                    if age_seconds <= self.candle_cache_ttl_seconds:
                        return cached_candles["candles"]

                logger.debug(f"SmartAPI candles: Found token {token} for {symbol}")

                # Use IST time instead of UTC for SmartAPI
                now_ist = self._get_ist_time()

                # Try with requested window first, then a shorter one to reduce payload pressure.
                request_windows = [days, max(12, int(days * 0.65))]
                seen_windows = set()
                for window_days in request_windows:
                    if window_days in seen_windows:
                        continue
                    seen_windows.add(window_days)

                    # Throttle: avoid AB1004 by sleeping before the retry attempt
                    if len(seen_windows) > 1:
                        time.sleep(0.6)  # 600ms between candle requests to stay under rate limit

                    # SmartAPI ONE_DAY candles only cover *completed* trading sessions.
                    # Requesting today's date as todate during market hours causes AB1012
                    # ("To datetime can't be greater than current datetime").
                    # Fix: use the previous trading day's 15:30 as todate ceiling while
                    # the market is open; switch to today's 15:30 once it has closed.
                    market_close_today = now_ist.replace(hour=15, minute=30, second=0, microsecond=0)
                    if now_ist >= market_close_today:
                        # Market has closed — today's candle is complete
                        to_dt = market_close_today
                    else:
                        # Market still open — use previous trading day's close
                        prev = now_ist - timedelta(days=1)
                        # Skip back over weekends so we always land on a weekday
                        while prev.weekday() >= 5:  # 5=Sat, 6=Sun
                            prev -= timedelta(days=1)
                        to_dt = prev.replace(hour=15, minute=30, second=0, microsecond=0)
                    from_dt = to_dt - timedelta(days=window_days)

                    params = {
                        "exchange": exchange,
                        "symboltoken": str(token),
                        "interval": "ONE_DAY",
                        "fromdate": from_dt.strftime("%Y-%m-%d %H:%M"),
                        "todate": to_dt.strftime("%Y-%m-%d %H:%M"),
                    }

                    logger.info(
                        f"📊 SmartAPI getCandleData for {symbol} (token={token}): "
                        f"{params['fromdate']} to {params['todate']}"
                    )

                    raw = smart_api.smart_api.getCandleData(params)

                    if isinstance(raw, dict) and raw.get('status') is False:
                        error_msg = raw.get('message', '')
                        if self._is_rate_limit_error(error_msg):
                            # Bug 3 fix: record rate limit under the candle-specific key
                            self._last_rate_limit[candle_rl_key] = datetime.utcnow()
                            logger.warning(f"⚠️ SmartAPI rate limited for {symbol}: {error_msg}")
                            raise Exception(f"SmartAPI rate limited: {error_msg}")
                        logger.warning(f"⚠️ SmartAPI candles failed for {symbol}: {error_msg}")
                        continue

                    payload = raw.get('data') if isinstance(raw, dict) else raw
                    candles = self._normalize_candles(payload)
                    if candles:
                        self.candle_cache[candle_cache_key] = {
                            "candles": candles,
                            "timestamp": datetime.utcnow(),
                        }
                        logger.info(f"✅ SmartAPI: Got {len(candles)} candles for {symbol}")
                        return candles

                logger.warning(f"⚠️ SmartAPI: No candles returned for {symbol}")
                return stale_candles
            finally:
                lock.release()
        except Exception as e:
            if 'rate limited' in str(e).lower():
                raise  # Re-raise rate limit errors for proper handling
            logger.warning(f"⚠️ SmartAPI candles exception for {symbol}: {e}")
            return []

    def _normalize_candles(self, raw: Any) -> List[Dict[str, float]]:
        """Normalize candles from providers into [{'open','high','low','close','volume'}]."""
        if not raw:
            return []

        normalized: List[Dict[str, float]] = []

        try:
            # SmartAPI style: [[ts, open, high, low, close, volume], ...]
            if isinstance(raw, list) and raw and isinstance(raw[0], (list, tuple)):
                for row in raw:
                    if len(row) < 5:
                        continue
                    normalized.append({
                        'open': float(row[1]),
                        'high': float(row[2]),
                        'low': float(row[3]),
                        'close': float(row[4]),
                        'volume': float(row[5]) if len(row) > 5 and row[5] is not None else 0.0,
                    })
                return normalized

            # Shoonya/dict style
            if isinstance(raw, list) and raw and isinstance(raw[0], dict):
                for row in raw:
                    o = row.get('open', row.get('o'))
                    h = row.get('high', row.get('h'))
                    l = row.get('low', row.get('l'))
                    c = row.get('close', row.get('c', row.get('intc')))
                    v = row.get('volume', row.get('v', 0))
                    if o is None or h is None or l is None or c is None:
                        continue
                    normalized.append({
                        'open': float(o),
                        'high': float(h),
                        'low': float(l),
                        'close': float(c),
                        'volume': float(v) if v is not None else 0.0,
                    })
                return normalized
        except Exception:
            return []

        return []

    def _build_analysis_from_candles(self, symbol: str, candles: List[Dict[str, float]], source: str) -> Optional[Dict]:
        """Build analysis metrics from normalized candles."""
        if not candles or len(candles) < 5:
            logger.debug(f"Analysis: Not enough candles for {symbol} (got {len(candles) if candles else 0})")
            return None

        closes = [c['close'] for c in candles if c.get('close') is not None]
        # Fix: Filter out None volumes explicitly to prevent comparison errors
        volumes = [c.get('volume') for c in candles if c.get('volume') is not None]

        if len(closes) < 5:
            logger.debug(f"Analysis: Not enough close values for {symbol}")
            return None

        # Use 0.0 as fallback if no valid volumes
        if not volumes:
            volumes = [0.0]

        last_close = float(closes[-1])
        prev_close = float(closes[-2]) if len(closes) >= 2 else last_close
        curr_vol = float(volumes[-1]) if volumes else 0.0

        recent_vols = volumes[-10:] if len(volumes) >= 10 else volumes
        vol_avg_10 = (sum(recent_vols) / len(recent_vols)) if recent_vols else 0.0

        # Safe comparisons with proper None handling
        if vol_avg_10 and vol_avg_10 > 0 and curr_vol is not None and curr_vol > 0:
            if curr_vol > (vol_avg_10 * 2):
                vol_status = "Volume Explosion! (2x Average)"
            elif curr_vol > (vol_avg_10 * 1.5):
                vol_status = "High Volume (1.5x Average)"
            elif curr_vol < (vol_avg_10 * 0.5):
                vol_status = "Low Volume"
            else:
                vol_status = "Average Volume"
        else:
            vol_status = "Average Volume"

        ma_window = closes[-20:] if len(closes) >= 20 else closes
        ma_20 = sum(ma_window) / len(ma_window)
        trend = "BULLISH" if last_close > ma_20 else "BEARISH"

        change_pct = ((last_close - prev_close) / prev_close * 100) if prev_close else 0.0

        logger.debug(f"Analysis for {symbol}: price={last_close:.2f}, change={change_pct:.2f}%, trend={trend}, source={source}")

        return {
            "symbol": symbol,
            "price": round(last_close, 2),
            "change_percent": round(change_pct, 2),
            "volume": int(curr_vol),
            "avg_volume": int(vol_avg_10) if vol_avg_10 else 0,
            "vol_status": vol_status,
            "trend": trend,
            "ma_20": round(ma_20, 2),
            "analysis_source": source,
        }
    
    def _get_yfinance_quote(self, symbol: str) -> Optional[Dict]:
        """Get quote from yfinance (fallback)"""
        try:
            import yfinance as yf
            
            yf_symbol = f"{symbol}.NS"
            ticker = yf.Ticker(yf_symbol)

            # Prefer lower-pressure daily endpoint (more resilient than frequent 1m pulls).
            daily_data = ticker.history(period="7d", interval="1d", auto_adjust=False, actions=False)
            if daily_data.empty:
                return None

            last_day = daily_data.iloc[-1]
            prev_close = float(last_day["Open"])
            if len(daily_data) >= 2:
                prev_close = float(daily_data.iloc[-2]["Close"])

            ltp = float(last_day["Close"])
            try:
                fi = getattr(ticker, "fast_info", None) or {}
                last_price = fi.get("lastPrice")
                if last_price is not None:
                    ltp = float(last_price)
            except Exception:
                pass

            return {
                "symbol": symbol,
                "ltp": round(ltp, 2),
                "volume": int(float(last_day.get("Volume", 0) or 0)),
                "close": round(prev_close, 2),
                "high": round(float(last_day["High"]), 2),
                "low": round(float(last_day["Low"]), 2),
                "open": round(float(last_day["Open"]), 2),
                "source": "yfinance",
            }
        except Exception as e:
            logger.debug(f"yfinance quote failed for {symbol}: {e}")
            
        return None
    
    def get_available_providers(self) -> List[str]:
        """Get list of currently available providers"""
        available = []
        for name, provider in self.providers.items():
            if provider.can_use():
                available.append(name)
        return available
    
    def get_provider_stats(self) -> Dict:
        """Get statistics for all providers"""
        stats = {}
        for name, provider in self.providers.items():
            stats[name] = {
                'connected': provider.connected,
                'rate_limited': provider.rate_limited,
                'failures': provider.failures,
                'consecutive_successes': provider.consecutive_successes,
                'last_error': provider.last_error,
                'last_success_at': provider.last_success_at.isoformat() if provider.last_success_at else None,
                'cooldown_until': provider.cooldown_until.isoformat() if provider.cooldown_until else None,
                'analysis_cooldown_until': (
                    self._analysis_provider_cooldown_until.get(name).isoformat()
                    if self._analysis_provider_cooldown_until.get(name)
                    else None
                ),
            }
        return stats
    
    def get_historical_data(self, symbol: str, period: str = "1mo", exchange: str = "NSE") -> list:
        """
        Fetch historical data.
        During market hours: yfinance only (to save SmartAPI for live quotes)
        Post market hours: SmartAPI REST API → yfinance (fallback)
        
        Args:
            symbol: Stock symbol (e.g., "SBIN", "TCS")
            period: Time period (1d, 5d, 1mo, 3mo, 6mo, 1y, 2y, 5y, max)
            exchange: Exchange (NSE, BSE)
        """
        symbol = self._normalize_symbol(symbol, exchange)
        is_market_hours = self._is_market_hours()
        
        # Convert period to days for SmartAPI
        period_days = {
            "1d": 2,
            "5d": 6,
            "1mo": 30,
            "3mo": 90,
            "6mo": 180,
            "1y": 365,
            "2y": 730,
            "5y": 1825,
            "max": 1825
        }
        days = period_days.get(period, 30)
        
        # Bug 4 fix: SmartAPI REST is independent of WebSocket — it does NOT compete
        # with live quotes. Always try SmartAPI REST first; only fall back to yfinance
        # if SmartAPI is unavailable or rate-limited.
        smart_api = self.smartapi_1 or self.smartapi_2
        if smart_api:
            try:
                candles = self._get_smartapi_candles(smart_api, symbol, exchange=exchange, days=days)
                if candles and len(candles) > 0:
                    src = "market hours" if is_market_hours else "post market"
                    logger.info(f"📊 Historical data for {symbol} from SmartAPI REST ({len(candles)} candles, {src})")
                    return candles
            except Exception as e:
                logger.debug(f"SmartAPI historical data failed for {symbol}: {e}")

        # Fallback to yfinance
        logger.info(f"📋 Historical data for {symbol}: falling back to yfinance")
        return self._get_yfinance_historical(symbol, period)
    
    def _get_yfinance_historical(self, symbol: str, period: str) -> list:
        """Get historical data from yfinance"""
        try:
            import yfinance as yf
            yf_symbol = f"{symbol}.NS"
            ticker = yf.Ticker(yf_symbol)
            hist = ticker.history(period=period)
            
            if hist.empty:
                return []
            
            results = []
            for date, row in hist.iterrows():
                results.append({
                    "date": date.strftime("%Y-%m-%d"),
                    "open": float(row["Open"]),
                    "high": float(row["High"]),
                    "low": float(row["Low"]),
                    "close": float(row["Close"]),
                    "volume": int(row["Volume"])
                })
            logger.info(f"📊 Historical data for {symbol} from yfinance ({len(results)} candles)")
            return results
        except Exception as e:
            logger.debug(f"yfinance historical data failed for {symbol}: {e}")
            return []
    
    def _get_yfinance_fundamentals(self, symbol: str) -> Optional[Dict]:
        """Fetch fundamentals using yfinance"""
        try:
            import yfinance as yf
            yf_symbol = f"{symbol}.NS"
            ticker = yf.Ticker(yf_symbol)
            info = ticker.info
            
            return {
                "symbol": symbol,
                "market_cap": info.get("marketCap"),
                "pe_ratio": info.get("trailingPE"),
                "pb_ratio": info.get("priceToBook"),
                "roe": info.get("returnOnEquity"),
                "book_value": info.get("bookValue"),
                "dividend_yield": info.get("dividendYield"),
                "sector": info.get("sector"),
            }
        except Exception as e:
            logger.debug(f"Fundamentals fetch failed for {symbol}: {e}")
            return None
    
    def _get_yfinance_analysis(self, symbol: str) -> Optional[Dict]:
        """Fetch technical analysis using yfinance (with 24h cache for fundamentals)."""
        # 24h cache — fundamentals change at most quarterly, daily TTL is safe
        cache_key = f"yf_analysis:{symbol}"
        cached = self._yf_analysis_cache.get(cache_key)
        if cached:
            age = (datetime.utcnow() - cached["ts"]).total_seconds()
            if age < 86400:  # 24 hours
                return cached["data"]

        try:
            import yfinance as yf
            
            yf_symbol = f"{symbol}.NS"
            ticker = yf.Ticker(yf_symbol)
            hist = ticker.history(period="3mo", interval="1d", auto_adjust=False, actions=False)
            
            if hist.empty or len(hist) < 5:
                return None

            candles = []
            for _, row in hist.iterrows():
                candles.append({
                    'open': float(row['Open']),
                    'high': float(row['High']),
                    'low': float(row['Low']),
                    'close': float(row['Close']),
                    'volume': float(row['Volume']),
                })

            return self._build_analysis_from_candles(symbol, candles, source='yfinance')
        except Exception as e:
            logger.debug(f"Analysis fetch failed for {symbol}: {e}")
            # Lightweight retry once for transient yfinance response errors.
            try:
                time.sleep(0.2)
                import yfinance as yf
                hist = yf.Ticker(f"{symbol}.NS").history(period="2mo", interval="1d", auto_adjust=False, actions=False)
                if hist.empty or len(hist) < 5:
                    return None
                candles = []
                for _, row in hist.iterrows():
                    candles.append({
                        'open': float(row['Open']),
                        'high': float(row['High']),
                        'low': float(row['Low']),
                        'close': float(row['Close']),
                        'volume': float(row['Volume']),
                    })
                return self._build_analysis_from_candles(symbol, candles, source='yfinance')
            except Exception:
                return None
