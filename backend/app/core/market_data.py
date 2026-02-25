"""
Market Data Service - Multi-Provider Wrapper
Uses MultiProviderMarketDataService for automatic fallback between SmartAPI accounts and yfinance
"""
import os
import logging
from typing import Optional, Dict

logger = logging.getLogger(__name__)


class MarketDataService:
    """Wrapper for MultiProviderMarketDataService"""
    
    def __init__(self):
        from app.core.multi_provider_market_data import MultiProviderMarketDataService
        self.service = MultiProviderMarketDataService()
        self.is_connected = False
        
    def login(self):
        """Initialize all market data providers"""
        success = self.service.login()
        self.is_connected = self.service.is_connected
        return success
    
    def get_quote(self, symbol: str, exchange: str = "NSE") -> Optional[Dict]:
        """Get quote with automatic provider fallback"""
        return self.service.get_quote(symbol, exchange)
    
    def get_historical_data(self, symbol: str, period: str = "1mo") -> list:
        """Get historical data"""
        return self.service.get_historical_data(symbol, period)
    
    def get_fundamentals(self, symbol: str) -> Optional[Dict]:
        """Get fundamentals (uses yfinance)"""
        return self.service._get_yfinance_fundamentals(symbol)
    
    def get_analysis(self, symbol: str) -> Optional[Dict]:
        """Get technical analysis with provider fallback"""
        return self.service.get_analysis(symbol)
    
    def get_available_providers(self):
        """Get list of available providers"""
        return self.service.get_available_providers()
    
    def get_provider_stats(self):
        """Get provider statistics"""
        return self.service.get_provider_stats()
