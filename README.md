# Whisker

**Self-hosted messaging, WebRTC audio/video calling, file transfer, and AI agent connectivity — with zero-app visitor access and battery-friendly FCM push wake-ups.**

Whisker pairs an **Android Mobile App** with a lightweight Python **Home Server**, **Web Visitor Portal** (`/`), drop-in **Embed Widget** (`/widget.js`), **Admin Console** (`/admin`), **Python CLI** (`whisker`), and zero-dependency **MCP Server** (`whisker mcp`).

---

## Screenshots

| Mobile App | Live WebRTC Call | Web Visitor Portal | Embed Widget | Admin Console |
| :---: | :---: | :---: | :---: | :---: |
| ![Mobile Overview](doc/screenshots/mobile_overview.png) | ![WebRTC Call](doc/screenshots/mobile_webrtc_call.png) | ![Web Visitor Portal](doc/screenshots/web_visitor.png) | ![Embed Widget](doc/screenshots/embed_widget.png) | ![Admin Console](doc/screenshots/admin_console.png) |

---

## Key Features

- **Strict Two-Endpoint JSON API**: `GET /api/public`, `POST /api/public`, and `POST /api/host` (query parameters and legacy `/api/*` routes are disabled).
- **Default-On E2EE Chat**: X25519 + HKDF-SHA256 + AES-256-GCM encryption for chat text messages (`is_encrypted: true`); files, thumbnails, and signaling use transport/token auth, and WebRTC media uses DTLS-SRTP.
- **Zero-App Access**: Guests reach you from `/` or by embedding `<script src="http://<server>:3000/widget.js"></script>`.
- **Multi-Server & Federation**: Connect one mobile app to multiple Home Servers, pair companion devices via Admin approval (Zero-PIN), and chat/call peer-to-peer on the same server or across servers via invite links.
- **Battery-Friendly Push**: Zero-metadata FCM HTTP v1 tickles wake the Android app on demand — no background polling or persistent mobile SSE streams.
- **WebRTC Calling & Media**: Bidirectional audio/video across Mobile, Web, Embed Widget, and Python CLI (with `--save-streams` recording and headless fallback).
- **AI Agent Ready (MCP + Watcher)**: Zero-dependency JSON-RPC 2.0 stdio MCP server exposing **10 tools**, 3 resources, and 2 prompts, plus event-driven wake-up via `whisker watch` / `whisker-watch`.

---

## Quick Start

### 1. FCM Push Setup (One-Time)

Create at least one Firebase project at [console.firebase.google.com](https://console.firebase.google.com), accept the Google Cloud & Firebase terms, then run:

```bash
whisker setup-fcm
# or: python3 -m whisker setup-fcm
```

This generates `whisker-push-sa.json`, which you can upload in the Web Admin Console (`/admin`).

### 2. Start the Home Server

**Python:**

```bash
pip install .
whisker server --name "Home Base" --port 3000 --admin-password "your-password"
```

*(Without installing: `python3 -m whisker server --name "Home Base" --port 3000 --admin-password "your-password"`. If `--admin-password` and `ADMIN_PASSWORD` are omitted, the fallback default is `admin`.)*

**Docker (Alpine ~50 MB, WSL Containers / Podman / Cloud Run compatible):**

```bash
docker compose up -d
```

Or build directly with `Dockerfile` / `Dockerfile.server`:

```bash
docker build -t whisker-server .
docker run -d \
  --name whisker \
  -p 3000:3000 \
  -v whisker_data:/data \
  -e SERVER_NAME="Home Base" \
  -e ADMIN_PASSWORD="your-password" \
  whisker-server
```

Open **`http://localhost:3000/admin`** to monitor devices, upload your FCM service account JSON, manage invites, toggle `allow_direct_calls` / `allow_widget`, transfer Admin rights, and configure file storage (default `/data/files`).

### 3. Pair the Android Mobile App

1. Open **Whisker** on Android and add a **Home Server** card with your server URL.
2. The first paired device is automatically approved as **Admin**; subsequent mobile devices appear as **Pending Companion Requests** for approval.
3. Share single-use `/invite/<code>` links to pair friends, browsers, CLI clients, or AI agents.

### 4. Python CLI (`whisker`)

Each `(username, server_name)` pairing creates `whisker_client_<user>_<server>.db` and `.<user>_<server>.secret` (`0600`). A single DB in the current directory is auto-selected; otherwise pass `-u` / `-s` / `--db`.

```bash
whisker init "http://<server>:3000/invite/CODE" --name "alice" --server "Home Base"
whisker clients
whisker info
whisker send "Hello from CLI!"
whisker send-file ~/Pictures/photo.jpg
whisker call -v /dev/video0 -a pulse --save-streams
whisker listen --all --storage-dir ./downloads
whisker remove -u "alice" -s "Home Base"   # deletes .db; keeps .secret so old messages stay readable
```

### 5. AI Agents (MCP Server & Event-Driven Watcher)

```bash
# Start MCP server (stdio JSON-RPC 2.0, zero external dependencies):
whisker mcp          # or: whisker-mcp / python3 -m whisker.mcp

# Event-driven wake-up watcher (writes whisker.attn atomically and exits on new host message):
whisker watch        # or: whisker-watch / python3 -m whisker.watcher
```

See [`doc/skills.md`](doc/skills.md) for Claude Desktop / Cursor configs, all 10 tools, and the watcher runbook.

---

## Documentation

- **[`doc/requirements.md`](doc/requirements.md)** — System architecture, Two-Endpoint JSON API, SQLite schema, multi-server model, WebRTC `call_id` protocol, and deployment specs.
- **[`doc/e2ee.md`](doc/e2ee.md)** — X25519 + HKDF-SHA256 + AES-256-GCM encryption specification, scope, key storage, and fallback behavior.
- **[`doc/skills.md`](doc/skills.md)** — MCP server setup, 10-tool reference, resources/prompts, and event-driven `whisker watch` agent wake-up guide.

---

## Disclaimer

This codebase was put together with the assistance of Google AI Studio.
