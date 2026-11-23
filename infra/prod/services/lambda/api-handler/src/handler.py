import base64
import csv
import hashlib
import json
import os
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from io import StringIO
from typing import Any

import boto3
from boto3.dynamodb.conditions import Key
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError
from zoneinfo import ZoneInfo


DYNAMODB_CLIENT = boto3.client("dynamodb")
DYNAMODB_RESOURCE = boto3.resource("dynamodb")
S3_CLIENT = boto3.client("s3")
SERIALIZER = TypeSerializer()
DESERIALIZER = TypeDeserializer()

CURRENT_SNAPSHOTS_TABLE = DYNAMODB_RESOURCE.Table(os.environ["CURRENT_SNAPSHOTS_TABLE"])
HISTORIC_STATS_TABLE = DYNAMODB_RESOURCE.Table(os.environ["HISTORIC_STATS_TABLE"])
DAILY_CLOSING_SNAPSHOTS_TABLE = DYNAMODB_RESOURCE.Table(os.environ["DAILY_CLOSING_SNAPSHOTS_TABLE"])
SESSION_VECTORS_TABLE = DYNAMODB_RESOURCE.Table(os.environ["SESSION_VECTORS_TABLE"])
ANALYTICS_CATALOG_TABLE = DYNAMODB_RESOURCE.Table(os.environ["ANALYTICS_CATALOG_TABLE"])
STOCK_ORDERS_TABLE = DYNAMODB_RESOURCE.Table(os.environ["STOCK_ORDERS_TABLE"])
PARSED_INVOICES_TABLE = DYNAMODB_RESOURCE.Table(os.environ["PARSED_INVOICES_TABLE"])
ISSUERS_TABLE = DYNAMODB_RESOURCE.Table(os.environ["ISSUERS_TABLE"])
API_SHARED_TOKEN = os.environ["API_SHARED_TOKEN"]
BOGOTA_TIMEZONE = ZoneInfo("America/Bogota")
SESSION_VECTOR_SAMPLING_SECONDS = 30
SESSION_VECTOR_SAMPLES_PER_SEGMENT = 156
MAX_SESSION_VECTOR_WINDOW_DAYS = 3
DEFAULT_SESSION_VECTOR_WINDOW_PAGE_SIZE_DAYS = 2
MAX_SESSION_VECTOR_WINDOW_PAGE_SIZE_DAYS = 2
STATS_SUMMARY_KEY = "stats_summary"
STATS_SUMMARY_METRICS = (
    "vwap",
    "spread_bps",
    "obi_l1",
    "obi_top_5",
    "traded_volume",
    "traded_value",
)
EXPECTED_STOCK_ORDER_COLUMNS = (
    "Fecha y hora",
    "Símbolo de la acción",
    "Tipo de orden",
    "Estado",
    "Acciones completadas",
    "Acciones pendientes",
    "Precio por acción",
    "Total invertido",
    "Valor comisión",
    "Total estimado",
)

SPANISH_MONTHS = {
    "ene": 1,
    "feb": 2,
    "mar": 3,
    "abr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "ago": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dic": 12,
}
SPANISH_DATETIME_PATTERN = re.compile(
    r"^\s*(?P<day>\d{1,2})\s+"
    r"(?P<month>[A-Za-záéíóúñÁÉÍÓÚÑ]{3,})\s+"
    r"(?P<year>\d{4}),\s+"
    r"(?P<hour>\d{1,2}):(?P<minute>\d{2})\s+"
    r"(?P<meridiem>[ap])\.\s*m\.\s*$",
    re.IGNORECASE,
)
USER_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._@-]{0,127}$")


def _next_monday(value: date) -> date:
    days_until_monday = (7 - value.weekday()) % 7
    if days_until_monday == 0:
        return value
    return value + timedelta(days=days_until_monday)


def _easter_sunday(year: int) -> date:
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _colombian_holidays(year: int) -> set[date]:
    easter = _easter_sunday(year)
    fixed_holidays = {
        date(year, 1, 1),
        date(year, 5, 1),
        date(year, 7, 20),
        date(year, 8, 7),
        date(year, 12, 8),
        date(year, 12, 25),
    }
    emiliani_holidays = {
        _next_monday(date(year, 1, 6)),
        _next_monday(date(year, 3, 19)),
        _next_monday(date(year, 6, 29)),
        _next_monday(date(year, 8, 15)),
        _next_monday(date(year, 10, 12)),
        _next_monday(date(year, 11, 1)),
        _next_monday(date(year, 11, 11)),
    }
    easter_related_holidays = {
        easter - timedelta(days=3),
        easter - timedelta(days=2),
        _next_monday(easter + timedelta(days=43)),
        _next_monday(easter + timedelta(days=64)),
        _next_monday(easter + timedelta(days=71)),
    }
    return fixed_holidays | emiliani_holidays | easter_related_holidays


def _is_colombian_business_day(value: date) -> bool:
    if value.weekday() >= 5:
        return False
    return value not in _colombian_holidays(value.year)

def _response(status_code: int, payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "statusCode": status_code,
        "headers": {"content-type": "application/json"},
        "body": json.dumps(payload),
    }


def _json_ready(value: Any) -> Any:
    if isinstance(value, Decimal):
        if value % 1 == 0:
            return int(value)
        return float(value)
    if isinstance(value, list):
        return [_json_ready(item) for item in value]
    if isinstance(value, dict):
        return {key: _json_ready(item) for key, item in value.items()}
    return value


def _normalize_headers(headers: dict[str, Any] | None) -> dict[str, str]:
    if not headers:
        return {}
    return {str(key).lower(): str(value) for key, value in headers.items() if value is not None}


def _query_params(event: dict[str, Any]) -> dict[str, str]:
    raw_params = event.get("queryStringParameters") or {}
    return {str(key): str(value) for key, value in raw_params.items() if value is not None}


def _list_issuers() -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    scan_kwargs: dict[str, Any] = {}
    while True:
        response = ISSUERS_TABLE.scan(**scan_kwargs)
        items.extend(response.get("Items", []))
        last_evaluated_key = response.get("LastEvaluatedKey")
        if not last_evaluated_key:
            break
        scan_kwargs["ExclusiveStartKey"] = last_evaluated_key

    items.sort(key=lambda item: str(item.get("symbol", "")))
    return {"count": len(items), "items": _json_ready(items)}


def _is_authorized(event: dict[str, Any]) -> bool:
    iam_context = (
        event.get("requestContext", {})
        .get("authorizer", {})
        .get("iam")
    )
    if isinstance(iam_context, dict) and iam_context:
        return True

    headers = _normalize_headers(event.get("headers"))
    provided_token = headers.get("x-api-token")
    if provided_token:
        return provided_token == API_SHARED_TOKEN

    authorization_header = headers.get("authorization", "")
    if authorization_header.lower().startswith("bearer "):
        return authorization_header[7:] == API_SHARED_TOKEN

    return False


def _parse_body(event: dict[str, Any]) -> dict[str, Any]:
    raw_body = event.get("body")
    if not raw_body:
        return {}

    if event.get("isBase64Encoded"):
        raw_body = base64.b64decode(raw_body).decode("utf-8")

    if isinstance(raw_body, str):
        try:
            return json.loads(raw_body)
        except json.JSONDecodeError as exc:
            raise ValueError("El cuerpo del request no contiene un JSON válido.") from exc

    if isinstance(raw_body, dict):
        return raw_body

    raise ValueError("El cuerpo del request tiene un formato no soportado.")


def _decode_base64_field(payload: dict[str, Any], field_name: str) -> bytes:
    value = payload.get(field_name)
    if not value:
        raise ValueError(f"El campo `{field_name}` es obligatorio.")
    try:
        return base64.b64decode(value)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"El campo `{field_name}` no contiene base64 válido.") from exc


def _json_checksum(payload: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _serialize_item(item: dict[str, Any]) -> dict[str, Any]:
    return {key: SERIALIZER.serialize(value) for key, value in item.items()}


def _deserialize_item(item: dict[str, Any]) -> dict[str, Any]:
    return {key: DESERIALIZER.deserialize(value) for key, value in item.items()}


def _decimalize(value: Any) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, Decimal):
        return value
    if isinstance(value, list):
        return [_decimalize(item) for item in value]
    if isinstance(value, dict):
        return {key: _decimalize(item) for key, item in value.items()}
    return value


