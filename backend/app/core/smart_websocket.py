"""
SmartAPI WebSocket V2 Service
Provides real-time market data using SmartAPI WebSocket V2 feed
This bypasses REST API rate limits for live quotes
"""
import logging
import json
import threading
import time
from typing import Dict, Optional, Callable, List, Any
from datetime import datetime
try:
    from zoneinfo import ZoneInfo
except ImportError:
    from backports.zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)


class SmartWebSocketV2Manager:
    """
    SmartAPI WebSocket V2 connection manager for real-time market data.
    Uses the official SmartWebSocketV2 class from SmartAPI Python library.
    """
    
    # Exchange Types
    NSE_CM = 1    # NSE Cash Market
    NSE_FO = 2    # NSE F&O
    BSE_CM = 3    # BSE Cash Market
    BSE_FO = 4    # BSE F&O
    MCX_FO = 5    # MCX F&O
    
    # Subscription Modes
    LTP_MODE = 1      # Last Traded Price only
    QUOTE_MODE = 2    # Quote (LTP, Open, High, Low, Close, Volume)
    SNAP_QUOTE = 3    # Snap Quote (Full depth)
    
    def __init__(self, auth_token: str, api_key: str, client_code: str, feed_token: str, account_id: str = "1"):
        """
        Initialize SmartAPI WebSocket V2
        
        Args:
            auth_token: JWT token from login API
            api_key: API Key from SmartAPI account
            client_code: Client code/User ID
            feed_token: Feed token from getfeedToken API
            account_id: Account identifier for logging
        """
        self.auth_token = auth_token
        self.api_key = api_key
        self.client_code = client_code
        self.feed_token = feed_token
        self.account_id = account_id
        
        self.ws: Optional[Any] = None
        self.is_connected = False
        self.is_running = False
        self._reconnect_requested = False  # Signal the manager thread to reconnect
        
        # Quote cache
        self.quotes_cache: Dict[str, Dict] = {}
        self.cache_ttl = 15  # seconds (increased from 5s)
        
        # Subscriptions
        self.subscribed_tokens: set = set()
        self._ws_thread: Optional[threading.Thread] = None  # The active ws.connect() thread
        self._manager_thread: Optional[threading.Thread] = None  # Reconnect manager
        
        # Callbacks
        self._on_quote_callbacks: List[Callable] = []
        
    def _get_ist_time(self):
        """Get current time in IST"""
        utc_now = datetime.now(ZoneInfo('UTC'))
        ist = utc_now.astimezone(ZoneInfo('Asia/Kolkata'))
        return ist
    
    def _is_market_hours(self) -> bool:
        """Check if current time is within market hours"""
        now = self._get_ist_time()
        is_weekend = now.weekday() >= 5
        
        market_start = now.replace(hour=9, minute=15, second=0, microsecond=0)
        market_end = now.replace(hour=15, minute=30, second=0, microsecond=0)
        
        return market_start <= now <= market_end and not is_weekend
    
    def connect(self) -> bool:
        """
        Establish WebSocket V2 connection
        
        Returns:
            bool: True if connection successful
        """
        try:
            if not all([self.auth_token, self.api_key, self.client_code, self.feed_token]):
                logger.error(f"❌ SmartAPI #{self.account_id}: Missing required tokens for WebSocket")
                return False
            
            logger.info(f"📡 SmartAPI #{self.account_id}: Connecting to WebSocket V2...")
            
            # Import SmartWebSocketV2
            from SmartApi.smartWebSocketV2 import SmartWebSocketV2
            
            # Create WebSocket instance with better retry settings
            self.ws = SmartWebSocketV2(
                auth_token=self.auth_token,
                api_key=self.api_key,
                client_code=self.client_code,
                feed_token=self.feed_token,
                max_retry_attempt=5,
                retry_strategy=1,  # Exponential backoff
                retry_delay=5
            )
            
            # Assign callbacks
            self.ws.on_open = self._on_open
            self.ws.on_close = self._on_close
            self.ws.on_error = self._on_error
            self.ws.on_data = self._on_data
            
            # Start connection manager thread (single long-running daemon)
            self.is_running = True
            self._manager_thread = threading.Thread(
                target=self._connection_manager,
                daemon=True,
                name=f"SmartWSMgr-{self.account_id}"
            )
            self._manager_thread.start()
            
            # Wait for connection (max 15 seconds)
            for i in range(30):
                time.sleep(0.5)
                if self.is_connected:
                    logger.info(f"✅ SmartAPI #{self.account_id}: WebSocket V2 connected successfully")
                    return True
                # Log progress every 5 seconds
                if i % 10 == 0:
                    logger.debug(f"📡 SmartAPI #{self.account_id}: Waiting for connection... ({i/2}s)")
            
            # Even if not immediately connected, the manager thread will keep trying
            logger.info(f"⚠️ SmartAPI #{self.account_id}: WebSocket manager started, will connect asynchronously")
            return True
                
        except ImportError as e:
            logger.error(f"❌ SmartAPI #{self.account_id}: SmartWebSocketV2 not available: {e}")
            return False
        except Exception as e:
            logger.error(f"❌ SmartAPI #{self.account_id}: WebSocket connection error: {e}")
            import traceback
            logger.error(traceback.format_exc())
            return False
    
    def _connection_manager(self):
        """Single long-running daemon thread: starts the ws.connect() call and
        re-initiates it after each disconnect while is_running is True.
        This replaces the old pattern of spawning new sibling threads on every
        close, which caused unbounded thread growth."""
        while self.is_running:
            try:
                if self.ws:
                    self.ws.connect()  # Blocks until disconnected
            except Exception as e:
                logger.error(f"❌ SmartAPI #{self.account_id}: WebSocket run error: {e}")
            self.is_connected = False
            if self.is_running:
                logger.info(f"🔄 SmartAPI #{self.account_id}: Reconnecting in 5 seconds...")
                time.sleep(5)
                # Re-create the ws object for a clean reconnect
                try:
                    self._reinitialize_ws()
                except Exception as reinit_err:
                    logger.warning(f"⚠️ SmartAPI #{self.account_id}: Re-init failed: {reinit_err}")

    def _reinitialize_ws(self):
        """Re-create the SmartWebSocketV2 instance for a clean reconnect."""
        from SmartApi.smartWebSocketV2 import SmartWebSocketV2
        self.ws = SmartWebSocketV2(
            auth_token=self.auth_token,
            api_key=self.api_key,
            client_code=self.client_code,
            feed_token=self.feed_token,
            max_retry_attempt=5,
            retry_strategy=1,
            retry_delay=5
        )
        self.ws.on_open = self._on_open
        self.ws.on_close = self._on_close
        self.ws.on_error = self._on_error
        self.ws.on_data = self._on_data
    
    def _on_open(self, wsapp):
        """Callback when WebSocket opens"""
        logger.info(f"✅ SmartAPI #{self.account_id}: WebSocket V2 opened")
        self.is_connected = True
        
        # Resubscribe to previous tokens
        if self.subscribed_tokens:
            time.sleep(1)  # Wait for connection to stabilize
            self._resubscribe()
    
    def _on_close(self, wsapp):
        """Callback when WebSocket closes.
        The _connection_manager loop handles reconnect — no new threads needed here."""
        logger.warning(f"⚠️ SmartAPI #{self.account_id}: WebSocket V2 closed")
        self.is_connected = False
        # _connection_manager will see ws.connect() return and loop to reconnect
    
    def _on_error(self, wsapp, error):
        """Callback when WebSocket has an error"""
        logger.error(f"❌ SmartAPI #{self.account_id}: WebSocket error: {error}")
        self.is_connected = False
    
    def _on_data(self, wsapp, data):
        """Callback for incoming data"""
        try:
            if not data:
                return
            
            # Handle different subscription modes
            subscription_mode = data.get('subscription_mode')
            
            if subscription_mode is None:
                # Control message
                return
            
            # Parse based on mode
            if subscription_mode == self.LTP_MODE:
                self._parse_ltp_data(data)
            elif subscription_mode == self.QUOTE_MODE:
                self._parse_quote_data(data)
            elif subscription_mode == self.SNAP_QUOTE:
                self._parse_snap_quote_data(data)
                
        except Exception as e:
            logger.debug(f"SmartAPI #{self.account_id}: Data parse error: {e}")
    
    def _parse_ltp_data(self, data: Dict):
        """Parse LTP (Last Traded Price) data"""
        try:
            token = data.get('token')
            if not token:
                return
            
            ltp = data.get('last_traded_price')
            if ltp is not None:
                ltp = float(ltp) / 100.0  # SmartAPI sends price in paise
                
            quote = {
                'symbol_token': token,
                'ltp': ltp,
                'timestamp': time.time()
            }
            
            self._update_cache(token, quote)
            
        except Exception as e:
            logger.debug(f"LTP parse error: {e}")
    
    def _parse_quote_data(self, data: Dict):
        """Parse Quote data (LTP, Open, High, Low, Close, Volume)"""
        try:
            token = data.get('token')
            if not token:
                return
            
            quote = {
                'symbol_token': token,
                'ltp': float(data.get('last_traded_price', 0)) / 100.0 if data.get('last_traded_price') else None,
                'open': float(data.get('open', 0)) / 100.0 if data.get('open') else None,
                'high': float(data.get('high', 0)) / 100.0 if data.get('high') else None,
                'low': float(data.get('low', 0)) / 100.0 if data.get('low') else None,
                'close': float(data.get('close', 0)) / 100.0 if data.get('close') else None,
                'volume': int(data.get('volume_trade_for_the_day', 0) or 0),
                'timestamp': time.time()
            }
            
            self._update_cache(token, quote)
            
            # Notify callbacks
            for callback in self._on_quote_callbacks:
                try:
                    callback(token, quote)
                except Exception as e:
                    logger.debug(f"Callback error: {e}")
                    
        except Exception as e:
            logger.debug(f"Quote parse error: {e}")
    
    def _parse_snap_quote_data(self, data: Dict):
        """Parse Snap Quote data (full depth)"""
        # For now, treat as quote
        self._parse_quote_data(data)
    
    def _update_cache(self, token: str, quote: Dict):
        """Update the quotes cache"""
        self.quotes_cache[token] = quote
    
    def _resubscribe(self):
        """Resubscribe to previously subscribed tokens"""
        if not self.subscribed_tokens:
            return
        
        try:
            # Group tokens by exchange
            tokens_by_exchange: Dict[int, List[str]] = {}
            
            for token in self.subscribed_tokens:
                # Default to NSE CM
                exchange = self.NSE_CM
                if exchange not in tokens_by_exchange:
                    tokens_by_exchange[exchange] = []
                tokens_by_exchange[exchange].append(token)
            
            # Subscribe for each exchange
            for exchange, tokens in tokens_by_exchange.items():
                self._subscribe_internal(exchange, tokens, self.QUOTE_MODE)
                
        except Exception as e:
            logger.error(f"Resubscribe error: {e}")
    
    def _subscribe_internal(self, exchange: int, tokens: List[str], mode: int):
        """Internal subscribe method"""
        try:
            if not self.ws or not self.is_connected:
                logger.warning(f"SmartAPI #{self.account_id}: Cannot subscribe - not connected")
                return
            
            token_list = [
                {
                    "exchangeType": exchange,
                    "tokens": tokens
                }
            ]
            
            correlation_id = f"pystock_{self.account_id}_{int(time.time())}"
            
            self.ws.subscribe(
                correlation_id=correlation_id,
                mode=mode,
                token_list=token_list
            )
            
            logger.info(f"📡 SmartAPI #{self.account_id}: Subscribed to {len(tokens)} tokens on exchange {exchange}")
            
        except Exception as e:
            logger.error(f"SmartAPI #{self.account_id}: Subscribe error: {e}")
    
    def subscribe(self, tokens: List[str], exchange: int = NSE_CM, mode: int = QUOTE_MODE):
        """
        Subscribe to tokens for real-time data
        
        Args:
            tokens: List of symbol tokens (e.g., ["3045", "11536"])
            exchange: Exchange type (NSE_CM=1, NSE_FO=2, BSE_CM=3)
            mode: Subscription mode (LTP_MODE=1, QUOTE_MODE=2, SNAP_QUOTE=3)
        """
        # Add to subscribed tokens set
        for token in tokens:
            self.subscribed_tokens.add(token)
        
        # Subscribe if connected
        if self.is_connected:
            self._subscribe_internal(exchange, tokens, mode)
        else:
            logger.warning(f"SmartAPI #{self.account_id}: Will subscribe when connected")
    
    def subscribe_by_symbols(self, symbols: List[str], exchange: str = "NSE", mode: int = QUOTE_MODE):
        """
        Subscribe to symbols (resolves tokens automatically)
        
        Args:
            symbols: List of stock symbols (e.g., ["SBIN", "TCS"])
            exchange: Exchange (NSE, BSE)
            mode: Subscription mode
        """
        try:
            from app.core.symbol_token import get_token_manager
            from app.core.smart_auth import SmartApiAuth
            
            # This is a bit awkward - we need the smart_api instance
            # For now, we'll handle this in the market_data service
            logger.info(f"SmartAPI #{self.account_id}: Symbol subscription requested for {symbols}")
            
        except Exception as e:
            logger.error(f"Subscribe by symbols error: {e}")
    
    def unsubscribe(self, tokens: List[str], exchange: int = NSE_CM):
        """Unsubscribe from tokens"""
        try:
            if not self.ws or not self.is_connected:
                return
            
            # Remove from subscribed
            for token in tokens:
                self.subscribed_tokens.discard(token)
            
            token_list = [
                {
                    "exchangeType": exchange,
                    "tokens": tokens
                }
            ]
            
            correlation_id = f"pystock_unsub_{self.account_id}_{int(time.time())}"
            
            self.ws.unsubscribe(
                correlation_id=correlation_id,
                token_list=token_list
            )
            
            logger.info(f"📡 SmartAPI #{self.account_id}: Unsubscribed from {len(tokens)} tokens")
            
        except Exception as e:
            logger.error(f"Unsubscribe error: {e}")
    
    def get_quote(self, token: str) -> Optional[Dict]:
        """
        Get quote from WebSocket cache
        
        Args:
            token: Symbol token
            
        Returns:
            dict: Quote data or None if not available
        """
        cached = self.quotes_cache.get(token)
        if not cached:
            return None
        
        # Check TTL
        age = time.time() - cached.get('timestamp', 0)
        if age > self.cache_ttl:
            return None
        
        return cached
    
    def add_quote_callback(self, callback: Callable[[str, Dict], None]):
        """Add a callback for quote updates"""
        self._on_quote_callbacks.append(callback)
    
    def remove_quote_callback(self, callback: Callable):
        """Remove a quote callback"""
        if callback in self._on_quote_callbacks:
            self._on_quote_callbacks.remove(callback)
    
    def disconnect(self):
        """Close WebSocket connection and stop the manager thread."""
        self.is_running = False
        if self.ws:
            try:
                self.ws.close()
            except Exception:
                pass
        # Wait briefly for manager thread to exit cleanly
        if self._manager_thread and self._manager_thread.is_alive():
            self._manager_thread.join(timeout=6)
        logger.info(f"🔌 SmartAPI #{self.account_id}: WebSocket disconnected")
    
    def get_status(self) -> Dict:
        """Get connection status"""
        return {
            'account_id': self.account_id,
            'is_connected': self.is_connected,
            'is_running': self.is_running,
            'subscribed_tokens': len(self.subscribed_tokens),
            'cached_quotes': len(self.quotes_cache),
            'market_hours': self._is_market_hours()
        }


