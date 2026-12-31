# Whisker System Requirements Specification

## 1. Executive Overview & System Architecture

**Whisker** is a secure, privacy-focused WebRTC communication gateway system supporting low-latency peer-to-peer audio/video calls, real-time messaging, guest request approval flows, and local tunnel connectivity.

The system consists of three primary components:
1. **Whisker Mobile Gateway App**: Primary host interface, WebRTC signaling endpoint, notification receiver, and call management hub (Android active; native iOS in roadmap).
2. **Whisker Home Server & CLI (`whisker`)**: Unified PyPI-compatible Python package (`whisker/server.py`, `whisker/cli.py`, `whisker/fcm.py`) acting as an event queue, FCM push tickle hub, WebRTC signaling bridge, and scriptable CLI client engine.
3. **Whisker Web Visitor Client (`whisker/index.html`)**: Web application served directly by the Home Server allowing instant visitor access, instant messaging, and audio/video calling without user registration or app installation.

---

## 2. Whisker Mobile App (Android Client) Requirements

### 2.1 Target API Level & Legacy Android Device Support (Repurposing Old Phones)
- **Minimum Supported API Version**: **API Level 23 (Android 6.0 Marshmallow)**.
  - **Rationale**: To maximize hardware reuse and allow older smartphones (from 2015+) to be repurposed as dedicated IP cameras, doorbell hubs, and Whisker gateways, the minimum SDK is pegged to the lowest viable API level permitted by modern Google Play Services and Firebase Messaging SDKs.
  - **Language & Runtime Compatibility**: Core Library Desugaring (`desugar_jdk_libs`) is enabled to allow modern Java 8+ APIs and Kotlin coroutines/flows to run seamlessly on Android 6.0+ devices without runtime missing symbol exceptions.
  - **Permission & Hardware Handling**:
    - Leverages dynamic runtime permissions (`CAMERA`, `RECORD_AUDIO`) introduced in Android 6.0 (API 23).
    - Features defensive camera hardware checks (`android.hardware.camera`, `android.hardware.camera.autofocus` declared with `required="false"`) ensuring smooth operation even on legacy devices with partial or front-only camera modules.
    - Uses backward-compatible screen wake & lockscreen dismissal flags (`FLAG_SHOW_WHEN_LOCKED`, `FLAG_TURN_SCREEN_ON`, `FLAG_KEEP_SCREEN_ON`, `FLAG_DISMISS_KEYGUARD`) alongside modern Android O+ APIs so incoming video calls wake legacy displays reliably.
    - Employs version-gated notification channels (supporting legacy notifications on Android 6.0-7.1 and Notification Channels on Android 8.0+).

### 2.2 Core Functionality
- **Home Server Connectivity**:
  - Connects to the Home Server via standard HTTP/HTTPS API routes.
  - Pure FCM Signaling & Battery Efficiency: When the app is in the background or dormant, persistent background connections (such as continuous SSE background streams or background polling loops) are explicitly prohibited to maximize battery life. Background event fetching is triggered strictly on-demand when an FCM push tickle notification is received. The app connects to the Home Server to fetch pending events and sync data (`/api/host`), processes the events, and immediately returns to a low-power sleep state.
  - Active Foreground Health & Client Presence Polling: When the mobile app is open and active in the foreground, the app runs a lightweight foreground polling loop to query client online statuses and verify server health, keeping the real-time Connection bubble and guest online indicators up-to-date.
  - No Battery Optimization Exemption Required: Every feature and background/Doze wakeup function must work out-of-the-box on standard Android power management without requiring battery optimization exemptions (`REQUEST_IGNORE_BATTERY_OPTIMIZATIONS`) or special whitelisting.
- **WebRTC Calling & Video**:
  - Receives incoming calls and places outgoing WebRTC audio/video calls with guest clients with live video rendering and WebRTC PeerConnection setup.
  - Requests runtime CAMERA and RECORD_AUDIO permissions upon setup and gracefully falls back to synthetic video/audio generators if physical media hardware is unavailable.
  - Handles SDP exchange (`offer`, `answer`) and WebRTC ICE candidate signaling (`webrtc_ice_candidate`) through the Home Server event pipeline.
- **Client & Access Control**:
  - Manages guest visitor approval flows (approving or rejecting pending guest registration requests).
  - Generates single-use guest invite links and codes for fast onboarding.
  - Maintains guest client profiles and active messaging threads.