def _to_decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        return None
    try:
        return Decimal(str(value))
    except Exception:  # noqa: BLE001
        return None


def _validate_snapshot_levels(levels: Any, *, field_name: str) -> None:
    if not isinstance(levels, list):
        raise ValueError(f"El campo `{field_name}` debe ser una lista.")
    if not levels:
        raise ValueError(f"El campo `{field_name}` no puede estar vacio.")

    for index, level in enumerate(levels, start=1):
        if not isinstance(level, dict):
            raise ValueError(f"Cada item de `{field_name}` debe ser un objeto.")
        required_level_keys = {"level", "quantity", "price"}
        missing_level_keys = required_level_keys - level.keys()
        if missing_level_keys:
            raise ValueError(
                f"El item {index} de `{field_name}` no incluye: {', '.join(sorted(missing_level_keys))}."
            )


def _validate_snapshot_schema(snapshot: dict[str, Any]) -> None:
    disallowed_legacy_keys = {
        "stock_snapshot",
        "technical_oscillators",
        "technical_moving_averages",
        "support_and_resistance",
    }
    legacy_keys_present = sorted(disallowed_legacy_keys & snapshot.keys())
    if legacy_keys_present:
        raise ValueError(
            "El payload de snapshots ya no soporta contratos tecnicos legacy: "
            + ", ".join(legacy_keys_present)
            + "."
        )

    required_keys = {
        "symbol",
        "asset_name",
        "currency",
        "captured_at",
        "timezone",
        "last_price",
        "daily_change_amount",
        "daily_change_percent",
        "daily_change_direction",
        "previous_close",
        "best_bid_price",
        "best_bid_quantity",
        "best_ask_price",
        "best_ask_quantity",
        "high_price",
        "low_price",
        "traded_value",
        "traded_volume",
        "bid_levels",
        "ask_levels",
    }
    missing_keys = sorted(required_keys - snapshot.keys())
    if missing_keys:
        raise ValueError(
            "El payload de snapshots no incluye todos los campos requeridos: "
            + ", ".join(missing_keys)
            + "."
        )

    _validate_snapshot_levels(snapshot.get("bid_levels"), field_name="bid_levels")
    _validate_snapshot_levels(snapshot.get("ask_levels"), field_name="ask_levels")


def _persist_snapshot(body: dict[str, Any]) -> dict[str, Any]:
    snapshot = body.get("snapshot")
    if not isinstance(snapshot, dict):
        raise ValueError("El payload de snapshots debe incluir un objeto `snapshot`.")
    _validate_snapshot_schema(snapshot)

    symbol = str(snapshot["symbol"]).strip().upper()
    captured_at = str(snapshot["captured_at"]).strip()
    normalized_snapshot = dict(snapshot)
    normalized_snapshot["symbol"] = symbol
    normalized_snapshot["captured_at"] = captured_at

    item = dict(normalized_snapshot)
    item["symbol"] = symbol
    item["captured_at"] = captured_at
    item["captured_date"] = captured_at[:10]
    item["snapshot_checksum"] = _json_checksum(normalized_snapshot)
    item["symbol_captured_at"] = f"{symbol}#{captured_at}"
    CURRENT_SNAPSHOTS_TABLE.put_item(
        Item=_decimalize(item),
        ConditionExpression="attribute_not_exists(symbol) AND attribute_not_exists(captured_at)",
    )

    return {
        "table": os.environ["CURRENT_SNAPSHOTS_TABLE"],
        "symbol": symbol,
        "captured_at": captured_at,
        "snapshot_checksum": item["snapshot_checksum"],
    }


def _parse_positive_int(raw_value: str | None, *, default: int) -> int:
    if raw_value is None or raw_value == "":
        return default
    parsed = int(raw_value)
    if parsed <= 0:
        raise ValueError("El parámetro `days` debe ser un entero positivo.")
    return parsed


def _parse_positive_limit(raw_value: str | None, *, default: int, maximum: int) -> int:
    parsed = _parse_positive_int(raw_value, default=default)
    return min(parsed, maximum)


def _parse_non_negative_int(raw_value: str | None, *, default: int, field_name: str) -> int:
    if raw_value is None or raw_value == "":
        return default
    parsed = int(raw_value)
    if parsed < 0:
        raise ValueError(f"El parametro `{field_name}` no puede ser negativo.")
    return parsed


def _parse_iso_date(raw_value: str | None, *, field_name: str) -> str | None:
    if raw_value is None or raw_value == "":
        return None
    try:
        return date.fromisoformat(str(raw_value).strip()).isoformat()
    except ValueError as exc:
        raise ValueError(f"El parámetro `{field_name}` debe tener formato YYYY-MM-DD.") from exc


def _parse_year_month(raw_value: str | None, *, field_name: str) -> str | None:
    if raw_value is None or raw_value == "":
        return None
    normalized = str(raw_value).strip()
    if not re.fullmatch(r"\d{4}-\d{2}", normalized):
        raise ValueError(f"El parámetro `{field_name}` debe tener formato YYYY-MM.")
    return normalized


def _normalize_user_name(raw_value: Any, *, field_name: str) -> str:
    normalized = "-".join(str(raw_value or "").strip().lower().split())
    if not normalized:
        raise ValueError(f"El campo `{field_name}` es obligatorio.")
    if not USER_NAME_PATTERN.fullmatch(normalized):
        raise ValueError(
            f"El campo `{field_name}` solo permite letras, numeros, punto, guion, guion bajo y @."
        )
    return normalized


def _parse_snapshot_timestamp(raw_value: str) -> datetime:
    normalized = raw_value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"

    timestamp = datetime.fromisoformat(normalized)
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return timestamp.astimezone(BOGOTA_TIMEZONE)


def _date_range(start_date, end_date) -> list[str]:
    total_days = (end_date - start_date).days
    return [(start_date + timedelta(days=offset)).isoformat() for offset in range(total_days + 1)]


def _list_recent_snapshots(event: dict[str, Any]) -> dict[str, Any]:
    params = _query_params(event)
    days = _parse_positive_int(params.get("days"), default=7)
    now_bogota = datetime.now(BOGOTA_TIMEZONE)
    from_bogota = now_bogota - timedelta(days=days)
    now_utc = now_bogota.astimezone(timezone.utc)
    from_utc = from_bogota.astimezone(timezone.utc)
    candidate_dates = sorted(
        set(_date_range(from_bogota.date(), now_bogota.date()))
        | set(_date_range(from_utc.date(), now_utc.date()))
    )

    items: list[dict[str, Any]] = []
    for target_date in candidate_dates:
        query_kwargs = {
            "IndexName": "captured-date-index",
            "KeyConditionExpression": Key("captured_date").eq(target_date),
        }
        while True:
            response = CURRENT_SNAPSHOTS_TABLE.query(**query_kwargs)
            items.extend(response.get("Items", []))
            last_evaluated_key = response.get("LastEvaluatedKey")
            if not last_evaluated_key:
                break
            query_kwargs["ExclusiveStartKey"] = last_evaluated_key

    filtered_items = []
    for item in items:
        try:
            captured_at = _parse_snapshot_timestamp(str(item["captured_at"]))
        except Exception:
            continue
        if from_bogota <= captured_at <= now_bogota:
            filtered_items.append((captured_at, item))

    filtered_items.sort(key=lambda pair: pair[0], reverse=True)

    return {
        "timezone": "America/Bogota",
        "from_date": from_bogota.date().isoformat(),
        "to_timestamp": now_bogota.isoformat(),
        "records": _json_ready([item for _, item in filtered_items]),
        "record_count": len(filtered_items),
    }


def _list_analytics_catalog(event: dict[str, Any]) -> dict[str, Any]:
    response = ANALYTICS_CATALOG_TABLE.get_item(Key={"pk": "analytics_catalog"})
    item = response.get("Item")
    if not item:
        return {
            "catalog": None,
            "symbols": [],
            "symbol_count": 0,
            "trading_date": None,
            "to_timestamp": None,
            "record_count": 0,
            "records": [],
        }

    return {
        "catalog": _json_ready(item),
        "symbols": _json_ready(item.get("symbols", [])),
        "symbol_count": int(item.get("symbol_count", 0) or 0),
        "trading_date": item.get("trading_date"),
        "to_timestamp": item.get("to_timestamp"),
        "record_count": int(item.get("record_count", 0) or 0),
        "records": _json_ready(item.get("records", [])),
    }


