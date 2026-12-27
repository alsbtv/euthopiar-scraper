"""Automated live check for the three production sources.

Runs search -> details -> episodes -> links for each source, prints the success
rate per source, and records the failure reason. A blocked source is recorded and
does not stop the other sources.

Usage: python scripts/provider_check.py [--query one] [--json out.json]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.providers.registry import PROVIDER_NAMES, build_providers  # noqa: E402

STEPS = ("search", "details", "episodes", "links")


async def check_provider(name: str, provider, query: str) -> dict:
    result = {
        "provider": name,
        "query": query,
        "steps": {},
        "passed": 0,
        "total": len(STEPS),
        "success_rate": 0.0,
        "blocked": False,
        "error": None,
    }

    def fail(step: str, exc: Exception) -> None:
        result["steps"][step] = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
        if "blocked" in type(exc).__name__.lower() or "blocked" in str(exc).lower():
            result["blocked"] = True
        result["error"] = f"{step}: {result['steps'][step]['error']}"

    ref = None
    try:
        found = await asyncio.wait_for(provider.search(query, limit=5), timeout=40)
        if not found:
            raise RuntimeError("search returned no results")
        result["steps"]["search"] = {"ok": True, "count": len(found), "first": found[0]["title"]}
        result["passed"] += 1
        ref = found[0]["id"].split(":", 1)[1]
    except Exception as exc:
        fail("search", exc)
        return _finish(result, fail)

    try:
        details = await asyncio.wait_for(provider.details(ref), timeout=40)
        if not details.get("title"):
            raise RuntimeError("details returned no title")
        result["steps"]["details"] = {"ok": True, "title": details["title"]}
        result["passed"] += 1
    except Exception as exc:
        fail("details", exc)

    episodes = []
    try:
        episodes = await asyncio.wait_for(provider.episodes(ref), timeout=40)
        if not episodes:
            raise RuntimeError("episodes returned no episodes")
        result["steps"]["episodes"] = {"ok": True, "count": len(episodes), "first": episodes[0]["label"]}
        result["passed"] += 1
    except Exception as exc:
        fail("episodes", exc)

    if episodes:
        try:
            target = episodes[0]["url"]
            links = await asyncio.wait_for(provider.links(target), timeout=60)
            if not links:
                raise RuntimeError("links returned no playable links")
            result["steps"]["links"] = {
                "ok": True,
                "count": len(links),
                "types": sorted({link.get("type") or "direct" for link in links}),
                "sample_server": links[0].get("server"),
            }
            result["passed"] += 1
        except Exception as exc:
            fail("links", exc)
    else:
        result["steps"]["links"] = {"ok": False, "error": "skipped: no episodes"}

    return _finish(result, fail)


def _finish(result: dict, fail) -> dict:
    result["success_rate"] = round(result["passed"] / result["total"] * 100.0, 1)
    # Fill steps that were skipped after an early failure.
    for step in STEPS:
        if step not in result["steps"]:
            result["steps"][step] = {"ok": False, "error": "skipped: earlier step failed"}
    return result


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--query", default="one")
    parser.add_argument("--json", default="")
    args = parser.parse_args()

    providers = build_providers()
    results = []
    for name in PROVIDER_NAMES:
        outcome = await check_provider(name, providers[name], args.query)
        results.append(outcome)
        print(
            f"{name}: {outcome['success_rate']}% ({outcome['passed']}/{outcome['total']} steps)"
            + (f" | blocked={outcome['blocked']} | error={outcome['error']}" if outcome["error"] else "")
        )
        for step, info in outcome["steps"].items():
            status = "OK" if info.get("ok") else "FAIL"
            detail = info.get("error") or info.get("first") or info.get("title") or info.get("count") or info.get("types")
            print(f"   {status} {step}: {detail}")

    overall = round(sum(r["success_rate"] for r in results) / len(results), 1) if results else 0.0
    print(f"overall: {overall}%")
    if args.json:
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(json.dumps({"providers": results, "overall": overall}, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
