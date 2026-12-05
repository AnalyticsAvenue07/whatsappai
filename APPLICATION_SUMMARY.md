# CRM WhatsApp Integration — Application Summary

## Overview

**CRM WhatsApp Integration** is a three-tier integration platform that connects **TeleCRM** (a CRM system), **WhatsApp** messaging, and an **AI-powered customer support assistant** for **Analytics Avenue** (a data analytics and business intelligence company).

The application receives lead events from TeleCRM in real time, stores them in a PostgreSQL database, notifies a WhatsApp group, and can automatically reply to inbound WhatsApp messages using Groq AI (Llama 3.1). A React dashboard provides visibility into leads, conversations, and WhatsApp status.

**Version:** Backend API v2.0.0 (webhook-driven architecture)

---

## What This Application Does

| Capability | Description |
|---|---|
| **TeleCRM webhook ingestion** | Receives push events (`lead_created`, `lead_updated`, `status_changed`, etc.) from TeleCRM |
| **Lead persistence** | Creates or updates leads in PostgreSQL with full raw payload stored as JSON |
| **WhatsApp group alerts** | Posts formatted notifications to a configured WhatsApp group (e.g. "Crm Testing") |
| **AI auto-replies** | Uses Groq LLM to respond to inbound WhatsApp messages as a human-like support agent |
| **Real-time dashboard** | React UI with lead stats, charts, conversation history, and live WebSocket updates |
| **Manual messaging** | Admin can broadcast to the group or send individual WhatsApp messages from the UI |

---

## High-Level Architecture

```
┌─────────────┐     webhook POST        ┌──────────────────────────────────────┐
│   TeleCRM   │ ──────────────────────► │           FastAPI Backend            │
│  (Async API)│   /webhooks/telecrm     │  (Python, port 8000)                 │
└─────────────┘                         │                                      │
                                        │  • Auth (HMAC / token)               │
                                        │  • Normalise payload                 │
                                        │  • DB upsert (PostgreSQL)            │
                                        │  • Background: WhatsApp + WebSocket    │
                                        └──────────┬───────────────┬───────────┘
                                                   │               │
                              HTTP POST /send      │               │ WebSocket /ws
                                                   ▼               ▼
                                        ┌──────────────────┐  ┌─────────────┐
                                        │ WhatsApp Bridge  │  │   React     │
                                        │ (Node.js, 3001)  │  │  Frontend   │
                                        │ Baileys library  │  │ (port 3000) │
                                        └────────┬─────────┘  └─────────────┘
                                                 │
                                                 ▼
                                        ┌──────────────────┐
                                        │  WhatsApp Web    │
                                        │  (QR-linked)     │
                                        └──────────────────┘

Inbound WhatsApp messages:
  WhatsApp → Bridge → POST /webhooks/whatsapp/incoming → AI (Groq) → Bridge → WhatsApp reply
```

---

## Tech Stack

### Backend (`backend/`)

| Layer | Technology |
|---|---|
| Language | Python 3.11 |
| Web framework | FastAPI 0.104.1 |
| ASGI server | Uvicorn 0.24.0 |
| ORM | SQLAlchemy 2.0.23 |
| Database driver | psycopg2-binary 2.9.9 |
| Validation | Pydantic 2.5.0 |
| HTTP client | httpx 0.25.1 |
| AI | Groq SDK 0.4.2 (model: `llama-3.1-8b-instant`) |
| Real-time | WebSockets 12.0 |
| Migrations (listed, not configured) | Alembic 1.12.1 |
| Config | python-dotenv 1.0.0 |

### WhatsApp Bridge (`whatsapp-bridge/`)

| Layer | Technology |
|---|---|
| Runtime | Node.js |
| Web framework | Express 4.22.2 |
| WhatsApp client | @whiskeysockets/baileys 6.7.22 |
| QR display | qrcode-terminal |
| Logging | pino |
| Caching | node-cache |
| Config | dotenv |

### Frontend (`frontend/`)

