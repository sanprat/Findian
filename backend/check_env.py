import yfinance as yf
import httpx
import json
import os

print(f"yfinance version: {yf.__version__}")
try:
    print("Testing yfinance download for TCS.NS...")
    t = yf.Ticker("TCS.NS")
    info = t.fast_info
    print(f"Price: {info['lastPrice']}")
except Exception as e:
    print(f"yfinance failed: {e}")

print("\nTesting internet connectivity...")
try:
    r = httpx.get("https://www.google.com", timeout=5)
    print(f"Google: {r.status_code}")
except Exception as e:
    print(f"Google connectivity failed: {e}")

try:
    r = httpx.get("https://guce.yahoo.com", timeout=5)
    print(f"Yahoo: {r.status_code}")
except Exception as e:
    print(f"Yahoo connectivity failed: {e}")
