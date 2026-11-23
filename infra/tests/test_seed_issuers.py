from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from botocore.exceptions import ClientError


ROOT_DIR = Path(__file__).resolve().parents[2]
SCRIPT_FILE = ROOT_DIR / "infra" / "scripts" / "seed_issuers.py"

spec = importlib.util.spec_from_file_location("seed_issuers", SCRIPT_FILE)
assert spec is not None and spec.loader is not None
seed_issuers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(seed_issuers)


class FakeTable:
    def __init__(self, existing: set[str] | None = None) -> None:
        self.existing = set(existing or ())
        self.put_calls: list[dict] = []

    def put_item(self, **kwargs):
        self.put_calls.append(dict(kwargs))
        symbol = kwargs["Item"]["symbol"]
        if symbol in self.existing:
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem")
        self.existing.add(symbol)


def test_symbol_from_url() -> None:
    assert seed_issuers.symbol_from_url("https://web.trii.co/stock/ECOPETROL") == "ECOPETROL"
    assert seed_issuers.symbol_from_url(" https://web.trii.co/stock/nuco/ ") == "NUCO"


def test_symbol_from_url_rejects_unexpected_paths() -> None:
    with pytest.raises(ValueError):
        seed_issuers.symbol_from_url("https://web.trii.co/portfolio")


def test_build_items_shape_and_seed_list_is_unique() -> None:
    items = seed_issuers.build_items(seed_issuers.ISSUER_URLS, "2026-11-23T00:00:00+00:00")

    assert len(items) == 17
    assert items[0] == {
        "symbol": "ECOPETROL",
        "url": "https://web.trii.co/stock/ECOPETROL",
        "is_active": True,
        "added_at": "2026-11-23T00:00:00+00:00",
        "updated_at": "2026-11-23T00:00:00+00:00",
    }


def test_build_items_rejects_duplicates() -> None:
    with pytest.raises(ValueError):
        seed_issuers.build_items(
            ["https://web.trii.co/stock/ISA", "https://web.trii.co/stock/isa"],
            "2026-11-23T00:00:00+00:00",
        )


def test_seed_is_idempotent_and_never_overwrites() -> None:
    table = FakeTable(existing={"ISA"})
    items = seed_issuers.build_items(
        ["https://web.trii.co/stock/ISA", "https://web.trii.co/stock/NUCO"],
        "2026-11-23T00:00:00+00:00",
    )

    result = seed_issuers.seed(table, items)

    assert result == {"created": ["NUCO"], "skipped_existing": ["ISA"]}
    assert all(call["ConditionExpression"] == "attribute_not_exists(symbol)" for call in table.put_calls)
