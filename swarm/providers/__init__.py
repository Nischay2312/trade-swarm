"""Pluggable adapters: market data, news, brokers.

The ``base`` module defines the abstract interfaces the rest of the system
talks to. ``registry`` exposes the factory used by the CLI / daemon to
instantiate the concrete adapter named in the config. Concrete
implementations live next to these in their own modules.
"""

from swarm.providers.base import (  # noqa: F401
    BrokerError,
    Broker,
    MarketDataProvider,
    NewsProvider,
    ProviderError,
)
from swarm.providers.registry import (  # noqa: F401
    build_broker,
    build_market_data,
    build_news,
)
