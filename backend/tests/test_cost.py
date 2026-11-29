from decimal import Decimal

import pytest

from backend.cost import (
    ModelPrice,
    PriceTable,
    compute_span_cost,
    load_price_table,
    trace_cost,
)


def test_known_model():
    table = PriceTable({
        "gpt-4o": ModelPrice(
            Decimal("0.0000025"),
            Decimal("0.00001")
        )
    })

    result = compute_span_cost("gpt-4o", 1000, 500, table)

    assert result.cost == Decimal("0.0075")
    assert result.price_unknown is False


def test_unknown_model():
    table = PriceTable({})

    result = compute_span_cost("unknown-model", 100, 50, table)

    assert result.cost == Decimal("0")
    assert result.price_unknown is True


def test_missing_model():
    table = PriceTable({})

    result = compute_span_cost(None, 100, 50, table)

    assert result.cost == Decimal("0")
    assert result.price_unknown is False


def test_missing_tokens():
    table = PriceTable({})

    result = compute_span_cost("unknown-model", None, 50, table)

    assert result.cost == Decimal("0")
    assert result.price_unknown is False


def test_trace_cost():
    result = trace_cost([
        Decimal("0.001"),
        Decimal("0.002"),
        Decimal("0.003")
    ])

    assert result == Decimal("0.006")


def test_empty_trace():
    assert trace_cost([]) == Decimal("0")


def test_load_price_table_from_mapping():
    table = load_price_table({
        "gpt-4o": {"prompt_price": "0.0000025", "completion_price": "0.00001"},
    })

    result = compute_span_cost("gpt-4o", 1000, 500, table)

    assert result.cost == Decimal("0.0075")
    assert result.price_unknown is False


def test_load_price_table_rejects_negative_price():
    with pytest.raises(ValueError):
        load_price_table({
            "bad": {"prompt_price": "-0.1", "completion_price": "0"},
        })
