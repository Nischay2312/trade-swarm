"""Provider factory.

Maps the string names in ``config.toml`` to concrete adapter classes.
Adapters that need extra dependencies (alpaca, ibkr, polygon, …) are
imported lazily so a missing optional package doesn't break the rest of
the system.
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from swarm.config import Config
from swarm.providers.base import Broker, MarketDataProvider, NewsProvider, ProviderError


# ---------------------------------------------------------------------------
# Internal registries — populated lazily on first use.
# ---------------------------------------------------------------------------


def _market_data_factories() -> dict[str, Callable[[Config], MarketDataProvider]]:
    from swarm.providers.yfinance_data import YFinanceMarketData

    factories: dict[str, Callable[[Config], MarketDataProvider]] = {
        "yfinance": lambda _cfg: YFinanceMarketData(),
    }
    return factories


def _news_factories() -> dict[str, Callable[[Config], Optional[NewsProvider]]]:
    def _finnhub(cfg: Config) -> Optional[NewsProvider]:
        from swarm.providers.finnhub_news import FinnhubNewsProvider

        env_name = getattr(cfg.providers, "finnhub_api_key_env", "FINNHUB_API_KEY")
        return FinnhubNewsProvider(api_key_env=env_name)

    def _finnhub_agg(cfg: Config) -> Optional[NewsProvider]:
        from swarm.providers.finnhub_agg import FinnhubAggNewsProvider

        return FinnhubAggNewsProvider(cfg)

    factories: dict[str, Callable[[Config], Optional[NewsProvider]]] = {
        "none": lambda _cfg: None,
        "finnhub": _finnhub,
        "finnhub_agg": _finnhub_agg,
    }
    return factories


def _broker_factories() -> dict[str, Callable[[Config], Broker]]:
    from swarm.providers.paper_broker import LocalPaperBroker
    from swarm.providers.yfinance_data import YFinanceMarketData

    def _paper(cfg: Config) -> Broker:
        return LocalPaperBroker(
            starting_cash=cfg.paper.starting_cash,
            currency=cfg.paper.currency,
            quote_provider=YFinanceMarketData(),
            # Rehydrate from the journal so positions + cash survive
            # across process restarts. The journal is the source of truth.
            journal_path=cfg.app.data_dir / "swarm.db",
        )

    def _alpaca_paper(cfg: Config) -> Broker:
        from swarm.providers.alpaca_broker import AlpacaBroker

        return AlpacaBroker(
            api_key_env=cfg.providers.alpaca_api_key_env,
            api_secret_env=cfg.providers.alpaca_api_secret_env,
            base_url_env=cfg.providers.alpaca_base_url_env,
        )

    factories: dict[str, Callable[[Config], Broker]] = {
        "paper": _paper,
        "alpaca_paper": _alpaca_paper,
        "alpaca": _alpaca_paper,
    }
    return factories


# ---------------------------------------------------------------------------
# Public builders
# ---------------------------------------------------------------------------


def _build(name: str, factories: dict[str, Callable[[Config], Any]], cfg: Config) -> Any:
    if name not in factories:
        raise ProviderError(
            f"Unknown provider {name!r}. Known: {sorted(factories)}. "
            "Add a factory in swarm/providers/registry.py."
        )
    return factories[name](cfg)


def build_market_data(cfg: Config) -> MarketDataProvider:
    return _build(cfg.providers.market_data, _market_data_factories(), cfg)


def build_news(cfg: Config) -> Optional[NewsProvider]:
    return _build(cfg.providers.news, _news_factories(), cfg)


def build_broker(cfg: Config) -> Broker:
    return _build(cfg.providers.broker, _broker_factories(), cfg)
