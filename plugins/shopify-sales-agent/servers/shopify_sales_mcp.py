import json
import os
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


SERVER_NAME = "shopify-sales-mcp"
SERVER_VERSION = "0.1.0"
TIMEZONE_FALLBACKS = {
    "Asia/Singapore": timezone(timedelta(hours=8)),
    "Asia/Shanghai": timezone(timedelta(hours=8)),
    "America/New_York": timezone(timedelta(hours=-4)),
    "US/Eastern": timezone(timedelta(hours=-4)),
    "UTC": timezone.utc,
}
PROJECT_ROOT = Path(__file__).resolve().parents[3]
ENV_FILES = [
    PROJECT_ROOT / "Gemini.env",
    PROJECT_ROOT / ".env",
]


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key or key in os.environ:
            continue

        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        os.environ[key] = value


for env_file in ENV_FILES:
    load_dotenv(env_file)


def send(message: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def parse_json(line: str) -> Optional[Dict[str, Any]]:
    line = line.strip()
    if not line:
        return None
    return json.loads(line)


def make_error(message: str) -> Dict[str, Any]:
    return {"isError": True, "content": [{"type": "text", "text": message}]}


def make_text_result(text: str) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def env(name: str, default: Optional[str] = None) -> Optional[str]:
    value = os.environ.get(name, default)
    if value is None:
        return None
    value = value.strip()
    return value or None


def normalize_shop_domain(domain: str) -> str:
    domain = domain.strip()
    domain = domain.removeprefix("https://").removeprefix("http://")
    return domain.rstrip("/")


def parse_date(value: str) -> date:
    return date.fromisoformat(value)


def resolve_timezone(name: Optional[str]):
    tz_name = name or env("DEFAULT_REPORT_TIMEZONE") or "Asia/Singapore"
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        fallback = TIMEZONE_FALLBACKS.get(tz_name)
        if fallback is not None:
            return fallback
        raise RuntimeError(f"No time zone found with key {tz_name!r}")


def timezone_label(tz: Any, requested_name: Optional[str]) -> str:
    if requested_name:
        return requested_name
    return env("DEFAULT_REPORT_TIMEZONE") or getattr(tz, "key", None) or "UTC"


def resolve_range(arguments: Dict[str, Any]) -> Tuple[datetime, datetime, str]:
    requested_timezone = arguments.get("timezone")
    tz = resolve_timezone(requested_timezone)
    preset = arguments.get("preset")
    today = datetime.now(tz).date()

    if arguments.get("start_date") and arguments.get("end_date"):
        start_date = parse_date(arguments["start_date"])
        end_date = parse_date(arguments["end_date"])
    elif preset == "today":
        start_date = today
        end_date = today
    elif preset == "yesterday":
        start_date = today - timedelta(days=1)
        end_date = start_date
    elif preset == "last_7_days":
        start_date = today - timedelta(days=6)
        end_date = today
    elif preset == "this_month":
        start_date = today.replace(day=1)
        end_date = today
    else:
        raise ValueError("Please provide `preset` or both `start_date` and `end_date`.")

    if end_date < start_date:
        raise ValueError("`end_date` must be on or after `start_date`.")

    start_local = datetime.combine(start_date, time.min, tzinfo=tz)
    end_local = datetime.combine(end_date + timedelta(days=1), time.min, tzinfo=tz)
    label = f"{start_date.isoformat()} to {end_date.isoformat()} ({timezone_label(tz, requested_timezone)})"
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc), label


@dataclass
class SalesSummary:
    currency: str
    sales_amount: Decimal
    subtotal_amount: Decimal
    refunded_amount: Decimal
    order_count: int
    cancelled_order_count: int
    average_order_value: Decimal
    period_label: str


