"""POST /api/panel/crashes: a panel's start/crash counts per build, behind a bearer secret."""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import panel_reports as PANEL  # noqa: E402
import verify_service as S  # noqa: E402

SECRET = "s" * 32
LOADED = {"metamod": "2.0.0.1496", "counterstrikesharp": "v1.0.414"}


def report(build=14202, **changes):
    body = {"schemaVersion": 2, "build": build,
            "servers": [{"loaded": LOADED, "ftp": False, "started": 120, "crashed": 3},
                        {"loaded": {}, "ftp": False, "started": 4, "crashed": 0}]}
    body.update(changes)
    return body


class PanelReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def post(self, body, token=SECRET, environ=None):
        service = S.Service(None, files_root=self.store)
        headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
        with mock.patch.dict(os.environ, {PANEL.SECRET_ENV: SECRET} if environ is None else environ, clear=False):
            return service.handle("POST", "/api/panel/crashes", json.dumps(body).encode(), headers)

    def test_stored_and_replaced_per_build(self):
        status, answer = self.post(report())
        self.assertEqual((status, answer["started"], answer["crashed"], answer["combinations"]), (200, 124, 3, 2))
        first = PANEL.load("14202", self.store)
        self.assertEqual(first["servers"][0], {"loaded": dict(sorted(LOADED.items())), "ftp": False, "started": 120, "crashed": 3})
        self.post(report(servers=[{"loaded": LOADED, "ftp": False, "started": 130, "crashed": 5}]))
        again = PANEL.load("14202", self.store)
        self.assertEqual([row["crashed"] for row in again["servers"]], [5])
        self.assertEqual(again["first"], first["first"])

    def test_one_row_per_loaded_set_and_ftp(self):
        rows = [{"loaded": LOADED, "ftp": False, "started": 120, "crashed": 2},
                {"loaded": LOADED, "ftp": True, "started": 14, "crashed": 5}]
        status, answer = self.post(report(servers=rows))
        self.assertEqual((status, answer["combinations"], answer["started"], answer["crashed"]), (200, 2, 134, 7))
        self.assertEqual([(row["ftp"], row["crashed"]) for row in PANEL.load("14202", self.store)["servers"]],
                         [(False, 2), (True, 5)])

    def test_secret(self):
        self.assertEqual(self.post(report(), token="x" * 32)[0], 401)
        self.assertEqual(self.post(report(), token=None)[0], 401)
        self.assertEqual(self.post(report(), environ={PANEL.SECRET_ENV: ""})[0], 404)
        self.assertEqual(self.post(report(), environ={PANEL.SECRET_ENV: "short"})[0], 404)
        self.assertIsNone(PANEL.load("14202", self.store))

    def test_refused(self):
        for bad in (report(schemaVersion=1), report(build="14202"), report(build=12), report(servers=[]),
                    report(servers=[{"loaded": LOADED, "ftp": False, "started": 1, "crashed": 2}]),
                    report(servers=[{"loaded": {"Bad Key": "1"}, "ftp": False, "started": 1, "crashed": 0}]),
                    report(servers=[{"loaded": {"metamod": "../x"}, "ftp": False, "started": 1, "crashed": 0}]),
                    report(servers=[{"loaded": LOADED, "ftp": False, "started": True, "crashed": 0}]),
                    report(servers=[{"loaded": LOADED, "started": 1, "crashed": 0}]),
                    report(servers=[{"loaded": LOADED, "ftp": 1, "started": 1, "crashed": 0}]),
                    report(servers=[{"loaded": LOADED, "ftp": False, "started": 1, "crashed": 0}] * 2)):
            self.assertEqual(self.post(bad)[0], 400, bad)
        with mock.patch.dict(os.environ, {PANEL.SECRET_ENV: SECRET}):
            service = S.Service(None, files_root=self.store)
            self.assertEqual(service.handle("GET", "/api/panel/crashes", None, {"Authorization": f"Bearer {SECRET}"})[0], 404)
            self.assertEqual(service.handle("POST", "/api/panel/crashes", b"not json",
                                            {"Authorization": f"Bearer {SECRET}"})[0], 400)

    def test_keeps_the_newest_builds(self):
        for build in range(14200, 14200 + PANEL.KEEP_BUILDS + 2):
            self.assertEqual(self.post(report(build=build))[0], 200)
        kept = PANEL.builds(self.store)
        self.assertEqual(len(kept), PANEL.KEEP_BUILDS)
        self.assertEqual(kept[0], str(14200 + PANEL.KEEP_BUILDS + 1))
        self.assertEqual(self.post(report(build=14200))[0], 400)


if __name__ == "__main__":
    unittest.main()
