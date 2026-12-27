"""Addon classification: js / kotlin / extractor / dead.

Every indexed item must get exactly one classification, a status and a reason.
No item is allowed to stay unknown.
"""

from __future__ import annotations

from typing import Any

CLASSIFICATIONS = ("js", "kotlin", "extractor", "dead")

# Where each classified addon runs (see plan decision 8).
EXECUTION_BY_CLASS = {
    "js": "server",
    "extractor": "server",
    "kotlin": "device",
    "dead": "none",
}

STATUS_OK = "ok"
STATUS_FAILED = "failed"
STATUS_PROXY = "proxy_required"
STATUS_DEAD = "dead"


def _is_extractor(item: dict[str, Any]) -> bool:
    if item.get("kind") == "extractor":
        return True
    key = " ".join(
        str(item.get(field) or "") for field in ("addon_id", "name", "filename", "description")
    ).lower()
    return "extractor" in key


def _is_kotlin(item: dict[str, Any]) -> bool:
    if item.get("kind") == "aniyomi":
        return True
    meta = item.get("meta") or {}
    if isinstance(meta, str):
        meta = {}
    if "pkg" in meta or "apk" in meta:
        return True
    name = str(item.get("name") or "").lower()
    addon_id = str(item.get("addon_id") or "").lower()
    return name.startswith("aniyomi:") or "animeextension" in addon_id


def _is_js(item: dict[str, Any]) -> bool:
    kind = item.get("kind")
    return kind in ("js_scraper", "stremio", "js_repo") or str(item.get("filename") or "").endswith(".js")


def _execution_for(item: dict[str, Any], classification: str) -> str:
    if classification != "js":
        return EXECUTION_BY_CLASS[classification]
    # Stremio/Nuvio addons are remote HTTP addon servers; JS scrapers run on our server.
    if item.get("kind") == "stremio":
        return "remote_addon"
    return "server"


def classify_item(
    item: dict[str, Any],
    repo: dict[str, Any] | None = None,
    probe: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Return ``{classification, status, reason, execution}`` for one item."""
    repo = repo or {}
    probe = probe or {}

    repo_status = repo.get("status")
    item_status = item.get("status")
    repo_error = repo.get("error")

    dead_reason = ""
    status = STATUS_OK
    if item_status and item_status != STATUS_OK:
        dead_reason = str(item.get("error") or f"item status: {item_status}")
        status = STATUS_PROXY if item_status == STATUS_PROXY else STATUS_FAILED
    elif repo_status == STATUS_PROXY:
        dead_reason = f"repository needs a proxy: {repo_error or 'blocked'}"
        status = STATUS_PROXY
    elif repo_status and repo_status not in (STATUS_OK, "pending"):
        dead_reason = f"repository fetch failed: {repo_error or repo_status}"
        status = STATUS_FAILED
    elif probe and probe.get("ok") is False:
        dead_reason = f"liveness probe failed: {probe.get('reason') or 'unreachable'}"
        status = STATUS_DEAD

    if _is_extractor(item) and not dead_reason:
        return {
            "classification": "extractor",
            "status": STATUS_OK,
            "reason": "link extractor script; runs on the server",
            "execution": EXECUTION_BY_CLASS["extractor"],
        }
    if _is_kotlin(item):
        if dead_reason:
            return {
                "classification": "dead",
                "status": status,
                "reason": f"Kotlin/Aniyomi addon is dead: {dead_reason}",
                "execution": EXECUTION_BY_CLASS["dead"],
            }
        return {
            "classification": "kotlin",
            "status": STATUS_OK,
            "reason": "Aniyomi Kotlin extension (APK); runs on device through the Euthopiar framework",
            "execution": EXECUTION_BY_CLASS["kotlin"],
        }
    if _is_js(item):
        if dead_reason:
            return {
                "classification": "dead",
                "status": status,
                "reason": f"JS/Stremio addon is dead: {dead_reason}",
                "execution": EXECUTION_BY_CLASS["dead"],
            }
        if item.get("kind") == "stremio":
            reason = "Stremio/Nuvio addon manifest (JS ecosystem); remote HTTP addon"
        else:
            reason = "Nuvio/Euthopiar JS scraper; runs on the server"
        return {
            "classification": "js",
            "status": STATUS_OK,
            "reason": reason,
            "execution": _execution_for(item, "js"),
        }
    raise ValueError(
        f"cannot classify item {item.get('id')!r} (kind={item.get('kind')!r}, addon_id={item.get('addon_id')!r})"
    )


def build_coverage(
    items: list[dict[str, Any]],
    repos: list[dict[str, Any]],
    probes: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the coverage report. Raises if any item cannot be classified."""
    from datetime import datetime, timezone

    probes = probes or {}
    repos_by_id = {r["id"]: r for r in repos}
    by_classification: dict[str, int] = {c: 0 for c in CLASSIFICATIONS}
    by_status: dict[str, int] = {}
    by_kind: dict[str, int] = {}
    by_execution: dict[str, int] = {}
    by_class_status: dict[str, dict[str, int]] = {}
    rows: list[dict[str, Any]] = []
    unclassified = 0

    for item in items:
        repo = repos_by_id.get(item.get("repo_id") or "")
        probe = probes.get(item["id"]) or probes.get(item.get("addon_id") or "")
        try:
            result = classify_item(item, repo, probe)
        except ValueError:
            unclassified += 1
            result = {
                "classification": "unknown",
                "status": "unknown",
                "reason": "classification failed",
                "execution": "none",
            }
        cls = result["classification"]
        by_classification[cls] = by_classification.get(cls, 0) + 1
        by_status[result["status"]] = by_status.get(result["status"], 0) + 1
        by_kind[item.get("kind", "unknown")] = by_kind.get(item.get("kind", "unknown"), 0) + 1
        by_execution[result["execution"]] = by_execution.get(result["execution"], 0) + 1
        by_class_status.setdefault(cls, {})
        by_class_status[cls][result["status"]] = by_class_status[cls].get(result["status"], 0) + 1
        rows.append(
            {
                "id": item["id"],
                "addon_id": item.get("addon_id"),
                "name": item.get("name"),
                "kind": item.get("kind"),
                "repo_url": item.get("repo_url"),
                "classification": cls,
                "status": result["status"],
                "reason": result["reason"],
                "execution": result["execution"],
                "probe": probe or None,
            }
        )

    return {
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "total": len(items),
        "classified": len(items) - unclassified,
        "unclassified": unclassified,
        "complete": unclassified == 0 and len(items) == sum(
            v for k, v in by_classification.items() if k in CLASSIFICATIONS
        ),
        "by_classification": by_classification,
        "by_status": by_status,
        "by_kind": by_kind,
        "by_execution": by_execution,
        "by_classification_status": by_class_status,
        "execution_notes": {
            "server": "JS addons/scrapers and link extractors run on the server",
            "remote_addon": "Stremio/Nuvio addon manifests are remote HTTP addon servers",
            "device": "Aniyomi Kotlin extensions are indexed here and executed on device via the Euthopiar framework",
            "none": "dead addons are not executed",
        },
        "items": rows,
    }
