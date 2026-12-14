import secrets
import tempfile
import unittest

from fastapi.testclient import TestClient

from app import AppConfig, create_app
from lottery import validate_selection


class SmokeTests(unittest.TestCase):
    def test_health_and_guest_draws(self):
        with tempfile.TemporaryDirectory() as data:
            with TestClient(create_app(AppConfig(data_dir=data, primary_rate_limit=10))) as client:
                self.assertEqual(client.get("/healthz").json(), {"status": "ok"})
                self.assertEqual(client.get("/api/history").status_code, 401)
                self.assertEqual(client.post("/api/recommendation", json={}).status_code, 403)
                token = client.get("/api/csrf").json()["csrf_token"]
                for game in ("kl8", "ssq", "dlt"):
                    self.assertEqual(client.get("/", params={"lottery": game}).status_code, 200)
                    for count in range(5, 12) if game == "kl8" else (None,):
                        payload = {"lottery": game, "csrf_token": token, "count": count}
                        result = client.post("/api/recommendation", json=payload).json()
                        self.assertFalse(result["saved"])
                        self.assertTrue(validate_selection(game, result["selection"], count))

    def test_member_history(self):
        with tempfile.TemporaryDirectory() as data:
            with TestClient(create_app(AppConfig(data_dir=data))) as client:
                form = {"username": "sample", "csrf_token": client.get("/api/csrf").json()["csrf_token"]}
                form["password"] = secrets.token_urlsafe(24)
                self.assertEqual(client.post("/register", data=form, follow_redirects=False).status_code, 303)
                token = client.get("/api/csrf").json()["csrf_token"]
                draw = client.post("/api/recommendation", json={"csrf_token": token}).json()
                self.assertTrue(draw["saved"])
                self.assertIn(draw["record_id"], client.get("/analysis").text)
                self.assertIn(draw["record_id"], client.get("/api/history/export").text)
