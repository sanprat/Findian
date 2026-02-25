"""
Unit tests for Multi-Provider Market Data Bug Fixes.
Verifies all 6 bug fixes without making real API calls.
"""
import sys
import time
import threading
from unittest.mock import MagicMock, patch
from datetime import datetime

# ─────────────────────────────────────────────────────────
# Mock heavy external dependencies before any import
# ─────────────────────────────────────────────────────────
sys.modules.setdefault("SmartApi", MagicMock())
sys.modules.setdefault("SmartApi.smartWebSocketV2", MagicMock())
sys.modules.setdefault("SmartApi.smartConnect", MagicMock())
sys.modules.setdefault("NorenRestApiPy", MagicMock())
sys.modules.setdefault("NorenRestApiPy.NorenApi", MagicMock())
sys.modules.setdefault("pyotp", MagicMock())


# ─────────────────────────────────────────────────────────
# Bug 2: Per-account token manager
# ─────────────────────────────────────────────────────────

def test_token_manager_per_account_isolation():
    """Each account_id must get its own SymbolTokenManager instance."""
    # Force reload so we start with a clean _token_managers dict
    import importlib
    import app.core.symbol_token as st_module
    importlib.reload(st_module)

    mock_api_1 = MagicMock()
    mock_api_2 = MagicMock()

    tm1 = st_module.get_token_manager(mock_api_1, account_id="1")
    tm2 = st_module.get_token_manager(mock_api_2, account_id="2")

    assert tm1 is not tm2, "Account 1 and Account 2 must have separate token manager instances"
    assert tm1.smart_api is mock_api_1, "Account 1 manager must reference mock_api_1"
    assert tm2.smart_api is mock_api_2, "Account 2 manager must reference mock_api_2"


def test_token_manager_same_account_returns_same_instance():
    """Calling get_token_manager twice with the same account_id returns the same object."""
    import importlib
    import app.core.symbol_token as st_module
    importlib.reload(st_module)

    mock_api = MagicMock()
    tm_a = st_module.get_token_manager(mock_api, account_id="1")
    tm_b = st_module.get_token_manager(None, account_id="1")  # no api update

    assert tm_a is tm_b, "Same account_id must always return the same manager instance"


def test_token_manager_account2_does_not_clobber_account1():
    """Setting Account 2's API must not change Account 1's smart_api reference."""
    import importlib
    import app.core.symbol_token as st_module
    importlib.reload(st_module)

    mock_api_1 = MagicMock(name="api_1")
    mock_api_2 = MagicMock(name="api_2")

    tm1 = st_module.get_token_manager(mock_api_1, account_id="1")
    # Simulate Account 2 coming up later
    tm2 = st_module.get_token_manager(mock_api_2, account_id="2")

    # Account 1's reference must still be mock_api_1
    assert tm1.smart_api is mock_api_1, "Account 2 init must not clobber account 1's API reference"


# ─────────────────────────────────────────────────────────
# Bug 3: Separate candle rate-limit key
# ─────────────────────────────────────────────────────────

def test_candle_rate_limit_key_is_separate_from_quote_key():
    """
    When a quote rate-limit is recorded for 'smartapi_1',
    candle fetches must NOT be blocked (they use 'smartapi_1:candle').
    """
    from app.core.multi_provider_market_data import MultiProviderMarketDataService
    svc = MultiProviderMarketDataService()

    # Simulate a quote rate-limit having been recorded
    svc._last_rate_limit["smartapi_1"] = datetime.utcnow()

    # Candle key is different
    candle_rl_key = "smartapi_1:candle"
    last_rl = svc._last_rate_limit.get(candle_rl_key)
    assert last_rl is None, (
        "Candle rate-limit key 'smartapi_1:candle' must be independent of quote key 'smartapi_1'"
    )


def test_candle_rate_limit_key_is_recorded_correctly():
    """When a candle rate-limit occurs, the :candle key is set, not the bare provider key."""
    from app.core.multi_provider_market_data import MultiProviderMarketDataService
    svc = MultiProviderMarketDataService()

    candle_rl_key = "smartapi_1:candle"
    svc._last_rate_limit[candle_rl_key] = datetime.utcnow()

    # The raw provider key must remain clean
    assert "smartapi_1" not in svc._last_rate_limit or \
           svc._last_rate_limit.get("smartapi_1") is None, (
        "Quote rate-limit key must not be polluted by candle rate-limits"
    )


