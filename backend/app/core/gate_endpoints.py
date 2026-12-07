"""Gate environment endpoints (Gate API v4 docs: 模拟交易 / TestNet)."""

TESTNET_REST_BASE = "https://api-testnet.gateapi.io/api/v4"
TESTNET_WS_USDT = "wss://ws-testnet.gate.com/v4/ws/futures/usdt"


def futures_ws_host(test_net: bool) -> str:
    """Explicit WS host: the gate_ws SDK still defaults TestNet to the retired fx-ws-testnet host."""
    return TESTNET_WS_USDT if test_net else ""
