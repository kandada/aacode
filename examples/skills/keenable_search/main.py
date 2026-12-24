"""Optional example skill: web search through the Keenable API.

API reference: https://docs.keenable.ai/api-reference/search
"""
import asyncio
import os
from typing import Any, Dict

import aiohttp

SEARCH_URL = "https://api.keenable.ai/v1/search"
TIMEOUT_SECONDS = 15


async def search(query: str, max_results: int = 10) -> Dict[str, Any]:
    """Search the web and return ranked results."""
    api_key = os.environ.get("KEENABLE_API_KEY", "").strip()
    if not api_key:
        return {"success": False, "error": "KEENABLE_API_KEY is not set"}
    if not query.strip():
        return {"success": False, "error": "query is empty"}

    limit = min(max(int(max_results), 1), 50)
    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=TIMEOUT_SECONDS)
        ) as session:
            async with session.post(
                SEARCH_URL,
                json={"query": query, "max_results": limit},
                headers={"Authorization": f"Bearer {api_key}"},
                allow_redirects=False,
            ) as resp:
                if resp.status != 200:
                    return {"success": False, "error": f"Keenable HTTP {resp.status}"}
                data = await resp.json()
    except asyncio.TimeoutError:
        return {"success": False, "error": f"Keenable timed out after {TIMEOUT_SECONDS}s"}
    except (aiohttp.ClientError, ValueError) as e:
        return {"success": False, "error": f"Keenable request failed: {e}"}

    results = [
        {
            "title": item.get("title", ""),
            "url": item.get("url", ""),
            "snippet": item.get("snippet", ""),
        }
        for item in (data.get("results") or [])[:limit]
    ]
    return {"success": True, "query": query, "results": results}