# Global WebSocket instances (one per SmartAPI account)
_ws_instances: Dict[str, SmartWebSocketV2Manager] = {}


def create_websocket(
    auth_token: str, 
    api_key: str, 
    client_code: str, 
    feed_token: str, 
    account_id: str = "1"
) -> SmartWebSocketV2Manager:
    """
    Create a new WebSocket V2 instance for a SmartAPI account
    
    Args:
        auth_token: JWT token from login
        api_key: API Key
        client_code: Client code
        feed_token: Feed token
        account_id: Account identifier
    
    Returns:
        SmartWebSocketV2Manager instance
    """
    ws = SmartWebSocketV2Manager(
        auth_token=auth_token,
        api_key=api_key,
        client_code=client_code,
        feed_token=feed_token,
        account_id=account_id
    )
    _ws_instances[account_id] = ws
    return ws


def get_websocket(account_id: str = "1") -> Optional[SmartWebSocketV2Manager]:
    """Get WebSocket instance for account"""
    return _ws_instances.get(account_id)


def get_all_websockets() -> Dict[str, SmartWebSocketV2Manager]:
    """Get all active WebSocket instances"""
    return _ws_instances.copy()


def close_all_websockets():
    """Close all WebSocket connections"""
    for account_id, ws in _ws_instances.items():
        ws.disconnect()
    _ws_instances.clear()
    logger.info("🔌 All WebSocket connections closed")
