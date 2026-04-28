import json
import re
import uuid
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional

import shopify_sales_mcp as sales_backend


HOST = "127.0.0.1"
PORT = 8765
STATIC_DIR = Path(__file__).resolve().parents[3] / "web" / "shopify-sales-chat"
DEFAULT_GOOGLE_LOCATION = "us-central1"
DEFAULT_GOOGLE_MODEL = "gemini-2.5-flash"
GOOGLE_SCOPE = "https://www.googleapis.com/auth/cloud-platform"

SESSIONS: Dict[str, Dict[str, Any]] = {}
GOOGLE_TOKEN_CACHE: Dict[str, Any] = {"access_token": None, "expires_at": None}


@dataclass
class SummaryPayload:
    period_label: str
    currency: str
    subtotal_amount: str
    refunded_amount: str
    sales_amount: str
    order_count: int
    cancelled_order_count: int
    average_order_value: str


def summary_to_payload(summary: sales_backend.SalesSummary) -> SummaryPayload:
    return SummaryPayload(
        period_label=summary.period_label,
        currency=summary.currency,
        subtotal_amount=str(summary.subtotal_amount.quantize(Decimal("0.01"))),
        refunded_amount=str(summary.refunded_amount.quantize(Decimal("0.01"))),
        sales_amount=str(summary.sales_amount.quantize(Decimal("0.01"))),
        order_count=summary.order_count,
        cancelled_order_count=summary.cancelled_order_count,
        average_order_value=str(summary.average_order_value.quantize(Decimal("0.01"))),
    )


def build_summary_conclusion(summary: Dict[str, Any]) -> str:
    sales_amount = Decimal(str(summary["sales_amount"]))
    refunded_amount = Decimal(str(summary["refunded_amount"]))
    order_count = int(summary["order_count"])
    average_order_value = Decimal(str(summary["average_order_value"]))
    cancelled_order_count = int(summary["cancelled_order_count"])

    if order_count == 0:
        return "运营结论：这个时间段暂无有效订单，建议先检查流量、投放或下单链路是否异常。"

    conclusion_parts = []
    if sales_amount > 0:
        conclusion_parts.append("这个时间段已有成交")
    else:
        conclusion_parts.append("这个时间段有访问迹象但成交偏弱")

    if average_order_value >= Decimal("100"):
        conclusion_parts.append("客单价表现不错")
    elif average_order_value > 0:
        conclusion_parts.append("客单价偏稳")

    if refunded_amount > 0:
        conclusion_parts.append("需要关注退款影响")

    if cancelled_order_count > 0:
        conclusion_parts.append("取消订单对转化有一定影响")

    return f"运营结论：{'，'.join(conclusion_parts)}。"


def payload_to_reply(summary: Dict[str, Any]) -> str:
    return (
        f"{build_summary_conclusion(summary)}\n"
        f"{summary['period_label']} 的销售摘要如下：\n"
        f"销售额：{summary['currency']} {summary['sales_amount']}\n"
        f"小计：{summary['currency']} {summary['subtotal_amount']}\n"
        f"退款：{summary['currency']} {summary['refunded_amount']}\n"
        f"订单量：{summary['order_count']}\n"
        f"取消订单数：{summary['cancelled_order_count']}\n"
        f"客单价：{summary['currency']} {summary['average_order_value']}"
    )


def get_session(session_id: Optional[str]) -> tuple[str, Dict[str, Any]]:
    if not session_id or session_id not in SESSIONS:
        session_id = str(uuid.uuid4())
        SESSIONS[session_id] = {
            "history": [],
            "last_summary": None,
            "last_trace": [],
        }
    return session_id, SESSIONS[session_id]


def trace_enabled() -> bool:
    return (sales_backend.env("DEBUG_AGENT_TRACE", "false") or "false").lower() in {"1", "true", "yes", "on"}


def add_trace(trace: list[Dict[str, str]], step_type: str, content: str) -> None:
    trace.append({"type": step_type, "content": content})


def format_trace(trace: list[Dict[str, str]]) -> str:
    lines = ["", "[TRACE]"]
    for item in trace:
        lines.append(f"{item['type']}: {item['content']}")
    return "\n".join(lines)


