r"""Apify Pay-Per-Event entrypoint for ai-readiness-llms-txt-auditor."""

from __future__ import annotations

import asyncio
import statistics
import time
from typing import Any

from apify import Actor

from . import ACTOR_VERSION
from .auditor import AuditHttpTransport, audit_domain, normalize_domain_targets

PPE_EVENT_NAME = "domain-audited"


async def main() -> None:
    async with Actor:
        t0 = time.perf_counter()
        actor_input: dict[str, Any] = await Actor.get_input() or {}

        targets = normalize_domain_targets(
            actor_input.get("urls") or [],
            actor_input.get("startUrls") or [],
        )
        check_wk = bool(actor_input.get("checkWellKnownManifests", True))
        check_md = bool(actor_input.get("checkMarkdownTwin", True))
        max_concurrency = max(1, min(40, int(actor_input.get("maxConcurrency") or 15)))
        timeout_secs = float(max(5, min(30, int(actor_input.get("timeoutSecs") or 15))))

        if not targets:
            Actor.log.warning("No valid domains supplied; exiting with 0 charged events.")
            await Actor.set_value("SUMMARY", {
                "actor_version": ACTOR_VERSION,
                "domains_total": 0,
                "reachable": 0,
                "unreachable_free": 0,
                "charged_events": 0,
                "llms_txt_found": 0,
                "median_score": 0,
                "elapsed_secs": round(time.perf_counter() - t0, 3),
            })
            return

        Actor.log.info(
            f"ai-readiness-llms-txt-auditor v{ACTOR_VERSION} | domains={len(targets)} "
            f"concurrency={max_concurrency} timeout={timeout_secs}s"
        )

        sem = asyncio.Semaphore(max_concurrency)
        transport = AuditHttpTransport(timeout_secs=min(10.0, timeout_secs * 0.65))

        async def _worker(dom: str, u: str) -> dict[str, Any]:
            async with sem:
                try:
                    return await asyncio.wait_for(
                        audit_domain(
                            dom,
                            u,
                            transport,
                            check_well_known=check_wk,
                            check_markdown_twin=check_md,
                        ),
                        timeout=timeout_secs,
                    )
                except asyncio.TimeoutError:
                    return {
                        "domain": dom,
                        "input_url": u,
                        "final_url": None,
                        "reachable": False,
                        "http_status": None,
                        "title": None,
                        "meta_description": None,
                        "ai_readiness_score": 0,
                        "readiness_grade": "F",
                        "has_llms_txt": False,
                        "llms_txt_url": None,
                        "llms_txt_scope": None,
                        "llms_txt_bytes": 0,
                        "llms_txt_truncated": False,
                        "llms_txt_links_count": 0,
                        "llms_txt_has_h1": False,
                        "has_llms_full_txt": False,
                        "llms_full_txt_bytes": 0,
                        "llms_full_txt_truncated": False,
                        "markdown_twin_supported": False,
                        "served_markdown_variant": False,
                        "well_known_manifests": [],
                        "has_robots_txt": False,
                        "ai_search_bots_allowed": False,
                        "ai_training_bots_allowed": False,
                        "blocked_ai_bots": [],
                        "allowed_ai_bots": [],
                        "meta_noai_directive": False,
                        "has_sitemap_xml": False,
                        "jsonld_types": [],
                        "thin_spa_shell": False,
                        "priority_fixes": ["domain_timeout"],
                        "elapsed_ms": int(timeout_secs * 1000),
                        "error": "domain_timeout",
                    }

        rows = await asyncio.gather(*(_worker(d, u) for d, u in targets))

        reachable_count = 0
        charged_events = 0
        llms_txt_count = 0
        reachable_scores: list[int] = []

        for row in rows:
            await Actor.push_data(row)
            if row.get("reachable"):
                reachable_count += 1
                reachable_scores.append(int(row.get("ai_readiness_score") or 0))
                if row.get("has_llms_txt"):
                    llms_txt_count += 1
                try:
                    charge_res = await Actor.charge(event_name=PPE_EVENT_NAME, count=1)
                    charged_events += 1
                    if getattr(charge_res, "event_charge_limit_reached", False):
                        Actor.log.info("Maximum Pay-Per-Event spend limit reached; stopping cleanly.")
                        break
                except Exception as exc:
                    Actor.log.warning(f"Actor.charge skipped in local mode: {exc}")

        summary = {
            "actor_version": ACTOR_VERSION,
            "domains_total": len(rows),
            "reachable": reachable_count,
            "unreachable_free": len(rows) - reachable_count,
            "charged_events": charged_events,
            "llms_txt_found": llms_txt_count,
            "median_score": int(statistics.median(reachable_scores)) if reachable_scores else 0,
            "elapsed_secs": round(time.perf_counter() - t0, 3),
        }
        await Actor.set_value("SUMMARY", summary)
        Actor.log.info(
            f"Done in {summary['elapsed_secs']}s | reachable={reachable_count}/{len(rows)} "
            f"charged_events={charged_events} llms_txt={llms_txt_count}"
        )