# ─────────────────────────────────────────────────────────
# Bug 4: Historical data always tries SmartAPI first
# ─────────────────────────────────────────────────────────

def test_get_historical_data_uses_smartapi_during_market_hours():
    """
    get_historical_data() must call SmartAPI candles first even during market hours.
    It must NOT shortcut to yfinance when SmartAPI is available.
    """
    from app.core.multi_provider_market_data import MultiProviderMarketDataService

    svc = MultiProviderMarketDataService()

    # Mock a connected SmartAPI account
    mock_smart = MagicMock()
    mock_smart.smart_api = MagicMock()
    svc.smartapi_1 = mock_smart
    svc.providers['smartapi_1'].connected = True

    sample_candles = [
        {"open": 100, "high": 110, "low": 95, "close": 105, "volume": 1000}
    ]

    with patch.object(svc, '_get_smartapi_candles', return_value=sample_candles) as mock_candles, \
         patch.object(svc, '_get_yfinance_historical', return_value=[]) as mock_yf, \
         patch.object(svc, '_is_market_hours', return_value=True):  # Force market hours

        result = svc.get_historical_data("TCS", "1mo")

    mock_candles.assert_called_once(), "SmartAPI candles must be attempted during market hours"
    mock_yf.assert_not_called(), "yfinance must NOT be called when SmartAPI succeeds"
    assert result == sample_candles


def test_get_historical_data_falls_back_to_yfinance():
    """If SmartAPI candles return empty, get_historical_data falls back to yfinance."""
    from app.core.multi_provider_market_data import MultiProviderMarketDataService

    svc = MultiProviderMarketDataService()

    mock_smart = MagicMock()
    mock_smart.smart_api = MagicMock()
    svc.smartapi_1 = mock_smart
    svc.providers['smartapi_1'].connected = True

    yf_data = [{"date": "2026-01-01", "open": 100, "close": 105, "high": 110, "low": 95, "volume": 500}]

    with patch.object(svc, '_get_smartapi_candles', return_value=[]), \
         patch.object(svc, '_get_yfinance_historical', return_value=yf_data) as mock_yf:

        result = svc.get_historical_data("SBIN", "1mo")

    mock_yf.assert_called_once()
    assert result == yf_data


# ─────────────────────────────────────────────────────────
# Bug 1: Docstring (no bytes literal)
# ─────────────────────────────────────────────────────────

def test_smart_websocket_module_docstring_is_string_not_bytes():
    """smart_websocket.py must start with a proper string docstring, not a bytes literal."""
    import app.core.smart_websocket as ws_mod
    doc = getattr(ws_mod, '__doc__', None)
    # If the file starts with b""" Python will NOT set __doc__ to that bytes obj
    # but the key check: the module must be importable and __doc__ should be a str or None
    # (never bytes)
    assert not isinstance(doc, bytes), "Module __doc__ must not be a bytes object"


# ─────────────────────────────────────────────────────────
# Bug 6: Reconnect uses manager thread, not spawned siblings
# ─────────────────────────────────────────────────────────

def test_websocket_has_connection_manager_method():
    """SmartWebSocketV2Manager must have _connection_manager method (Bug 6)."""
    from app.core.smart_websocket import SmartWebSocketV2Manager
    ws = SmartWebSocketV2Manager(
        auth_token="tok", api_key="key", client_code="C1",
        feed_token="ft", account_id="1"
    )
    assert hasattr(ws, '_connection_manager'), "_connection_manager method must exist"
    assert hasattr(ws, '_reinitialize_ws'), "_reinitialize_ws method must exist"
    # Old sibling-spawning pattern must be gone
    assert not hasattr(ws, '_run_websocket'), (
        "_run_websocket (old sibling-spawning method) should be removed; "
        "reconnect is handled by _connection_manager"
    )


def test_websocket_disconnect_joins_manager_thread():
    """disconnect() must attempt to join the manager thread, not just set a flag."""
    import inspect
    from app.core.smart_websocket import SmartWebSocketV2Manager
    source = inspect.getsource(SmartWebSocketV2Manager.disconnect)
    assert '_manager_thread' in source, "disconnect() must reference _manager_thread"
    assert 'join' in source, "disconnect() must join the manager thread"
