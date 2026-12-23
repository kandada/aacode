import asyncio
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

if "aiohttp" not in sys.modules:
    aiohttp_stub = types.ModuleType("aiohttp")
    aiohttp_stub.ClientSession = MagicMock
    aiohttp_stub.ClientTimeout = lambda **kw: kw
    aiohttp_stub.TCPConnector = MagicMock
    sys.modules["aiohttp"] = aiohttp_stub

if "aacode" not in sys.modules:
    aacode_pkg = types.ModuleType("aacode")
    i18n_mod = types.ModuleType("aacode.i18n")
    i18n_mod.t = lambda key, **kw: key
    aacode_pkg.i18n = i18n_mod
    sys.modules["aacode"] = aacode_pkg
    sys.modules["aacode.i18n"] = i18n_mod

from tools.web_tools import WebTools, _detect_engine_type


class TestKeenableSearch(unittest.TestCase):
    def test_detect_engine_type_keenable(self):
        self.assertEqual(_detect_engine_type("https://api.keenable.ai/v1/search"), "keenable")
        self.assertEqual(_detect_engine_type("https://api.keenable.ai/v1"), "keenable")
        self.assertEqual(_detect_engine_type("https://www.googleapis.com/customsearch/v1"), "google_cse")

    def test_search_keenable_missing_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict("os.environ", {"SEARCHXNG_URL": "https://api.keenable.ai/v1/search"}, clear=False):
                wt = WebTools(Path(tmp), MagicMock())
                wt.search_engines["keenable"]["api_key"] = ""
                res = asyncio.run(wt._search_keenable("python", 5, True, 5))
                self.assertFalse(res["success"])
                self.assertIn("KEENABLE_API_KEY", res["error"])

    def test_search_keenable_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "SEARCHXNG_URL": "https://api.keenable.ai/v1/search",
                "KEENABLE_API_KEY": "kn_test_key",
            }
            with patch.dict("os.environ", env, clear=False):
                wt = WebTools(Path(tmp), MagicMock())
                self.assertTrue(wt.search_engines["keenable"]["enabled"])

                captured = {}

                class FakeResp:
                    status = 200

                    async def json(self):
                        return {
                            "query": "python",
                            "results": [
                                {
                                    "title": "Python Docs",
                                    "url": "https://docs.python.org",
                                    "snippet": "Official Python documentation.",
                                }
                            ],
                        }

                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *args):
                        return False

                class FakeSession:
                    closed = False

                    def post(self, url, json=None, headers=None, timeout=None):
                        captured["url"] = url
                        captured["json"] = json
                        captured["headers"] = headers
                        return FakeResp()

                wt.session = FakeSession()
                res = asyncio.run(wt._search_keenable("python", 5, True, 5))
                self.assertTrue(res["success"])
                self.assertEqual(res["engine"], "keenable")
                self.assertEqual(captured["url"], "https://api.keenable.ai/v1/search")
                self.assertEqual(captured["json"], {"query": "python", "max_results": 5})
                self.assertEqual(captured["headers"]["Authorization"], "Bearer kn_test_key")
                self.assertEqual(
                    res["results"],
                    [
                        {
                            "title": "Python Docs",
                            "url": "https://docs.python.org",
                            "content": "Official Python documentation.",
                            "engine": "keenable",
                            "score": 0,
                        }
                    ],
                )


if __name__ == "__main__":
    unittest.main()
