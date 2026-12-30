import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request


VALID_SA = {
    "type": "service_account",
    "project_id": "whisker-admin-test-123",
    "private_key_id": "key123",
    "private_key": "-----BEGIN PRIVATE KEY-----\nMOCKKEY\n-----END PRIVATE KEY-----\n",
    "client_email": "whisker-push@whisker-admin-test-123.iam.gserviceaccount.com",
    "client_id": "1234567890",
    "token_uri": "https://oauth2.googleapis.com/token",
}


def get_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def http_get_text(url):
    with urllib.request.urlopen(url, timeout=5) as resp:
        return resp.status, resp.read().decode("utf-8")


def http_post_json(url, payload, headers=None):
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=hdrs,
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"error": raw}


class TestAdminConsole(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "admin_test_server.db")
        self.port = get_free_port()
        cmd = [
            sys.executable, "-m", "whisker", "server",
            "--name", "Admin Test Server",
            "--port", str(self.port),
            "--db", self.db_path,
            "--admin-password", "adminSecret!1",
        ]
        env = os.environ.copy()
        env["PYTHONPATH"] = "."
        self.proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.base_url = f"http://127.0.0.1:{self.port}"

        deadline = time.time() + 10.0
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"{self.base_url}/api/public", timeout=1) as resp:
                    if resp.status == 200:
                        return
            except Exception:
                time.sleep(0.15)
        self.proc.terminate()
        raise RuntimeError("Server failed to start within timeout")

    def tearDown(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=3)
        except Exception:
            self.proc.kill()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_admin_console_full_lifecycle(self):
        # 1. Serve /admin HTML and verify no legacy native dialog calls remain
        st, html = http_get_text(f"{self.base_url}/admin")
        self.assertEqual(st, 200)
        self.assertIn("Admin Authentication", html)
        self.assertNotIn("alert(", html)
        self.assertNotIn("confirm(", html)
        self.assertNotIn("prompt(", html)
        self.assertIn("AUTO_REFRESH_MS = 3000", html)
        self.assertIn("visibilitychange", html)

        # 2. Invalid password returns 401; valid password returns admin token
        st, bad = http_post_json(f"{self.base_url}/api/host", {"action": "admin_login", "password": "wrong"})
        self.assertEqual(st, 401)
        st, login = http_post_json(f"{self.base_url}/api/host", {"action": "admin_login", "password": "adminSecret!1"})
        self.assertEqual(st, 200)
        admin_token = login["token"]
        admin_headers = {"Authorization": f"Bearer {admin_token}", "X-Admin-Token": admin_token}

        # 3. Overview works BEFORE any mobile app is paired (both admin_overview and sync alias)
        st, ov = http_post_json(f"{self.base_url}/api/host", {"action": "admin_overview"}, admin_headers)
        self.assertEqual(st, 200)
        self.assertFalse(ov["initialized"])
        self.assertEqual(ov["server"]["name"], "Admin Test Server")
        self.assertEqual(ov["server"]["port"], self.port)
        self.assertFalse(ov["fcm_configured"])

        st, ov_sync = http_post_json(f"{self.base_url}/api/host", {"action": "sync"}, admin_headers)
        self.assertEqual(st, 200)
        self.assertEqual(ov_sync["server"]["name"], "Admin Test Server")

        # 4. Pre-initialization SA upload & settings update via admin token
        st, sa_res = http_post_json(
            f"{self.base_url}/api/host",
            {"action": "upload_sa", "service_account": VALID_SA},
            admin_headers,
        )
        self.assertEqual(st, 200)
        self.assertEqual(sa_res["project_id"], "whisker-admin-test-123")

        custom_files_dir = os.path.join(self.temp_dir, "files_vault")
        st, cfg_res = http_post_json(
            f"{self.base_url}/api/host",
            {
                "action": "admin_config",
                "server_name": "Updated Base",
                "files_storage_path": custom_files_dir,
            },
            admin_headers,
        )
        self.assertEqual(st, 200)
        self.assertTrue(cfg_res["success"])

        # 5. Pair two mobile apps (first becomes ADMIN, second is PENDING COMPANION)
        st, m1 = http_post_json(
            f"{self.base_url}/api/host",
            {"action": "register_mobile", "username": "Phone1", "pin_token": "pin_1"},
        )
        self.assertEqual(st, 200)
        self.assertEqual(m1["is_admin"], 1)
        m1_uuid = m1["host_uuid"]

        st, m2 = http_post_json(
            f"{self.base_url}/api/host",
            {"action": "register_mobile", "username": "Phone2", "pin_token": "pin_2"},
        )
        self.assertEqual(st, 200)
        self.assertEqual(m2["status"], "PENDING")
        m2_uuid = m2["host_uuid"]

        # 6. Admin Console sees both hosts without leaking pin_token, approves Phone2, toggles features, transfers admin
        st, ov2 = http_post_json(f"{self.base_url}/api/host", {"action": "admin_overview"}, admin_headers)
        self.assertEqual(st, 200)
        self.assertTrue(ov2["initialized"])
        self.assertTrue(ov2["fcm_configured"])
        self.assertEqual(ov2["settings"]["server_name"], "Updated Base")
        self.assertEqual(ov2["settings"]["files_storage_path"], custom_files_dir)
        self.assertEqual(len(ov2["hosts"]), 2)
        for h in ov2["hosts"]:
            self.assertNotIn("pin_token", h)

        st, app_h = http_post_json(
            f"{self.base_url}/api/host",
            {"action": "approve_host", "host_uuid": m2_uuid},
            admin_headers,
        )
        self.assertEqual(st, 200)
        self.assertEqual(app_h["host_status"], "APPROVED")

        st, dc_res = http_post_json(
            f"{self.base_url}/api/host",
            {"action": "direct_calls", "host_uuid": m1_uuid, "allow_direct_calls": True},
            admin_headers,
        )
        self.assertEqual(st, 200)
        self.assertTrue(dc_res["allow_direct_calls"])

        st, wg_res = http_post_json(
            f"{self.base_url}/api/host",
            {"action": "widget_access", "host_uuid": m1_uuid, "allow_widget": False},
            admin_headers,
        )
        self.assertEqual(st, 200)
        self.assertFalse(wg_res["allow_widget"])

        st, xfer = http_post_json(
            f"{self.base_url}/api/host",
            {"action": "transfer_admin", "target_uuid": m2_uuid},
            admin_headers,
        )
        self.assertEqual(st, 200)
        self.assertEqual(xfer["new_admin_uuid"], m2_uuid)

        # 6b. Phone1 sync marks it online, and host_offline immediately flips it offline
        phone1_headers = {"Authorization": "Bearer pin_1"}
        st, _ = http_post_json(f"{self.base_url}/api/host", {"action": "sync"}, phone1_headers)
        self.assertEqual(st, 200)
        st, ov_on = http_post_json(f"{self.base_url}/api/host", {"action": "admin_overview"}, admin_headers)
        self.assertEqual(st, 200)
        p1_on = next(h for h in ov_on["hosts"] if h["uuid"] == m1_uuid)
        self.assertTrue(p1_on["is_online"])

        st, off_res = http_post_json(f"{self.base_url}/api/host", {"action": "host_offline"}, phone1_headers)
        self.assertEqual(st, 200)
        st, ov_off = http_post_json(f"{self.base_url}/api/host", {"action": "admin_overview"}, admin_headers)
        self.assertEqual(st, 200)
        p1_off = next(h for h in ov_off["hosts"] if h["uuid"] == m1_uuid)
        self.assertFalse(p1_off["is_online"])

        # 7. Invites via admin token (create + sync event + delete)
        st, inv = http_post_json(
            f"{self.base_url}/api/host",
            {"action": "create_invite", "name": "CLI Backup", "host_uuid": m2_uuid},
            admin_headers,
        )
        self.assertEqual(st, 200)
        inv_code = inv["code"]
        self.assertEqual(inv["host_uuid"], m2_uuid)

        phone2_headers = {"Authorization": "Bearer pin_2"}
        st, m2_sync = http_post_json(f"{self.base_url}/api/host", {"action": "sync"}, phone2_headers)
        self.assertEqual(st, 200)
        self.assertTrue(any(i["code"] == inv_code for i in m2_sync.get("invites", [])))
        self.assertTrue(
            any(
                ev.get("type") == "invites_updated" and ev.get("payload", {}).get("reason") == "created"
                for ev in m2_sync.get("events", [])
            )
        )

        # 8. Visitor request -> admin approve -> admin revoke (using client_uuid!)
        vis_uuid = "visitor_test_uuid_1234567890"
        st, vis_reg = http_post_json(
            f"{self.base_url}/api/public",
            {"action": "register_visitor", "uuid": vis_uuid, "name": "Alice's Browser", "reason": "Chat"},
        )
        self.assertEqual(st, 200)

        st, app_c = http_post_json(
            f"{self.base_url}/api/host",
            {"action": "approve_client", "client_uuid": vis_uuid},
            admin_headers,
        )
        self.assertEqual(st, 200)
        self.assertEqual(app_c["client_status"], "APPROVED")

        st, ov3 = http_post_json(f"{self.base_url}/api/host", {"action": "admin_overview"}, admin_headers)
        self.assertEqual(st, 200)
        self.assertEqual(len(ov3["clients"]), 1)
        self.assertNotIn("token", ov3["clients"][0])

        st, del_c = http_post_json(
            f"{self.base_url}/api/host",
            {"action": "delete_client", "client_uuid": vis_uuid},
            admin_headers,
        )
        self.assertEqual(st, 200)
        self.assertTrue(del_c["success"])

        st, del_inv = http_post_json(
            f"{self.base_url}/api/host",
            {"action": "delete_invite", "code": inv_code},
            admin_headers,
        )
        self.assertEqual(st, 200)
        self.assertTrue(del_inv["success"])

        st, m2_sync_del = http_post_json(f"{self.base_url}/api/host", {"action": "sync"}, phone2_headers)
        self.assertEqual(st, 200)
        self.assertFalse(any(i["code"] == inv_code for i in m2_sync_del.get("invites", [])))
        self.assertTrue(
            any(
                ev.get("type") == "invites_updated" and ev.get("payload", {}).get("reason") == "deleted"
                for ev in m2_sync_del.get("events", [])
            )
        )

        st, del_h = http_post_json(
            f"{self.base_url}/api/host",
            {"action": "delete_client", "host_uuid": m1_uuid},
            admin_headers,
        )
        self.assertEqual(st, 200)

        # 9. Admin logout invalidates token cleanly
        st, lo = http_post_json(f"{self.base_url}/api/host", {"action": "admin_logout"}, admin_headers)
        self.assertEqual(st, 200)
        st, after_lo = http_post_json(f"{self.base_url}/api/host", {"action": "admin_overview"}, admin_headers)
        self.assertEqual(st, 401)


if __name__ == "__main__":
    unittest.main()
