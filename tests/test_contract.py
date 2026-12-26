"""重构前的 HTTP、持久化和生命周期行为契约。"""

import asyncio
import csv
import io
import json
import re
import secrets
import sqlite3
import stat
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from fastapi.testclient import TestClient

from app import AppConfig, create_app
from config import APP_VERSION
from database import Database


DRAW = "/api/recommendation"
EXPORT = "/api/history/export"
POSTS = ("/login", "/register", "/logout", DRAW, "/api/history/delete")
# TEST-NET-1 文档专用地址，仅在进程内模拟代理和客户端。
PEER, FIRST, SECOND = ("192.0.2.1", "192.0.2.2", "192.0.2.3")


class Page(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.inputs = {}
        self.switch_links = []
        self.in_switch = False
        self.members = []
        self.feed(source)
        self.close()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "input":
            self.inputs[attrs.get("name")] = attrs
        if tag == "p":
            self.in_switch = "form-switch" in attrs.get("class", "").split()
        if tag == "a" and self.in_switch:
            self.switch_links.append(attrs.get("href"))
        if tag == "details" and "registered-users" in attrs.get("class", "").split():
            self.members.append("open" in attrs)

    def handle_endtag(self, tag):
        if tag == "p":
            self.in_switch = False


class Contracts(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def start(self, **options):
        options.setdefault("primary_rate_limit", 50)
        self.config = AppConfig(data_dir=self.directory, trusted_proxies=(PEER,), **options)
        self.app = create_app(self.config)
        self.db = self.app.state.db
        self.client = self.enterContext(TestClient(
            self.app, client=(PEER, 1234), follow_redirects=False,
        ))
        self.token = self.client.get("/api/csrf").json()["csrf_token"]

    def auth(self, route="/register", username="fixture", password=None, nickname=""):
        old = self.token
        response = self.client.post(route, data={
            "username": username, "nickname": nickname,
            "password": password or secrets.token_urlsafe(24), "csrf_token": old,
        })
        self.assertEqual(response.status_code, 303)
        self.token = self.client.get("/api/csrf").json()["csrf_token"]
        return old

    def draw(self, game="kl8", headers=None):
        return self.client.post(DRAW, json={"csrf_token": self.token, "lottery": game},
                                headers=headers)

    def test_body_encoding_and_size(self):
        self.start()
        unsupported = self.client.post(DRAW, content=b"{}", headers={
            "Content-Type": "text/plain", "X-CSRF-Token": self.token,
        })
        self.assertEqual(unsupported.status_code, 415)
        body = b'{"lottery":"kl8"}'
        for payload, status in (
            (b'{"extra":"\xff"}', 400),
            (body.decode().encode("utf-16"), 200),
            (br'{"extra":"\ud800"}', 400),
            (br'{"extra":"\udc00"}', 400),
            (b"[]", 400),
            (body.ljust(65536), 200),
            (body.ljust(65537), 413),
        ):
            with self.subTest(size=len(payload), prefix=payload[:20]):
                response = self.client.post(DRAW, content=payload, headers={
                    "Content-Type": "application/json", "X-CSRF-Token": self.token,
                })
                self.assertEqual(response.status_code, status)
        for value in (b"%FF", b"\xff"):
            response = self.client.post(DRAW, content=b"extra=" + value, headers={
                "Content-Type": "application/x-www-form-urlencoded", "X-CSRF-Token": self.token,
            })
            self.assertEqual(response.status_code, 200)

    def test_form_field_limits(self):
        self.start()
        for size, status in ((16, 200), (17, 400)):
            fields = {"csrf_token": self.token, **{f"x{i}": "v" for i in range(size - 1)}}
            for form in ({"data": fields}, {"files": {k: (None, v) for k, v in fields.items()}}):
                with self.subTest(size=size, kind=next(iter(form))):
                    self.assertEqual(self.client.post(DRAW, **form).status_code, status)

    def test_count(self):
        self.start()
        for game, count in (("kl8", " "), ("kl8", True), ("kl8", False), ("kl8", 6.0),
                            ("kl8", 5.5), ("ssq", 6), ("dlt", 5)):
            with self.subTest(game=game, count=count):
                payload = {"csrf_token": self.token, "lottery": game, "count": count}
                self.assertEqual(self.client.post(DRAW, json=payload).status_code, 400)
        response = self.client.post(DRAW, json={"csrf_token": self.token, "count": ""})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["selection"]["numbers"]), 11)

    def test_body_errors_before_csrf(self):
        self.start()
        for route in POSTS:
            for kind, body, status in (
                ("application/json", b" " * 65537, 413),
                ("text/plain", b"{}", 415),
                ("application/json", b"{", 400),
                ("application/json", b"{}", 403),
            ):
                with self.subTest(route=route, status=status):
                    response = self.client.post(route, content=body, headers={"Content-Type": kind})
                    self.assertEqual(response.status_code, status)

    def test_auth_rotates_csrf(self):
        self.start()
        password = secrets.token_urlsafe(24)
        self.db.create_user("fixture_login", "", password)
        for route, name in (("/register", "fixture_new"), ("/login", "fixture_login")):
            with self.subTest(route=route):
                old = self.auth(route, name, password)
                self.assertNotEqual(old, self.token)
                self.assertEqual(self.client.post(DRAW, json={"csrf_token": old}).status_code, 403)
                response = self.draw()
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.json()["saved"])
                self.assertEqual(self.client.post("/logout", data={"csrf_token": self.token}).status_code, 303)
                self.token = self.client.get("/api/csrf").json()["csrf_token"]

    def check_failure(self, route, target, expected, status, message):
        password = secrets.token_urlsafe(24)
        form = dict(username="xy", nickname="样本&昵称", password=password, csrf_token=self.token,
                    next=target)
        response = self.client.post(route, data=form)
        self.assertEqual(response.status_code, status)
        self.assertIn(message, response.text)
        self.assertNotIn(password, response.text)
        page = Page(response.text)
        self.assertFalse(page.inputs["password"].get("value"))
        self.assertEqual(page.inputs["username"]["value"], form["username"])
        if route == "/register":
            self.assertEqual(page.inputs["nickname"]["value"], form["nickname"])
        self.assertEqual(page.inputs["next"]["type"], "hidden")
        self.assertEqual(page.inputs["next"]["value"], expected)
        switch = "/login" if route == "/register" else "/register"
        query = "?" + urlencode({"next": expected}) if expected != "/" else ""
        self.assertEqual(page.switch_links, [switch + query])
        if target != expected:
            self.assertNotIn(target, response.text)
            self.assertNotIn(urlencode({"next": target}), response.text)

    def test_auth_failure_pages(self):
        self.start(auth_rate_limit=4)
        valid = "/analysis?lottery=dlt&page=2"
        for route, status, error, limited in (
            ("/login", 401, "用户名或密码错误", "登录尝试过于频繁，请稍后再试"),
            ("/register", 400, "用户名需为3到32位字母、数字或下划线", "注册请求过于频繁，请稍后再试"),
        ):
            for attempt in range(2):
                for target in (valid, "//host", r"/a\b", "https://host.invalid/path"):
                    with self.subTest(route=route, limited=attempt, target=target):
                        self.check_failure(route, target, valid if target == valid else "/",
                                           429 if attempt else status, limited if attempt else error)

    def test_analysis_redirect(self):
        self.start()
        for query, location in (
            ("lottery=ssq&page=2&x=a%20b", "/login?next=%2Fanalysis%3Flottery%3Dssq%26page%3D2%26x%3Da%2520b"),
            (r"x=a\b", "/login?next=%2Fanalysis"),
        ):
            response = self.client.get("/analysis?" + query)
            self.assertEqual(response.status_code, 303)
            self.assertEqual(response.headers["location"], location)

    def test_member_limits_by_user_ip_and_game(self):
        self.start(primary_rate_limit=1)
        self.auth()
        first = {"X-Forwarded-For": FIRST}
        second = {"X-Forwarded-For": SECOND}
        self.assertEqual(self.draw(headers=first).status_code, 200)
        self.assertEqual(self.draw(headers=second).status_code, 429)
        for game in ("ssq", "dlt"):
            self.assertEqual(self.draw(game, first).status_code, 200)
            self.assertEqual(self.draw(game, second).status_code, 429)
        self.client.cookies.clear()
        self.token = self.client.get("/api/csrf").json()["csrf_token"]
        self.auth(username="fixture_two")
        self.assertEqual(self.draw(headers=first).status_code, 429)
        self.assertEqual(self.draw(headers=second).status_code, 200)

    def test_duplicate_forwarded_headers(self):
        self.start(primary_rate_limit=1)
        self.assertEqual(self.draw().status_code, 200)
        duplicate = [("X-Forwarded-For", FIRST), ("X-Forwarded-For", SECOND)]
        self.assertEqual(self.draw(headers=duplicate).status_code, 429)
        for address in (FIRST, SECOND):
            self.assertEqual(self.draw(headers={"X-Forwarded-For": address}).status_code, 200)

    def test_atomic_rates(self):
        self.start()
        self.assertTrue(self.db.allow_rates(("full",), 1, 60))
        for keys in (("free", "full"), ("full", "free")):
            self.assertFalse(self.db.allow_rates(keys, 1, 60))
            with self.db._connect() as conn:
                rows = conn.execute("SELECT event_key, COUNT(*) FROM rate_events GROUP BY event_key")
                self.assertEqual(dict(rows), {"full": 1})

    def test_connection_rollback(self):
        self.start()
        with self.assertRaisesRegex(RuntimeError, "abort"):
            with self.db._connect() as conn:
                conn.execute("INSERT INTO rate_events VALUES ('fixture', 1)")
                raise RuntimeError("abort")
        with self.db._connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM rate_events").fetchone()[0], 0)

    def check_migration(self, orphan):
        config = AppConfig(data_dir=self.directory)
        db = Database(config.db_path, config)
        user = db.create_user("fixture", "", secrets.token_urlsafe(24))
        table = "recommendations_new" if orphan else "recommendations"
        with db._connect() as conn:
            if orphan:
                conn.executescript("""
                    DROP INDEX recommendations_user_idx;
                    DROP INDEX recommendations_created_idx;
                    ALTER TABLE recommendations RENAME TO recommendations_new;
                """)
            else:
                conn.executescript("""
                    DROP TABLE recommendations;
                    CREATE TABLE recommendations (
                        id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
                        lottery TEXT NOT NULL, play_type TEXT NOT NULL,
                        selection_json TEXT NOT NULL, created_at TEXT NOT NULL
                    );
                    CREATE INDEX recommendations_user_idx ON recommendations(user_id, created_at);
                    CREATE INDEX recommendations_created_idx ON recommendations(created_at);
                """)
            row = ("fixture", user["id"], "kl8", "样本", '{"numbers":[1,2,3,4,5]}',
                   datetime.now(timezone.utc).isoformat())
            conn.execute(f"INSERT INTO {table} (id,user_id,lottery,play_type,selection_json,created_at)"
                         " VALUES (?,?,?,?,?,?)", row)
            if orphan:
                conn.execute("UPDATE recommendations_new SET guest_label='样本'")

        def snapshot():
            with db._connect() as conn:
                schema = conn.execute(
                    "SELECT name,sql FROM sqlite_master WHERE tbl_name IN "
                    "('recommendations','recommendations_new') ORDER BY name"
                ).fetchall()
                data = conn.execute(f"SELECT * FROM {table}").fetchall()
                return schema, data

        before = snapshot()
        connect = sqlite3.connect
        denied = []

        def fault_connection(*args, **kwargs):
            conn = connect(*args, **kwargs)
            renamed = False

            def authorize(action, name, target, schema, source):
                nonlocal renamed
                # 启动时也会检查索引，仅在替换表改名后拒绝重建第二个索引。
                if action == sqlite3.SQLITE_ALTER_TABLE and target == "recommendations_new":
                    renamed = True
                if renamed and action == sqlite3.SQLITE_CREATE_INDEX and name == "recommendations_created_idx":
                    denied.append(name)
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            conn.set_authorizer(authorize)
            return conn

        with patch.object(sqlite3, "connect", fault_connection):
            with self.assertRaises(sqlite3.DatabaseError):
                Database(config.db_path, config)
        self.assertEqual(denied, ["recommendations_created_idx"])
        self.assertEqual(snapshot(), before)

        restarted = Database(config.db_path, config)
        with restarted._connect() as conn:
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='recommendations_new'"
            ).fetchone())
            columns = {r["name"]: r["notnull"] for r in conn.execute("PRAGMA table_info(recommendations)")}
            self.assertEqual(set(columns), {"id", "user_id", "guest_label", "lottery",
                                            "play_type", "selection_json", "created_at"})
            self.assertEqual(columns["user_id"], 0)
            self.assertEqual(columns["guest_label"], 1)
            indexes = {r["name"] for r in conn.execute("PRAGMA index_list(recommendations)")}
            for name, fields in (("recommendations_user_idx", ["user_id", "created_at"]),
                                 ("recommendations_created_idx", ["created_at"])):
                self.assertIn(name, indexes)
                self.assertEqual([r["name"] for r in conn.execute(f"PRAGMA index_info({name})")], fields)
            records = conn.execute(
                "SELECT id,user_id,lottery,play_type,selection_json,created_at,guest_label FROM recommendations"
            )
            self.assertEqual(list(map(tuple, records)), [row + ("样本" if orphan else "",)])

    def test_legacy_index_failure(self):
        self.check_migration(orphan=False)

    def test_orphan_index_failure(self):
        self.check_migration(orphan=True)

    def test_selection_copy_and_bytes(self):
        self.start()
        selection = {"red": (1, 2, 3, 4, 5, 6), "blue": [7]}
        expected = json.dumps(selection, ensure_ascii=False).encode()
        record = self.db.create_recommendation(user_id=None, lottery="ssq", play_type="样本",
                                               selection=selection)
        result = record["selection"]
        self.assertEqual(result, {"red": [1, 2, 3, 4, 5, 6], "blue": [7]})
        self.assertIsInstance(selection["red"], tuple)
        selection["blue"].append(8)
        self.assertEqual(result["blue"], [7])
        result["blue"][0] = 9
        self.assertEqual(selection["blue"], [7, 8])
        with self.db._connect() as conn:
            stored = conn.execute("SELECT CAST(selection_json AS BLOB) FROM recommendations WHERE id=?",
                                  (record["record_id"],)).fetchone()[0]
            self.assertEqual(stored, expected)

    def test_corrupt_selection(self):
        self.start()
        self.auth()
        for game in ("ssq", "dlt"):
            with self.subTest(game=game):
                record_id = self.draw(game).json()["record_id"]
                with self.db._connect() as conn:
                    conn.execute("UPDATE recommendations SET selection_json='{' WHERE id=?", (record_id,))
                for route in ("/analysis", EXPORT):
                    response = self.client.get(route, params={"lottery": game})
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(record_id, response.text)

    def test_csv_batches(self):
        self.start()
        self.auth(nickname="=1+1")
        with self.db._connect() as conn:
            user_id = conn.execute("SELECT id FROM users WHERE username='fixture'").fetchone()[0]
        selection = {"numbers": [1, 2, 3, 4, 5]}
        now = datetime.now(timezone.utc)
        stamp = now.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
        expected = []
        for i in range(51):
            play = ("+1", "-2", "@x", " =3", "\t4", "普通")[i % 6]
            record = self.db.create_recommendation(
                user_id=user_id, lottery="kl8", play_type=play, selection=selection,
                created_at=now.isoformat(),
            )
            safe = play if play == "普通" else "'" + play
            expected.append([record["record_id"], "fixture", "'=1+1", "kl8", safe,
                             json.dumps(selection, ensure_ascii=False), stamp])
        response = self.client.get(EXPORT)
        self.assertEqual(response.status_code, 200)
        raw = response.content
        header = b"record_id,username,nickname,lottery,play_type,selection,created_at"
        self.assertEqual(raw.split(b"\r\n", 1)[0], b"\xef\xbb\xbf" + header)
        self.assertEqual(raw.count(b"\r\n"), 52)
        self.assertTrue(raw.endswith(b"\r\n"))
        self.assertNotRegex(raw.replace(b"\r\n", b""), br"[\r\n]")
        rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline="")))
        self.assertEqual(rows[1:], sorted(expected, reverse=True))

    def test_session_secret_restart(self):
        config = AppConfig(data_dir=self.directory)
        secret = self.directory / ".lucky_random_session_secret"
        with TestClient(create_app(config)) as first:
            token = first.get("/api/csrf").json()["csrf_token"]
            original = secret.read_bytes()
            self.assertGreaterEqual(len(original.strip()), 32)
            self.assertEqual(stat.S_IMODE(secret.stat().st_mode), 0o600)
        with TestClient(create_app(AppConfig(data_dir=self.directory))) as second:
            second.cookies.update(first.cookies)
            self.assertEqual(second.get("/api/csrf").json()["csrf_token"], token)
            self.assertEqual(secret.read_bytes(), original)
            self.assertEqual(stat.S_IMODE(secret.stat().st_mode), 0o600)

    def test_retention_failure_and_cancel(self):
        app = create_app(AppConfig(data_dir=self.directory))
        db = app.state.db

        async def exercise():
            loop = asyncio.get_running_loop()
            done = asyncio.Event()
            calls = []

            def fail():
                calls.append("history")
                raise RuntimeError("synthetic cleanup failure")

            def rates():
                calls.append("rates")

            def users():
                calls.append("users")
                loop.call_soon_threadsafe(done.set)

            with (
                patch("app.HISTORY_CLEANUP_INTERVAL_SECONDS", 0.01),
                patch.object(db, "purge_expired", fail),
                patch.object(db, "purge_expired_rate_events", rates),
                patch.object(db, "purge_inactive_users", users),
                self.assertLogs(level="ERROR"),
            ):
                before = asyncio.all_tasks()
                async with app.router.lifespan_context(app):
                    await asyncio.wait_for(done.wait(), timeout=2)
                    self.assertEqual(calls[:3], ["history", "rates", "users"])
                    tasks = asyncio.all_tasks() - before
                    self.assertTrue(tasks)
                self.assertTrue(all(task.cancelled() for task in tasks))

        asyncio.run(asyncio.wait_for(exercise(), timeout=4))

    def test_member_details(self):
        password = secrets.token_urlsafe(24)
        self.start(admin_username="fixture_owner", admin_password=password)
        self.auth("/login", "fixture_owner", password)
        for path, opened in (("/member", False), ("/member?page=1", True)):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(Page(response.text).members, [opened])

    def test_version_on_every_page(self):
        self.assertRegex(APP_VERSION, r"\A\d+\.\d+\.\d+\Z")
        self.start()
        label = f'<p class="app-version">v{APP_VERSION}</p>'
        for path in ("/", "/login", "/register", "/member"):
            self.assertEqual(self.client.get(path).text.count(label), 1, path)
        failed = self.client.post("/login", data={"csrf_token": self.token, "username": "fixture"})
        self.assertEqual(failed.status_code, 401)
        self.assertEqual(failed.text.count(label), 1)
        self.auth()
        self.assertEqual(self.client.get("/analysis").text.count(label), 1)

    def test_raw_home_links(self):
        self.start()
        for game, suffix in (("kl8", "&count=7"), ("ssq", ""), ("dlt", "")):
            target = f"/?lottery={game}{suffix}"
            response = self.client.get(target)
            self.assertEqual(response.status_code, 200)
            links = re.findall(r'<a\b(?=[^>]*\bdata-home-link\b)[^>]*\bhref="([^"]*)"', response.text)
            self.assertEqual(links, [target, target])
