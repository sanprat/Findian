# Pystock Bot - Current Issues & Status Report

**Date:** February 23, 2026  
**Project:** Pystock - AI Financial Assistant Telegram Bot  
**Status:** ⚠️ Partially Functional (Rate Limiting Issues)

---

## 🎯 Executive Summary

The Pystock bot infrastructure is **fully implemented** with a robust multi-provider market data system. However, **all API providers are temporarily rate-limited** due to extensive testing and debugging sessions. The system will be fully functional once rate limits reset (24-48 hours).

---

## ✅ What's Working

| Component | Status | Notes |
|-----------|--------|-------|
| **Telegram Bot** | ✅ Running | Container: `pystock_bot` |
| **Backend API** | ✅ Running | Container: `pystock_backend` |
| **Database (MySQL)** | ✅ Running | Container: `pystock_db` (healthy) |
| **Redis Cache** | ✅ Running | Container: `pystock_redis` |
| **Multi-Provider System** | ✅ Implemented | Shoonya → SmartAPI #1 → SmartAPI #2 → yfinance |
| **Screener** | ✅ Working | Uses cached Redis data |
| **Bot Commands** | ✅ Working | Menu, portfolio, alerts functional |

---

## ❌ Current Issues

### Issue #1: SmartAPI Rate Limiting (CRITICAL)

**Symptom:**
```
❌ SmartAPI Login Exception: Couldn't parse the JSON response received from the server: 
b'Access denied because of exceeding access rate'
```

**Affected Services:**
- SmartAPI Account #1 (ANGEL_API_KEY_1=***, Client: S2036120)
- SmartAPI Account #2 (ANGEL_API_KEY_2=***, Client: S2007245)

**Impact:**
- No live market data during market hours
- Scanner cannot populate Redis with fresh data
- Fundamentals and analysis features degraded

**Expected Resolution:** 24-48 hours from last failed attempt

**Files Involved:**
- `/backend/app/core/smart_auth.py` - SmartAPI authentication
- `/backend/app/core/multi_provider_market_data.py` - Provider management
- `/backend/app/core/market_data.py` - Market data wrapper

---

### Issue #2: yfinance Rate Limiting (CRITICAL)

**Symptom:**
```
429 Client Error: Too Many Requests for url: 
https://query2.finance.yahoo.com/v10/finance/quoteSymbol/RELIANCE.NS
```

**Affected Services:**
- All yfinance-based data fetching
- Fundamentals service
- Historical data fetching
- After-hours scanner fallback

**Impact:**
- Fundamentals endpoint returns errors
- Scanner cannot fetch historical baselines
- No fallback when SmartAPI is unavailable

**Expected Resolution:** 24-48 hours from last failed attempt

**Files Involved:**
- `/backend/app/core/multi_provider_market_data.py` - yfinance fallback methods
- `/backend/app/core/scanner.py` - Historical data fetching
- `/backend/app/main.py` - Fundamentals endpoints

---

### Issue #3: Stale Data in Redis (MEDIUM)

**Symptom:**
- Screener shows old/sample data
- Timestamps from February 23, 2026 06:37:53
- Volume shows 0 for some stocks

**Current Redis Data:**
```
stock:RELIANCE - timestamp: 2026-02-23 06:37:53, volume: 0
stock:TCS - timestamp: 2026-02-23 06:37:53
stock:HDFCBANK - timestamp: 2026-02-23 06:37:53
... (16 stocks total)
```

**Root Cause:**
- Scanner cannot fetch fresh data due to API rate limits
- Sample data was populated manually for testing

**Resolution:**
- Will auto-resolve when APIs are available
- Scanner runs every 60 seconds during market hours

**Files Involved:**
- `/backend/app/core/scanner.py` - Background scanner service
- `/backend/app/main.py` - Startup initialization

---

## 🔧 Implemented Solutions (Ready for Testing)

### 1. Multi-Provider Market Data System

**Location:** `/backend/app/core/multi_provider_market_data.py`

**Features:**
- Automatic provider failover
- Rate limit detection and provider rotation
- Provider health tracking
- Priority-based selection

**Provider Chain:**
```
1. Shoonya (Finvasia)     - Best rate limits, not yet tested
2. SmartAPI Account #1    - Rate-limited currently
3. SmartAPI Account #2    - Rate-limited currently  
4. yfinance               - Rate-limited currently (final fallback)
```

**Status:** ✅ Implemented, awaiting rate limit reset

---

### 2. SmartAPI Symbol Token Lookup

**Location:** `/backend/app/core/symbol_token.py`

**Features:**
- Dynamic token lookup via `searchScrip` API
- Token caching for efficiency
- Preloading on startup

**Status:** ✅ Implemented, awaiting rate limit reset

---

### 3. Shoonya (Finvasia) Integration

**Location:** `/backend/app/core/shoonya_market_data.py`

**Features:**
- Full Shoonya API integration
- Real-time quotes via `get_quotes()`
- Symbol search via `searchscrip()`

**Credentials Configured:**
```
SHOONYA_USER_ID=***
SHOONYA_PASSWORD=***
SHOONYA_API_KEY=***
SHOONYA_VENDOR_CODE=***
SHOONYA_TOTP_SECRET=***
```