| Layer | Technology |
|---|---|
| Framework | React 18.2 |
| Build tool | Create React App (react-scripts 5.0.1) |
| UI library | Material UI (MUI) 5.14 |
| Routing | react-router-dom 6.20 |
| HTTP | axios 1.6 |
| Charts | recharts 2.10 |
| Notifications | react-hot-toast |
| Real-time | Native WebSocket (not socket.io despite dependency) |

### Database

| Component | Technology |
|---|---|
| Primary DB | PostgreSQL |
| Default connection | `postgresql://crm_user:crm_password@localhost:5432/crm_whatsapp_db` |

---

## Project Structure

```
crm-whatsapp-integration/
├── backend/
│   ├── app/
│   │   ├── main.py                 # FastAPI entry, CORS, routers, WebSocket
│   │   ├── config.py               # Environment-based settings
│   │   ├── database.py             # SQLAlchemy engine & session
│   │   ├── models.py               # Lead, Conversation, Notification tables
│   │   ├── schemas.py              # Pydantic request/response models
│   │   ├── crud.py                 # Database CRUD operations
│   │   ├── websocket_manager.py    # WebSocket connection manager
│   │   ├── api/
│   │   │   ├── webhooks.py         # TeleCRM + WhatsApp incoming webhooks
│   │   │   ├── whatsapp.py         # Outbound WhatsApp API
│   │   │   ├── leads.py            # Lead read endpoints
│   │   │   └── conversations.py    # AI response generation
│   │   ├── services/
│   │   │   ├── telecrm_service.py  # Webhook auth, normalisation, notifications
│   │   │   ├── whatsapp_service.py # HTTP client to WhatsApp bridge
│   │   │   ├── message_handler.py  # Inbound message + AI pipeline
│   │   │   └── ai_service.py       # Groq LLM integration
│   │   └── utils/
│   │       └── helpers.py          # Phone validation, field extraction
│   ├── requirements.txt
│   ├── run.py                      # Uvicorn launcher
│   └── test_telecrm_auth.py        # TeleCRM token diagnostic script
│
├── whatsapp-bridge/
│   ├── index.js                    # Baileys connection + Express API
│   ├── package.json
│   └── auth_info/                  # Persisted WhatsApp session credentials
│
└── frontend/
    └── src/
        ├── App.js                  # Routes & theme
        ├── components/
        │   ├── Dashboard.jsx       # Stats, charts, recent leads
        │   ├── LeadList.jsx        # Searchable lead table
        │   ├── ConversationView.jsx# Chat UI with AI responses
        │   ├── WhatsAppChat.jsx    # Manual group/individual messaging
        │   └── NotificationBar.jsx # Real-time toast notifications
        └── services/
            ├── api.js              # REST client to backend
            └── websocket.js        # WebSocket client
```

---

## Core Business Logic

### 1. TeleCRM Webhook Flow (Primary Inbound Path)

**Endpoint:** `POST /webhooks/telecrm`

This is the **only** way leads enter the system. There is **no polling** and **no outbound calls** to TeleCRM's Sync API.

**Step-by-step:**

1. **Read raw body** — Required for HMAC signature validation before JSON parsing.
2. **Check `TELECRM_ENABLED`** — If disabled, return `{"status": "ignored"}`.
3. **Authenticate** the request using one of:
   - **HMAC-SHA256** (`x-telecrm-signature` header + `TELECRM_WEBHOOK_SECRET`) — preferred when secret is set.
   - **Token header** (`x-telecrm-token` or `x-access-token` or `Authorization: Bearer`) compared to `TELECRM_ACCESS_TOKEN`.
   - **Dev mode** — Accepts unauthenticated requests with a warning if neither secret nor token is configured.
4. **Parse JSON** payload from TeleCRM.
5. **Normalise** into a `NormalisedLead` object:
   - Extracts `event_type` from `event`, `eventType`, `type`, etc.
   - Finds lead data under `lead`, `leadData`, `data`, `contact`, or root.
   - Maps fields: `_id`/`id` → `lead_id`, `name`, `phone`/`mobile`, `email`, `status`, `source`.
   - For `status_changed` events, prefers `newStatus` / `new_status`.