- **Real-Time Messaging & Historical Chain Sync**:
  - Bidirectional text chat with approved guest clients.
  - Automatically syncs complete message history chains using `previousMessageId` links and `POST /api/host` (`action: "get_message"`, `message_id` in JSON body) when receiving new message event notifications.
  - Message status delivery indicators and thread organization.

### 2.3 Home Server Configuration UI (Multi-Server Cards)
- **Per-Server Cards**: Each configured Home Server is managed via its own server card and edit dialog (no single-server global Settings screen).
- **Fields & Actions**:
  - **Home Server Address** (`serverUrl`) and resolved **Server Name** (fetched from the server).
  - Server enable/disable toggle (sends `POST /api/host` `{ "action": "host_offline" }` when disabled).
  - Role/approval indicator (`ADMIN` / `COMPANION` / `PENDING`), `Calls ON/OFF` (`allow_direct_calls`), and `Widget ON/OFF` (`allow_widget`) toggles.
  - **Home Server Access Key** and **FCM Push Token** registration/status management.

---

## 3. Whisker Home Server (`whisker server`) Requirements

### 3.1 Architecture & Storage
- **Runtime**: Python 3.7+ standalone HTTP server with minimum dependencies (`sqlite3`, `requests`).
- **Data Persistence**:
  - Primary: SQLite database engine (`sqlite3` / `better-sqlite3`).
  - Fallback: Graceful in-memory data store if SQLite native drivers are unavailable.
- **Database Schema (`whisker/db.py`)**:
  - `requests`: `uuid` (PK), `name`, `reason`, `status` (`PENDING` / `APPROVED`), `token`, `created_at`, `client_type` (default `'WEB'`, supports `'WEB'`, `'CLI'`, `'EMBED'`, `'MCP'`, `'MOBILE'`), `server_address` (default `'local'`), `remote_uuid`, `remote_token`, `push_token`, `target_host_uuid`.
  - `hosts`: `uuid` (PK), `username`, `pin_token`, `push_token`, `is_admin`, `status`, `created_at`, `allow_direct_calls` (default `0`), `allow_widget` (default `1`).
  - `client_host_approvals`: `client_uuid`, `host_uuid` (composite PK).
  - `invites`: `code` (PK), `name`, `used` (`0`/`1`), `created_at`, `host_uuid`.
  - `messages`: `id` (PK), `client_uuid`, `host_uuid`, `sender` (`guest`/`phone`), `text`, `file_path`, `created_at`, `previous_message_id`, `is_encrypted` (`0`/`1`).
  - `host_events`: `id` (PK), `type`, `payload`, `created_at`, `host_uuid`.
  - `guest_events`: `id` (PK), `client_uuid`, `type`, `payload`, `created_at`, `host_uuid`.
  - `client_presence`: `uuid` (PK), `is_online` (`0`/`1`), `last_seen`.
  - `client_status_logs`: `id` (INTEGER PK AUTOINCREMENT), `uuid`, `status`, `timestamp`.
  - `settings`: `key` (PK), `value` (including `server_name`, `server_uuid`, `server_pub_key`, `admin_password`, `files_storage_path`, and FCM service account config).

### 3.2 Strict Two-Endpoint JSON API (`/api/public` & `/api/host`)
Whisker enforces a strict Two-Endpoint API model. URL query parameters on any `/api/*` route return **`400 Bad Request`**, `GET /api/host` returns **`405 Method Not Allowed`**, and all legacy `/api/*` routes return **`404 Not Found`**.

