import asyncio
import importlib.util
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp import web

SKILL = Path(__file__).parent.parent / "examples" / "skills" / "keenable_search" / "main.py"


def _load():
    spec = importlib.util.spec_from_file_location("keenable_search_example", SKILL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _call(module, handler, **kwargs):
    """Run the skill against a local server instead of the real API."""
    app = web.Application()
    app.router.add_post("/v1/search", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        with patch.object(module, "SEARCH_URL", f"http://127.0.0.1:{port}/v1/search"):
            return await module.search(**kwargs)
    finally:
        await runner.cleanup()


class TestKeenableSearchSkill(unittest.TestCase):
    def test_missing_key(self):
        with patch.dict(os.environ, {"KEENABLE_API_KEY": ""}):
            res = asyncio.run(_load().search("python"))
        self.assertFalse(res["success"])
        self.assertIn("KEENABLE_API_KEY", res["error"])

    def test_success(self):
        seen = {}

        async def handler(request):
            seen["auth"] = request.headers.get("Authorization")
            seen["json"] = await request.json()
            return web.json_response(
                {"results": [{"title": "Docs", "url": "https://docs.python.org", "snippet": "Python docs"}]}
            )

        with patch.dict(os.environ, {"KEENABLE_API_KEY": "kn_test"}):
            res = asyncio.run(_call(_load(), handler, query="python", max_results=99))
        self.assertTrue(res["success"])
        self.assertEqual(seen["auth"], "Bearer kn_test")
        self.assertEqual(seen["json"], {"query": "python", "max_results": 50})
        self.assertEqual(
            res["results"],
            [{"title": "Docs", "url": "https://docs.python.org", "snippet": "Python docs"}],
        )

    def test_http_error(self):
        async def handler(_request):
            return web.Response(status=401)

        with patch.dict(os.environ, {"KEENABLE_API_KEY": "kn_test"}):
            res = asyncio.run(_call(_load(), handler, query="python"))
        self.assertEqual(res, {"success": False, "error": "Keenable HTTP 401"})


if __name__ == "__main__":
    unittest.main()
