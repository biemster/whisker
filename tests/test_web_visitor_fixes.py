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
from whisker.server import WhiskerServerHandler, save_uploaded_file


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
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


class TestWebVisitorFixes(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmp_dir, "server.db")
        self.files_dir = os.path.join(self.tmp_dir, "files")
        os.makedirs(self.files_dir, exist_ok=True)
        self.db = DatabaseManager(self.db_path)
        self.db.set_setting("files_storage_path", self.files_dir)

        WhiskerServerHandler.db = self.db
        WhiskerServerHandler.admin_password = "pw"
        WhiskerServerHandler.server_name = "WebVisitorTest"
        WhiskerServerHandler.files_storage_path = self.files_dir
        WhiskerServerHandler.host_last_seen.clear()
        WhiskerServerHandler.guest_last_seen.clear()
        with WhiskerServerHandler.streams_lock:
            WhiskerServerHandler.host_streams.clear()
            WhiskerServerHandler.guest_streams.clear()
        with WhiskerServerHandler.calls_lock:
            WhiskerServerHandler.active_calls.clear()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), WhiskerServerHandler)
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_whisker_crypto_js_served(self):
        with urllib.request.urlopen(f"{self.base_url}/whisker_crypto.js", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("javascript", resp.headers.get("Content-Type", ""))
            body = resp.read().decode("utf-8")
            self.assertIn("WhiskerWebCrypto", body)

    def test_file_download_mime_and_path_traversal(self):
        img_bytes = b"\xff\xd8\xff\xe0TESTJPEGDATA"
        _, rel_path, saved_name, _ = save_uploaded_file(
            self.db, "wwebb", "b100", "IMG_1798476957713.jpg", img_bytes
        )

        # Direct GET on relative storage path must stay 404 (Two-Endpoint design)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(f"{self.base_url}/{rel_path.lstrip('/')}", timeout=5)
        self.assertEqual(ctx.exception.code, 404)

        # POST /api/host file_download returns 200 + image/jpeg + exact bytes
        status, headers, raw = post_json(
            f"{self.base_url}/api/host",
            {"action": "file_download", "path": rel_path, "name": saved_name},
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "image/jpeg")
        self.assertEqual(raw, img_bytes)

        # Path traversal attempt must return 404
        status_bad, _, _ = post_json(
            f"{self.base_url}/api/host",
            {"action": "file_download", "path": "../server.db"},
        )
        self.assertEqual(status_bad, 404)

    def test_direct_call_two_endpoint_flow(self):
        # Register approved mobile host
        status, _, raw = post_json(
            f"{self.base_url}/api/host",
            {
                "action": "register_mobile",
                "username": "HostPhone",
                "pin_token": "tok_host_1",
                "uuid": "host_uuid_1",
            },
        )
        self.assertEqual(status, 200)
        reg = json.loads(raw.decode("utf-8"))
        host_token = reg.get("token") or "tok_host_1"
        host_uuid = reg.get("uuid") or "host_uuid_1"

        direct_uuid = "direct_abc123"
        call_id = "call_direct_1"

        # Rejected when allow_direct_calls is disabled
        status, _, _ = post_json(
            f"{self.base_url}/api/host",
            {
                "action": "call",
                "event": "call",
                "uuid": direct_uuid,
                "name": "Visitor",
                "reason": "Quick hello",
                "host_uuid": host_uuid,
                "call_id": call_id,
                "video": False,
                "is_direct_call": True,
                "sdp": "v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n",
            },
        )
        self.assertEqual(status, 403)

        # Enable direct calls for host
        status, _, _ = post_json(
            f"{self.base_url}/api/host",
            {"action": "direct_calls", "allow_direct_calls": True},
            token=host_token,
        )
        self.assertEqual(status, 200)

        # Direct call initiates cleanly
        status, _, raw = post_json(
            f"{self.base_url}/api/host",
            {
                "action": "call",
                "event": "call",
                "uuid": direct_uuid,
                "name": "Visitor",
                "reason": "Quick hello",
                "host_uuid": host_uuid,
                "call_id": call_id,
                "video": False,
                "is_direct_call": True,
                "sdp": "v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n",
            },
        )
        self.assertEqual(status, 200)
        res = json.loads(raw.decode("utf-8"))
        self.assertEqual(res.get("call_id"), call_id)

        # Host receives direct call event
        events = self.db.get_host_events(host_uuid)
        self.assertTrue(any(e["type"] == "call" and e["payload"].get("is_direct_call") for e in events))

        # Direct caller ICE candidate routes cleanly
        status, _, _ = post_json(
            f"{self.base_url}/api/host",
            {
                "action": "signal",
                "event": "signal",
                "type": "webrtc_ice_candidate",
                "uuid": direct_uuid,
                "call_id": call_id,
                "is_direct_call": True,
                "candidate": {"candidate": "candidate:1 1 UDP 2122260223 127.0.0.1 50000 typ host"},
            },
        )
        self.assertEqual(status, 200)

        # Host reply (answer) routes to direct caller without 403
        status, _, _ = post_json(
            f"{self.base_url}/api/host",
            {
                "action": "response",
                "type": "webrtc_call_answer",
                "clientUuid": direct_uuid,
                "call_id": call_id,
                "sdp": "v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n",
            },
            token=host_token,
        )
        self.assertEqual(status, 200)
        guest_events = self.db.get_guest_events(direct_uuid)
        self.assertTrue(any(e["type"] == "webrtc_call_answer" for e in guest_events))

        # Host cannot send arbitrary chat messages to an unapproved direct caller
        status, _, _ = post_json(
            f"{self.base_url}/api/host",
            {
                "action": "response",
                "type": "chat_message",
                "clientUuid": direct_uuid,
                "text": "Should be blocked",
            },
            token=host_token,
        )
        self.assertEqual(status, 403)

        # Direct caller hangup marks call ENDED
        status, _, _ = post_json(
            f"{self.base_url}/api/host",
            {
                "action": "hangup",
                "event": "hangup",
                "uuid": direct_uuid,
                "call_id": call_id,
                "is_direct_call": True,
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(WhiskerServerHandler.active_calls[call_id]["status"], "ENDED")

    def test_index_html_defines_escape_html_and_uses_file_download(self):
        html_path = os.path.join(os.path.dirname(__file__), "..", "whisker", "index.html")
        with open(html_path, "r", encoding="utf-8") as f:
            html = f.read()
        self.assertIn("function escapeHtml(", html)
        self.assertIn("action: 'file_download'", html)
        self.assertNotIn("msg.filePath.startsWith('/') ? (HOME_SERVER_URL + msg.filePath)", html)

    def test_widget_js_uses_file_download(self):
        widget_path = os.path.join(os.path.dirname(__file__), "..", "whisker", "widget.js")
        with open(widget_path, "r", encoding="utf-8") as f:
            js = f.read()
        self.assertIn("action: 'file_download'", js)
        self.assertNotIn("${serverUrl}${fileUrl}", js)
        self.assertIn("wasAlreadyApproved", js)
        self.assertIn("m.pendingSync === true && !m.sending", js)
        self.assertNotIn("m.id.startsWith('local_')", js)
        self.assertIn("filePath: smFile", js)

    def test_duplicate_encrypted_guest_message_deduplicated(self):
        with urllib.request.urlopen(f"{self.base_url}/widget.js", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("X-Whisker-Widget-Version"), "2026-12-28-v2")
            self.assertIn("no-store", resp.headers.get("Cache-Control", ""))

        post_json(
            f"{self.base_url}/api/host",
            {"action": "register_mobile", "username": "HostB", "pin_token": "tok_hb", "uuid": "host_hb"},
        )
        post_json(
            f"{self.base_url}/api/public",
            {"action": "register_visitor", "uuid": "vis_1", "name": "Vis", "reason": "hi", "client_type": "EMBED", "target_host": "host_hb"},
        )
        msg_body = {
            "action": "message",
            "uuid": "vis_1",
            "token": "",
            "name": "Vis",
            "contact": "host_hb",
            "text": "SAME_CIPHERTEXT_ENVELOPE_1234567890",
            "is_encrypted": True,
        }
        st1, _, r1 = post_json(f"{self.base_url}/api/host", msg_body)
        self.assertEqual(st1, 200)
        d1 = json.loads(r1.decode("utf-8"))

        # Exact same ciphertext retried on approval -> deduplicated
        st2, _, r2 = post_json(f"{self.base_url}/api/host", msg_body)
        self.assertEqual(st2, 200)
        d2 = json.loads(r2.decode("utf-8"))
        self.assertTrue(d2.get("deduplicated"))
        self.assertEqual(d2.get("messageId"), d1.get("messageId"))

        # Different ciphertext (new random IV) -> stored as new message
        msg_body_2 = dict(msg_body, text="DIFFERENT_CIPHERTEXT_ENVELOPE_999999")
        st3, _, r3 = post_json(f"{self.base_url}/api/host", msg_body_2)
        self.assertEqual(st3, 200)
        d3 = json.loads(r3.decode("utf-8"))
        self.assertNotEqual(d3.get("messageId"), d1.get("messageId"))
        self.assertEqual(len(self.db.get_messages("vis_1")), 2)


if __name__ == "__main__":
    unittest.main()