1. **`POST /api/host` (Unified Host, Admin, Guest & Signaling Dispatcher)**:
   - **Access**: Host Bearer token (`Authorization: Bearer <pin_token>`), Admin token (`admin_login`), or guest `uuid`/`token` in JSON body depending on action.
   - **Actions**:
     - `sync` / `status` / `ping`: Combined identity (`me`), pending events (`events`), clients, invites, and FCM config (supports `fcm_hash` unchanged shortcut).
     - `register_mobile` / `register`: Pairs or registers mobile host credentials (`username`, `pin_token`, `push_token`, `public_key`).
     - `get_message` / `message_lookup`: Fetches a single message by `message_id`.
     - `messages` / `get_messages`: Retrieves message history for a client UUID or host.
     - `events` / `stream`: Opens the SSE event stream for host or guest (`Accept: text/event-stream`).
     - `ack` / `clear_event`: Acknowledges processed host events (`eventId`).
     - `host_offline` / `disconnect` / `offline`: Marks host immediately offline (clearing `host_last_seen` and active streams).
     - `register_push` / `update_push`, `fcm_config`, `upload_sa` / `upload_service_account`: Push token and FCM service account management.
     - `direct_calls` / `allow_direct_calls`, `widget_access` / `allow_widget`: Per-host visitor toggles.
     - `create_invite` / `invite`, `delete_invite` / `revoke_invite`, `invites` / `get_invites`: Single-use invite management.
     - `approve_host` / `reject_host`, `approve_client` / `reject_client`, `delete_client` / `remove_client` / `remove_contact` / `delete_host`, `transfer_admin` / `switch_admin`: Approval and admin controls.
     - `admin_login`, `admin_logout`, `admin_overview`, `admin_config` / `save_config`: Web Admin Console (`/admin`) authentication and configuration.
     - `claim_remote_invite`: Cross-server mobile peer invite claim.
     - `file_upload` / `upload`, `file_download` / `download` / `file`: Token-authenticated file upload and download under `files_storage_path` (default `/data/files`).
     - `call_status` / `call_state`: Active call session lookup.
     - `response` / `chat_message` / `message` / `call` / `signal` / `hangup` / `registration_response` / `mobile_pairing_response`: Messaging, approvals, and WebRTC signaling.
   - **Message Encryption Fields**: Encrypted chat messages use `text` (Base64 `IV[12] || Ciphertext || Tag[16]`) paired with `is_encrypted: true`.

### 3.3 Public Discovery & Guest Endpoints
1. **`GET /api/public` (Unauthenticated Discovery & Health, no query string)**:
   ```json
   {
     "status": "ok",
     "server_name": "Home Base",
     "version": "0.1.0",
     "sa_configured": true,
     "push_configured": true,
     "host_connected": true,
     "host_reachable": true,
     "allow_direct_calls": true,
     "direct_call_hosts": ["Host Name"],
     "available_hosts": [ { "uuid": "...", "name": "Host Name", "online": true } ],
     "server_uuid": "srv_<hex>",
     "public_key": "srv_<hex>"
   }
   ```
2. **`POST /api/public` (Unauthenticated Guest Entry Actions)**:
   - `action: "claim_invite"` / `"claim"`: Claims a single-use invite code (`code`, `client_type`, `public_key`, optional `name`).
   - `action: "register"` / `"register_visitor"`: Submits a visitor access request (`uuid`, `name`, `reason`, `public_key`).
   - Any other body returns the same discovery payload as `GET /api/public`.

---

## 4. Web Visitor Application (`whisker/index.html`) Requirements

- **Responsive Web Portal**: Served directly by `whisker/server.py` at the server root URL.
- **Multi-Connection Browser Management**:
  - Automatically manages multiple paired host sessions in browser `localStorage` (`whisker_connections`).
  - Top navigation bar features a dynamic **Connected Devices** dropdown switcher showing paired host names, active indicator, and one-click session switching or manual invite code claiming.
- **Active Call Expansion**:
  - When an audio or video call is active, the call video window expands to fill the full container width and height (up to 2/3 view on mobile screens).
  - The instant messages thread smoothly re-positions below the active video element.
- **Interactive Header Connectivity Status**:
  - Clicking the "Connected" system status bubble opens a comprehensive **Connectivity Modal**.
  - Modal displays live status for Home Server, Mobile Phone App (Online/Sleeping), Direct Socket Stream, FCM Push Notifications, Guest Name, and Client UUID.
- **Clean Aesthetic & Mobile First**:
  - Minimal top padding between header and main control area.
  - "Instant messages:" thread view with local clear capabilities.
  - Synthetic canvas/AudioContext media stream generator fallback when webcam/mic permission is denied or unsupported in browser environment.

---

## 5. Whisker Python CLI (`whisker`) Requirements

### 5.1 Local Persistence & Per-Profile CLI Storage
- **Storage**: Each `(username, server_name)` pairing is stored in its own SQLite database file (`whisker_client_<username>_<server_name>.db`) with a matching private key file (`.<username>_<server_name>.secret`, mode `0600`).
- **Database Table**: `config` key-value table storing credentials and server metadata for that profile.
- **Profile Resolution**: When a single client DB exists in the working directory it is auto-selected; otherwise disambiguate with `-u <user>`, `-s <server>`, or `--db <file>`.