def resolve_chat_timezone():
    return sales_backend.resolve_timezone(
        sales_backend.env("DEFAULT_REPORT_TIMEZONE") or "Asia/Singapore"
    )


def today_in_timezone():
    return datetime.now(resolve_chat_timezone()).date()


def build_range(start_date, end_date) -> Dict[str, str]:
    return {
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
    }


def this_week_range() -> Dict[str, str]:
    today = today_in_timezone()
    start_date = today - timedelta(days=today.weekday())
    return build_range(start_date, today)


def last_week_range() -> Dict[str, str]:
    today = today_in_timezone()
    current_week_start = today - timedelta(days=today.weekday())
    last_week_end = current_week_start - timedelta(days=1)
    last_week_start = last_week_end - timedelta(days=6)
    return build_range(last_week_start, last_week_end)


def this_month_range() -> Dict[str, str]:
    today = today_in_timezone()
    start_date = today.replace(day=1)
    return build_range(start_date, today)


def last_month_range() -> Dict[str, str]:
    today = today_in_timezone()
    this_month_start = today.replace(day=1)
    last_month_end = this_month_start - timedelta(days=1)
    last_month_start = last_month_end.replace(day=1)
    return build_range(last_month_start, last_month_end)


def format_summary(summary: sales_backend.SalesSummary) -> str:
    return payload_to_reply(asdict(summary_to_payload(summary)))


def format_change(value: Decimal, currency: str) -> str:
    if value >= 0:
        return f"+{sales_backend.format_money(value, currency)}"
    return f"-{sales_backend.format_money(abs(value), currency)}"


def format_percent_change(base: Decimal, diff: Decimal) -> str:
    if base == 0:
        return "N/A"
    percent = (diff / base * Decimal("100")).quantize(Decimal("0.01"))
    if percent >= 0:
        return f"+{percent}%"
    return f"{percent}%"


def compare_summaries(
    left: sales_backend.SalesSummary,
    right: sales_backend.SalesSummary,
    intro: str,
) -> str:
    sales_diff = right.sales_amount - left.sales_amount
    order_diff = right.order_count - left.order_count
    aov_diff = right.average_order_value - left.average_order_value
    if sales_diff > 0:
        sales_conclusion = "运营结论：后一个时间段销售额在增长"
    elif sales_diff < 0:
        sales_conclusion = "运营结论：后一个时间段销售额下滑，需要优先关注转化变化"
    else:
        sales_conclusion = "运营结论：两个时间段销售额基本持平"

    if order_diff > 0:
        order_conclusion = "订单量在提升"
    elif order_diff < 0:
        order_conclusion = "订单量在下降"
    else:
        order_conclusion = "订单量基本稳定"

    if aov_diff > 0:
        aov_conclusion = "客单价有所提升"
    elif aov_diff < 0:
        aov_conclusion = "客单价有所回落"
    else:
        aov_conclusion = "客单价基本稳定"

    return (
        f"{sales_conclusion}，{order_conclusion}，{aov_conclusion}。\n"
        f"{intro}\n"
        f"{left.period_label}：销售额 {sales_backend.format_money(left.sales_amount, left.currency)}，"
        f"订单量 {left.order_count}，客单价 {sales_backend.format_money(left.average_order_value, left.currency)}\n"
        f"{right.period_label}：销售额 {sales_backend.format_money(right.sales_amount, right.currency)}，"
        f"订单量 {right.order_count}，客单价 {sales_backend.format_money(right.average_order_value, right.currency)}\n"
        f"销售额变化：{format_change(sales_diff, right.currency)}，"
        f"变化幅度：{format_percent_change(left.sales_amount, sales_diff)}\n"
        f"订单量变化：{order_diff:+d}\n"
        f"客单价变化：{format_change(aov_diff, right.currency)}"
    )


def extract_date_range(message: str) -> Optional[Dict[str, str]]:
    matches = re.findall(r"(\d{4}-\d{2}-\d{2})", message)
    if len(matches) >= 2:
        return {"start_date": matches[0], "end_date": matches[1]}
    return None