6. **Database upsert:**
   - **New lead** → `crud.create_lead()` + create `Notification` record.
   - **Existing lead** → `crud.update_lead()` with merged fields and updated `data` JSON.
7. **Background tasks** (non-blocking):
   - Send formatted WhatsApp group notification via `TeleCRMService.send_whatsapp_notification()`.
   - Broadcast `lead_update` event over WebSocket to connected dashboard clients.

**Supported TeleCRM events:**

`lead_created`, `lead_updated`, `lead_assigned`, `status_changed`, `followup_added`, `lead_deleted`, `note_added`, `call_logged`, `email_sent` (unknown events are still processed generically).

---

### 2. Inbound WhatsApp Message Flow

**Endpoint:** `POST /webhooks/whatsapp/incoming`

Triggered by the WhatsApp bridge when a non-self message is received.

**Step-by-step:**

1. Bridge forwards `{ from, message, sender, isGroup, timestamp }` to the backend.
2. `MessageHandler.process_incoming_message()` runs in a background task:
   - **Lookup lead** by phone number (`crud.get_lead_by_external_id`).
   - **If no lead exists** → create a new lead with `source: "whatsapp"` and send a welcome message.
   - **Load conversation history** (last 10 messages).
   - **Generate AI response** via `AIService.generate_response()` using Groq.
   - **Save conversation** to the database.
   - **Send AI reply** back through the WhatsApp bridge to the sender.

**AI behaviour (`ai_service.py`):**

- System prompt positions the bot as a human Analytics Avenue support representative.
- Uses up to 10 prior conversation turns for context.
- Model: `llama-3.1-8b-instant` (configurable via `GROQ_MODEL`).
- Simple keyword-based sentiment detection (positive / negative / neutral).
- Falls back to a polite error message if Groq API fails.

---

### 3. Outbound WhatsApp Flow

**Path:** Backend → `WhatsAppService` → HTTP `POST {WHATSAPP_BRIDGE_URL}/send` → Baileys → WhatsApp

**Use cases:**

| Trigger | Message type |
|---|---|
| New TeleCRM lead event | Formatted group notification with emoji, name, phone, status, timestamp |
| Inbound WhatsApp (new contact) | Welcome message |
| Inbound WhatsApp (existing) | AI-generated reply |
| Dashboard `ConversationView` | Manual AI-assisted reply to lead |
| Dashboard `WhatsAppChat` | Group broadcast or individual message |

**Group resolution:** The bridge looks up groups by exact name match (`GROUP_NAME` env / `WHATSAPP_GROUP_NAME` config, default: "Crm Testing").

---

### 4. Real-Time Dashboard Updates

**WebSocket endpoint:** `ws://localhost:8000/ws`

The `ConnectionManager` broadcasts JSON messages to all connected clients:

```json
{
  "type": "lead_update",
  "lead_id": 42,
  "update_type": "created",
  "data": { "lead_id": "...", "name": "...", "phone": "...", ... }
}
```

Frontend components (`Dashboard`, `NotificationBar`) listen for these events and refresh data or show toast notifications.

---

## Database Schema

### `leads`

| Column | Type | Description |
|---|---|---|
| `id` | Integer (PK) | Internal auto-increment ID |
| `lead_id` | String (unique) | External TeleCRM ID or WhatsApp JID |
| `name` | String | Lead name |
| `phone` | String | Phone number |
| `email` | String | Email address |
| `status` | String | e.g. `new`, `contacted`, `converted` |
| `source` | String | e.g. `telecrm`, `whatsapp` |
| `data` | JSON | Full normalised payload + raw webhook data |
| `created_at` | DateTime | Auto-set on creation |
| `updated_at` | DateTime | Updated on modification |

### `conversations`

