# Shopify Sales Agent

This project is a local Shopify sales assistant.

It supports two modes:

- Rule-based mode when no Google model credentials are configured.
- Google Vertex AI mode when a Google access token or service account file is configured.

In Google Vertex AI mode, the chat server uses Gemini on Vertex AI for language understanding and tool selection, while Shopify remains the source of truth for sales data.

## Key files

- `plugins/shopify-sales-agent/servers/shopify_sales_chat.py`
- `plugins/shopify-sales-agent/servers/shopify_sales_mcp.py`
- `web/shopify-sales-chat/index.html`
- `web/shopify-sales-chat/app.js`
- `start-shopify-sales-chat.bat`
- `.env`

## Environment variables

Required Shopify config:

- `SHOPIFY_SHOP_DOMAIN`
- `SHOPIFY_ADMIN_ACCESS_TOKEN`
- `SHOPIFY_API_VERSION`

Optional business config:

- `DEFAULT_REPORT_TIMEZONE`
- `FEISHU_BOT_WEBHOOK`

Google Vertex AI config:

- `GOOGLE_CLOUD_PROJECT`
- `GOOGLE_CLOUD_LOCATION` default: `us-central1`
- `GOOGLE_MODEL` default: `gemini-2.5-flash`
- `GOOGLE_SERVICE_ACCOUNT_FILE`
- `GOOGLE_ACCESS_TOKEN`

Use one of the following authentication paths:

- Recommended: set `GOOGLE_SERVICE_ACCOUNT_FILE` to a local service account JSON file path and make sure `google-auth` is available in your Python environment.
- Alternative: set `GOOGLE_ACCESS_TOKEN` directly if you mint the bearer token elsewhere.

## Start

```bat
start-shopify-sales-chat.bat
```

Then open:

```text
http://127.0.0.1:8765
```

## What changed

- Replaced OpenAI integration with Google Vertex AI Gemini.
- Added Gemini tool calling for Shopify sales summary lookup and Feishu sending.
- Kept the old rule-based fallback when no Google credentials are configured.