def infer_period(message: str) -> Dict[str, str]:
    date_range = extract_date_range(message)
    lowered = message.lower()
    if date_range:
        return date_range
    if "上月" in message:
        return last_month_range()
    if "本月" in message or "这个月" in message:
        return this_month_range()
    if "上周" in message:
        return last_week_range()
    if "本周" in message or "这周" in message:
        return this_week_range()
    if "最近7天" in message or "近7天" in message:
        return {"preset": "last_7_days"}
    if "昨天" in message:
        return {"preset": "yesterday"}
    if "今天" in message or "今日" in message:
        return {"preset": "today"}
    if "last month" in lowered:
        return last_month_range()
    if "this month" in lowered:
        return this_month_range()
    if "last week" in lowered:
        return last_week_range()
    if "this week" in lowered:
        return this_week_range()
    if "last 7 days" in lowered:
        return {"preset": "last_7_days"}
    if "yesterday" in lowered:
        return {"preset": "yesterday"}
    return {"preset": "today"}


def query_summary(period_args: Dict[str, str]) -> sales_backend.SalesSummary:
    arguments = dict(period_args)
    arguments["timezone"] = sales_backend.env("DEFAULT_REPORT_TIMEZONE") or "Asia/Singapore"
    start_utc, end_utc, label = sales_backend.resolve_range(arguments)
    client = sales_backend.ShopifyClient()
    return client.get_sales_summary(start_utc, end_utc, label)


def contains_any(text: str, needles: list[str]) -> bool:
    return any(needle in text for needle in needles)


def detect_comparison(message: str) -> Optional[tuple[Dict[str, str], Dict[str, str], str]]:
    lowered = message.lower()
    compare_words = ["compare", "vs", "pk", "对比", "相比", "比较"]
    if not (contains_any(lowered, compare_words) or contains_any(message, ["对比", "相比", "比较"])):
        return None
    if contains_any(message, ["昨天", "今天", "今日"]):
        return ({"preset": "yesterday"}, {"preset": "today"}, "昨天 vs 今天：")
    if contains_any(message, ["上周", "本周", "这周"]):
        return (last_week_range(), this_week_range(), "上周 vs 本周：")
    if contains_any(message, ["上月", "本月", "这个月"]):
        return (last_month_range(), this_month_range(), "上月 vs 本月：")
    if contains_any(lowered, ["yesterday", "today"]):
        return ({"preset": "yesterday"}, {"preset": "today"}, "Yesterday vs today:")
    if contains_any(lowered, ["last week", "this week"]):
        return (last_week_range(), this_week_range(), "Last week vs this week:")
    if contains_any(lowered, ["last month", "this month"]):
        return (last_month_range(), this_month_range(), "Last month vs this month:")
    return None


def render_cached_summary(summary: Dict[str, Any]) -> str:
    return (
        f"{build_summary_conclusion(summary)}\n"
        f"我沿用你上一轮查询的时间范围：{summary['period_label']}。\n"
        f"销售额：{summary['currency']} {summary['sales_amount']}\n"
        f"小计：{summary['currency']} {summary['subtotal_amount']}\n"
        f"退款：{summary['currency']} {summary['refunded_amount']}\n"
        f"订单量：{summary['order_count']}\n"
        f"取消订单数：{summary['cancelled_order_count']}\n"
        f"客单价：{summary['currency']} {summary['average_order_value']}"
    )


def google_ai_enabled() -> bool:
    return bool(
        sales_backend.env("GOOGLE_ACCESS_TOKEN")
        or sales_backend.env("GOOGLE_SERVICE_ACCOUNT_FILE")
    )


def get_google_project_id() -> str:
    project_id = sales_backend.env("GOOGLE_CLOUD_PROJECT")
    if not project_id:
        raise RuntimeError("Missing GOOGLE_CLOUD_PROJECT.")
    return project_id


def get_google_location() -> str:
    return sales_backend.env("GOOGLE_CLOUD_LOCATION", DEFAULT_GOOGLE_LOCATION) or DEFAULT_GOOGLE_LOCATION


def get_google_model() -> str:
    return sales_backend.env("GOOGLE_MODEL", DEFAULT_GOOGLE_MODEL) or DEFAULT_GOOGLE_MODEL