| Column | Type | Description |
|---|---|---|
| `id` | Integer (PK) | |
| `lead_id` | Integer (FK → leads) | |
| `message` | Text | Incoming user message |
| `response` | Text | AI or system response |
| `direction` | String | `incoming` or `outgoing` |
| `timestamp` | DateTime | |

### `notifications`

| Column | Type | Description |
|---|---|---|
| `id` | Integer (PK) | |
| `type` | String | Event type (e.g. `lead_created`) |
| `title` | String | |
| `message` | Text | |
| `data` | JSON | Associated lead data |
| `sent_to_whatsapp` | Boolean | Default `false` (not always updated) |
| `created_at` | DateTime | |

Tables are created automatically on startup via `Base.metadata.create_all()` — no Alembic migrations are set up in the repo.

---

## API Reference

### Health

| Method | Path | Description |
|---|---|---|
| GET | `/` | API info and version |
| GET | `/health` | Health check |

### Webhooks

| Method | Path | Description |
|---|---|---|
| POST | `/webhooks/telecrm` | TeleCRM Async event receiver |
| POST | `/webhooks/whatsapp/incoming` | Inbound WhatsApp message handler |

### Leads

| Method | Path | Description |
|---|---|---|
| GET | `/leads/` | List leads (paginated: `skip`, `limit`) |
| GET | `/leads/{lead_id}` | Get lead by internal ID |
| GET | `/leads/{lead_id}/conversations` | Get conversation history |

### Conversations

| Method | Path | Description |
|---|---|---|
| POST | `/conversations/{lead_id}/respond` | Generate AI response for a message |

### WhatsApp

| Method | Path | Description |
|---|---|---|
| POST | `/whatsapp/send` | Send message to number or group |
| GET | `/whatsapp/status` | Check bridge connection status |
| POST | `/whatsapp/group/broadcast` | Broadcast to "Crm Testing" group |

### WebSocket

| Path | Description |
|---|---|
| `/ws` | Real-time lead updates and notifications |

### WhatsApp Bridge API (port 3001)

| Method | Path | Description |
|---|---|---|
| GET | `/status` | Connection status, group ID, uptime |
| GET | `/health` | Simple health check |
| GET | `/groups` | List all WhatsApp groups |
| POST | `/send` | Send message (`to`, `message`, optional `group_name`) |
| POST | `/send-to-group` | Send to group by name |

---

## Frontend Pages

| Route | Component | Purpose |
|---|---|---|
| `/dashboard` | `Dashboard` | Lead counts, 7-day chart, recent leads, WhatsApp status |
| `/leads` | `LeadList` | Searchable, paginated lead table |
| `/leads/:leadId/conversations` | `ConversationView` | Chat history + AI-assisted replies |
| `/whatsapp` | `WhatsAppChat` | Manual group broadcast and individual messaging |

---

## Configuration (Environment Variables)

### Backend (`backend/.env`)

| Variable | Purpose | Default |
|---|---|---|
| `DATABASE_URL` | PostgreSQL connection string | `postgresql://crm_user:crm_password@localhost:5432/crm_whatsapp_db` |
| `TELECRM_ENTERPRISE_ID` | Enterprise ID (logging) | `""` |
| `TELECRM_ACCESS_TOKEN` | Webhook auth token from TeleCRM | `""` |
| `TELECRM_WEBHOOK_SECRET` | HMAC signing secret | `""` |
| `TELECRM_AUTH_HEADER_NAME` | Token header name | `x-telecrm-token` |
| `TELECRM_ENABLED` | Enable/disable TeleCRM processing | `true` |
| `GROQ_API_KEY` | Groq API key for AI | `""` |
| `GROQ_MODEL` | LLM model name | `llama-3.1-8b-instant` |
| `WHATSAPP_GROUP_NAME` | Target WhatsApp group | `Crm Testing` |
| `ADMIN_WHATSAPP_NUMBER` | Admin phone number | `""` |
| `WHATSAPP_BRIDGE_URL` | Bridge service URL | `http://localhost:3001` |
| `CORS_ORIGINS` | Allowed frontend origins | `["http://localhost:3000"]` |
| `SECRET_KEY` | App secret key | `change-me-in-production` |
| `LOG_LEVEL` | Logging level | `INFO` |

