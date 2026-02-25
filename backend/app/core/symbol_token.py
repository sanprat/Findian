"""
SmartAPI Symbol Token Manager
Handles lookup and caching of symbol tokens for NSE/BSE stocks using searchScrip.
"""
import logging
import json
import os

logger = logging.getLogger(__name__)


class SymbolTokenManager:
    """Manages symbol token lookup and caching for SmartAPI"""
    
    def __init__(self, smart_api=None):
        self.smart_api = smart_api
        self.token_cache = {}  # Start empty, populate from searchScrip
        self.last_lookup = {}  # Track last lookup time per symbol

    def _canonical_symbol(self, symbol: str, exchange: str = "NSE") -> str:
        """Normalize common aliases to exchange trading symbols."""
        s = (symbol or "").upper().strip()

        # Frequent user aliases that differ from NSE trading symbol
        if exchange == "NSE":
            alias_map = {
                "SBI": "SBIN",
                "STATE BANK OF INDIA": "SBIN",
                "HDFC": "HDFCBANK",
                "INFOSYS": "INFY",
                "HDFC BANK": "HDFCBANK",
                "ICICI BANK": "ICICIBANK",
                "ICICI": "ICICIBANK",
                "BAJAJ FINANCE": "BAJFINANCE",
                "BAJAJ FINSERV": "BAJAJFINSV",
                "BAJAJ FINSERV": "BAJAJFINSV",
                "L&T": "LT",
                "L AND T": "LT",
                "LARSEN": "LT",
                "LARSEN AND TOUBRO": "LT",
                "M AND M": "M&M",
                "MAHINDRA": "M&M",
                "RELIANCE INDUSTRIES": "RELIANCE",
                "TATA CONSUMER": "TATACONSUM",
                "TATA STEEL": "TATASTEEL",
                "TATA MOTORS DVR": "TMCV",
            }
            return alias_map.get(s, s)

        return s
        
    def get_token(self, symbol: str, exchange: str = "NSE") -> str:
        """
        Get symbol token for a given symbol.
        Returns token from cache or looks it up via searchScrip.
        """
        canonical_symbol = self._canonical_symbol(symbol, exchange)
        cache_key = f"{exchange}:{canonical_symbol}"
        
        # Check cache first
        if cache_key in self.token_cache:
            return self.token_cache[cache_key]
        
        # Lookup via searchScrip if SmartAPI is available
        if self.smart_api:
            token = self._lookup_token(canonical_symbol, exchange)
            if token:
                self.token_cache[cache_key] = token
                return token
        
        # Return None if not found
        return None
    
    def _lookup_token(self, symbol: str, exchange: str = "NSE") -> str:
        """Look up symbol token using SmartAPI searchScrip"""
        try:
            if not self.smart_api:
                return None

            response = None

            # SmartAPI SDK signatures differ across versions.
            # Try the currently installed signature first: searchScrip(exchange, searchscrip)
            try:
                response = self.smart_api.searchScrip(
                    exchange=exchange,
                    searchscrip=symbol
                )
            except TypeError:
                # Backward compatibility fallback for older wrappers
                try:
                    response = self.smart_api.searchScrip(
                        exchange=exchange,
                        symbolname=symbol
                    )
                except TypeError:
                    # Last fallback: positional args
                    response = self.smart_api.searchScrip(exchange, symbol)
            
            if response and response.get('status') and response.get('data'):
                # Response contains list of matching symbols
                data = response['data']
                if isinstance(data, list) and len(data) > 0:
                    target = symbol.upper()

                    # 1) Prefer exact EQ contract (e.g. RELIANCE-EQ)
                    for item in data:
                        tradingsymbol = (item.get('tradingsymbol') or '').upper()
                        if tradingsymbol == f"{target}-EQ":
                            token = item.get('symboltoken')
                            if token:
                                logger.info(f"✅ Found EQ token for {exchange}:{symbol} = {token}")
                                return token

                    # 2) Exact symbol/tradingsymbol match
                    for item in data:
                        sym_name = (item.get('symbolname') or '').upper()
                        trading = (item.get('tradingsymbol') or '').upper()
                        if sym_name == target or trading == target:
                            token = item.get('symboltoken')
                            if token:
                                logger.info(f"✅ Found token for {exchange}:{symbol} = {token}")
                                return token

                    # 3) Prefix match (e.g. RELIANCE-*)
                    for item in data:
                        trading = (item.get('tradingsymbol') or '').upper()
                        if trading.startswith(f"{target}-"):
                            token = item.get('symboltoken')
                            if token:
                                logger.info(f"✅ Found prefix token for {exchange}:{symbol} = {token}")
                                return token
                    
                    # 4) Fallback: first result with token
                    token = data[0].get('symboltoken')
                    if token:
                        logger.debug(f"⚠️ Using first match token for {exchange}:{symbol} = {token}")
                        return token
                        
        except Exception as e:
            logger.debug(f"Token lookup failed for {exchange}:{symbol}: {e}")
        
        return None
    
    def preload_tokens(self, symbols: list, exchange: str = "NSE") -> dict:
        """
        Preload tokens for multiple symbols using searchScrip.
        This is more efficient than looking up one by one.
        """
        logger.info(f"📥 Preloading tokens for {len(symbols)} symbols...")
        loaded = 0
        
        for symbol in symbols:
            try:
                # Try NSE first
                token = self._lookup_token(symbol, "NSE")
                if token:
                    self.token_cache[f"NSE:{symbol}"] = token
                    loaded += 1
                    continue
                
                # Try BSE if NSE fails
                token = self._lookup_token(symbol, "BSE")
                if token:
                    self.token_cache[f"BSE:{symbol}"] = token
                    loaded += 1
                    
            except Exception as e:
                logger.debug(f"Failed to get token for {symbol}: {e}")
            
            # Small delay to avoid rate limiting
            import time
            time.sleep(0.1)
        
        logger.info(f"✅ Preloaded {loaded}/{len(symbols)} tokens")
        return self.token_cache
    
    def get_all_tokens(self, symbols: list, exchange: str = "NSE") -> dict:
        """Get tokens for multiple symbols"""
        result = {}
        for symbol in symbols:
            token = self.get_token(symbol, exchange)
            if token:
                result[symbol] = token
        return result


# Per-account token manager registry.
# Keyed by account_id (str, e.g. "1" or "2") so each SmartAPI account has
# its own isolated SymbolTokenManager.  This prevents Account 2's API instance
# from silently overwriting Account 1's after init (Bug 2 fix).
_token_managers: dict = {}

def get_token_manager(smart_api=None, account_id: str = "default"):
    """Get or create a SymbolTokenManager for the given account_id.

    Args:
        smart_api: SmartConnect instance for this account (used for searchScrip).
        account_id: Unique string identifier for the account ("1", "2", etc.).
                    Pass a consistent id so the same manager is reused across
                    calls for the same account.
    """
    global _token_managers
    if account_id not in _token_managers:
        _token_managers[account_id] = SymbolTokenManager(smart_api)
    elif smart_api is not None:
        # Update the API reference only for this account's manager
        _token_managers[account_id].smart_api = smart_api
    return _token_managers[account_id]