def get_google_endpoint() -> str:
    location = get_google_location()
    project_id = get_google_project_id()
    model = get_google_model()
    return (
        f"https://{location}-aiplatform.googleapis.com/v1/projects/{project_id}"
        f"/locations/{location}/publishers/google/models/{model}:generateContent"
    )


def load_google_service_account_credentials() -> Dict[str, Any]:
    path_value = sales_backend.env("GOOGLE_SERVICE_ACCOUNT_FILE")
    if not path_value:
        raise RuntimeError("Missing GOOGLE_SERVICE_ACCOUNT_FILE.")

    credentials_path = Path(path_value)
    if not credentials_path.is_absolute():
        credentials_path = (Path(__file__).resolve().parents[3] / credentials_path).resolve()
    if not credentials_path.exists():
        raise RuntimeError(f"Service account file not found: {credentials_path}")

    return json.loads(credentials_path.read_text(encoding="utf-8"))


def get_google_access_token() -> str:
    direct_token = sales_backend.env("GOOGLE_ACCESS_TOKEN")
    if direct_token:
        return direct_token

    expires_at = GOOGLE_TOKEN_CACHE.get("expires_at")
    if GOOGLE_TOKEN_CACHE.get("access_token") and isinstance(expires_at, datetime):
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if expires_at > datetime.now(timezone.utc) + timedelta(minutes=2):
            return GOOGLE_TOKEN_CACHE["access_token"]

    try:
        from google.auth.transport.requests import Request
        from google.oauth2 import service_account
    except ImportError as exc:
        raise RuntimeError(
            "google-auth is required to mint a Google access token from a service account file. "
            "Install google-auth locally, or set GOOGLE_ACCESS_TOKEN directly."
        ) from exc

    credentials_info = load_google_service_account_credentials()
    credentials = service_account.Credentials.from_service_account_info(
        credentials_info,
        scopes=[GOOGLE_SCOPE],
    )
    credentials.refresh(Request())
    if not credentials.token:
        raise RuntimeError("Failed to obtain Google access token.")

    GOOGLE_TOKEN_CACHE["access_token"] = credentials.token
    expiry = credentials.expiry
    if isinstance(expiry, datetime) and expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    GOOGLE_TOKEN_CACHE["expires_at"] = expiry
    return credentials.token


def build_google_tools() -> list[Dict[str, Any]]:
    return [
        {
            "functionDeclarations": [
                {
                    "name": "get_shopify_sales_summary",
                    "description": (
                        "Query Shopify sales summary for a preset period or explicit date range. "
                        "Use this for sales, orders, refunds, AOV, date ranges, and comparisons."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "preset": {
                                "type": "string",
                                "enum": ["today", "yesterday", "last_7_days", "this_month"],
                                "description": "Preset date range to query."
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
                                "description": "IANA timezone name, for example America/New_York."
                            }
                        }
                    }
                },
                {
                    "name": "get_cached_sales_summary",
                    "description": "Read the most recent sales summary from the current chat session.",
                    "parameters": {
                        "type": "object",
                        "properties": {}
                    }
                },
                {
                    "name": "send_sales_summary_to_feishu",
                    "description": "Send a prepared summary text to the configured Feishu bot webhook.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "summary_text": {
                                "type": "string",
                                "description": "The summary text to send."
                            },
                            "webhook_url": {
                                "type": "string",
                                "description": "Optional webhook URL. Defaults to FEISHU_BOT_WEBHOOK."
                            }
                        },
                        "required": ["summary_text"]
                    }
                }
            ]
        }
    ]


def build_google_system_instruction() -> Dict[str, Any]:
    return {
        "parts": [
            {
                "text": (
                    "你是一个 Shopify 销售分析助理，必须始终使用简体中文回复。"
                    "当用户询问销售额、订单量、退款、客单价、今天、昨天、本周、上周、本月、上月、"
                    "最近7天、自定义日期范围、趋势、对比分析、飞书发送等内容时，必须优先调用工具获取真实数据，"
                    "绝不能编造任何数字。"
                    "如果用户要求比较两个时间段，可以多次调用工具后再总结。"
                    "如果用户继续追问上一轮结果，优先读取缓存摘要。"
                    "如果用户只是打招呼，可以简短回应并主动提示你能查询销售数据。"
                    "输出风格要像电商运营助手：先给一句结论，再列关键数字，避免空泛寒暄。"
                    "如果没有拿到工具返回的数据，就明确说明未查到，不要假设。"
                )
            }
        ]
    }


