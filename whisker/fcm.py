import os
import json
import time
import base64
import tempfile
import subprocess
import urllib.request
import urllib.parse

def sign_rs256(private_key_pem: str, data: bytes) -> bytes:
    """Signs bytes with RSA-SHA256 using OpenSSL binary or subprocess."""
    with tempfile.NamedTemporaryFile('w', delete=False) as f:
        f.write(private_key_pem)
        key_path = f.name
    try:
        proc = subprocess.Popen(
            ['openssl', 'dgst', '-sha256', '-sign', key_path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE
        )
        out, err = proc.communicate(input=data)
        if proc.returncode != 0:
            raise RuntimeError(f"OpenSSL signature failed: {err.decode('utf-8')}")
        return out
    finally:
        if os.path.exists(key_path):
            os.remove(key_path)

def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode('utf-8').rstrip('=')

def get_service_account_file(db=None):
    env_json = os.environ.get('SERVICE_ACCOUNT_JSON')
    if env_json:
        try:
            parsed = json.loads(env_json)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass

    base_dir = os.path.dirname(os.path.abspath(__file__))
    possible_files = [
        os.environ.get('SERVICE_ACCOUNT_PATH'),
        os.environ.get('GOOGLE_APPLICATION_CREDENTIALS'),
    ]
    if db is not None and getattr(db, 'db_path', None):
        possible_files.append(
            os.path.join(os.path.dirname(os.path.abspath(db.db_path)), 'whisker-push-sa.json')
        )
    possible_files.extend([
        os.path.join(base_dir, 'whisker-push-sa.json'),
        os.path.join(os.getcwd(), 'whisker-push-sa.json'),
        'whisker-push-sa.json',
        os.path.join(base_dir, 'service-account.json'),
        'service-account.json',
        'firebase-service-account.json',
        'serviceAccountKey.json'
    ])
    for p in possible_files:
        if p and os.path.isfile(p):
            try:
                with open(p, 'r', encoding='utf-8') as f:
                    parsed = json.load(f)
                    if isinstance(parsed, dict):
                        return parsed
            except Exception:
                pass

    if db is not None:
        db_json = db.get_setting('service_account_json')
        if db_json:
            try:
                parsed = json.loads(db_json)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass
    return None


def save_service_account_file(sa_data: dict, db=None) -> str:
    if not isinstance(sa_data, dict):
        raise ValueError("Service account payload must be a JSON object.")
    for required_field in ('project_id', 'client_email', 'private_key'):
        val = sa_data.get(required_field)
        if not val or not isinstance(val, str) or not val.strip():
            raise ValueError(f"Service account JSON must contain a valid '{required_field}'.")

    json_str = json.dumps(sa_data, indent=2)
    saved_to_db = False
    if db is not None:
        db.set_setting('service_account_json', json_str)
        saved_to_db = True

    target_path = os.environ.get('SERVICE_ACCOUNT_PATH')
    if not target_path:
        if db is not None and getattr(db, 'db_path', None):
            target_path = os.path.join(os.path.dirname(os.path.abspath(db.db_path)), 'whisker-push-sa.json')
        else:
            target_path = os.path.join(os.getcwd(), 'whisker-push-sa.json')

    try:
        parent_dir = os.path.dirname(os.path.abspath(target_path))
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)
        with open(target_path, 'w', encoding='utf-8') as f:
            f.write(json_str)
    except OSError:
        if not saved_to_db:
            raise

    return target_path


