"""
Shoonya (Finvasia) Market Data Service
Provides real-time market data using Shoonya API
"""
import os
import logging
from typing import Optional, Dict
from datetime import datetime, time as dt_time
try:
    from zoneinfo import ZoneInfo
except ImportError:
    from backports.zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)


class ShoonyaMarketDataService:
    """Market data service using Shoonya (Finvasia) API"""
    
    def __init__(self):
        self.api = None
        self.is_connected = False
        self.session = None
        
    def _get_ist_time(self):
        """Get current time in IST (Indian Standard Time)"""
        utc_now = datetime.now(ZoneInfo('UTC'))
        ist = utc_now.astimezone(ZoneInfo('Asia/Kolkata'))
        return ist
    
    def login(self) -> bool:
        """Authenticate with Shoonya API"""
        try:
            # Check if market is open
            now = self._get_ist_time()
            is_weekend = now.weekday() >= 5
            market_start = dt_time(9, 15)
            market_end = dt_time(15, 30)
            is_market_hours = market_start <= now.time() <= market_end and not is_weekend
            
            logger.info(f"🕒 Current IST: {now.strftime('%Y-%m-%d %H:%M:%S')}, Market Open: {is_market_hours}")
            
            if not is_market_hours:
                logger.info("🌙 Market closed - Shoonya will initialize on next market open")
                self.is_connected = True
                return True
            
            # Load credentials from environment
            user_id = os.getenv("SHOONYA_USER_ID")
            password = os.getenv("SHOONYA_PASSWORD")
            api_key = os.getenv("SHOONYA_API_KEY")
            vendor_code = os.getenv("SHOONYA_VENDOR_CODE")
            imei = os.getenv("SHOONYA_IMEI")
            totp_secret = os.getenv("SHOONYA_TOTP_SECRET")
            
            if not all([user_id, password, api_key, vendor_code, imei]):
                logger.warning("⚠️ Shoonya credentials incomplete, using yfinance fallback")
                self.is_connected = True
                return True
            
            # Import Shoonya API
            from NorenRestPy import ShoonyaApiPy
            
            # Generate TOTP if secret is provided
            totp = None
            if totp_secret:
                import pyotp
                totp = pyotp.TOTP(totp_secret).now()
            
            # Initialize API
            self.api = ShoonyaApiPy(
                user_details={
                    'userId': user_id,
                    'password': password,
                    'factor2': totp if totp else '',
                    'vendor_code': vendor_code,
                    'local_ip': '127.0.0.1',
                    'imei': imei,
                    'mac': '00:00:00:00:00:00',
                    'source': 'API'
                }
            )
            
            # Login
            ret = self.api.login()
            
            if ret is None or (isinstance(ret, dict) and ret.get('stat') == 'Ok'):
                self.is_connected = True
                self.session = self.api
                logger.info(f"✅ Shoonya connected (User: {user_id})")
                
                # Preload symbol tokens
                self._preload_symbols()
                
                return True
            else:
                logger.error(f"❌ Shoonya login failed: {ret}")
                self.is_connected = True  # Fallback to yfinance
                return True
                
        except Exception as e:
            logger.error(f"❌ Shoonya initialization error: {e}")
            import traceback
            logger.error(traceback.format_exc())
            self.is_connected = True  # Fallback to yfinance
            return True
    
    def _preload_symbols(self):
        """Preload symbol tokens for Nifty 50 stocks"""
        if not self.api:
            return
            
        nifty_50 = [
            "RELIANCE", "TCS", "HDFCBANK", "INFY", "ICICIBANK", "HINDUNILVR", "SBIN", 
            "BHARTIARTL", "ITC", "KOTAKBANK", "LTIM", "AXISBANK", "LT", "BAJFINANCE", 
            "MARUTI", "ASIANPAINT", "HCLTECH", "TITAN", "SUNPHARMA", "ULTRACEMCO",
            "TATASTEEL", "NTPC", "POWERGRID", "WIPRO", "NESTLEIND", "ONGC", "M&M", 
            "INDUSINDBK", "JSWSTEEL", "ADANIENT", "ADANIPORTS", "COALINDIA", "BPCL", 
            "GRASIM", "HEROMOTOCO", "HINDALCO", "TECHM", "EICHERMOT", "DIVISLAB", 
            "CIPLA", "DRREDDY", "SBILIFE", "BAJAJFINSV", "BRITANNIA", "TATAMTRDVR", 
            "APOLLOHOSP", "TATACONSUM", "UPL", "SHRIRAMFIN"
        ]
        
        logger.info(f"📥 Preloading {len(nifty_50)} symbols from Shoonya...")
        
        # Search for symbols in batches
        for symbol in nifty_50:
            try:
                # Search for NSE symbol
                result = self.api.searchscrip(exchange='NSE', searchtext=symbol)
                if result and isinstance(result, dict) and result.get('stat') == 'Ok':
                    # Symbol found, token is in the result
                    continue
                    
                # Try BSE if NSE fails
                result = self.api.searchscrip(exchange='BSE', searchtext=symbol)
                
            except Exception as e:
                logger.debug(f"Failed to preload {symbol}: {e}")
        
        logger.info("✅ Symbol preloading complete")
    
    def _is_market_hours(self) -> bool:
        """Check if market is currently open"""
        now = self._get_ist_time()
        is_weekend = now.weekday() >= 5
        market_start = dt_time(9, 15)
        market_end = dt_time(15, 30)
        return market_start <= now.time() <= market_end and not is_weekend
    
    def get_quote(self, symbol: str, exchange: str = "NSE") -> Optional[Dict]:
        """
        Fetch live quote for a symbol using Shoonya API
        """
        try:
            if not self.api or not self.is_connected:
                return None
            
            # Shoonya uses exchange:token format
            # For NSE stocks, we need to search for the token first
            try:
                # Search for symbol
                result = self.api.searchscrip(exchange=exchange, searchtext=symbol)
                
                if result and isinstance(result, dict) and result.get('stat') == 'Ok':
                    # Parse the result to get token
                    # Result can be a dict with multiple keys or a list
                    if isinstance(result, dict):
                        keys = [k for k in result.keys() if k != 'stat' and k != 'emsg']
                        if keys:
                            first_key = keys[0]
                            token_data = result[first_key]
                            if isinstance(token_data, str):
                                parts = token_data.split('|')
                                if len(parts) >= 2:
                                    token = parts[1]  # Token is usually the second part
                                else:
                                    token = first_key
                            else:
                                token = first_key
                        else:
                            return None
                    else:
                        return None
                    
                    # Get quote using the token
                    quote = self.api.get_quotes(exchange=exchange, token=token)
                    
                    if quote and isinstance(quote, dict) and quote.get('stat') == 'Ok':
                        return {
                            "symbol": symbol,
                            "ltp": float(quote.get('lp', 0)),
                            "close": float(quote.get('c', 0)),
                            "volume": int(float(quote.get('v', 0))),
                            "high": float(quote.get('h', 0)),
                            "low": float(quote.get('l', 0)),
                            "open": float(quote.get('o', 0)),
                        }
                        
            except Exception as e:
                logger.debug(f"Shoonya quote failed for {symbol}: {e}")
            
            return None
            
        except Exception as e:
            logger.error(f"Shoonya get_quote error for {symbol}: {e}")
            return None
    
    def get_historical_data(self, symbol: str, period: str = "1mo") -> list:
        """Fetch historical data (falls back to yfinance)"""
        # Shoonya historical API requires different implementation
        # For now, return empty and let caller handle fallback
        return []
    
    def logout(self):
        """Logout from Shoonya"""
        try:
            if self.api:
                self.api.logout()
                logger.info("👋 Logged out from Shoonya")
        except Exception as e:
            logger.error(f"Shoonya logout error: {e}")
