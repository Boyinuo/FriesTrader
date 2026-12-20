"""Supported Bybit environments. Never infer the network from a truthy value."""

PUBLIC_HOSTS = {"demo": "api-demo.bybit.com", "mainnet": "api.bybit.com"}
NETWORKS = tuple(PUBLIC_HOSTS)


def validate_network(network):
    if type(network) is not str or network not in NETWORKS:
        raise ValueError("网络仅支持 demo（模拟盘）或 mainnet（主网）。")
    return network
