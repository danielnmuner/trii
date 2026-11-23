"""Seed the trii-prod-issuers DynamoDB table.

Idempotent: each issuer is written with a conditional put, so existing items
(and their added_at / is_active values) are never overwritten.

Usage:
    python infra/scripts/seed_issuers.py --dry-run
    python infra/scripts/seed_issuers.py --profile circleup-browser
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse


ISSUERS_TABLE_NAME = "trii-prod-issuers"
AWS_REGION = "us-east-1"

ISSUER_URLS: list[str] = [
    "https://web.trii.co/stock/ECOPETROL",
    "https://web.trii.co/stock/CIBEST",
    "https://web.trii.co/stock/PFCIBEST",
    "https://web.trii.co/stock/GRUPOSURA",
    "https://web.trii.co/stock/PFGRUPSURA",
    "https://web.trii.co/stock/NUCO",
    "https://web.trii.co/stock/GRUPOARGOS",
    "https://web.trii.co/stock/PFGRUPOARG",
    "https://web.trii.co/stock/PFDAVVNDA",
    "https://web.trii.co/stock/PFDAVIGRP",
    "https://web.trii.co/stock/PFCORFICOL",
    "https://web.trii.co/stock/CORFICOLCF",
    "https://web.trii.co/stock/PFCEMARGOS",
    "https://web.trii.co/stock/CEMARGOS",
    "https://web.trii.co/stock/ICOLCAP",
    "https://web.trii.co/stock/ISA",
    "https://web.trii.co/stock/MINEROS",
]


def symbol_from_url(url: str) -> str:
    segments = [segment for segment in urlparse(url.strip()).path.split("/") if segment]
    if len(segments) != 2 or segments[0] != "stock":
        raise ValueError(f"Expected a /stock/<SYMBOL> url, got: {url!r}")
    return segments[1].upper()


def build_issuer_item(url: str, now: str) -> dict[str, Any]:
    return {
        "symbol": symbol_from_url(url),
        "url": url.strip(),
        "is_active": True,
        "added_at": now,
        "updated_at": now,
    }


def build_items(urls: list[str], now: str) -> list[dict[str, Any]]:
    items = [build_issuer_item(url, now) for url in urls]
    symbols = [item["symbol"] for item in items]
    duplicates = sorted({symbol for symbol in symbols if symbols.count(symbol) > 1})
    if duplicates:
        raise ValueError(f"Duplicate symbols in seed list: {duplicates}")
    return items


def seed(table, items: list[dict[str, Any]]) -> dict[str, list[str]]:
    from botocore.exceptions import ClientError

    result: dict[str, list[str]] = {"created": [], "skipped_existing": []}
    for item in items:
        try:
            table.put_item(Item=item, ConditionExpression="attribute_not_exists(symbol)")
            result["created"].append(item["symbol"])
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            result["skipped_existing"].append(item["symbol"])
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--table-name", default=ISSUERS_TABLE_NAME)
    parser.add_argument("--region", default=AWS_REGION)
    parser.add_argument("--profile", default=None)
    parser.add_argument("--dry-run", action="store_true", help="Print the items without writing them.")
    args = parser.parse_args(argv)

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    items = build_items(ISSUER_URLS, now)

    if args.dry_run:
        print(json.dumps(items, indent=2))
        return 0

    import boto3

    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    table = session.resource("dynamodb").Table(args.table_name)
    result = seed(table, items)
    print(json.dumps({"table": args.table_name, **result}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