### WhatsApp Bridge (`whatsapp-bridge/.env`)

| Variable | Purpose | Default |
|---|---|---|
| `PORT` | Express server port | `3001` |
| `GROUP_NAME` | WhatsApp group to target | (must match backend `WHATSAPP_GROUP_NAME`) |

---

## How to Run

### Prerequisites

- Python 3.11+
- Node.js 18+
- PostgreSQL running with the configured database
- Groq API key (for AI replies)
- TeleCRM webhook configured to point to your public `/webhooks/telecrm` URL
- A WhatsApp account linked via QR code scan

### Start Services

```bash
# 1. Backend
cd backend
python -m venv venv
venv\Scripts\activate        # Windows
pip install -r requirements.txt
python run.py                # → http://localhost:8000

# 2. WhatsApp Bridge
cd whatsapp-bridge
npm install
npm start                    # → http://localhost:3001 (scan QR on first run)

# 3. Frontend
cd frontend
npm install
npm start                    # → http://localhost:3000
```

### TeleCRM Webhook Registration

In TeleCRM Dashboard → Integrations → Webhooks:

- **URL:** `https://<your-domain>/webhooks/telecrm`
- **Events:** `lead_created`, `lead_updated`, `lead_assigned`, `status_changed`, `followup_added`

---

## Key Design Decisions

1. **Webhook-only TeleCRM integration** — The v2.0 architecture removed polling and outbound TeleCRM API calls. Async API tokens are used only to *verify* inbound webhooks, not to query TeleCRM.

2. **Baileys over official WhatsApp Business API** — Uses an unofficial WhatsApp Web protocol via Baileys. This requires QR-based linking and session files in `auth_info/`, but avoids Meta Business API setup costs.

3. **Background task processing** — WhatsApp notifications and WebSocket broadcasts run as FastAPI `BackgroundTasks` so webhook responses return quickly (important because TeleCRM retries on non-2xx).

4. **Always return 200 on DB errors** — Prevents TeleCRM from retrying and creating duplicate processing; errors are logged for manual review.

5. **AI as first-line support** — Inbound WhatsApp messages are handled automatically with conversation history, positioning Analytics Avenue as always available.

---

## Known Limitations & Gaps

| Area | Detail |
|---|---|
| **No authentication on API** | Backend REST endpoints have no auth middleware |
| **Hardcoded URLs** | Frontend and bridge use `localhost` URLs (not env-configurable) |
| **No Alembic migrations** | Schema managed via `create_all()` only |
| **`sent_to_whatsapp` flag** | Created but not consistently updated after sending |
| **Group messages** | Inbound group messages are forwarded to backend but AI replies are suppressed for groups in the bridge |
| **Dashboard `getDashboardStats`** | Imported in `Dashboard.jsx` but not defined in `api.js` (unused dead import) |
| **`socket.io-client` dependency** | Listed in frontend `package.json` but native WebSocket is used instead |
| **WhatsApp ToS risk** | Baileys is unofficial; accounts can be banned by WhatsApp |
| **Legacy TeleCRM test script** | `test_telecrm_auth.py` tests Sync API search — not used by the webhook architecture |

---

## Summary

This application is a **real-time CRM-to-WhatsApp bridge** built for Analytics Avenue. TeleCRM pushes lead events via webhooks; the FastAPI backend stores them, alerts a WhatsApp group, and powers an AI chatbot for inbound customer messages. A React dashboard gives the sales/support team visibility into leads, conversations, and messaging tools — all connected through a Node.js WhatsApp bridge using the Baileys library.

**Data flows in one direction from TeleCRM (push only)** and **bidirectionally through WhatsApp** (notifications out, customer messages in with AI replies).