### 5.2 Commands & Workflows
1. `whisker server --name <NAME> [--port PORT] [--db DB_FILE] [--admin-password PWD]`: Starts the Home Server (default admin password fallback: `admin`).
2. `whisker init <invite_url> [--name USER] [--server SERVER] [--db DB_FILE]`: Claims an invite via `POST /api/public` (`action: "claim_invite"`), generating/reusing `.<user>_<server>.secret` and creating `whisker_client_<user>_<server>.db`.
3. `whisker clients` *(aliases: `client`, `list-clients`, `dbs`)*: Lists local client databases in the current directory. (`connections` and `switch` are legacy informational aliases only.)
4. `whisker remove [-u USER] [-s SERVER] [--db DB_FILE]` *(aliases: `delete`, `disconnect`)*: Deletes the local `.db` file while **intentionally keeping** `.<user>_<server>.secret` so historical encrypted messages remain readable.
5. `whisker send [-u USER] [-s SERVER] [-c CONTACT] [--db DB_FILE] <message>`: Sends an E2EE text message via `POST /api/host` (`action: "message"`).
6. `whisker send-file [-u USER] [-s SERVER] [-c CONTACT] [--db DB_FILE] <file_path>`: Uploads and sends a file or photo via `POST /api/host` (`action: "file_upload"`).
7. `whisker call [-u USER] [-s SERVER] [-c CONTACT] [-v DEV] [-a DEV] [--save-streams] [--db DB_FILE]`: Initiates a WebRTC A/V call via `POST /api/host` (`action: "call"`).
8. `whisker listen [-u USER] [-s SERVER] [-c CONTACT] [-v DEV] [-a DEV] [--save-streams] [--all] [--storage-dir DIR] [--db DB_FILE]`: Listens on SSE (`POST /api/host` `action: "events"`), auto-downloads incoming files (default `./downloads`), and auto-answers calls.
9. `whisker watch [-u USER] [-s SERVER] [-c CONTACT] [--db DB_FILE] [--directory DIR] [--timeout SEC] [--attn-file PATH]` *(also `whisker-watch` / `python3 -m whisker.watcher`)*: Event-driven SSE watcher that atomically writes `whisker.attn` and exits on new host messages to wake AI agent harnesses.
10. `whisker info [-u USER] [-s SERVER] [-c CONTACT] [--db DB_FILE]`: Displays client configuration and queries `GET /api/public` for server reachability and push status.
11. `whisker setup-fcm`: Runs the interactive Firebase / FCM OAuth2 service account setup tool.
12. `whisker mcp [--directory DIR]`: Starts the zero-dependency JSON-RPC 2.0 stdio MCP server.

---

## 6. Security, Authentication & Data Flow Protocols

1. **Host Authentication & Dynamic Pairing**:
   - The Mobile Gateway App authenticates to the Home Server using the **Home Server Access Key** sent in the `Authorization: Bearer <HOME_SERVER_ACCESS_KEY>` HTTP header.
   - On initial setup, the Home Server starts in uninitialized pairing mode. When the Mobile Gateway App makes its first API call, the Home Server pairs and locks onto the app's randomly generated Access Key (persisting it in the `settings` database).
   - Once paired, the Home Server restricts all subsequent `/api/host` host operations to requests carrying this exact Access Key, ensuring only one mobile app instance is linked and preventing unauthorized third-party access.
2. **Guest Authentication**:
   - Guests are issued a unique `uuid` and `token` upon registration approval or invite code claim.
   - Guest requests require valid `uuid` and `token` pairs verified against approved database records.
3. **Pure FCM Push Tickle Architecture & Battery Preservation**:
   - When a guest posts a call, message, or invite claim event, the Home Server enqueues the event and triggers an FCM HTTP v1 "tickle" payload via Google's OAuth2 service account credentials (`whisker-push-sa.json`) to wake up or notify the Whisker Mobile Gateway App.
   - FCM HTTP v1 authentication uses Google OAuth2 JWT tokens dynamically generated from `whisker-push-sa.json` (created via `whisker setup-fcm`). Legacy FCM server keys are deprecated and removed.
   - Zero Metadata in Push Messages: Push notifications never include message text, sender names, contact UUIDs, tokens, or SDP. Message/request wake events (`message`, `visitor`, `invite_claimed`, `mobile_pairing`) include a generic zero-metadata `notification` block (`messages_channel`) alongside `data` for non-root microG Doze alerting. Incoming calls (`call`, `webrtc_call_initiate`) remain `HIGH`-priority data-only so `MyFirebaseMessagingService` can post a `setFullScreenIntent` call notification on `incoming_calls_channel` (even as a fallback when Doze blocks background sync). Silent control events (`invites_updated`, ICE candidates, answer/hangup) also remain data-only.
   - The Mobile App relies strictly on FCM push notifications to trigger fetching pending events from `/api/host` on-demand when in the background or dormant. Continuous background SSE streams and background polling loops are explicitly prohibited to conserve mobile device battery.
   - When the mobile app is open in the foreground, a lightweight foreground presence/health polling loop is permitted to maintain accurate real-time connection bubbles and client online status indicators.
   - No battery optimization exemption is required for standard operation.