def _analytics_catalog_trading_date() -> str | None:
    response = ANALYTICS_CATALOG_TABLE.get_item(Key={"pk": "analytics_catalog"})
    item = response.get("Item") or {}
    trading_date = item.get("trading_date")
    if not trading_date:
        return None
    return _parse_iso_date(str(trading_date), field_name="trading_date_to")


def _session_vector_manifest_record_type(trading_date: str) -> str:
    return f"session_vector#{trading_date}"


def _session_vector_segment_record_type(trading_date: str, segment_index: int) -> str:
    return f"{_session_vector_manifest_record_type(trading_date)}#segment#{segment_index:03d}"


def _session_vector_segment_prefix(trading_date: str) -> str:
    return f"{_session_vector_manifest_record_type(trading_date)}#segment#"


def _session_vector_record_type_to_trading_date(record_type: str) -> str | None:
    normalized = str(record_type or "").strip()
    if not normalized.startswith("session_vector#") or "#segment#" in normalized:
        return None

    trading_date = normalized.removeprefix("session_vector#")
    return trading_date if re.fullmatch(r"\d{4}-\d{2}-\d{2}", trading_date) else None


def _split_session_vector_items(items: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    manifest = None
    segments: list[dict[str, Any]] = []
    for item in items:
        record_type = str(item.get("record_type") or "").strip()
        if "#segment#" in record_type:
            segments.append(item)
        elif record_type:
            manifest = item
    segments.sort(key=lambda item: int(item.get("segment_index", 0) or 0))
    return manifest, segments


def _session_vector_symbol_and_date(event: dict[str, Any]) -> tuple[str, str]:
    params = _query_params(event)
    symbol = str(params.get("symbol") or "").strip().upper()
    trading_date = _parse_iso_date(params.get("trading_date"), field_name="trading_date")
    if not symbol:
        raise ValueError("El parametro `symbol` es obligatorio para consultar session vectors.")
    if not trading_date:
        raise ValueError("El parametro `trading_date` es obligatorio para consultar session vectors.")
    return symbol, trading_date


def _session_vector_days_request(event: dict[str, Any]) -> tuple[str, str, int]:
    params = _query_params(event)
    symbol = str(params.get("symbol") or "").strip().upper()
    if not symbol:
        raise ValueError("El parametro `symbol` es obligatorio para consultar session vectors.")

    trading_date_to = _parse_iso_date(params.get("trading_date_to"), field_name="trading_date_to")
    if not trading_date_to:
        trading_date_to = _analytics_catalog_trading_date()
    if not trading_date_to:
        raise ValueError(
            "El parametro `trading_date_to` es obligatorio cuando el catalogo no tiene `trading_date`."
        )

    days = _parse_positive_limit(
        params.get("days"),
        default=MAX_SESSION_VECTOR_WINDOW_DAYS,
        maximum=MAX_SESSION_VECTOR_WINDOW_DAYS,
    )
    return symbol, trading_date_to, days


def _session_vector_window_request(event: dict[str, Any]) -> tuple[str, str, int, int, int]:
    params = _query_params(event)
    next_token = str(params.get("next_token") or "").strip()
    if next_token:
        token_payload = _decode_session_vector_window_token(next_token)
        symbol = str(params.get("symbol") or token_payload["symbol"]).strip().upper()
        trading_date_to = _parse_iso_date(
            params.get("trading_date_to") or token_payload["trading_date_to"],
            field_name="trading_date_to",
        )
        days = _parse_positive_limit(
            params.get("days") or str(token_payload["days"]),
            default=int(token_payload["days"]),
            maximum=MAX_SESSION_VECTOR_WINDOW_DAYS,
        )
        page_size_days = _parse_positive_limit(
            params.get("page_size_days") or str(token_payload["page_size_days"]),
            default=int(token_payload["page_size_days"]),
            maximum=MAX_SESSION_VECTOR_WINDOW_PAGE_SIZE_DAYS,
        )
        if symbol != str(token_payload["symbol"]).upper():
            raise ValueError("El parametro `symbol` no coincide con el `next_token`.")
        if trading_date_to != token_payload["trading_date_to"]:
            raise ValueError("El parametro `trading_date_to` no coincide con el `next_token`.")
        if days != int(token_payload["days"]):
            raise ValueError("El parametro `days` no coincide con el `next_token`.")
        if page_size_days != int(token_payload["page_size_days"]):
            raise ValueError("El parametro `page_size_days` no coincide con el `next_token`.")
        return symbol, trading_date_to, days, page_size_days, int(token_payload["next_index"])

    symbol = str(params.get("symbol") or "").strip().upper()
    trading_date_to = _parse_iso_date(params.get("trading_date_to"), field_name="trading_date_to")
    if not symbol:
        raise ValueError("El parametro `symbol` es obligatorio para consultar session vectors.")
    if not trading_date_to:
        raise ValueError("El parametro `trading_date_to` es obligatorio para consultar session vectors.")
    days = _parse_positive_limit(
        params.get("days"),
        default=MAX_SESSION_VECTOR_WINDOW_DAYS,
        maximum=MAX_SESSION_VECTOR_WINDOW_DAYS,
    )
    page_size_days = _parse_positive_limit(
        params.get("page_size_days"),
        default=DEFAULT_SESSION_VECTOR_WINDOW_PAGE_SIZE_DAYS,
        maximum=MAX_SESSION_VECTOR_WINDOW_PAGE_SIZE_DAYS,
    )
    return symbol, trading_date_to, days, page_size_days, 0


def _encode_session_vector_window_token(payload: dict[str, Any]) -> str:
    encoded = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ).decode("utf-8")
    return encoded.rstrip("=")


def _decode_session_vector_window_token(raw_token: str) -> dict[str, Any]:
    normalized = raw_token.strip()
    if not normalized:
        raise ValueError("El parametro `next_token` no puede estar vacio.")
    padding = "=" * (-len(normalized) % 4)
    try:
        decoded = base64.urlsafe_b64decode((normalized + padding).encode("utf-8")).decode("utf-8")
        payload = json.loads(decoded)
    except Exception as exc:  # noqa: BLE001
        raise ValueError("El parametro `next_token` no es valido.") from exc
    required_fields = {"symbol", "trading_date_to", "days", "page_size_days", "next_index"}
    if not isinstance(payload, dict) or required_fields - payload.keys():
        raise ValueError("El parametro `next_token` no es valido.")
    return payload


def _resolve_available_session_vector_trading_date(symbol: str, requested_trading_date: str) -> str | None:
    exact_manifest = SESSION_VECTORS_TABLE.get_item(
        Key={
            "symbol": symbol,
            "record_type": _session_vector_manifest_record_type(requested_trading_date),
        }
    ).get("Item")
    if exact_manifest is not None:
        return requested_trading_date

    response = SESSION_VECTORS_TABLE.query(
        KeyConditionExpression=Key("symbol").eq(symbol)
        & Key("record_type").begins_with("session_vector#"),
    )
    candidate_dates = sorted(
        {
            trading_date
            for item in response.get("Items", [])
            if (trading_date := _session_vector_record_type_to_trading_date(str(item.get("record_type") or "")))
            and trading_date <= requested_trading_date
        },
        reverse=True,
    )

    return candidate_dates[0] if candidate_dates else None


