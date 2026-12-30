import base64
import json
import os
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from whisker.db import DatabaseManager
from whisker.server import WhiskerServerHandler


def post_json(url, data, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        url,
        data=json.dumps(data).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


class TestCrossServerInvite(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmp_dir, "server.db")
        self.files_dir = os.path.join(self.tmp_dir, "files")
        os.makedirs(self.files_dir, exist_ok=True)
        self.db = DatabaseManager(self.db_path)

        WhiskerServerHandler.db = self.db
        WhiskerServerHandler.admin_password = "pw"
        WhiskerServerHandler.server_name = "Server1"
        WhiskerServerHandler.files_storage_path = self.files_dir
        WhiskerServerHandler.host_last_seen.clear()
        WhiskerServerHandler.guest_last_seen.clear()
        with WhiskerServerHandler.streams_lock:
            WhiskerServerHandler.host_streams.clear()
            WhiskerServerHandler.guest_streams.clear()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), WhiskerServerHandler)
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _run_bidirectional_checks(self, tok_b):
        # Drain initial events on Phone A
        _, sync_a = post_json(f"{self.base_url}/api/host", {"action": "sync"}, token="pin_A")
        for ev in sync_a["events"]:
            post_json(f"{self.base_url}/api/host", {"action": "ack", "eventId": ev["id"]}, token="pin_A")

        # 1. Phone B (member) -> Phone A (host): text message
        st, r = post_json(
            f"{self.base_url}/api/host",
            {
                "action": "response",
                "type": "chat_message",
                "event": "message",
                "sender": "phone",
                "clientUuid": "PUB_A",
                "text": "hello from invitee",
            },
            token=tok_b,
        )
        self.assertEqual(st, 200)
        self.assertEqual(r.get("message"), "Message routed to host")

        # 2. Phone B (member) -> Phone A (host): base64 file upload
        sample_bytes = b"invitee file payload"
        data_uri = "data:text/plain;base64," + base64.b64encode(sample_bytes).decode("ascii")
        st, r = post_json(
            f"{self.base_url}/api/host",
            {
                "action": "response",
                "type": "chat_message",
                "event": "message",
                "sender": "phone",
                "clientUuid": "PUB_A",
                "text": "my caption",
                "filename": "report.txt",
                "filePath": data_uri,
            },
            token=tok_b,
        )
        self.assertEqual(st, 200)

        _, sync_a = post_json(f"{self.base_url}/api/host", {"action": "sync"}, token="pin_A")
        msg_events_a = [e for e in sync_a["events"] if e["type"] == "message"]
        self.assertEqual(len(msg_events_a), 2)
        self.assertEqual(msg_events_a[0]["payload"]["text"], "hello from invitee")
        self.assertEqual(msg_events_a[1]["payload"]["filename"], "report.txt")
        self.assertFalse(str(msg_events_a[1]["payload"]["filePath"]).startswith("data:"))

        # 3. Phone A (host) -> Phone B (member): text message, call, ICE signal, hangup
        st, r = post_json(
            f"{self.base_url}/api/host",
            {
                "action": "response",
                "type": "chat_message",
                "event": "message",
                "sender": "phone",
                "clientUuid": "PUB_B",
                "text": "hello from inviter",
            },
            token="pin_A",
        )
        self.assertEqual(st, 200)
        self.assertEqual(r.get("message"), "Response routed")

        st, r = post_json(
            f"{self.base_url}/api/host",
            {
                "action": "response",
                "type": "webrtc_call_initiate",
                "event": "call",
                "clientUuid": "PUB_B",
                "sdp": "v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n",
                "call_id": "call_b_1",
            },
            token="pin_A",
        )
        self.assertEqual(st, 200)
        self.assertEqual(r.get("message"), "Response routed")

        st, r = post_json(
            f"{self.base_url}/api/host",
            {
                "action": "response",
                "type": "webrtc_ice_candidate",
                "event": "ice_candidate",
                "clientUuid": "PUB_B",
                "candidate": {"candidate": "candidate:1 1 udp 1 127.0.0.1 9 typ host"},
                "call_id": "call_b_1",
            },
            token="pin_A",
        )
        self.assertEqual(st, 200)
        self.assertEqual(r.get("message"), "Response routed")

        st, r = post_json(
            f"{self.base_url}/api/host",
            {
                "action": "response",
                "type": "webrtc_call_hangup",
                "event": "call_ended",
                "clientUuid": "PUB_B",
                "call_id": "call_b_1",
            },
            token="pin_A",
        )
        self.assertEqual(st, 200)
        self.assertEqual(r.get("message"), "Response routed")

        _, sync_b = post_json(f"{self.base_url}/api/host", {"action": "sync"}, token=tok_b)
        b_types = [e["type"] for e in sync_b["events"]]
        self.assertEqual(
            b_types,
            ["message", "webrtc_call_initiate", "webrtc_ice_candidate", "webrtc_call_hangup"],
        )
        self.assertEqual(sync_b["events"][0]["payload"]["text"], "hello from inviter")
        # Stale host event queue for PUB_B must remain empty
        self.assertEqual(self.db.get_host_events("PUB_B"), [])

        # ACK clears member events
        for ev in sync_b["events"]:
            st, _ = post_json(
                f"{self.base_url}/api/host",
                {"action": "ack", "eventId": ev["id"]},
                token=tok_b,
            )
            self.assertEqual(st, 200)
        _, sync_b_after = post_json(f"{self.base_url}/api/host", {"action": "sync"}, token=tok_b)
        self.assertEqual(sync_b_after["events"], [])

    def test_clean_cross_server_invite_bidirectional(self):
        post_json(
            f"{self.base_url}/api/host",
            {"action": "register_mobile", "host_uuid": "PUB_A", "username": "PhoneA", "pin_token": "pin_A"},
        )
        _, inv = post_json(
            f"{self.base_url}/api/host",
            {"action": "create_invite", "name": "PhoneB"},
            token="pin_A",
        )
        st, cl = post_json(
            f"{self.base_url}/api/public",
            {
                "action": "claim_invite",
                "code": inv["code"],
                "name": "PhoneB",
                "client_type": "MOBILE",
                "public_key": "PUB_B",
            },
        )
        self.assertEqual(st, 200)
        self._run_bidirectional_checks(cl["token"])

    def test_reused_pubkey_after_companion_role_routes_to_member(self):
        # Part A: Phone A (admin) and Phone B (companion host) share PUB_A / PUB_B
        post_json(
            f"{self.base_url}/api/host",
            {"action": "register_mobile", "host_uuid": "PUB_A", "username": "PhoneA", "pin_token": "pin_A"},
        )
        post_json(
            f"{self.base_url}/api/host",
            {"action": "register_mobile", "host_uuid": "PUB_B", "username": "PhoneB", "pin_token": "pin_B"},
        )
        st, app_res = post_json(
            f"{self.base_url}/api/host",
            {"action": "response", "type": "mobile_pairing_response", "event": "approved", "uuid": "PUB_B"},
            token="pin_A",
        )
        self.assertEqual(st, 200)
        self.assertEqual(app_res.get("status"), "ok")

        # Simulate Phone B having polled earlier as a companion host
        post_json(f"{self.base_url}/api/host", {"action": "sync"}, token="pin_B")

        # Part B: Phone B claims an invite from Phone A using the SAME X25519 pubkey PUB_B
        _, inv = post_json(
            f"{self.base_url}/api/host",
            {"action": "create_invite", "name": "PhoneB Invite"},
            token="pin_A",
        )
        st, cl = post_json(
            f"{self.base_url}/api/public",
            {
                "action": "claim_invite",
                "code": inv["code"],
                "name": "PhoneB",
                "client_type": "MOBILE",
                "public_key": "PUB_B",
            },
        )
        self.assertEqual(st, 200)
        tok_b = cl["token"]

        # No stray mobile_pairing_response event in guest_events
        self.assertEqual(self.db.get_guest_events("PUB_B"), [])

        # Even before B's first member poll, A sees B online and routes A->B to guest_events
        _, sync_a = post_json(f"{self.base_url}/api/host", {"action": "sync"}, token="pin_A")
        b_entry = next(c for c in sync_a["clients"] if c["uuid"] == "PUB_B")
        self.assertEqual(b_entry["is_online"], 1)

        self._run_bidirectional_checks(tok_b)

        # Also verify restart tiebreaker when in-memory last_seen dicts are empty
        WhiskerServerHandler.host_last_seen.clear()
        WhiskerServerHandler.guest_last_seen.clear()
        st, r = post_json(
            f"{self.base_url}/api/host",
            {
                "action": "response",
                "type": "chat_message",
                "event": "message",
                "sender": "phone",
                "clientUuid": "PUB_B",
                "text": "after server restart",
            },
            token="pin_A",
        )
        self.assertEqual(st, 200)
        self.assertEqual(r.get("message"), "Response routed")
        _, sync_b = post_json(f"{self.base_url}/api/host", {"action": "sync"}, token=tok_b)
        self.assertEqual([e["payload"]["text"] for e in sync_b["events"]], ["after server restart"])
        self.assertEqual(self.db.get_host_events("PUB_B"), [])

    def test_server_url_respects_forwarded_headers(self):
        post_json(
            f"{self.base_url}/api/host",
            {"action": "register_mobile", "host_uuid": "PUB_A", "username": "PhoneA", "pin_token": "pin_A"},
        )
        req = urllib.request.Request(
            f"{self.base_url}/api/host",
            data=json.dumps({"action": "create_invite", "name": "ProxyGuest"}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer pin_A",
                "X-Forwarded-Proto": "https, http",
                "X-Forwarded-Host": "chat.example.com, internal:8000",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(resp.status, 200)
            self.assertTrue(data["url"].startswith("https://chat.example.com/invite/"))


if __name__ == "__main__":
    unittest.main()