---

## 8. Multi-Mobile App Support (Implementation Requirements)

As part of the roadmap for supporting multiple mobile apps on a single Home Server, the following architecture and behavioral rules apply:

### 8.1 First Pairing (Admin Mobile App)
- **Auto-Approval**: The first mobile app to pair with the Home Server is automatically approved and becomes the **Admin** of the server.
- **Username Requirement**: The user must specify a **Username** in addition to the Home Server Address during pairing. This username is displayed in the web client and CLI.
- **ID-Based Connection**: Connections and routing remain ID-based (UUID). The mobile app can dynamically change its username at will without losing functionality. The Home Server will silently inform web/cli clients of this username change.
- **Legacy Compatibility**: For the first paired app, the setup experience and HTML presented to the web client remain identical to the single-host setup.

### 8.2 Subsequent Pairings (Secondary Mobile Apps)
- **Admin Approval Required**: A second (and any subsequent) mobile app attempting to pair must be explicitly approved by the Admin mobile app.
- **Pairing Request UI**: The pairing request appears in the Admin's mobile app similar to a web/cli visitor request, but is clearly badged and prioritized as a **Mobile App Pairing Request**.
- **Early FCM Registration**: Secondary mobile apps must register their FCM push token *during* the initial pairing request (before approval). 
- **Approval/Rejection Tickles**: The Admin's response (approve/reject) triggers an FCM tickle to the secondary mobile app. In the case of a rejection, the rejection status is exceptionally included directly in the FCM tickle payload, because the rejected app lacks the API credentials to fetch events from the Home Server's restricted endpoints.

### 8.3 Web & CLI Client Isolation
- **Scoped Visibility**: Web and CLI clients only have access to, and knowledge of, the specific mobile app(s) that invited or approved them. Other paired mobile apps on the same Home Server are completely invisible to them.
- **CLI `--contact` Parameter**: The `whisker` CLI will introduce a `--contact` parameter. If a CLI client has been approved by multiple mobile apps on the same Home Server, this parameter specifies which mobile app to message or call.
- **Web Client Contact Selection**: If a web client is approved by or holds invites for more than one mobile app on the same Home Server, the web client's landing page will present a contact selection screen before initiating communication.

### 8.4 Future-Proofing
- The implementation data model and routing logic supports direct connections (messaging/calling) between different mobile apps on the same Home Server, as well as cross-server federation.

### 8.5 Identified Edge Cases & Architectural Adjustments
1. **Unauthenticated FCM Registration (Edge Case)**: Secondary mobile apps submit their FCM token during the pairing request (`POST /api/host` with `action: "register_mobile"`) before approval.
2. **Data Model Restructuring**: The Home Server's database utilizes a dedicated `hosts` table (`host_uuid`, `username`, `pin_token`, `push_token`, `is_admin`, `status`) to replace global single-host settings entries.
3. **Routing Relationships**: The `requests`, `messages`, and `events` tables include `host_uuid` foreign keys to support multi-host isolation and targeted routing.
4. **Admin Single Point of Failure**: If the sole Admin mobile app is uninstalled or disconnected permanently, the Home Server can be reset or a secondary host promoted via CLI.
5. **FCM Payload Limits**: Rejection data sent in the FCM tickle is kept minimal to strictly adhere to FCM's 4KB data payload limits.

### 8.6 Multi-Server Architecture, Server Naming & Admin Approval Scheme (Zero-PIN Pairing)
- **Equal Status for All Home Servers**: Every registered Home Server operates on an equal status without any 'primary' server designation. During initial app setup, configuring the first server provides an unconfigured starting point, but once saved, all registered home servers maintain equal peer status.
- **Server Name Attribution**: In addition to its host/IP address, each Home Server has a distinct name configured via the `--servername` (or `--server-name`) CLI argument on `whisker server`.
- **Zero-PIN Admin Approval Scheme**:
  - Home Server cards and server configuration dialogs in the mobile app do not require manual PIN entry.
  - The initial pairing of the first mobile app to an unconfigured Home Server automatically approves that mobile app as the Admin connection (`is_admin: 1`, `status: APPROVED`).
  - For all subsequent companion mobile app connections, pairing requests are registered as `PENDING` and enqueued as `mobile_pairing_request` events delivered directly to the Admin mobile app.
  - The Admin mobile user reviews and approves or rejects companion pairing requests directly in the mobile app's Approvals interface. No manual PIN exchange or entry is required.
