from typing import Any

from .base import Strategy
from .pullback import PullbackStrategy

STRATEGY_REGISTRY: dict[str, type[Strategy]] = {
    PullbackStrategy.name: PullbackStrategy,
}


def create_strategy(name: str = PullbackStrategy.name, **kwargs: Any) -> Strategy:
    strategy_cls = STRATEGY_REGISTRY.get(name)
    if strategy_cls is None:
        raise ValueError(f"Nieznana strategia: {name}")
    return strategy_cls(**kwargs)


__all__ = ["Strategy", "PullbackStrategy", "STRATEGY_REGISTRY", "create_strategy"]