class ShopifyClient:
    def __init__(self) -> None:
        domain = env("SHOPIFY_SHOP_DOMAIN")
        token = env("SHOPIFY_ADMIN_ACCESS_TOKEN")
        version = env("SHOPIFY_API_VERSION", "2026-01")

        if not domain:
            raise RuntimeError("Missing SHOPIFY_SHOP_DOMAIN.")
        if not token:
            raise RuntimeError("Missing SHOPIFY_ADMIN_ACCESS_TOKEN.")

        self.domain = normalize_shop_domain(domain)
        self.token = token
        self.version = version
        self.endpoint = f"https://{self.domain}/admin/api/{self.version}/graphql.json"

    def graphql(self, query: str, variables: Dict[str, Any]) -> Dict[str, Any]:
        payload = json.dumps({"query": query, "variables": variables}).encode("utf-8")
        request = urllib.request.Request(
            self.endpoint,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "X-Shopify-Access-Token": self.token,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                body = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Shopify API HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Failed to reach Shopify API: {exc}") from exc

        data = json.loads(body)
        if data.get("errors"):
            raise RuntimeError(f"Shopify GraphQL error: {json.dumps(data['errors'], ensure_ascii=False)}")
        return data["data"]

    def get_sales_summary(self, start_utc: datetime, end_utc: datetime, period_label: str) -> SalesSummary:
        query_string = f"created_at:>='{start_utc.isoformat()}' AND created_at:<'{end_utc.isoformat()}'"
        print(f"DEBUG query_string: {query_string}", file=sys.stderr)
        query = """
        query FetchOrders($cursor: String, $query: String!) {
          orders(first: 100, after: $cursor, query: $query, sortKey: CREATED_AT) {
            pageInfo {
              hasNextPage
              endCursor
            }
            nodes {
              id
              name
              createdAt
              cancelledAt
              subtotalPriceSet {
                shopMoney {
                  amount
                  currencyCode
                }
              }
              totalRefundedSet {
                shopMoney {
                  amount
                  currencyCode
                }
              }
            }
          }
        }
        """

        cursor = None
        sales_amount = Decimal("0")
        subtotal_amount = Decimal("0")
        refunded_amount = Decimal("0")
        order_count = 0
        cancelled_order_count = 0
        currency = "USD"

        while True:
            data = self.graphql(query, {"cursor": cursor, "query": query_string})
            orders = data["orders"]
            for order in orders["nodes"]:
                subtotal_money = order["subtotalPriceSet"]["shopMoney"]
                refunded_money = order["totalRefundedSet"]["shopMoney"]
                currency = subtotal_money["currencyCode"] or refunded_money["currencyCode"] or currency
                subtotal = parse_decimal(subtotal_money["amount"])
                refunded = parse_decimal(refunded_money["amount"])
                total_sales = subtotal - refunded
                print(
                    "DEBUG order: "
                    f"name={order['name']}, "
                    f"createdAt={order['createdAt']}, "
                    f"cancelledAt={order.get('cancelledAt')}, "
                    f"subtotal={subtotal_money['amount']}, "
                    f"refunded={refunded_money['amount']}",
                    file=sys.stderr,
                )
                if order.get("cancelledAt"):
                    cancelled_order_count += 1
                    refunded_amount += refunded
                    continue
                subtotal_amount += subtotal
                refunded_amount += refunded
                sales_amount += total_sales
                order_count += 1

            if not orders["pageInfo"]["hasNextPage"]:
                break
            cursor = orders["pageInfo"]["endCursor"]

        average_order_value = Decimal("0")
        if order_count:
            average_order_value = sales_amount / Decimal(order_count)

        return SalesSummary(
            currency=currency,
            sales_amount=sales_amount,
            subtotal_amount=subtotal_amount,
            refunded_amount=refunded_amount,
            order_count=order_count,
            cancelled_order_count=cancelled_order_count,
            average_order_value=average_order_value,
            period_label=period_label,
        )


def parse_decimal(value: Any) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise RuntimeError(f"Invalid decimal value from Shopify: {value}") from exc


def format_money(amount: Decimal, currency: str) -> str:
    quantized = amount.quantize(Decimal("0.01"))
    return f"{currency} {quantized}"


def summary_to_text(summary: SalesSummary) -> str:
    lines = [
        f"Period: {summary.period_label}",
        f"Subtotal: {format_money(summary.subtotal_amount, summary.currency)}",
        f"Refunded: {format_money(summary.refunded_amount, summary.currency)}",
        f"Sales: {format_money(summary.sales_amount, summary.currency)}",
        f"Orders: {summary.order_count}",
        f"Cancelled orders: {summary.cancelled_order_count}",
        f"Average order value: {format_money(summary.average_order_value, summary.currency)}",
    ]
    return "\n".join(lines)


def build_feishu_payload(text: str) -> bytes:
    body = {"msg_type": "text", "content": {"text": text}}
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def send_feishu_message(text: str, webhook_url: Optional[str]) -> str:
    url = webhook_url or env("FEISHU_BOT_WEBHOOK")
    if not url:
        raise RuntimeError("Missing Feishu webhook URL. Provide `webhook_url` or set FEISHU_BOT_WEBHOOK.")

    request = urllib.request.Request(
        url,
        data=build_feishu_payload(text),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            body = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Feishu webhook HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Failed to reach Feishu webhook: {exc}") from exc

    return body


TOOLS = [
    {
        "name": "get_shopify_sales_summary",
        "description": "Query Shopify sales summary for a preset period or explicit date range.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "preset": {
                    "type": "string",
                    "enum": ["today", "yesterday", "last_7_days", "this_month"]
                },
                "start_date": {
                    "type": "string",
                    "description": "Inclusive start date in YYYY-MM-DD format."
                },
                "end_date": {
                    "type": "string",
                    "description": "Inclusive end date in YYYY-MM-DD format."
                },
                "timezone": {
                    "type": "string",
                    "description": "IANA timezone name, for example Asia/Singapore."
                }
            }
        }
    },
    {
        "name": "send_sales_summary_to_feishu",
        "description": "Send a sales summary text to a Feishu bot webhook.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "summary_text": {
                    "type": "string",
                    "description": "The already prepared sales summary text."
                },
                "webhook_url": {
                    "type": "string",
                    "description": "Optional Feishu bot webhook URL. Falls back to FEISHU_BOT_WEBHOOK."
                }
            },
            "required": ["summary_text"]
        }
    }
]