- **Contact Server Attribution & Subtle Connection Indicators**:
  - All approved contacts (Web, CLI, and Mobile) prominently display their Home Server name and address.
  - Mobile app contacts never display `local (Same Server)`; they always display the server name and address like Web and CLI clients.
  - Mobile app contact cards subtly indicate whether a connection is via a **Shared Home Server** (both peers connected through the same server) or **Indirect** (cross-server federation where peers are hosted on different home servers).
  - CLI clients receive their own dedicated `CLI Client` badge across the application, distinct from `Web Client`.

---

## 9. Mobile-to-Mobile Messaging & Communication Specification

Whisker supports full-duplex messaging, media transfer, and WebRTC audio/video calls directly between mobile apps—both on the **same Home Server** (shared server) and across **different Home Servers** (indirect remote federation).

### 9.1 Technical Architecture & Signaling Flow

1. **Shared Home Server (Both Peers on the Same Home Server)**:
   - Mobile apps paired to the same Home Server communicate using the internal event broker (`_notify_host_streams`) as web and CLI clients.
   - Outgoing messages and WebRTC SDP offers/answers are posted to the Home Server's unified response/message endpoints with the target peer's `host_uuid`.
   - The Home Server enqueues the event, pushes an FCM tickle to the target mobile device, and delivers the event payload upon retrieval.
   - **UI Representation**: The contact card and chat header display `📱 Mobile App`, the Home Server name and address (e.g. `Living Room (http://192.168.1.50:3000)`), and a subtle `🔗 Shared Server` indicator.

2. **Cross-Server (Indirect / Remote Home Server Federation)**:
   - When connecting mobile apps across different Home Servers, Home Server A acts as a client on Home Server B and vice versa, establishing a symmetric bidirectional channel.
   - **Invite Mechanism**: Connection uses the same invite structure as standard visitors (`http://<remote-server-address>/invite/<invite-code>`).
   - **Claim Flow**: The local mobile app enters or scans the invite URL via the **Connect Peer via Invite** dialog (`POST /api/host` with action `claim_remote_invite` or direct client claim). The local client claims the invite on the remote server, obtaining a guest `uuid` and `token` alongside the remote server's address.
   - **Outbound Signaling & Messaging**: When messaging or calling a remote mobile peer, the local app issues `POST /api/host` requests (`action`: `"message"`, `"call"`, `"signal"`, `"hangup"`) directly to the remote server using the claimed guest credentials.
   - **Inbound Event Streaming & Sync**: Remote events from the peer server are received via `POST /api/host` (`action: "events"` / `"messages"`) and synced into the local Room database.
   - **UI Representation**: In both mobile apps, the contact card and chat header display the `📱 Mobile` badge and the remote Home Server name and address (e.g. `Office (http://100.64.0.5:3000)`).

### 9.2 Zero Inter-Server Background Traffic & On-Demand Architecture
- **Strictly Event-Driven / On-Demand**: Home Servers never continuously ping, poll, or broadcast to other Home Servers. There are zero background heartbeats, synchronization cycles, or gossip protocols between servers.
- **Zero Idle Overhead**: When no user is actively sending a message or initiating a call, inter-server network traffic is strictly 0.0 KB/s.
- **Client-Initiated Action**: Communication to a remote Home Server occurs exclusively on-demand when the mobile application performs an explicit user-initiated action (e.g., sending a text message, uploading a file, or initiating a WebRTC call handshake) or upon receiving an incoming event wake-up tickle.
- **Infinite Scalability ($O(1)$ Overhead)**: Because servers operate in complete isolation without global discovery or mesh maintenance, global server capacity scales infinitely with zero performance degradation regardless of the total number of deployed Whisker instances.

### 9.3 Mobile UI Indicator Rules
- **Peer Type Badges** (`GatewayUi.kt`):
  - `📱 Mobile` (Purple `#8B5CF6`) for paired mobile applications / companion apps.
  - `🤖 MCP` (Amber `#F59E0B`) for MCP AI agent clients (`🤖 MCP AGENT` in pending approvals, `🤖 MCP Agent` in chat header).
  - `⌨️ CLI` (Emerald `#10B981`) for scriptable CLI clients.
  - `🌐 Embed` (Cyan `#06B6D4`) for embedded widget visitors (`🌐 EMBED WIDGET` in pending approvals, `🌐 Embed Widget` in chat header).
  - `💻 Web` (Blue `#3B82F6`) for web portal visitors.
