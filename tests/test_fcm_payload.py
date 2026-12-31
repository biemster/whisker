import json
import unittest
from unittest.mock import patch, MagicMock

from whisker.fcm import FCMManager


class TestFcmPayload(unittest.TestCase):
    def _capture_payload(self, event_type, extra_status=None, event_id="evt_1", username="Alice", server_name="Home Base", server_address="http://127.0.0.1:3000"):
        mgr = FCMManager(db=None)
        captured = {}

        def fake_urlopen(req, timeout=10):
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data.decode("utf-8"))
            resp = MagicMock()
            resp.status = 200
            resp.__enter__ = lambda s: s
            resp.__exit__ = lambda s, *args: False
            return resp

        fake_sa = {"project_id": "proj-1", "client_email": "a@b", "private_key": "k"}
        with patch("whisker.fcm.get_service_account_file", return_value=fake_sa), \
             patch.object(mgr, "get_fcm_access_token", return_value="tok"), \
             patch("whisker.fcm.urllib.request.urlopen", side_effect=fake_urlopen):
            ok = mgr.send_tickle_notification(
                "valid_fcm_token_xyz",
                event_id=event_id,
                event_type=event_type,
                extra_status=extra_status,
                username=username,
                server_address=server_address,
                server_name=server_name,
            )
        self.assertTrue(ok)
        return captured["body"]["message"]

    def test_call_includes_zero_metadata_notification_on_calls_channel(self):
        msg = self._capture_payload("call", event_id="evt_call_1")
        self.assertEqual(msg["android"]["priority"], "HIGH")
        self.assertIn("notification", msg)
        self.assertEqual(msg["android"]["notification"]["channel_id"], "calls_channel")
        self.assertEqual(msg["android"]["notification"]["notification_priority"], "PRIORITY_MAX")
        notif_text = f"{msg['notification']['title']} {msg['notification']['body']}"
        self.assertNotIn("Alice", notif_text)
        self.assertNotIn("Home Base", notif_text)
        self.assertNotIn("evt_call_1", notif_text)

    def test_message_includes_zero_metadata_notification_on_messages_channel(self):
        msg = self._capture_payload("message", event_id="evt_msg_1")
        self.assertEqual(msg["android"]["priority"], "HIGH")
        self.assertIn("notification", msg)
        self.assertEqual(msg["android"]["notification"]["channel_id"], "messages_channel")
        self.assertEqual(msg["android"]["notification"]["tag"], "whisker_message")
        notif_text = f"{msg['notification']['title']} {msg['notification']['body']}"
        self.assertNotIn("Alice", notif_text)
        self.assertNotIn("Home Base", notif_text)

    def test_mobile_pairing_statuses(self):
        approved = self._capture_payload("mobile_pairing", extra_status="approved")
        rejected = self._capture_payload("mobile_pairing", extra_status="rejected")
        pending = self._capture_payload("mobile_pairing")
        self.assertIn("approved", approved["notification"]["body"].lower())
        self.assertIn("rejected", rejected["notification"]["body"].lower())
        self.assertIn("request", pending["notification"]["body"].lower())

    def test_silent_control_events_remain_data_only(self):
        for et in ("invites_updated", "webrtc_ice_candidate", "webrtc_call_hangup", "webrtc_call_answer"):
            msg = self._capture_payload(et)
            self.assertNotIn("notification", msg, f"{et} should stay data-only")
            self.assertNotIn("notification", msg["android"], f"{et} should not have android.notification")
            self.assertEqual(msg["data"]["event"], "tickle")


if __name__ == "__main__":
    unittest.main()