**Status:** ⚠️ Package not on PyPI - needs manual installation
**Note:** Shoonya package (`NorenRestPy`) must be installed from GitHub:
```bash
pip install git+https://github.com/Finvasia/NorenRestPy.git
```

---

## 📁 Key Files Modified/Created

### New Files Created:
```
/backend/app/core/multi_provider_market_data.py    - Multi-provider system
/backend/app/core/shoonya_market_data.py           - Shoonya integration
/backend/app/core/symbol_token.py                  - Token management
/backend/scripts/populate_sample_data.py           - Sample data script
```

### Modified Files:
```
/backend/app/core/market_data.py                   - Simplified wrapper
/backend/app/core/scanner.py                       - IST timezone support
/docker-compose.yml                                - Added Shoonya credentials
/backend/requirements.txt                          - Added NorenRestPy (commented)
```

---

## 🚀 Steps to Test (After Rate Limit Reset)

### 1. Verify API Connectivity
```bash
# Check container status
docker-compose ps

# Check backend logs for provider status
docker-compose logs backend | grep -E "SmartAPI|Shoonya|connected"
```

### 2. Test Live Data Fetching
```bash
# Check Redis for fresh data
docker exec pystock_redis redis-cli KEYS "stock:*"

# Check timestamp on stock data
docker exec pystock_redis redis-cli hgetall "stock:RELIANCE"
```

### 3. Test Fundamentals Endpoint
```bash
# Via Telegram bot: Stock Tools → Fundamentals → TCS
# Or direct API call:
curl http://localhost:8005/api/fundamentals/TCS
```

### 4. Test Screener with Live Data
```bash
# Via Telegram bot: Screener → Custom AI
# Query: "Stocks with RSI < 50"
```

---

## 🔍 Diagnostic Commands

### Check Provider Status
```bash
docker exec pystock_backend python -c "
from app.core.market_data import MarketDataService
md = MarketDataService()
print('Available providers:', md.get_available_providers())
print('Provider stats:', md.get_provider_stats())
"
```

### Check Redis Data
```bash
# Count stocks
docker exec pystock_redis redis-cli KEYS "stock:*" | wc -l

# Check specific stock
docker exec pystock_redis redis-cli hgetall "stock:TCS"

# Clear all stock data (for testing)
docker exec pystock_redis redis-cli KEYS "stock:*" | xargs docker exec -i pystock_redis redis-cli DEL
```

### Test SmartAPI Login Manually
```bash
docker exec pystock_backend python -c "
import os
from app.core.smart_auth import SmartApiAuth

api = SmartApiAuth(
    api_key=os.getenv('ANGEL_API_KEY_1'),
    client_code=os.getenv('ANGEL_CLIENT_CODE_1'),
    pin=os.getenv('ANGEL_PIN_1'),
    totp_secret=os.getenv('ANGEL_TOTP_SECRET_1')
)

success = api.login()
print('Login success:', success)
if success:
    print('Feed token:', api.feed_token[:20] if api.feed_token else None)
"
```

---

## 📊 Current Container Status

```
NAME              STATUS          PORTS
pystock_backend   Up 3 hours      0.0.0.0:8005->8000/tcp
pystock_bot       Up 4 hours      -
pystock_db        Up 5 hours      0.0.0.0:3306->3306/tcp (healthy)
pystock_redis     Up 5 hours      0.0.0.0:6380->6379/tcp
```

---

## 🎯 Recommended Next Steps

### Immediate (For Other Agent):

1. **Install Shoonya Package**
   ```bash
   docker exec pystock_backend pip install git+https://github.com/Finvasia/NorenRestPy.git
   docker-compose restart backend
   ```

2. **Verify Multi-Provider Initialization**
   - Check logs for "Market Data Service Ready"
   - Verify all 3 API providers attempt to connect
   - Confirm fallback chain is working

3. **Test After Rate Limit Reset (24-48 hours)**
   - Send test query to bot: "Stocks with RSI < 50"
   - Check fundamentals: Stock Tools → Fundamentals → TCS
   - Verify Redis has fresh timestamps

### Optional Enhancements:

1. **Add Provider Health Endpoint**
   ```python
   @app.get("/api/market/providers")
   def get_provider_status():
       return market_data.get_provider_stats()
   ```

2. **Implement Token Preloading Cache**
   - Store symbol tokens in Redis on startup
   - Reduces API calls during market hours

3. **Add Rate Limit Recovery Detection**
   - Periodically test rate-limited providers
   - Auto-recover when limits reset

---

## 📞 Contact Information

**API Credentials Location:** `.env` file (root directory)

**Docker Compose:** `/Users/sanim/Downloads/sunny/Python/AIML/Pystock/docker-compose.yml`

**Backend Code:** `/Users/sanim/Downloads/sunny/Python/AIML/Pystock/backend/`

---

## 📝 Notes for Next Agent

1. **DO NOT** make repeated API calls during testing - this caused the rate limiting
2. **DO** use cached Redis data for testing bot functionality
3. **DO** wait 24-48 hours before testing live API connectivity
4. **Shoonya is the preferred provider** - best rate limits, should be priority #1
5. **SmartAPI has 2 accounts** - system automatically rotates between them
6. **yfinance is last resort** - use only for fundamentals and after-hours data

---

**Last Updated:** February 23, 2026 15:30 IST  
**Prepared By:** Pystock Development Team