- **Home Server Attribution**:
  - Contacts display `🏠 <server_name>` (or `Remote Server` when no paired local server matches) and expand to show `HOME SERVER: <name> (<address>)`.
  - *(Note: inside the expanded contact card detail row, `CLIENT TYPE:` currently renders `"Mobile App Peer"`, `"CLI Client"`, or falls through to `"Web Client"`.)*
- **Actions Available**:
  - Direct **💬 Chat** button opening the encrypted message stream for that specific peer.
  - Direct **📞 Call** button initiating a peer-to-peer WebRTC video/audio call.
  - **Inline Rename** to assign friendly custom contact names.
  - **Revoke / Disconnect** to permanently unpair the peer.

---

## 10. WebRTC Signaling Lifecycle & Call State Synchronization Protocol

To ensure robust call state transitions and prevent desynchronized call states (e.g. ghost calls where one client remains connected after the peer hangs up, or race conditions where stale ICE candidates/hangup signals pollute subsequent sessions), all Whisker clients (**Mobile App**, **Web Portal**, and **Python CLI**) adhere to the unified **`call_id` State Synchronization Protocol**.

### 10.1 `call_id` Session Lifecycle
1. **Generation on Call Init**:
   - Every outgoing call generates a unique session identifier: `call_<timestamp>_<random_hex>` (e.g., `call_1772442655000_a1b2c3`).
   - The `call_id` is included in all signaling messages: initial offer (`call` / `webrtc_call_initiate`), answer (`webrtc_call_answer`), ICE candidates (`webrtc_ice_candidate`), and termination (`webrtc_call_hangup` / `call_declined` / `call_ended`).
2. **State Scoping & Validation**:
   - **Incoming Calls**: The callee registers the incoming `call_id`. If an incoming call is received while another call is already active or in progress, conflicting signals from older/unmatched `call_id` sessions are ignored.
   - **Answer Processing**: An outgoing caller only transitions from `Outgoing` (ringing) to `Active` (connected) if the incoming `webrtc_call_answer` event matches the active session's `call_id`.
   - **ICE Candidate Routing**: Candidates received for expired or mismatched `call_id` sessions are dropped to prevent stale network candidate routing.
   - **Hangup & Decline Handling**: Hangup signals explicitly propagate the `call_id`. A client tearing down a call verifies that the hangup matches its current call session, ensuring that network jitter or duplicate hangup deliveries do not prematurely terminate subsequent new calls.

### 10.2 Client-Specific Implementations

1. **Python CLI Client (`whisker call` & `whisker listen`)**:
   - **Automatic WebRTC Answering**: `whisker listen` handles incoming `call` offers asynchronously, captures camera/microphone or generates synthetic test streams, and automatically posts the SDP answer and ICE candidates carrying the session's `call_id`.
   - **Tkinter Video Window & Headless Fallbacks**: When GUI libraries are present, incoming and outgoing video streams are rendered in a responsive Tkinter video frame; in headless environments, audio and synthetic pipelines operate seamlessly without raising unhandled GUI exceptions.
   - **Async Coroutine & PeerConnection Cleanup**: Uses strict asynchronous task lifecycle management (`await pc.close()`, `await session.handle_remote_ice_candidate`) to eliminate pending unawaited coroutine warnings and ensure clean socket closure upon hangup or Ctrl+C.

2. **Whisker Web Client (`whisker/index.html`)**:
   - Maintains a scoped `currentCallId` in the global application state.
   - Generates `call_id` in `initiateCall` and forwards it in the initial `POST /api/host` (`action: "call"`) request.
   - Filters SSE signaling events (`webrtc_call_answer`, `webrtc_ice_candidate`, `webrtc_call_hangup`) against `currentCallId`.
   - Resets `currentCallId` and closes WebRTC tracks/peer connection on call hangup, decline, or window unload.

3. **Android Mobile App (`GatewayNetworkManager.kt` & `GatewayUi.kt`)**:
   - `CallState` hierarchy (`Incoming`, `Outgoing`, `Active`) tracks the associated `callId`.
   - `WebRtcSignal` payload wrapper parses and carries `callId`.
   - `processIncomingPayload` validates incoming answers and hangup signals against the current `CallState`'s `callId`.
   - Outbound signaling helpers (`publishOutgoingSdpOffer`, `publishSdpAnswer`, `publishIceCandidate`, `declineOrEndCall`) attach `call_id` / `callId` to all outgoing payloads.
   - `WebRtcCallContainer` WebView JS bridge filters incoming signals by `callId` and propagates `callId` back to native Android networking handlers.