class FCMManager:
    def __init__(self, db=None):
        self.db = db
        self._cached_token = None
        self._token_expiry = 0

    def clear_cache(self):
        self._cached_token = None
        self._token_expiry = 0

    def get_fcm_access_token(self, sa):
        now = int(time.time())
        if self._cached_token and now < self._token_expiry - 60:
            return self._cached_token

        client_email = sa.get('client_email')
        private_key = sa.get('private_key')
        token_uri = sa.get('token_uri', 'https://oauth2.googleapis.com/token')

        if not client_email or not private_key:
            raise ValueError("Service account JSON missing 'client_email' or 'private_key'")

        header = json.dumps({"alg": "RS256", "typ": "JWT"}).encode('utf-8')
        claimset = json.dumps({
            "iss": client_email,
            "scope": "https://www.googleapis.com/auth/firebase.messaging",
            "aud": token_uri,
            "exp": now + 3600,
            "iat": now
        }).encode('utf-8')

        to_sign = f"{b64url(header)}.{b64url(claimset)}".encode('utf-8')
        sig = sign_rs256(private_key, to_sign)
        assertion = f"{to_sign.decode('utf-8')}.{b64url(sig)}"

        req_body = urllib.parse.urlencode({
            'grant_type': 'urn:ietf:params:oauth:grant-type:jwt-bearer',
            'assertion': assertion
        }).encode('utf-8')

        req = urllib.request.Request(token_uri, data=req_body, headers={'Content-Type': 'application/x-www-form-urlencoded'})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            self._cached_token = data.get('access_token')
            self._token_expiry = now + data.get('expires_in', 3600)
            return self._cached_token


    @staticmethod
    def _build_notification_block(event_type=None, extra_status=None, event_id=None):
        """Builds a zero-metadata FCM notification block for user-facing wake events.

        Required for non-root microG / Doze compatibility where data-only tickles
        may be dropped or blocked from opening network sockets during idle mode.
        Silent control events (e.g. invites_updated, ICE candidates, hangup) stay data-only.
        """
        et = (event_type or "").strip().lower()
        silent_events = {
            "invites_updated",
            "webrtc_ice_candidate",
            "ice_candidate",
            "webrtc_call_answer",
            "call_answer",
            "webrtc_call_hangup",
            "call_hangup",
            "call_declined",
            "call_ended",
        }
        if et in silent_events:
            return None, None

        if et in ("call", "webrtc_call_initiate") or ("call" in et and "end" not in et and "hangup" not in et and "decline" not in et and "answer" not in et):
            notification = {
                "title": "Whisker Call",
                "body": "Incoming call — tap to answer",
            }
            android_notif = {
                "channel_id": "calls_channel",
                "notification_priority": "PRIORITY_MAX",
                "tag": f"whisker_call_{event_id or 'active'}",
                "default_sound": True,
                "default_vibrate_timings": True,
            }
            return notification, android_notif

        if et in ("message", "chat_message"):
            notification = {
                "title": "Whisker",
                "body": "New message — tap to view",
            }
            android_notif = {
                "channel_id": "messages_channel",
                "notification_priority": "PRIORITY_HIGH",
                "tag": "whisker_message",
                "default_sound": True,
            }
            return notification, android_notif

        if et == "mobile_pairing":
            status_val = (extra_status or "").strip().lower()
            if status_val == "approved":
                body = "Pairing request approved"
            elif status_val == "rejected":
                body = "Pairing request rejected"
            else:
                body = "New pairing request — tap to review"
            return (
                {"title": "Whisker", "body": body},
                {
                    "channel_id": "messages_channel",
                    "notification_priority": "PRIORITY_HIGH",
                    "tag": "whisker_request",
                    "default_sound": True,
                },
            )

        if et in ("visitor", "invite_claimed"):
            return (
                {"title": "Whisker", "body": "New connection request — tap to review"},
                {
                    "channel_id": "messages_channel",
                    "notification_priority": "PRIORITY_HIGH",
                    "tag": "whisker_request",
                    "default_sound": True,
                },
            )

        return (
            {"title": "Whisker", "body": "New activity — tap to open"},
            {
                "channel_id": "messages_channel",
                "notification_priority": "PRIORITY_HIGH",
                "tag": "whisker_event",
                "default_sound": True,
            },
        )

    def send_tickle_notification(self, push_token, event_id=None, event_type=None, extra_status=None, username=None, server_address=None, server_name=None):
        user_label = f" to user '{username}'" if username else ""
        if not push_token or push_token.startswith('device-push-token-') or push_token.startswith('mock-'):
            print(f"[Push Notification] Skipping FCM tickle for event '{event_type}'{user_label}: No valid pushToken registered.")
            return False

        sa = get_service_account_file(self.db)
        if not sa:
            print(f"[Push Notification] Skipping FCM tickle for event '{event_type}'{user_label}: Service account file not found.")
            return False

        project_id = sa.get('project_id')
        if not project_id:
            print(f"[Push Notification] Error: Service account JSON missing 'project_id'.")
            return False

        try:
            access_token = self.get_fcm_access_token(sa)
        except Exception as e:
            print(f"[Push Notification] Error generating OAuth access token{user_label}: {e}")
            return False

        # Pure tickle payload
        data_payload = {
            "event": "tickle",
            "timestamp": str(int(time.time() * 1000))
        }
        if event_id is not None:
            data_payload["id"] = str(event_id)
            data_payload["eventId"] = str(event_id)
            data_payload["messageId"] = str(event_id)
        if event_type:
            data_payload["eventType"] = str(event_type)
        if extra_status:
            data_payload["status"] = str(extra_status)
        if username:
            data_payload["username"] = str(username)
        if server_address:
            data_payload["server_address"] = str(server_address)
        if server_name:
            data_payload["server_name"] = str(server_name)

        fcm_url = f"https://fcm.googleapis.com/v1/projects/{project_id}/messages:send"
        android_block = {
            "priority": "HIGH"
        }
        message_block = {
            "token": push_token,
            "data": data_payload,
            "android": android_block
        }

        notification_block, android_notif_block = self._build_notification_block(
            event_type=event_type,
            extra_status=extra_status,
            event_id=event_id
        )
        if notification_block is not None:
            message_block["notification"] = notification_block
            android_block["notification"] = android_notif_block

        payload = {"message": message_block}
        try:
            req_data = json.dumps(payload).encode('utf-8')
            req = urllib.request.Request(
                fcm_url,
                data=req_data,
                headers={
                    'Content-Type': 'application/json',
                    'Authorization': f'Bearer {access_token}'
                }
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                print(f"[Push Notification] FCM tickle delivered{user_label} (token: {push_token[:12]}...) for event '{event_type}' (id: {event_id}) -> HTTP {resp.status}")
                return True
        except Exception as e:
            print(f"[Push Notification] FCM send failed{user_label} for event '{event_type}': {e}")
            return False
