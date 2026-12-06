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

    def __call__(self, method, url, headers):
        self.calls.append((method, url, dict(headers)))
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
            c = sc.SpeleoDBClient()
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


if __name__ == "__main__":
    unittest.main()
