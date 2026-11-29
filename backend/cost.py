import json
import os
from dataclasses import dataclass
from decimal import Decimal
from typing import Iterable, Mapping


@dataclass(frozen=True)
class ModelPrice:
    prompt_price: Decimal
    completion_price: Decimal

    def __post_init__(self):
        if not isinstance(self.prompt_price, Decimal):
            raise TypeError("prompt_price must be a Decimal")

        if not isinstance(self.completion_price, Decimal):
            raise TypeError("completion_price must be a Decimal")

        if self.prompt_price < 0 or self.completion_price < 0:
            raise ValueError("Prices must be non-negative")


class PriceTable:
    def __init__(self, prices: dict[str, ModelPrice]):
        self._prices = dict(prices)

    def get(self, model: str | None) -> ModelPrice | None:
        if model is None:
            return None

        return self._prices.get(model)


@dataclass(frozen=True)
class CostResult:
    cost: Decimal
    price_unknown: bool


def compute_span_cost(
    model: str | None,
    prompt_tokens: int | None,
    completion_tokens: int | None,
    table: PriceTable,
) -> CostResult:

    if model is None or prompt_tokens is None or completion_tokens is None:
        return CostResult(cost=Decimal("0"), price_unknown=False)

    model_price = table.get(model)

    if model_price is None:
        return CostResult(cost=Decimal("0"), price_unknown=True)

    cost = (
        prompt_tokens * model_price.prompt_price
        + completion_tokens * model_price.completion_price
    )

    return CostResult(cost=cost, price_unknown=False)


def trace_cost(span_costs: Iterable[Decimal]) -> Decimal:
    return sum(span_costs, Decimal("0"))


def load_price_table(prices: Mapping[str, Mapping[str, str]]) -> PriceTable:
    """Build a PriceTable from a mapping of model id -> {prompt_price, completion_price}.

    Prices are read as strings and converted with Decimal to avoid float drift.
    """
    parsed: dict[str, ModelPrice] = {}
    for model, entry in prices.items():
        parsed[model] = ModelPrice(
            prompt_price=Decimal(str(entry["prompt_price"])),
            completion_price=Decimal(str(entry["completion_price"])),
        )
    return PriceTable(parsed)


def load_price_table_from_env(
    env_var: str = "PRICE_TABLE_PATH",
) -> PriceTable:
    """Load a PriceTable from a JSON file whose path is given by an env var.

    Returns an empty PriceTable when the variable is unset. The JSON is a
    mapping of model id -> {"prompt_price": "...", "completion_price": "..."}.
    """
    path = os.environ.get(env_var)
    if not path:
        return PriceTable({})

    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)

    return load_price_table(data)