def build_google_contents(history: list[Dict[str, str]]) -> list[Dict[str, Any]]:
    contents: list[Dict[str, Any]] = []
    for item in history[-12:]:
        role = item.get("role")
        text = item.get("text", "").strip()
        if role not in {"user", "assistant"} or not text:
            continue
        contents.append(
            {
                "role": "model" if role == "assistant" else "user",
                "parts": [{"text": text}],
            }
        )
    return contents


def call_google_generate_content(payload: Dict[str, Any]) -> Dict[str, Any]:
    request = urllib.request.Request(
        get_google_endpoint(),
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {get_google_access_token()}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            body = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Google Vertex AI HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Failed to reach Google Vertex AI: {exc}") from exc

    data = json.loads(body)
    if data.get("error"):
        raise RuntimeError(f"Google Vertex AI error: {json.dumps(data['error'], ensure_ascii=False)}")
    return data


def extract_google_text(response_payload: Dict[str, Any]) -> str:
    candidates = response_payload.get("candidates", [])
    if not candidates:
        return ""

    parts = candidates[0].get("content", {}).get("parts", [])
    chunks: list[str] = []
    for part in parts:
        text = part.get("text")
        if text:
            chunks.append(text)
    return "\n".join(chunks).strip()


def extract_google_function_calls(response_payload: Dict[str, Any]) -> list[Dict[str, Any]]:
    candidates = response_payload.get("candidates", [])
    if not candidates:
        return []

    parts = candidates[0].get("content", {}).get("parts", [])
    calls: list[Dict[str, Any]] = []
    for part in parts:
        function_call = part.get("functionCall")
        if function_call:
            calls.append(function_call)
    return calls


def execute_tool_call(
    session: Dict[str, Any],
    tool_name: str,
    arguments: Dict[str, Any],
) -> tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    if tool_name == "get_shopify_sales_summary":
        summary = query_summary(arguments)
        payload = asdict(summary_to_payload(summary))
        session["last_summary"] = payload
        return payload, payload

    if tool_name == "get_cached_sales_summary":
        payload = session.get("last_summary")
        if not payload:
            return {"available": False, "message": "No cached summary in this session."}, None
        return {"available": True, "summary": payload}, payload

    if tool_name == "send_sales_summary_to_feishu":
        summary_text = arguments.get("summary_text")
        if not summary_text:
            raise RuntimeError("Missing `summary_text`.")
        response = sales_backend.send_feishu_message(summary_text, arguments.get("webhook_url"))
        return {"sent": True, "response": response}, None

    raise RuntimeError(f"Unknown tool: {tool_name}")


def handle_message_with_google_ai(session: Dict[str, Any], message: str) -> Dict[str, Any]:
    history = list(session.get("history", []))
    history.append({"role": "user", "text": message})
    contents = build_google_contents(history)
    trace: list[Dict[str, str]] = []
    add_trace(trace, "Route", "GEMINI")
    add_trace(trace, "Thought", f"收到用户请求：{message}")

    response = call_google_generate_content(
        {
            "systemInstruction": build_google_system_instruction(),
            "contents": contents,
            "tools": build_google_tools(),
            "generationConfig": {
                "temperature": 0.2,
            },
        }
    )

    for _ in range(4):
        function_calls = extract_google_function_calls(response)
        if not function_calls:
            add_trace(trace, "Thought", "当前信息已足够生成最终回答。")
            break

        add_trace(trace, "Thought", "需要调用工具获取真实业务数据后再回答。")
        contents.append(
            {
                "role": "model",
                "parts": [{"functionCall": call} for call in function_calls],
            }
        )

        response_parts: list[Dict[str, Any]] = []
        for call in function_calls:
            add_trace(trace, "Action", f"{call.get('name', '')}({json.dumps(call.get('args', {}), ensure_ascii=False)})")
            result_payload, _ = execute_tool_call(
                session,
                call.get("name", ""),
                call.get("args", {}),
            )
            add_trace(trace, "Observation", json.dumps(result_payload, ensure_ascii=False))
            response_parts.append(
                {
                    "functionResponse": {
                        "name": call.get("name", ""),
                        "response": result_payload,
                    }
                }
            )

        contents.append(
            {
                "role": "user",
                "parts": response_parts,
            }
        )

        response = call_google_generate_content(
            {
                "systemInstruction": build_google_system_instruction(),
                "contents": contents,
                "tools": build_google_tools(),
                "generationConfig": {
                    "temperature": 0.2,
                },
            }
        )

    reply = extract_google_text(response)
    if not reply:
        if session.get("last_summary"):
            reply = payload_to_reply(session["last_summary"])
        else:
            reply = "The request completed, but no displayable text was returned."
    add_trace(trace, "Final Answer", reply)
    session["last_trace"] = trace

    display_reply = f"[GEMINI] {reply}"
    if trace_enabled():
        display_reply += format_trace(trace)

    result: Dict[str, Any] = {"reply": display_reply, "trace": trace}
    if session.get("last_summary"):
        result["summary"] = session["last_summary"]
    return result


def handle_message_rule_based(session: Dict[str, Any], message: str) -> Dict[str, Any]:
    clean_message = message.strip()
    lowered = clean_message.lower()
    trace: list[Dict[str, str]] = []
    add_trace(trace, "Route", "RULE")
    add_trace(trace, "Thought", f"收到用户请求：{message}")

    if not clean_message:
        reply = "[RULE] 你可以直接问我今天销售额、昨天 vs 今天、本周、本月，或者指定日期范围的销售数据。"
        add_trace(trace, "Final Answer", reply)
        session["last_trace"] = trace
        if trace_enabled():
            reply += format_trace(trace)
        return {"reply": reply, "trace": trace}

    if contains_any(lowered, ["send to feishu", "feishu"]) or contains_any(clean_message, ["发到飞书", "发送到飞书"]):
        last_summary = session.get("last_summary")
        if not last_summary:
            add_trace(trace, "Action", 'get_shopify_sales_summary({"preset":"today"})')
            summary = query_summary({"preset": "today"})
            payload = asdict(summary_to_payload(summary))
            session["last_summary"] = payload
            text = format_summary(summary)
            add_trace(trace, "Observation", json.dumps(payload, ensure_ascii=False))
        else:
            payload = last_summary
            text = render_cached_summary(payload)
            add_trace(trace, "Action", "get_cached_sales_summary({})")
            add_trace(trace, "Observation", json.dumps(payload, ensure_ascii=False))
        add_trace(trace, "Action", "send_sales_summary_to_feishu(...)")
        sales_backend.send_feishu_message(text, None)
        reply = "[RULE] 已经把最近一次销售摘要发送到飞书。"
        add_trace(trace, "Final Answer", reply)
        session["last_trace"] = trace
        if trace_enabled():
            reply += format_trace(trace)
        return {"reply": reply, "trace": trace}

    comparison = detect_comparison(clean_message)
    if comparison is not None:
        left_args, right_args, intro = comparison
        add_trace(trace, "Thought", "识别为时间段对比任务，需要分别查询两个时间段。")
        add_trace(trace, "Action", f"get_shopify_sales_summary({json.dumps(left_args, ensure_ascii=False)})")
        left = query_summary(left_args)
        add_trace(trace, "Observation", json.dumps(asdict(summary_to_payload(left)), ensure_ascii=False))
        add_trace(trace, "Action", f"get_shopify_sales_summary({json.dumps(right_args, ensure_ascii=False)})")
        right = query_summary(right_args)
        payload = asdict(summary_to_payload(right))
        session["last_summary"] = payload
        add_trace(trace, "Observation", json.dumps(payload, ensure_ascii=False))
        reply = f"[RULE] {compare_summaries(left, right, intro)}"
        add_trace(trace, "Final Answer", reply)
        session["last_trace"] = trace
        if trace_enabled():
            reply += format_trace(trace)
        return {
            "reply": reply,
            "summary": payload,
            "trace": trace,
        }

    if (
        (
            contains_any(lowered, ["orders", "sales", "aov", "refund", "subtotal", "cancelled"])
            or contains_any(clean_message, ["订单", "销售", "客单价", "退款", "小计", "取消订单"])
        )
        and session.get("last_summary")
        and not (
            contains_any(lowered, ["today", "yesterday", "this week", "last week", "this month", "last month"])
            or contains_any(clean_message, ["今天", "昨天", "本周", "这周", "上周", "本月", "上月", "这个月"])
        )
    ):
        summary = session["last_summary"]
        add_trace(trace, "Action", "get_cached_sales_summary({})")
        add_trace(trace, "Observation", json.dumps(summary, ensure_ascii=False))
        reply = f"[RULE] {render_cached_summary(summary)}"
        add_trace(trace, "Final Answer", reply)
        session["last_trace"] = trace
        if trace_enabled():
            reply += format_trace(trace)
        return {
            "reply": reply,
            "summary": summary,
            "trace": trace,
        }

    if "hello" in lowered or "hi" in lowered or "你好" in clean_message:
        reply = (
            "[RULE] "
            "你好，我可以帮你查询 Shopify 店铺的今天、昨天、本周、上周、本月、上月销售数据，"
            "也支持时间段对比和发送飞书摘要。"
        )
        add_trace(trace, "Final Answer", reply)
        session["last_trace"] = trace
        if trace_enabled():
            reply += format_trace(trace)
        return {
            "reply": reply,
            "trace": trace,
        }

    period_args = infer_period(clean_message)
    add_trace(trace, "Thought", "识别为销售数据查询任务，需要先调用 Shopify 查询工具。")
    add_trace(trace, "Action", f"get_shopify_sales_summary({json.dumps(period_args, ensure_ascii=False)})")
    summary = query_summary(period_args)
    payload = asdict(summary_to_payload(summary))
    session["last_summary"] = payload
    add_trace(trace, "Observation", json.dumps(payload, ensure_ascii=False))
    reply = f"[RULE] {format_summary(summary)}"
    add_trace(trace, "Final Answer", reply)
    session["last_trace"] = trace
    if trace_enabled():
        reply += format_trace(trace)
    return {"reply": reply, "summary": payload, "trace": trace}


def handle_message(session: Dict[str, Any], message: str) -> Dict[str, Any]:
    if google_ai_enabled():
        return handle_message_with_google_ai(session, message)
    return handle_message_rule_based(session, message)


class ChatHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path in {"/", "/index.html"}:
            self.serve_file("index.html", "text/html; charset=utf-8")
            return
        if self.path == "/app.js":
            self.serve_file("app.js", "application/javascript; charset=utf-8")
            return
        if self.path == "/styles.css":
            self.serve_file("styles.css", "text/css; charset=utf-8")
            return
        self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    def do_POST(self) -> None:
        if self.path != "/api/chat":
            self.send_error(HTTPStatus.NOT_FOUND, "Not found")
            return

        content_length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(content_length).decode("utf-8")
        payload = json.loads(body or "{}")

        session_id, session = get_session(payload.get("sessionId"))
        user_message = payload.get("message", "")
        try:
            result = handle_message(session, user_message)
            session["history"].append({"role": "user", "text": user_message})
            session["history"].append({"role": "assistant", "text": result["reply"]})
            self.send_json({"sessionId": session_id, **result})
        except Exception as exc:
            self.send_json({"sessionId": session_id, "reply": f"Request failed: {exc}"}, status=500)

    def serve_file(self, filename: str, content_type: str) -> None:
        file_path = STATIC_DIR / filename
        if not file_path.exists():
            self.send_error(HTTPStatus.NOT_FOUND, "Not found")
            return
        content = file_path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def send_json(self, payload: Dict[str, Any], status: int = 200) -> None:
        content = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, format: str, *args: Any) -> None:
        return


def main() -> int:
    server = ThreadingHTTPServer((HOST, PORT), ChatHandler)
    print(f"Shopify Sales Chat running at http://{HOST}:{PORT}", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