def _query_session_vector_metadata_for_symbol(symbol: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    query_kwargs: dict[str, Any] = {
        "KeyConditionExpression": Key("symbol").eq(symbol)
        & Key("record_type").begins_with("session_vector#"),
        "ProjectionExpression": "record_type, trading_date, latest_captured_at, latest_sample_index, segment_count",
    }
    while True:
        response = SESSION_VECTORS_TABLE.query(**query_kwargs)
        items.extend(response.get("Items", []))
        last_evaluated_key = response.get("LastEvaluatedKey")
        if not last_evaluated_key:
            break
        query_kwargs["ExclusiveStartKey"] = last_evaluated_key
    return items


def _available_session_vector_days(symbol: str, trading_date_to: str, days: int) -> list[dict[str, Any]]:
    available_days: list[dict[str, Any]] = []
    for item in _query_session_vector_metadata_for_symbol(symbol):
        trading_date = _session_vector_record_type_to_trading_date(str(item.get("record_type") or ""))
        if not trading_date or trading_date > trading_date_to:
            continue
        available_days.append(
            {
                "trading_date": trading_date,
                "latest_captured_at": item.get("latest_captured_at"),
                "latest_sample_index": item.get("latest_sample_index"),
                "segment_count": int(item.get("segment_count", 0) or 0),
            }
        )
    available_days.sort(key=lambda item: str(item["trading_date"]), reverse=True)
    return available_days[:days]


def _load_session_vector_day(symbol: str, trading_date: str) -> dict[str, Any]:
    response = SESSION_VECTORS_TABLE.query(
        KeyConditionExpression=Key("symbol").eq(symbol)
        & Key("record_type").begins_with(_session_vector_manifest_record_type(trading_date)),
    )
    manifest, segments = _split_session_vector_items(response.get("Items", []))
    return {
        "trading_date": trading_date,
        "segment_count": len(segments),
        "manifest": None if manifest is None else _json_ready(manifest),
        "segments": _json_ready(segments),
    }


def _get_session_vector(event: dict[str, Any]) -> dict[str, Any]:
    symbol, requested_trading_date = _session_vector_symbol_and_date(event)
    trading_date = _resolve_available_session_vector_trading_date(symbol, requested_trading_date) or requested_trading_date
    response = SESSION_VECTORS_TABLE.query(
        KeyConditionExpression=Key("symbol").eq(symbol)
        & Key("record_type").begins_with(_session_vector_manifest_record_type(trading_date)),
    )
    manifest, segments = _split_session_vector_items(response.get("Items", []))

    return {
        "symbol": symbol,
        "trading_date": trading_date,
        "sampling_seconds": SESSION_VECTOR_SAMPLING_SECONDS,
        "samples_per_segment": SESSION_VECTOR_SAMPLES_PER_SEGMENT,
        "segment_count": len(segments),
        "manifest": None if manifest is None else _json_ready(manifest),
        "segments": _json_ready(segments),
    }


def _get_session_vector_head(event: dict[str, Any]) -> dict[str, Any]:
    symbol, requested_trading_date = _session_vector_symbol_and_date(event)
    trading_date = _resolve_available_session_vector_trading_date(symbol, requested_trading_date) or requested_trading_date
    response = SESSION_VECTORS_TABLE.get_item(
        Key={
            "symbol": symbol,
            "record_type": _session_vector_manifest_record_type(trading_date),
        }
    )
    manifest = response.get("Item")
    return {
        "symbol": symbol,
        "trading_date": trading_date,
        "manifest": None if manifest is None else _json_ready(manifest),
        "found": manifest is not None,
    }


def _get_session_vector_segments(event: dict[str, Any]) -> dict[str, Any]:
    symbol, requested_trading_date = _session_vector_symbol_and_date(event)
    trading_date = _resolve_available_session_vector_trading_date(symbol, requested_trading_date) or requested_trading_date
    params = _query_params(event)
    from_segment = _parse_non_negative_int(
        params.get("from_segment"),
        default=0,
        field_name="from_segment",
    )

    response = SESSION_VECTORS_TABLE.query(
        KeyConditionExpression=Key("symbol").eq(symbol)
        & Key("record_type").between(
            _session_vector_segment_record_type(trading_date, from_segment),
            _session_vector_segment_record_type(trading_date, 999),
        ),
    )
    _manifest, segments = _split_session_vector_items(response.get("Items", []))
    segments = [item for item in segments if int(item.get("segment_index", 0) or 0) >= from_segment]

    return {
        "symbol": symbol,
        "trading_date": trading_date,
        "from_segment": from_segment,
        "segment_count": len(segments),
        "segments": _json_ready(segments),
    }


def _get_session_vector_window(event: dict[str, Any]) -> dict[str, Any]:
    symbol, trading_date_to, days, page_size_days, next_index = _session_vector_window_request(event)
    available_days = _available_session_vector_days(symbol, trading_date_to, days)
    page_days = available_days[next_index:next_index + page_size_days]
    records = [_load_session_vector_day(symbol, str(day["trading_date"])) for day in page_days]
    following_index = next_index + len(page_days)
    has_more = following_index < len(available_days)

    next_token = None
    if has_more:
        next_token = _encode_session_vector_window_token(
            {
                "symbol": symbol,
                "trading_date_to": trading_date_to,
                "days": days,
                "page_size_days": page_size_days,
                "next_index": following_index,
            }
        )

    return {
        "symbol": symbol,
        "trading_date_to": trading_date_to,
        "days_requested": days,
        "available_day_count": len(available_days),
        "page_size_days": page_size_days,
        "returned_day_count": len(records),
        "has_more": has_more,
        "next_token": next_token,
        "available_dates": _json_ready(available_days),
        "records": records,
    }


def _get_session_vector_days(event: dict[str, Any]) -> dict[str, Any]:
    symbol, trading_date_to, days = _session_vector_days_request(event)
    available_days = _available_session_vector_days(symbol, trading_date_to, days)
    default_trading_date = available_days[0]["trading_date"] if available_days else None

    return {
        "symbol": symbol,
        "trading_date_to": trading_date_to,
        "days_requested": days,
        "available_day_count": len(available_days),
        "default_trading_date": default_trading_date,
        "available_dates": _json_ready(available_days),
    }


def _project_order_record(item: dict[str, Any]) -> dict[str, Any]:
    projected_item = {
        "user_name": item.get("user_name"),
        "record_checksum": item.get("record_checksum"),
        "source_file_checksum": item.get("source_file_checksum"),
        "source_line_number": item.get("source_line_number"),
        "created_at": item.get("created_at"),
        "created_month": item.get("created_month"),
        "created_at_symbol": item.get("created_at_symbol"),
        "symbol": item.get("symbol"),
        "order_side": item.get("order_side"),
        "raw_status": item.get("raw_status"),
        "normalized_status": item.get("normalized_status"),
        "requested_quantity": item.get("requested_quantity"),
        "filled_quantity": item.get("filled_quantity"),
        "pending_quantity": item.get("pending_quantity"),
        "price_per_share": item.get("price_per_share"),
        "gross_amount": item.get("gross_amount"),
        "commission_amount": item.get("commission_amount"),
        "net_amount": item.get("net_amount"),
        "currency": item.get("currency"),
        "imported_at": item.get("imported_at"),
    }
    return _json_ready(projected_item)

def _list_orders(event: dict[str, Any]) -> dict[str, Any]:
    params = _query_params(event)
    user_name = _normalize_user_name(params.get("user_name"), field_name="user_name")
    record_checksum = str(params.get("record_checksum") or "").strip()
    symbol = str(params.get("symbol") or "").strip().upper()
    created_month = _parse_year_month(params.get("created_month"), field_name="created_month")
    limit = _parse_positive_limit(params.get("limit"), default=100, maximum=500)

    filters_used = [
        bool(record_checksum),
        bool(symbol),
        bool(created_month),
    ]
    if sum(filters_used) != 1:
        raise ValueError(
            "Debes enviar exactamente uno de estos parametros: `record_checksum`, `symbol`, o `created_month`."
        )

    projection_expression = (
        "user_name, record_checksum, source_file_checksum, source_line_number, "
        "created_at, created_month, created_at_symbol, symbol, order_side, "
        "raw_status, normalized_status, requested_quantity, filled_quantity, "
        "pending_quantity, price_per_share, gross_amount, commission_amount, "
        "net_amount, currency, imported_at"
    )

    if record_checksum:
        response = STOCK_ORDERS_TABLE.get_item(
            Key={"record_checksum": record_checksum},
            ProjectionExpression=projection_expression,
        )
        item = response.get("Item")
        if item is not None and str(item.get("user_name") or "") != user_name:
            item = None
        records = [] if item is None else [_project_order_record(item)]
        return {
            "user_name": user_name,
            "lookup_mode": "record_checksum",
            "record_checksum": record_checksum,
            "record_count": len(records),
            "records": records,
        }

    if symbol:
        response = STOCK_ORDERS_TABLE.query(
            IndexName="user-symbol-created-at-index",
            KeyConditionExpression=Key("user_symbol").eq(f"{user_name}#{symbol}"),
            ProjectionExpression=projection_expression,
            ScanIndexForward=False,
            Limit=limit,
        )
        records = [_project_order_record(item) for item in response.get("Items", [])]
        return {
            "user_name": user_name,
            "lookup_mode": "symbol",
            "symbol": symbol,
            "record_count": len(records),
            "records": records,
        }

    response = STOCK_ORDERS_TABLE.query(
        IndexName="user-created-month-index",
        KeyConditionExpression=Key("user_created_month").eq(f"{user_name}#{created_month}"),
        ProjectionExpression=projection_expression,
        ScanIndexForward=False,
        Limit=limit,
    )
    records = [_project_order_record(item) for item in response.get("Items", [])]
    return {
        "user_name": user_name,
        "lookup_mode": "created_month",
        "created_month": created_month,
        "record_count": len(records),
        "records": records,
    }


def _list_invoices(event: dict[str, Any]) -> dict[str, Any]:
    params = _query_params(event)
    user_name = _normalize_user_name(params.get("user_name"), field_name="user_name")
    invoice_uuid = str(params.get("invoice_uuid") or "").strip()
    order_reference_id = str(params.get("order_reference_id") or "").strip()
    issued_month = _parse_year_month(params.get("issued_month"), field_name="issued_month")
    source_xml_checksum = str(params.get("source_xml_checksum") or "").strip()
    limit = _parse_positive_limit(params.get("limit"), default=100, maximum=500)

    filters_used = [
        bool(invoice_uuid),
        bool(order_reference_id),
        bool(issued_month),
        bool(source_xml_checksum),
    ]
    if sum(filters_used) != 1:
        raise ValueError(
            "Debes enviar exactamente uno de estos parametros: "
            "`invoice_uuid`, `order_reference_id`, `issued_month`, o `source_xml_checksum`."
        )

    if invoice_uuid:
        response = PARSED_INVOICES_TABLE.get_item(Key={"invoice_uuid": invoice_uuid})
        item = response.get("Item")
        if item is not None and str(item.get("user_name") or "") != user_name:
            item = None
        records = [] if item is None else [_json_ready(item)]
        return {
            "user_name": user_name,
            "lookup_mode": "invoice_uuid",
            "invoice_uuid": invoice_uuid,
            "record_count": len(records),
            "records": records,
        }

    if order_reference_id:
        response = PARSED_INVOICES_TABLE.query(
            IndexName="user-order-reference-issued-at-index",
            KeyConditionExpression=Key("user_order_reference_id").eq(f"{user_name}#{order_reference_id}"),
            ScanIndexForward=False,
            Limit=limit,
        )
        records = [_json_ready(item) for item in response.get("Items", [])]
        return {
            "user_name": user_name,
            "lookup_mode": "order_reference_id",
            "order_reference_id": order_reference_id,
            "record_count": len(records),
            "records": records,
        }

    if issued_month:
        response = PARSED_INVOICES_TABLE.query(
            IndexName="user-issued-month-index",
            KeyConditionExpression=Key("user_issued_month").eq(f"{user_name}#{issued_month}"),
            ScanIndexForward=False,
            Limit=limit,
        )
        records = [_json_ready(item) for item in response.get("Items", [])]
        return {
            "user_name": user_name,
            "lookup_mode": "issued_month",
            "issued_month": issued_month,
            "record_count": len(records),
            "records": records,
        }

    response = PARSED_INVOICES_TABLE.query(
        IndexName="source-xml-checksum-index",
        KeyConditionExpression=Key("source_xml_checksum").eq(source_xml_checksum),
        Limit=limit,
    )
    records = [
        _json_ready(item)
        for item in response.get("Items", [])
        if str(item.get("user_name") or "") == user_name
    ]
    return {
        "user_name": user_name,
        "lookup_mode": "source_xml_checksum",
        "source_xml_checksum": source_xml_checksum,
        "record_count": len(records),
        "records": records,
    }

def _find_latest_daily_closing_trading_date(*, lookback_days: int = 14) -> str | None:
    for offset in range(lookback_days + 1):
        candidate_date = datetime.now(BOGOTA_TIMEZONE).date() - timedelta(days=offset)
        if not _is_colombian_business_day(candidate_date):
            continue
        candidate = candidate_date.isoformat()
        response = DAILY_CLOSING_SNAPSHOTS_TABLE.query(
            IndexName="trading-date-index",
            KeyConditionExpression=Key("trading_date").eq(candidate),
            Limit=1,
        )
        if response.get("Items"):
            return candidate
    return None


def _list_daily_closing_snapshots(event: dict[str, Any]) -> dict[str, Any]:
    params = _query_params(event)
    symbol = str(params.get("symbol") or "").strip().upper()
    trading_date = _parse_iso_date(params.get("trading_date"), field_name="trading_date")
    limit = _parse_positive_limit(params.get("limit"), default=60, maximum=500)
    if trading_date and not _is_colombian_business_day(date.fromisoformat(trading_date)):
        return {
            "symbol": symbol or None,
            "trading_date": trading_date,
            "record_count": 0,
            "records": [],
        }

    if symbol and trading_date:
        response = DAILY_CLOSING_SNAPSHOTS_TABLE.get_item(
            Key={"symbol": symbol, "trading_date": trading_date}
        )
        item = response.get("Item")
        records = [] if item is None else [_json_ready(item)]
        return {
            "symbol": symbol,
            "trading_date": trading_date,
            "record_count": len(records),
            "records": records,
        }

    if symbol:
        response = DAILY_CLOSING_SNAPSHOTS_TABLE.query(
            KeyConditionExpression=Key("symbol").eq(symbol),
            ScanIndexForward=False,
            Limit=limit,
        )
        records = [
            item
            for item in response.get("Items", [])
            if _is_colombian_business_day(date.fromisoformat(str(item.get("trading_date") or "")))
        ]
        return {
            "symbol": symbol,
            "trading_date": None,
            "record_count": len(records),
            "records": _json_ready(records),
        }

    normalized_trading_date = trading_date or _find_latest_daily_closing_trading_date()
    if normalized_trading_date is None:
        return {
            "symbol": None,
            "trading_date": None,
            "record_count": 0,
            "records": [],
        }

    records: list[dict[str, Any]] = []
    query_kwargs = {
        "IndexName": "trading-date-index",
        "KeyConditionExpression": Key("trading_date").eq(normalized_trading_date),
    }
    while len(records) < limit:
        response = DAILY_CLOSING_SNAPSHOTS_TABLE.query(**query_kwargs)
        records.extend(response.get("Items", []))
        last_evaluated_key = response.get("LastEvaluatedKey")
        if not last_evaluated_key:
            break
        query_kwargs["ExclusiveStartKey"] = last_evaluated_key

    records = [
        item
        for item in records
        if _is_colombian_business_day(date.fromisoformat(str(item.get("trading_date") or "")))
    ]
    records = sorted(records, key=lambda item: str(item.get("symbol") or ""))[:limit]
    return {
        "symbol": None,
        "trading_date": normalized_trading_date,
        "record_count": len(records),
        "records": _json_ready(records),
    }


def _latest_snapshot_for_symbol(symbol: str) -> dict[str, Any] | None:
    response = CURRENT_SNAPSHOTS_TABLE.query(
        KeyConditionExpression=Key("symbol").eq(symbol),
        ScanIndexForward=False,
        Limit=1,
    )
    items = response.get("Items", [])
    if not items:
        return None
    return items[0]


def _query_snapshots_for_symbol(
    symbol: str,
    *,
    from_timestamp: datetime | None = None,
    to_timestamp: datetime | None = None,
    limit: int = 2,
) -> list[dict[str, Any]]:
    key_condition = Key("symbol").eq(symbol)
    if from_timestamp is not None and to_timestamp is not None:
        key_condition &= Key("captured_at").between(
            from_timestamp.isoformat(),
            to_timestamp.isoformat(),
        )
    elif to_timestamp is not None:
        key_condition &= Key("captured_at").lte(to_timestamp.isoformat())
    elif from_timestamp is not None:
        key_condition &= Key("captured_at").gte(from_timestamp.isoformat())

    query_kwargs = {
        "KeyConditionExpression": key_condition,
        "ScanIndexForward": False,
        "Limit": limit,
    }
    response = CURRENT_SNAPSHOTS_TABLE.query(**query_kwargs)
    return response.get("Items", [])


def _load_historic_stats_for_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    symbol = str(snapshot["symbol"]).strip().upper()
    return _load_historic_stats(symbol)


def _expand_stats_summary_item(summary_item: dict[str, Any]) -> list[dict[str, Any]]:
    symbol = str(summary_item.get("symbol") or summary_item.get("pk") or "").strip().upper()
    metrics = summary_item.get("metrics") or {}
    expanded_items: list[dict[str, Any]] = []

    for metric_name in STATS_SUMMARY_METRICS:
        metric_payload = metrics.get(metric_name)
        if not isinstance(metric_payload, dict):
            continue
        expanded_item = {
            "pk": symbol,
            "sk": metric_name,
            "symbol": symbol,
            "metric": metric_name,
        }
        expanded_item.update(metric_payload)
        expanded_items.append(expanded_item)

    return expanded_items


def _load_historic_stats(symbol: str, metric: str | None = None) -> dict[str, Any]:
    response = HISTORIC_STATS_TABLE.query(
        KeyConditionExpression=Key("pk").eq(symbol),
    )
    items = response.get("Items", [])
    seasonality_key = "seasonality_profile"
    summary_item = None
    summary_metrics: dict[str, dict[str, Any]] = {}
    seasonality_items: list[dict[str, Any]] = []

    for item in items:
        item_sk = str(item.get("sk") or "").strip()
        item_record_type = str(item.get("record_type") or "").strip()
        is_seasonality_profile = item_sk == seasonality_key or item_record_type == seasonality_key
        is_stats_summary = item_sk == STATS_SUMMARY_KEY or item_record_type == STATS_SUMMARY_KEY

        if is_stats_summary:
            summary_item = item
            continue
        if is_seasonality_profile:
            seasonality_items.append(item)
            continue

    if summary_item is not None:
        for expanded_item in _expand_stats_summary_item(summary_item):
            summary_metrics[str(expanded_item["metric"])] = expanded_item

    filtered_items = []
    if metric is None:
        filtered_items.extend(summary_metrics.values())
        filtered_items.extend(seasonality_items)
    elif metric == seasonality_key:
        filtered_items.extend(seasonality_items)
    elif metric == STATS_SUMMARY_KEY:
        if summary_item is not None:
            filtered_items.append(summary_item)
    elif metric in summary_metrics:
        filtered_items.append(summary_metrics[metric])

    filtered_items.sort(
        key=lambda item: (
            0 if item.get("metric") else 1,
            str(item.get("metric") or ""),
            str(item.get("sk") or ""),
        )
    )

    return {
        "symbol": symbol,
        "metric": metric,
        "record_count": len(filtered_items),
        "records": _json_ready(filtered_items),
    }


def _get_analytics_snapshot(event: dict[str, Any]) -> dict[str, Any]:
    params = _query_params(event)
    symbol = str(params.get("symbol") or "").strip().upper()
    if not symbol:
        raise ValueError("El parametro `symbol` es obligatorio para consultar analytics.")

    captured_at = str(params.get("captured_at") or "").strip()
    limit = _parse_positive_limit(params.get("limit"), default=2, maximum=20)
    if captured_at:
        response = CURRENT_SNAPSHOTS_TABLE.get_item(
            Key={
                "symbol": symbol,
                "captured_at": captured_at,
            }
        )
        snapshot = response.get("Item")
        previous_snapshots = []
        if snapshot:
            previous_snapshots = _query_snapshots_for_symbol(
                symbol,
                to_timestamp=_parse_snapshot_timestamp(captured_at),
                limit=limit,
            )
    else:
        previous_snapshots = _query_snapshots_for_symbol(
            symbol,
            limit=limit,
        )
        snapshot = previous_snapshots[0] if previous_snapshots else None

    if not snapshot:
        raise ValueError("No se encontro un snapshot para el simbolo solicitado.")

    current_snapshot = snapshot
    previous_snapshot = None
    if previous_snapshots:
        if captured_at:
            previous_snapshot = next(
                (
                    item
                    for item in previous_snapshots
                    if str(item.get("captured_at", "")).strip() != captured_at
                ),
                None,
            )
        elif len(previous_snapshots) > 1:
            previous_snapshot = previous_snapshots[1]

    snapshots = [_json_ready(current_snapshot)]
    if previous_snapshot is not None:
        snapshots.append(_json_ready(previous_snapshot))

    return {
        "symbol": symbol,
        "record_count": len(snapshots),
        "from_timestamp": str((previous_snapshot or current_snapshot).get("captured_at", "")),
        "to_timestamp": str(current_snapshot.get("captured_at", "")),
        "current_snapshot": _json_ready(current_snapshot),
        "previous_snapshot": None if previous_snapshot is None else _json_ready(previous_snapshot),
        "snapshots": snapshots,
    }


def _get_historic_stats(event: dict[str, Any]) -> dict[str, Any]:
    params = _query_params(event)
    symbol = str(params.get("symbol") or "").strip().upper()
    if not symbol:
        raise ValueError("El parametro `symbol` es obligatorio para consultar historic stats.")

    metric = str(params.get("metric") or "").strip()
    if not metric:
        metric = None

    return _load_historic_stats(symbol, metric=metric)


def _parse_quantity(raw_value: str) -> int:
    value = raw_value.strip()
    if not value:
        return 0
    return int(value.split("/")[0])


def _parse_requested_quantity(completed_value: str, pending_value: str) -> int:
    pending_quantity = _parse_quantity(pending_value)
    completed_clean = completed_value.strip()
    requested_hint = None

    if "/" in completed_clean:
        requested_hint = int(completed_clean.split("/", maxsplit=1)[1])

    filled_quantity = _parse_quantity(completed_clean)
    requested_quantity = filled_quantity + pending_quantity
    if requested_hint is not None:
        requested_quantity = max(requested_quantity, requested_hint)
    return requested_quantity


def _normalize_status(raw_status: str) -> str:
    mapping = {
        "aprobado": "approved",
        "aprobada": "approved",
        "cancelado": "cancelled",
        "pendiente": "pending",
        "rechazado": "rejected",
    }
    return mapping.get(raw_status.strip().lower(), "unknown")


def _normalize_order_side(raw_value: str) -> str:
    normalized = raw_value.strip().lower()
    if normalized == "compra":
        return "buy"
    if normalized == "venta":
        return "sell"
    raise ValueError(f"Tipo de orden no soportado: {raw_value}")


def _validate_approved_order(raw_status: str, normalized_status: str) -> None:
    if normalized_status != "approved":
        raise ValueError(
            f"Solo se permite cargar ordenes aprobadas; se recibio estado `{raw_status}`."
        )


def _parse_spanish_datetime(raw_value: str) -> str:
    match = SPANISH_DATETIME_PATTERN.match(raw_value)
    if match is None:
        raise ValueError(f"Fecha y hora inválida: {raw_value}")

    month = SPANISH_MONTHS.get(match.group("month")[:3].lower())
    if month is None:
        raise ValueError(f"Mes no soportado en fecha: {raw_value}")

    hour = int(match.group("hour"))
    minute = int(match.group("minute"))
    meridiem = match.group("meridiem").lower()
    if meridiem == "p" and hour != 12:
        hour += 12
    if meridiem == "a" and hour == 12:
        hour = 0

    return datetime(
        int(match.group("year")),
        month,
        int(match.group("day")),
        hour,
        minute,
        tzinfo=BOGOTA_TIMEZONE,
    ).isoformat()


def _parse_decimal(raw_value: Any) -> Decimal:
    value = str(raw_value).strip().replace("$", "").replace(" ", "")
    if not value:
        return Decimal("0")
    if "," in value and "." in value:
        value = value.replace(",", "")
    elif "," in value:
        value = value.replace(",", ".")
    return Decimal(value)


def _order_record_checksum(record: dict[str, Any]) -> str:
    canonical_payload = {
        "user_name": record["user_name"],
        "created_at": record["created_at"],
        "symbol": record["symbol"],
        "order_side": record["order_side"],
        "raw_status": record["raw_status"],
        "requested_quantity": record["requested_quantity"],
        "filled_quantity": record["filled_quantity"],
        "pending_quantity": record["pending_quantity"],
        "price_per_share": str(record["price_per_share"]),
        "gross_amount": str(record["gross_amount"]),
        "commission_amount": str(record["commission_amount"]),
        "net_amount": str(record["net_amount"]),
        "currency": record["currency"],
    }
    return _json_checksum(canonical_payload)

def _load_csv_rows(raw_bytes: bytes) -> list[dict[str, str]]:
    text = raw_bytes.decode("utf-8-sig").strip()
    if not text:
        raise ValueError("El archivo CSV de movimientos esta vacio.")

    reader = csv.DictReader(StringIO(text))
    columns = tuple(reader.fieldnames or ())
    if columns != EXPECTED_STOCK_ORDER_COLUMNS:
        missing = [column for column in EXPECTED_STOCK_ORDER_COLUMNS if column not in columns]
        unexpected = [column for column in columns if column not in EXPECTED_STOCK_ORDER_COLUMNS]
        details: list[str] = []
        if missing:
            details.append("faltan: " + ", ".join(missing))
        if unexpected:
            details.append("sobran: " + ", ".join(unexpected))
        raise ValueError(
            "El CSV de movimientos no coincide con la estructura esperada de Trii; "
            + "; ".join(details)
            + "."
        )

    rows = [{key: (value or "").strip() for key, value in row.items()} for row in reader]
    rows = [row for row in rows if any(value for value in row.values())]
    if not rows:
        raise ValueError("El archivo CSV de movimientos no contiene filas validas.")
    return rows


def _normalize_order_records(raw_bytes: bytes, *, user_name: str) -> list[dict[str, Any]]:
    rows = _load_csv_rows(raw_bytes)
    imported_at = datetime.now(BOGOTA_TIMEZONE).replace(microsecond=0).isoformat()
    source_file_checksum = hashlib.sha256(raw_bytes).hexdigest()
    symbol_column = EXPECTED_STOCK_ORDER_COLUMNS[1]
    order_side_column = EXPECTED_STOCK_ORDER_COLUMNS[2]
    raw_status_column = EXPECTED_STOCK_ORDER_COLUMNS[3]
    completed_quantity_column = EXPECTED_STOCK_ORDER_COLUMNS[4]
    pending_quantity_column = EXPECTED_STOCK_ORDER_COLUMNS[5]
    price_per_share_column = EXPECTED_STOCK_ORDER_COLUMNS[6]
    gross_amount_column = EXPECTED_STOCK_ORDER_COLUMNS[7]
    commission_amount_column = EXPECTED_STOCK_ORDER_COLUMNS[8]
    net_amount_column = EXPECTED_STOCK_ORDER_COLUMNS[9]

    records: list[dict[str, Any]] = []
    seen_checksums: set[str] = set()
    for line_number, row in enumerate(rows, start=2):
        created_at = _parse_spanish_datetime(row["Fecha y hora"])
        symbol = row[symbol_column].strip().upper()
        raw_status = row[raw_status_column]
        normalized_status = _normalize_status(raw_status)
        _validate_approved_order(raw_status, normalized_status)
        record = {
            "user_name": user_name,
            "source_file_checksum": source_file_checksum,
            "source_line_number": line_number,
            "created_at": created_at,
            "created_month": created_at[:7],
            "user_symbol": f"{user_name}#{symbol}",
            "user_created_month": f"{user_name}#{created_at[:7]}",
            "created_at_symbol": f"{created_at}#{symbol}",
            "symbol": symbol,
            "order_side": _normalize_order_side(row[order_side_column]),
            "raw_status": raw_status,
            "normalized_status": normalized_status,
            "requested_quantity": _parse_requested_quantity(
                row[completed_quantity_column],
                row[pending_quantity_column],
            ),
            "filled_quantity": _parse_quantity(row[completed_quantity_column]),
            "pending_quantity": _parse_quantity(row[pending_quantity_column]),
            "price_per_share": _parse_decimal(row[price_per_share_column]),
            "gross_amount": _parse_decimal(row[gross_amount_column]),
            "commission_amount": _parse_decimal(row[commission_amount_column]),
            "net_amount": _parse_decimal(row[net_amount_column]),
            "currency": "COP",
            "imported_at": imported_at,
        }
        record["record_checksum"] = _order_record_checksum(record)
        if record["record_checksum"] in seen_checksums:
            raise ValueError(
                "El CSV de movimientos contiene checksums duplicados dentro del mismo archivo; se rechaza el lote completo."
            )
        seen_checksums.add(record["record_checksum"])
        records.append(record)

    return records

def _persist_order_if_new(record: dict[str, Any]) -> bool:
    try:
        STOCK_ORDERS_TABLE.put_item(
            Item=_decimalize(record),
            ConditionExpression="attribute_not_exists(record_checksum)",
        )
        return True
    except ClientError as exc:
        error_code = exc.response.get("Error", {}).get("Code", "")
        if error_code == "ConditionalCheckFailedException":
            return False
        raise


def _normalize_iso_timestamp(raw_value: Any) -> str:
    normalized = str(raw_value).strip()
    if not normalized:
        raise ValueError("Cada orden debe incluir `created_at`.")
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"

    timestamp = datetime.fromisoformat(normalized)
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=BOGOTA_TIMEZONE)
    return timestamp.astimezone(BOGOTA_TIMEZONE).isoformat()