def handle_tools_call(arguments: Dict[str, Any], tool_name: str) -> Dict[str, Any]:
    if tool_name == "get_shopify_sales_summary":
        start_utc, end_utc, label = resolve_range(arguments)
        client = ShopifyClient()
        summary = client.get_sales_summary(start_utc, end_utc, label)
        return make_text_result(summary_to_text(summary))

    if tool_name == "send_sales_summary_to_feishu":
        summary_text = arguments.get("summary_text")
        if not summary_text:
            return make_error("Missing `summary_text`.")
        response = send_feishu_message(summary_text, arguments.get("webhook_url"))
        return make_text_result(f"Feishu webhook response: {response}")

    return make_error(f"Unknown tool: {tool_name}")


def handle_request(request: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    method = request.get("method")
    request_id = request.get("id")

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": "2025-03-26",
                "capabilities": {
                    "tools": {}
                },
                "serverInfo": {
                    "name": SERVER_NAME,
                    "version": SERVER_VERSION
                }
            }
        }

    if method == "notifications/initialized":
        return None

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "tools": TOOLS
            }
        }

    if method == "tools/call":
        params = request.get("params", {})
        tool_name = params.get("name")
        arguments = params.get("arguments", {})
        try:
            result = handle_tools_call(arguments, tool_name)
        except Exception as exc:
            result = make_error(str(exc))
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": result
        }

    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {
            "code": -32601,
            "message": f"Method not found: {method}"
        }
    }


def main() -> int:
    for line in sys.stdin:
        try:
            request = parse_json(line)
            if request is None:
                continue
            response = handle_request(request)
            if response is not None:
                send(response)
        except Exception as exc:
            send({
                "jsonrpc": "2.0",
                "id": None,
                "error": {
                    "code": -32000,
                    "message": str(exc)
                }
            })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