---

## 11. Model Context Protocol (MCP) Server & Container Deployment

### 11.1 Model Context Protocol (MCP) Server Specification (`whisker/mcp.py`)
- **Transport**: JSON-RPC 2.0 stdio (newline-delimited JSON). Standard output is reserved strictly for JSON-RPC messages; all debug and runtime logging is routed to standard error (`stderr`).
- **Zero-Dependency Core**: Implemented purely using the Python standard library, ensuring compatibility across all Python 3.8+ environments without external package dependencies.
- **Capabilities**:
  - `tools`: **10** tools (`whisker_list_clients`, `whisker_init`, `whisker_info`, `whisker_send_message`, `whisker_get_messages`, `whisker_wait_new_messages`, `whisker_poll_events`, `whisker_initiate_call`, `whisker_remove_client`, `whisker_server_status`).
  - `resources`: 3 read-only URIs (`whisker://clients`, `whisker://status`, `whisker://messages`).
  - `prompts`: Pre-configured prompt templates (`send_alert`, `check_status`).
- **Event-Driven Wake-Up**: `whisker watch` (also `whisker-watch` / `python3 -m whisker.watcher`) blocks on SSE (`POST /api/host` `action: "events"`) and atomically writes `whisker.attn` on new host messages.
- **Database Resolution**: Conforms to the standard single-database automatic resolution and explicit disambiguation (`-u username`, `-s server_name`) rules of the Whisker CLI.
- **Client Configuration Guide**: Full documentation and integration recipes for Claude Desktop, Cursor, OpenClaw, and LLM harnesses maintained in [`skills.md`](skills.md).

### 11.2 Lightweight Alpine Docker Container Specification
- **Base Image**: `python:3.11-alpine` for minimal container footprint (~50MB total).
- **Security & Dependencies**: Installs `openssl` for FCM RSA-SHA256 token signing and `ca-certificates`.
- **Persistent Storage**: Dedicated `/data` mount point designated as a container `VOLUME` for SQLite databases (`/data/whisker_server.db`), uploaded files (`files_storage_path` default `/data/files`), and backups (`/data/backups`).
- **Environment Configuration**: Supports dynamic configuration via `SERVER_NAME` (default `"Home Base"`), `PORT` (default `3000`), `DB_FILE` (default `"/data/whisker_server.db"`), and `ADMIN_PASSWORD` (default `"admin"`, matching `server.py` fallback).

---

## 12. End-to-End Encryption (E2EE) Specification & Roadmap

### 12.1 Operational E2EE Cryptographic Specification
Whisker implements default-on End-to-End Encryption (E2EE) across all ecosystem endpoints (Home Server, Android Mobile Gateway, CLI Client, MCP Server, Web Visitor Client, and Embed Widget):
- **Key Exchange**: Elliptic Curve Diffie-Hellman (ECDH) over Curve25519 / X25519 (RFC 7748). 32-byte private and public keys. Public keys are 44-character Base64 strings used directly as node identifiers (`uuid` / server ID).
- **Key Derivation**: HKDF-SHA256 (RFC 5869) using `salt = "whisker-e2ee-v1"` and `info = "whisker-msg-aes256-gcm"` to derive a 32-byte AES key.
- **Payload Cipher**: AES-256-GCM authenticated encryption with a 12-byte CSPRNG IV and a 16-byte authentication tag.
- **Wire Envelope**: Base64 string of `IV[12] || Ciphertext || Tag[16]`. Messages carry the `is_encrypted: true` flag.
- **Key Storage**: Private key files are stored directly in the working directory as `.<username>_<server>.secret` with POSIX `0600` permissions. Android stores keypairs in app-private SharedPreferences; browser clients store keypairs in `localStorage`.
- **Zero-Knowledge Relay**: The Home Server acts strictly as a zero-knowledge relay, storing encrypted messages as received in SQLite `messages.text` with `is_encrypted = 1` and delivering them intact to authorized peers.

### 12.2 Feature Roadmap Sequence
1. **Core Two-Endpoint REST Architecture & ETag Caching** *(Completed)*
2. **End-to-End Encryption (E2EE) for All Clients** *(Completed)*
3. **Native iOS Mobile Application** *(Subsequent milestone)*
4. **Decentralized Multi-Server Federation & DHT Mesh**