def _normalize_payload_order_records(body: dict[str, Any], *, user_name: str) -> list[dict[str, Any]]:
    payload_records = body.get("records")
    if not isinstance(payload_records, list) or not payload_records:
        raise ValueError("El payload de movimientos debe incluir una lista `records` no vacia.")

    source_file_checksum = str(body.get("source_file_checksum") or "").strip()
    if not source_file_checksum:
        source_file_checksum = _json_checksum(payload_records)

    imported_at = datetime.now(BOGOTA_TIMEZONE).replace(microsecond=0).isoformat()
    records: list[dict[str, Any]] = []
    seen_checksums: set[str] = set()

    for position, payload_record in enumerate(payload_records, start=1):
        if not isinstance(payload_record, dict):
            raise ValueError("Cada item de `records` debe ser un objeto.")

        created_at = _normalize_iso_timestamp(payload_record.get("created_at"))
        symbol = str(payload_record.get("symbol") or "").strip().upper()
        if not symbol:
            raise ValueError("Cada orden debe incluir `symbol`.")

        raw_status = str(payload_record.get("raw_status") or "").strip()
        if not raw_status:
            raise ValueError("Cada orden debe incluir `raw_status`.")
        normalized_status = _normalize_status(raw_status)
        _validate_approved_order(raw_status, normalized_status)

        order_side = str(payload_record.get("order_side") or "").strip().lower()
        if order_side == "buy":
            normalized_order_side = "buy"
        elif order_side == "sell":
            normalized_order_side = "sell"
        else:
            normalized_order_side = _normalize_order_side(order_side)

        record = {
            "user_name": user_name,
            "source_file_checksum": source_file_checksum,
            "source_line_number": int(payload_record.get("source_line_number") or position + 1),
            "created_at": created_at,
            "created_month": created_at[:7],
            "user_symbol": f"{user_name}#{symbol}",
            "user_created_month": f"{user_name}#{created_at[:7]}",
            "created_at_symbol": f"{created_at}#{symbol}",
            "symbol": symbol,
            "order_side": normalized_order_side,
            "raw_status": raw_status,
            "normalized_status": normalized_status,
            "requested_quantity": int(payload_record.get("requested_quantity") or 0),
            "filled_quantity": int(payload_record.get("filled_quantity") or 0),
            "pending_quantity": int(payload_record.get("pending_quantity") or 0),
            "price_per_share": _parse_decimal(payload_record.get("price_per_share", "0")),
            "gross_amount": _parse_decimal(payload_record.get("gross_amount", "0")),
            "commission_amount": _parse_decimal(payload_record.get("commission_amount", "0")),
            "net_amount": _parse_decimal(payload_record.get("net_amount", "0")),
            "currency": str(payload_record.get("currency") or "COP").strip().upper(),
            "imported_at": imported_at,
        }
        record["record_checksum"] = _order_record_checksum(record)
        if record["record_checksum"] in seen_checksums:
            raise ValueError(
                "El payload de movimientos contiene checksums duplicados dentro del mismo archivo; se rechaza el lote completo."
            )
        seen_checksums.add(record["record_checksum"])
        records.append(record)

    return records

