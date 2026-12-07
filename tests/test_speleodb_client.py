import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import _path  # noqa: F401
import fixtures
import speleodb_client as sc

ARIANE_ID = "11111111-1111-4111-8111-111111111111"
COMPASS_ID = "22222222-2222-4222-8222-222222222222"
SHA = "abcdef0123456789abcdef0123456789abcdef01"
PROJECTS = [
    {"id": ARIANE_ID, "name": "Lafayette Blue", "type": "ariane",
     "latest_commit": {"id": SHA, "formats": []}},
    {"id": COMPASS_ID, "name": "Madison Blue", "type": "compass",
     "latest_commit": {"id": SHA, "formats": []}},
    {"id": "33333333-3333-4333-8333-333333333333", "name": "Madison Annex", "type": "walls"},
]


def zip_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


class FakeTransport:
    def __init__(self, routes):
        self.routes = routes  # path -> HTTPResponse or callable
        self.calls = []
        self.bodies = []

    def __call__(self, method, url, headers, body=None):
        self.calls.append((method, url, dict(headers)))
        self.bodies.append(body)
        path = url.split("://", 1)[1].split("/", 1)[1]
        resp = self.routes.get("/" + path)
        if resp is None:
            return sc.HTTPResponse(404, {}, b'{"error": "not found"}')
        return resp


def ok_json(data):
    return sc.HTTPResponse(200, {"content-type": "application/json"}, json.dumps(data).encode())


class ClientTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = Path(self.tmp.name)
        d = Path(self.tmp.name) / "src"
        d.mkdir()
        self.tml_bytes = fixtures.write_tml(d / "x.tml").read_bytes()
        mak = fixtures.utm_mak(d)
        self.compass_zip = zip_bytes({"tiny.mak": mak.read_bytes(),
                                      "tiny.dat": (d / "tiny.dat").read_bytes()})

    def tearDown(self):
        self.tmp.cleanup()

    def client(self, routes, **kw):
        t = FakeTransport({"/api/v2/projects/": ok_json(PROJECTS), **routes})
        return sc.SpeleoDBClient("https://example.test/", token="tok", transport=t, **kw), t

    def test_env_defaults(self):
        with mock.patch.dict(os.environ, {"SPELEODB_TOKEN": "envtok"}, clear=False):
            os.environ.pop("SPELEODB_URL", None)
            c = sc.SpeleoDBClient(token_file=self.cache / "missing")
        self.assertEqual(c.base_url, "https://www.speleodb.org")
        self.assertEqual(c.token, "envtok")

    def test_list_sends_token_and_accepts_envelope(self):
        c, t = self.client({})
        self.assertEqual(len(c.list_projects()), 3)
        self.assertEqual(t.calls[0][1], "https://example.test/api/v2/projects/")
        self.assertEqual(t.calls[0][2]["Authorization"], "Token tok")
        c, _ = self.client({"/api/v2/projects/": ok_json({"data": PROJECTS})})
        self.assertEqual(len(c.list_projects()), 3)

    def test_resolve(self):
        c, _ = self.client({})
        self.assertEqual(c.resolve_project(ARIANE_ID.upper())["name"], "Lafayette Blue")
        self.assertEqual(c.resolve_project("lafayette blue")["id"], ARIANE_ID)
        self.assertEqual(c.resolve_project("Lafay")["id"], ARIANE_ID)
        with self.assertRaisesRegex(sc.SpeleoDBError, "several"):
            c.resolve_project("Madison")
        with self.assertRaises(sc.SpeleoDBError):
            c.resolve_project("Nowhere")

    def test_fetch_ariane_and_cache(self):
        path = f"/api/v2/projects/{ARIANE_ID}/download/ariane_tml/"
        c, t = self.client({path: sc.HTTPResponse(200, {}, self.tml_bytes)})
        got = c.fetch_survey("Lafayette", cache_dir=self.cache)
        self.assertEqual(got, self.cache / ARIANE_ID / SHA / "ariane.tml")
        self.assertEqual(got.read_bytes(), self.tml_bytes)
        n = len(t.calls)
        self.assertEqual(c.fetch_survey("Lafayette", cache_dir=self.cache), got)
        self.assertEqual([u for _, u, _ in t.calls[n:]], ["https://example.test/api/v2/projects/"])

    def test_fetch_compass_pinned_commit(self):
        path = f"/api/v2/projects/{COMPASS_ID}/download/compass_zip/1234abcd/"
        c, _ = self.client({path: sc.HTTPResponse(200, {}, self.compass_zip)})
        got = c.fetch_survey(COMPASS_ID, commit="1234abcd", cache_dir=self.cache)
        self.assertEqual(got.name, "tiny.mak")
        self.assertTrue((got.parent / "tiny.dat").exists())

    def test_fallback_to_dump(self):
        base = f"/api/v2/projects/{COMPASS_ID}/download/"
        c, t = self.client({
            base + "compass_zip/": sc.HTTPResponse(422, {}, b'{"error": "no compass.toml"}'),
            base + "dump/": sc.HTTPResponse(200, {}, zip_bytes({"sub/tiny.mak": b"#tiny.dat,A0;",
                                                                 "misc/readme.txt": b"x"})),
        })
        got = c.fetch_survey("Madison Blue", cache_dir=self.cache)
        self.assertEqual(got.name, "tiny.mak")
        self.assertTrue(t.calls[-1][1].endswith("/dump/"))

    def test_errors(self):
        c, _ = self.client({"/api/v2/projects/": sc.HTTPResponse(401, {}, b'{"detail": "bad token"}')})
        with self.assertRaisesRegex(sc.SpeleoDBError, "SPELEODB_TOKEN"):
            c.list_projects()
        c = sc.SpeleoDBClient("https://example.test", token="", transport=FakeTransport({}))
        with self.assertRaisesRegex(sc.SpeleoDBError, "not set"):
            c.list_projects()
        c, _ = self.client({})
        with self.assertRaisesRegex(sc.SpeleoDBError, "walls"):
            c.fetch_survey("Madison Annex", cache_dir=self.cache)
        with self.assertRaisesRegex(sc.SpeleoDBError, "bad commit"):
            c.download(ARIANE_ID, "dump", commit="../../etc")

    def test_fetch_ariane_tmlu_project(self):
        base = f"/api/v2/projects/{ARIANE_ID}/download/"
        c, t = self.client({
            base + "ariane_tml/": sc.HTTPResponse(422, {}, b'{"error": "no ariane.tml"}'),
            base + "ariane_tmlu/": sc.HTTPResponse(200, {}, b"<CaveFile/>"),
        })
        got = c.fetch_survey("Lafayette", cache_dir=self.cache)
        self.assertEqual(got, self.cache / ARIANE_ID / SHA / "ariane.tmlu")
        self.assertEqual(got.read_bytes(), b"<CaveFile/>")

    def test_server_ids_cannot_escape_the_cache(self):
        bad = [dict(PROJECTS[0], id="../../../tmp/x"),
               dict(PROJECTS[0], latest_commit={"id": "../../x"})]
        for proj in bad:
            t = FakeTransport({"/api/v2/projects/": ok_json([proj])})
            c = sc.SpeleoDBClient("https://example.test", token="tok", transport=t)
            with self.assertRaises(sc.SpeleoDBError):
                c.fetch_survey("Lafayette", cache_dir=self.cache)
            self.assertEqual(len(t.calls), 1)

    def test_refuses_path_traversal(self):
        path = f"/api/v2/projects/{COMPASS_ID}/download/compass_zip/"
        c, _ = self.client({path: sc.HTTPResponse(200, {}, zip_bytes({"../evil.mak": b"x"}))})
        with self.assertRaisesRegex(sc.SpeleoDBError, "outside"):
            c.fetch_survey("Madison Blue", cache_dir=self.cache)

    def test_open_input_speleodb_prefix(self):
        import passages
        path = f"/api/v2/projects/{ARIANE_ID}/download/ariane_tml/"
        c, _ = self.client({path: sc.HTTPResponse(200, {}, self.tml_bytes)})
        with mock.patch.object(sc, "SpeleoDBClient", return_value=c):
            src = passages.open_input("speleodb:Lafayette Blue", cache_dir=str(self.cache))
        self.assertIsInstance(src, passages.SurveySource)
        self.assertEqual(src.cave.name, "tiny")


TOKEN = "0123456789abcdef0123456789abcdef01234567"


class TokenFileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.file = Path(self.tmp.name) / "cfg" / "speleodb" / "token"

    def tearDown(self):
        self.tmp.cleanup()

    def no_env(self):
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        os.environ.pop("SPELEODB_TOKEN", None)
        self.addCleanup(env.stop)

    def test_env_token_wins_over_file(self):
        sc.write_token_file("filetok", self.file)
        with mock.patch.dict(os.environ, {"SPELEODB_TOKEN": "envtok"}):
            self.assertEqual(sc.SpeleoDBClient(token_file=self.file).token, "envtok")

    def test_falls_back_to_file(self):
        self.no_env()
        sc.write_token_file(TOKEN, self.file)
        t = FakeTransport({"/api/v2/projects/": ok_json(PROJECTS)})
        c = sc.SpeleoDBClient("https://example.test", transport=t, token_file=self.file)
        c.list_projects()
        self.assertEqual(t.calls[0][2]["Authorization"], f"Token {TOKEN}")

    def test_default_path_is_module_constant(self):
        self.no_env()
        sc.write_token_file(TOKEN, self.file)
        with mock.patch.object(sc, "TOKEN_FILE", self.file):
            self.assertEqual(sc.SpeleoDBClient().token, TOKEN)

    def test_refuses_group_or_other_readable_file(self):
        self.no_env()
        sc.write_token_file(TOKEN, self.file)
        for mode in (0o640, 0o604, 0o660):
            os.chmod(self.file, mode)
            c = sc.SpeleoDBClient("https://example.test", transport=FakeTransport({}), token_file=self.file)
            with self.assertRaisesRegex(sc.SpeleoDBError, "chmod 600"):
                c.list_projects()

    def test_missing_file_reports_login(self):
        self.no_env()
        c = sc.SpeleoDBClient("https://example.test", transport=FakeTransport({}), token_file=self.file)
        with self.assertRaisesRegex(sc.SpeleoDBError, "--login"):
            c.list_projects()

    def test_write_is_private_and_replaces(self):
        self.file.parent.mkdir(parents=True)
        self.file.write_text("old")
        os.chmod(self.file, 0o644)
        sc.write_token_file(TOKEN, self.file)
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(sc.read_token_file(self.file), TOKEN)


class LoginTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.file = Path(self.tmp.name) / "speleodb" / "token"

    def tearDown(self):
        self.tmp.cleanup()

    def test_login_posts_credentials_and_stores_token(self):
        t = FakeTransport({"/api/v2/user/auth-token/": ok_json({"user": "diver@example.test", "token": TOKEN})})
        c = sc.SpeleoDBClient("https://example.test", token="", transport=t)
        user = sc.login_interactive(c, lambda _: " diver@example.test ", lambda _: "s3cret", self.file)
        self.assertEqual(user, "diver@example.test")
        method, url, headers = t.calls[0]
        self.assertEqual((method, url), ("POST", "https://example.test/api/v2/user/auth-token/"))
        self.assertNotIn("Authorization", headers)
        self.assertEqual(json.loads(t.bodies[0]), {"email": "diver@example.test", "password": "s3cret"})
        self.assertEqual(self.file.read_text().strip(), TOKEN)
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.file.parent.stat().st_mode & 0o777, 0o700)

    def test_created_status_is_success(self):
        t = FakeTransport({"/api/v2/user/auth-token/": sc.HTTPResponse(
            201, {}, json.dumps({"user": "a@b.test", "token": TOKEN}).encode())})
        c = sc.SpeleoDBClient("https://example.test", token="", transport=t)
        self.assertEqual(c.login("a@b.test", "pw"), ("a@b.test", TOKEN))

    def test_bad_credentials_write_nothing(self):
        t = FakeTransport({"/api/v2/user/auth-token/": sc.HTTPResponse(
            400, {}, b'{"errors": {"non_field_errors": ["Unable to log in"]}, "success": false}')})
        c = sc.SpeleoDBClient("https://example.test", token="", transport=t)
        with self.assertRaisesRegex(sc.SpeleoDBError, "Unable to log in"):
            sc.login_interactive(c, lambda _: "a@b.test", lambda _: "wrong", self.file)
        self.assertFalse(self.file.exists())

    def test_rejects_malformed_answer(self):
        for body in (b"{}", b"not json", json.dumps({"token": "../../x"}).encode()):
            t = FakeTransport({"/api/v2/user/auth-token/": sc.HTTPResponse(200, {}, body)})
            c = sc.SpeleoDBClient("https://example.test", token="", transport=t)
            with self.assertRaises(sc.SpeleoDBError):
                sc.login_interactive(c, lambda _: "a@b.test", lambda _: "pw", self.file)
        self.assertFalse(self.file.exists())

    def test_empty_credentials(self):
        c = sc.SpeleoDBClient("https://example.test", token="", transport=FakeTransport({}))
        with self.assertRaisesRegex(sc.SpeleoDBError, "required"):
            sc.login_interactive(c, lambda _: "", lambda _: "pw", self.file)


if __name__ == "__main__":
    unittest.main()
