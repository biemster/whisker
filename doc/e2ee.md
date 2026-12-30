# Whisker End-to-End Encryption (E2EE) Specification

## 1. Overview & Architecture

Whisker implements default-on End-to-End Encryption (E2EE) for **chat text messages** across all ecosystem clients (Android Mobile App, CLI Client, MCP Server, Web Visitor Client, and Embed Widget). Home Servers act as zero-knowledge relays for encrypted text payloads.

> **Encryption Scope**: X25519 + HKDF-SHA256 + AES-256-GCM payload encryption applies to chat text fields (`messages.text` with `is_encrypted: true`). File uploads, thumbnails, and WebRTC signaling messages are **not** payload-encrypted by `WhiskerCrypto` and rely on transport security (HTTPS/TLS) and token authentication; live WebRTC audio/video media streams use standard DTLS-SRTP encryption.

Text communication between nodes uses peer-to-peer authenticated key agreement via Elliptic Curve Diffie-Hellman (ECDH) on Curve25519 / X25519, combined with HKDF-SHA256 key derivation and AES-256-GCM symmetric authenticated encryption.

```
+-----------------------------------------------------------------------------------+
|                                 Whisker E2EE                                      |
|                                                                                   |
|  [Sender Node]                                                    [Recipient Node]|
|  1. X25519 Private Key A         ECDH Shared Secret             1. X25519 Priv B |
|  2. Peer Public Key B    ------------------------------------>  2. Peer Pub A     |
|                                         |                                         |
|                                   HKDF-SHA256                                     |
|                             Salt: "whisker-e2ee-v1"                               |
|                          Info: "whisker-msg-aes256-gcm"                           |
|                                         |                                         |
|                                  32-byte AES Key                                  |
|                                         |                                         |
|  Plaintext Payload ---------------> AES-256-GCM ---------------> Decrypted Plain  |
|                               IV[12] + Ciphertext + Tag[16]                       |
+-----------------------------------------------------------------------------------+
```

---

## 2. Cryptographic Specifications

| Component | Standard / Algorithm | Details |
| :--- | :--- | :--- |
| **Asymmetric Key Exchange** | X25519 / Curve25519 (RFC 7748) | 32-byte scalar Montgomery curve arithmetic. Public key is 44-char Base64, used directly as `uuid` / server ID. |
| **Key Derivation Function** | HKDF-SHA256 (RFC 5869) | `salt = "whisker-e2ee-v1"`, `info = "whisker-msg-aes256-gcm"`. Produces 32-byte key. |
| **Authenticated Symmetric Cipher** | AES-256-GCM | 12-byte CSPRNG IV, 16-byte authentication tag. |
| **Wire Envelope Format** | Base64 String | `Base64( IV[12] || Ciphertext || AuthTag[16] )` |

---

## 3. Key Generation & Storage Model

1. **Working Directory Key Storage (CLI / MCP)**:
   - Private key files are stored directly in the application working directory alongside database files.
   - File Naming: `.<username>_<server_name>.secret` (e.g. `.b100_main.secret`) for CLI and MCP clients.
   - **Key Retention on Removal**: `whisker remove` and `whisker_remove_client` delete only the SQLite `.db` file and **intentionally keep** `.<username>_<server_name>.secret` so historical encrypted messages remain decryptable.
   - Home Servers do not maintain an X25519 private key file. Instead, `server.py` generates a persistent random identifier (`srv_<uuid4_hex>`) and stores it in SQLite `settings` under both `server_uuid` and the legacy key name `server_pub_key` (not an X25519 public key).
   - File Permissions: POSIX mode `0600` (`-rw-------`).
   - Version Control Safety: `.*.secret` pattern is in `.gitignore`.

2. **Mobile App Key Storage**:
   - Keys are generated at first launch or pairing using `WhiskerCrypto.generateKeyPair()`.
   - Currently stored in Android app-private `SharedPreferences` (`"whisker_e2ee_keys"`, `Context.MODE_PRIVATE`).
   - *Future hardening option*: Migrating keypair storage to `EncryptedSharedPreferences` backed by the Android Keystore is noted as a possible update.

3. **Web & Embed Widget Key Storage**:
   - Keypairs generated using WebCrypto / `WhiskerWebCrypto.generateKeyPair()`.
   - Stored in browser `localStorage` (`whisker_client_keypair` in `index.html`, session record in `widget.js`).

---

## 4. Message Storage Invariance, On-Demand Decryption & Plaintext Fallback

- **Storage Invariance**: Message payloads are stored in `messages.text` (SQLite database) **exactly as received** on the wire.
- **Database Schema**:
  - `is_encrypted`: `INTEGER` (`0` for plaintext, `1` for E2EE encrypted).
- **On-Demand Decryption**: Payloads are decrypted strictly on-demand when a user or authorized client renders/reads the message in the UI or CLI/MCP output.
- **Pre-Approval / Missing-Key Plaintext Fallback**: If a sender does not yet have a valid peer X25519 public key (for example, pre-approval visitor/embed messages before host key exchange) or if client-side encryption raises an error, browser clients (`index.html`, `widget.js`) log a warning and fall back to sending plaintext with `is_encrypted: false`.

---

## 5. Protocol Updates & Payload Compatibility

The strict Two-Endpoint API (`POST /api/host`) and SSE event stream preserve backward and forward compatibility via the explicit `is_encrypted` boolean flag:

```json
{
  "action": "message",
  "uuid": "44-char-Base64-Public-Key",
  "token": "auth-token",
  "name": "Sender Name",
  "text": "Base64-IV-Ciphertext-Tag-Envelope",
  "is_encrypted": true,
  "timestamp": 1794328981799
}
```