def _persist_orders(body: dict[str, Any]) -> dict[str, Any]:
    user_name = _normalize_user_name(body.get("user_name"), field_name="user_name")
    file_name = str(body.get("file_name") or "").strip()
    if not file_name:
        raise ValueError("El payload de movimientos debe incluir `file_name`.")

    if body.get("records") is not None:
        records = _normalize_payload_order_records(body, user_name=user_name)
    else:
        raw_bytes = _decode_base64_field(body, "file_content_base64")
        records = _normalize_order_records(raw_bytes, user_name=user_name)
    imported_records = 0
    duplicate_records = 0

    for new_record in records:
        if _persist_order_if_new(new_record):
            imported_records += 1
        else:
            duplicate_records += 1

    return {
        "table": os.environ["STOCK_ORDERS_TABLE"],
        "user_name": user_name,
        "file_name": file_name,
        "source_file_checksum": records[0]["source_file_checksum"],
        "received_records": len(records),
        "imported_records": imported_records,
        "duplicate_records": duplicate_records,
        "symbols": sorted({record["symbol"] for record in records}),
    }

def _persist_invoices(body: dict[str, Any]) -> dict[str, Any]:
    user_name = _normalize_user_name(body.get("user_name"), field_name="user_name")
    documents = body.get("documents")
    if not isinstance(documents, list) or not documents:
        raise ValueError(
            "El payload de facturas debe incluir una lista `documents` con XML y PDF por factura."
        )

    persisted_documents = []
    for document_payload in documents:
        archive_name = str(document_payload.get("archive_name") or "").strip()
        archive_stem = str(document_payload.get("archive_stem") or "").strip()
        xml_file_name = str(document_payload.get("xml_file_name") or "").strip()
        pdf_file_name = str(document_payload.get("pdf_file_name") or "").strip()

        if not archive_name:
            raise ValueError("Cada factura debe incluir `archive_name`.")
        if not archive_stem:
            raise ValueError("Cada factura debe incluir `archive_stem`.")
        if not xml_file_name.lower().endswith(".xml"):
            raise ValueError(f"La factura `{archive_name}` debe incluir un `xml_file_name` valido.")
        if not pdf_file_name.lower().endswith(".pdf"):
            raise ValueError(f"La factura `{archive_name}` debe incluir un `pdf_file_name` valido.")

        xml_bytes = _decode_base64_field(document_payload, "xml_content_base64")
        pdf_bytes = _decode_base64_field(document_payload, "pdf_content_base64")
        if not xml_bytes:
            raise ValueError(f"La factura `{archive_name}` tiene un XML vacio.")
        if not pdf_bytes:
            raise ValueError(f"La factura `{archive_name}` tiene un PDF vacio.")

        source_xml_checksum = hashlib.sha256(xml_bytes).hexdigest()
        base_prefix = f"invoices/{user_name}/{source_xml_checksum}"
        xml_s3_key = f"{base_prefix}/{xml_file_name}"
        pdf_s3_key = f"{base_prefix}/{pdf_file_name}"

        S3_CLIENT.put_object(
            Bucket=os.environ["SOURCE_DOCUMENTS_BUCKET"],
            Key=xml_s3_key,
            Body=xml_bytes,
            ContentType="application/xml",
            Metadata={
                "archive-name": archive_name,
                "document-type": "xml",
            },
        )
        S3_CLIENT.put_object(
            Bucket=os.environ["SOURCE_DOCUMENTS_BUCKET"],
            Key=pdf_s3_key,
            Body=pdf_bytes,
            ContentType="application/pdf",
            Metadata={
                "archive-name": archive_name,
                "document-type": "pdf",
            },
        )
        persisted_documents.append(
            {
                "archive_name": archive_name,
                "archive_stem": archive_stem,
                "source_xml_checksum": source_xml_checksum,
                "source_folder_s3_prefix": f"{base_prefix}/",
                "xml_s3_key": xml_s3_key,
                "pdf_s3_key": pdf_s3_key,
            }
        )

    return {
        "bucket": os.environ["SOURCE_DOCUMENTS_BUCKET"],
        "user_name": user_name,
        "uploaded_files": len(persisted_documents) * 2,
        "documents": persisted_documents,
    }

