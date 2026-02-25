#!/usr/bin/env python3
"""Populate Redis with sample stock data for testing"""
import redis
import os
from datetime import datetime

redis_url = os.getenv('REDIS_URL', 'redis://redis:6379/0')
r = redis.from_url(redis_url, decode_responses=True)

# Sample Nifty 50 data (approximate values for demo)
sample_data = {
    "RELIANCE": {"ltp": 2450.50, "change_percent": 1.2, "volume": 5000000, "high": 2460, "low": 2430, "prev_close": 2421, "rsi": 55.5, "avg_volume": 4500000, "high_52w": 2600, "low_52w": 2200},
    "TCS": {"ltp": 3850.00, "change_percent": -0.5, "volume": 2000000, "high": 3880, "low": 3840, "prev_close": 3869, "rsi": 48.2, "avg_volume": 2200000, "high_52w": 4200, "low_52w": 3300},
    "HDFCBANK": {"ltp": 1650.75, "change_percent": 0.8, "volume": 8000000, "high": 1660, "low": 1640, "prev_close": 1637, "rsi": 52.1, "avg_volume": 7500000, "high_52w": 1800, "low_52w": 1400},
    "INFY": {"ltp": 1520.25, "change_percent": 1.5, "volume": 4500000, "high": 1530, "low": 1505, "prev_close": 1497, "rsi": 58.3, "avg_volume": 4000000, "high_52w": 1700, "low_52w": 1300},
    "ICICIBANK": {"ltp": 1050.00, "change_percent": -0.2, "volume": 6000000, "high": 1060, "low": 1045, "prev_close": 1052, "rsi": 49.8, "avg_volume": 5800000, "high_52w": 1150, "low_52w": 850},
    "SBIN": {"ltp": 780.50, "change_percent": 0.3, "volume": 12000000, "high": 785, "low": 775, "prev_close": 778, "rsi": 51.0, "avg_volume": 11000000, "high_52w": 900, "low_52w": 600},
    "BHARTIARTL": {"ltp": 1150.00, "change_percent": 2.1, "volume": 7000000, "high": 1160, "low": 1130, "prev_close": 1126, "rsi": 62.5, "avg_volume": 6500000, "high_52w": 1300, "low_52w": 900},
    "ITC": {"ltp": 450.25, "change_percent": -0.8, "volume": 9000000, "high": 455, "low": 448, "prev_close": 454, "rsi": 45.2, "avg_volume": 8500000, "high_52w": 500, "low_52w": 400},
    "KOTAKBANK": {"ltp": 1820.00, "change_percent": 0.5, "volume": 3000000, "high": 1830, "low": 1810, "prev_close": 1811, "rsi": 50.5, "avg_volume": 2800000, "high_52w": 2000, "low_52w": 1600},
    "LT": {"ltp": 3550.75, "change_percent": 1.8, "volume": 1500000, "high": 3570, "low": 3520, "prev_close": 3488, "rsi": 59.8, "avg_volume": 1400000, "high_52w": 3900, "low_52w": 3000},
}

# Clear old data
keys = r.keys("stock:*")
if keys:
    r.delete(*keys)
    print(f"🗑️ Cleared {len(keys)} old keys")

timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

for symbol, data in sample_data.items():
    key = f"stock:{symbol}"
    data["symbol"] = symbol
    data["timestamp"] = timestamp
    data["pct_from_52w_high"] = round((data["ltp"] - data["high_52w"]) / data["high_52w"] * 100, 2)
    r.hset(key, mapping=data)
    print(f"✅ Stored {symbol}")

print(f"\n✅ Stored {len(sample_data)} stocks in Redis")
print(f"🕒 Timestamp: {timestamp}")
print(f"\n📊 To test the screener, send a query like:")
print(f"   'stocks with RSI < 55'")
print(f"   'stocks with volume > 5000000'")