def handler(event: dict[str, Any], _context: Any) -> dict[str, Any]:
    route_key = event.get("routeKey", "")

    if route_key == "GET /health":
        return _response(
            200,
            {
                "status": "ok",
                "service": "api_handler",
            },
        )

    if route_key == "GET /issuers":
        # Public, read-only: the issuers list is not sensitive and is consumed
        # by the chrome extension and the web app without credentials.
        try:
            return _response(200, {"status": "ok", "route": route_key, "result": _list_issuers()})
        except ClientError as exc:
            return _response(500, {"status": "error", "message": str(exc)})

    if not _is_authorized(event):
        return _response(
            401,
            {
                "status": "error",
                "message": "Unauthorized",
            },
        )

    try:
        if route_key == "GET /snapshots":
            return _response(
                200,
                {
                    "status": "ok",
                    "route": route_key,
                    "result": _list_recent_snapshots(event),
                },
            )

        if route_key == "GET /orders":
            return _response(
                200,
                {
                    "status": "ok",
                    "route": route_key,
                    "result": _list_orders(event),
                },
            )

        if route_key == "GET /invoices":
            return _response(
                200,
                {
                    "status": "ok",
                    "route": route_key,
                    "result": _list_invoices(event),
                },
            )

        if route_key == "GET /analytics/snapshot":
            return _response(
                200,
                {
                    "status": "ok",
                    "route": route_key,
                    "result": _get_analytics_snapshot(event),
                },
            )

        if route_key == "GET /analytics/session-vector":
            return _response(
                200,
                {
                    "status": "ok",
                    "route": route_key,
                    "result": _get_session_vector(event),
                },
            )

        if route_key == "GET /analytics/session-vector/head":
            return _response(
                200,
                {
                    "status": "ok",
                    "route": route_key,
                    "result": _get_session_vector_head(event),
                },
            )

        if route_key == "GET /analytics/session-vector/days":
            return _response(
                200,
                {
                    "status": "ok",
                    "route": route_key,
                    "result": _get_session_vector_days(event),
                },
            )

        if route_key == "GET /analytics/session-vector/segments":
            return _response(
                200,
                {
                    "status": "ok",
                    "route": route_key,
                    "result": _get_session_vector_segments(event),
                },
            )

        if route_key == "GET /analytics/session-vector/window":
            return _response(
                200,
                {
                    "status": "ok",
                    "route": route_key,
                    "result": _get_session_vector_window(event),
                },
            )

        if route_key == "GET /analytics/historic-stats":
            return _response(
                200,
                {
                    "status": "ok",
                    "route": route_key,
                    "result": _get_historic_stats(event),
                },
            )

        if route_key == "GET /analytics/catalog":
            return _response(
                200,
                {
                    "status": "ok",
                    "route": route_key,
                    "result": _list_analytics_catalog(event),
                },
            )

        if route_key == "GET /analytics/daily-closing":
            return _response(
                200,
                {
                    "status": "ok",
                    "route": route_key,
                    "result": _list_daily_closing_snapshots(event),
                },
            )

        body = _parse_body(event)

        if route_key == "POST /snapshots":
            return _response(
                201,
                {
                    "status": "ok",
                    "route": route_key,
                    "result": _persist_snapshot(body),
                },
            )

        if route_key == "POST /orders":
            return _response(
                201,
                {
                    "status": "ok",
                    "route": route_key,
                    "result": _persist_orders(body),
                },
            )

        if route_key in {"POST /invoices", "POST /documents"}:
            return _response(
                201,
                {
                    "status": "ok",
                    "route": route_key,
                    "result": _persist_invoices(body),
                },
            )

        return _response(
            404,
            {
                "status": "error",
                "message": f"Unsupported route: {route_key}",
            },
        )
    except ValueError as exc:
        return _response(
            400,
            {
                "status": "error",
                "message": str(exc),
            },
        )
    except ClientError as exc:
        error_code = exc.response.get("Error", {}).get("Code", "")
        if error_code == "ConditionalCheckFailedException":
            return _response(
                409,
                {
                    "status": "error",
                    "message": "El snapshot fue rechazado porque ya existe una llave primaria igual.",
                },
            )
        return _response(
            500,
            {
                "status": "error",
                "message": exc.response.get("Error", {}).get("Message", "AWS client error"),
            },
        )
    except Exception:
        return _response(
            500,
            {
                "status": "error",
                "message": "Internal server error",
            },
        )
