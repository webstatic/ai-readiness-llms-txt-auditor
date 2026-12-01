r"""Offline unit, RFC 9309 robots.txt, soft-404, billing-order, and schema suite for Actor #3."""

from __future__ import annotations

import asyncio
import json
import pathlib
import sys
import unittest

from src import ACTOR_VERSION
from src.auditor import (
    HttpSnapshot,
    audit_domain,
    extract_html_signals,
    normalize_domain_targets,
    parse_robots_ai_policy,
    validate_json_manifest,
    validate_llms_txt,
    validate_markdown_twin,
)

ACTOR_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _validate_row_against_schema(row: dict, fields_schema: dict) -> None:
    for req in fields_schema["required"]:
        assert req in row, f"Missing required field: {req}"
    props = fields_schema["properties"]
    for k, v in row.items():
        assert k in props, f"Undeclared field in row: {k}"
        allowed = props[k]["type"]
        allowed_types = allowed if isinstance(allowed, list) else [allowed]
        if v is None:
            assert "null" in allowed_types, f"{k} is None but null not allowed"
        elif isinstance(v, bool):
            assert "boolean" in allowed_types, f"{k} bool mismatch"
        elif isinstance(v, int):
            assert "integer" in allowed_types or "number" in allowed_types, f"{k} int mismatch"
        elif isinstance(v, str):
            assert "string" in allowed_types, f"{k} str mismatch"
        elif isinstance(v, list):
            assert "array" in allowed_types, f"{k} list mismatch"


class TestAiReadinessAuditor(unittest.TestCase):
    def test_offline_suite_never_imports_apify_sdk(self) -> None:
        self.assertNotIn("apify", sys.modules)

    def test_manifest_title_cap_and_version_sync(self) -> None:
        actor_json = json.loads((ACTOR_ROOT / ".actor" / "actor.json").read_text(encoding="utf-8"))
        self.assertEqual(ACTOR_VERSION, "0.1")
        self.assertEqual(actor_json["version"], ACTOR_VERSION)
        self.assertLessEqual(len(actor_json["title"]), 63)
        self.assertEqual(actor_json["defaultMemoryMbytes"], 1024)
        self.assertEqual(actor_json["maxMemoryMbytes"], 4096)
        self.assertTrue((ACTOR_ROOT / "README.md").is_file())

    def test_push_before_charge_and_unreachable_free_guard(self) -> None:
        main_src = (ACTOR_ROOT / "src" / "main.py").read_text(encoding="utf-8")
        push_idx = main_src.index("await Actor.push_data(row)")
        reach_idx = main_src.index('if row.get("reachable"):')
        charge_idx = main_src.index("await Actor.charge(")
        self.assertLess(push_idx, reach_idx)
        self.assertLess(reach_idx, charge_idx)
        self.assertIn('PPE_EVENT_NAME = "domain-audited"', main_src)
        self.assertIn('"charged_events": charged_events', main_src)

    def test_domain_deduplication_and_maps_object_support(self) -> None:
        targets = normalize_domain_targets(
            ["cloudflare.com", "https://www.cloudflare.com/products", "  STRIPE.COM  "],
            [{"website": "https://apify.com/store"}, {"url": "https://stripe.com/docs"}],
        )
        self.assertEqual([d for d, _ in targets], ["cloudflare.com", "stripe.com", "apify.com"])

    def test_llms_txt_rejects_spa_html_soft_404(self) -> None:
        spa_html = "<!DOCTYPE html><html><head><title>App</title></head><body><div id='root'></div></body></html>"
        self.assertFalse(validate_llms_txt(spa_html, "text/html")["valid"])
        self.assertFalse(validate_llms_txt(spa_html, "text/plain")["valid"])

        real_llms = "# Example Platform\n\n> Developer API documentation.\n\n## Docs\n- [Quickstart](https://example.com/docs/start)\n- [API](https://example.com/docs/api)\n- [SDK](https://example.com/docs/sdk)\n"
        res = validate_llms_txt(real_llms, "text/markdown; charset=utf-8")
        self.assertTrue(res["valid"])
        self.assertTrue(res["has_h1"])
        self.assertEqual(res["links_count"], 3)

    def test_spa_mount_detector_is_quote_tolerant_and_exact(self) -> None:
        """Real pages mount with double, single or unquoted attributes; a substring list missed all
        but the hard-coded style, so `thin_spa_shell` was a silent false negative."""
        from src.auditor import detect_spa_mount

        self.assertTrue(detect_spa_mount('<div id="__next"></div>'))          # Next.js, double
        self.assertTrue(detect_spa_mount("<div id='root'></div>"))            # React, single
        self.assertTrue(detect_spa_mount("<div id=app></div>"))               # Svelte/Vue, unquoted
        self.assertTrue(detect_spa_mount('<main ID = "App" >x</main>'))       # case + spaces
        self.assertTrue(detect_spa_mount('<div id="__next nuxt"></div>'))     # id list

        self.assertFalse(detect_spa_mount('<div id="app-root-view"></div>'))  # token, not prefix
        self.assertFalse(detect_spa_mount('<div data-id="root"></div>'))      # wrong attribute
        self.assertFalse(detect_spa_mount("<a href='/id=root'>x</a>"))        # id inside a value
        self.assertFalse(detect_spa_mount("<div>nothing here</div>"))

    def test_well_known_manifest_rejects_html_fallback(self) -> None:
        self.assertFalse(validate_json_manifest("<html><body>404</body></html>", "text/html"))
        self.assertFalse(validate_json_manifest("{}", "application/json"))
        self.assertTrue(validate_json_manifest('{"mcpVersion": "1.0", "name": "demo"}', "application/json"))

    def test_robots_txt_rfc9309_search_vs_training_bots(self) -> None:
        robots = """
        User-agent: *
        Allow: /

        User-agent: GPTBot
        User-agent: CCBot
        Disallow: /

        User-agent: OAI-SearchBot
        Allow: /

        Sitemap: https://example.com/sitemap.xml
        """
        pol = parse_robots_ai_policy(robots)
        self.assertTrue(pol["ai_search_bots_allowed"])
        self.assertFalse(pol["ai_training_bots_allowed"])
        self.assertIn("GPTBot", pol["blocked_ai_bots"])
        self.assertIn("OAI-SearchBot", pol["allowed_ai_bots"])
        self.assertEqual(pol["sitemap_urls"], ["https://example.com/sitemap.xml"])

    def test_html_jsonld_noai_and_thin_spa_detection(self) -> None:
        thin_spa = (
            "<html><head><title>Demo</title>"
            "<meta name='robots' content='index, noai'>"
            "<script type='application/ld+json'>{\"@context\":\"https://schema.org\",\"@type\":\"SoftwareApplication\"}</script>"
            "</head><body><div id='__next'></div></body></html>"
        )
        sig = extract_html_signals(thin_spa, {})
        self.assertEqual(sig["title"], "Demo")
        self.assertTrue(sig["meta_noai_directive"])
        self.assertEqual(sig["jsonld_types"], ["SoftwareApplication"])
        self.assertTrue(sig["thin_spa_shell"])

    def test_v012_homepage_probe_never_offers_markdown_by_negotiation(self) -> None:
        """Measured root cause: `Accept: ...text/markdown...` (implicit q=1.0) made
        cloudflare.com / linear.app / resend.com answer the homepage as Markdown, so every HTML
        signal was empty and the row invented `complete_title_and_meta_description`."""
        from src.auditor import HTML_ACCEPT, MD_NEGOTIATE_ACCEPT

        self.assertNotIn("markdown", HTML_ACCEPT.lower())
        self.assertTrue(HTML_ACCEPT.lower().startswith("text/html"))
        self.assertEqual(MD_NEGOTIATE_ACCEPT, "text/markdown")

    def test_v012_markdown_variant_signals_read_front_matter_not_html_tags(self) -> None:
        fm = ('---\ntitle: "Cloudflare - Global Serverless Platform"\n'
              'description: "Deploy serverless code instantly across the globe."\n'
              'url: "https://www.cloudflare.com"\n---\n\n# Cloudflare\n')
        sig = extract_html_signals(fm, {"content-type": "text/markdown; charset=utf-8"})
        self.assertEqual(sig["title"], "Cloudflare - Global Serverless Platform")
        self.assertEqual(sig["meta_description"], "Deploy serverless code instantly across the globe.")
        self.assertTrue(sig["served_markdown_variant"])
        self.assertEqual(sig["jsonld_types"], [])
        self.assertFalse(sig["thin_spa_shell"])

        plain = extract_html_signals("# Resend\n\n> The email API for developers.\n", {"content-type": "text/plain"})
        self.assertEqual(plain["title"], "Resend")
        self.assertEqual(plain["meta_description"], "The email API for developers.")
        self.assertFalse(plain["served_markdown_variant"])

    def test_v012_clip_body_reports_truncation_instead_of_lying(self) -> None:
        from src.auditor import clip_body

        body, cut = clip_body("x" * 100, 200)
        self.assertEqual((len(body), cut), (100, False))
        body, cut = clip_body("y" * 500, 200)
        self.assertEqual((len(body), cut), (200, True))
        body, cut = clip_body("\u00e9" * 300, 400)          # multibyte: never split a codepoint
        self.assertTrue(cut)
        self.assertTrue(body.endswith("\u00e9"))
        self.assertEqual(clip_body("", 10), ("", False))

    def test_full_audit_end_to_end_and_dataset_schema_compliance(self) -> None:
        ds_schema = json.loads((ACTOR_ROOT / ".actor" / "dataset_schema.json").read_text(encoding="utf-8"))["fields"]

        class FakeTransport:
            async def fetch(self, url: str, *, accept: str | None = None, max_bytes: int = 350_000) -> HttpSnapshot:
                if "dead-example.test" in url:
                    return HttpSnapshot(url=url, status=0, content_type="", headers={}, body="", error="TimeoutError")
                if url.endswith("/robots.txt"):
                    return HttpSnapshot(url, 200, "text/plain", {}, "User-agent: *\nAllow: /\nSitemap: https://ready.test/sitemap.xml\n")
                if "docs.subonly.test" in url and url.endswith("/llms.txt"):
                    return HttpSnapshot(url, 200, "text/markdown", {}, "# Subonly Docs\n\n- [A](https://docs.subonly.test/a)\n- [B](https://docs.subonly.test/b)\n- [C](https://docs.subonly.test/c)\n")
                if url == "https://subonly.test/llms.txt":
                    return HttpSnapshot(url, 404, "text/html", {}, "<html><body>no root llms index</body></html>")
                if url.endswith("/llms.txt"):
                    return HttpSnapshot(url, 200, "text/markdown", {}, "# Ready Corp\n\n- [API](https://ready.test/api)\n- [Guide](https://ready.test/guide)\n- [MCP](https://ready.test/mcp)\n")
                if url.endswith("/llms-full.txt"):
                    return HttpSnapshot(url, 200, "text/markdown", {}, "# Ready Corp Full Docs\n\nDetailed reference text for LLM agents.\n")
                if url.endswith("/.well-known/agent-skills/index.json"):
                    return HttpSnapshot(url, 200, "application/json", {}, '{"skills": [{"name": "demo"}]}')
                if accept == "text/markdown":
                    return HttpSnapshot(url, 200, "text/markdown", {}, "# Ready Corp\n\nClean markdown twin response for agents.")
                if url.endswith("/"): 
                    body = (
                        "<html><head><title>Ready Corp</title>"
                        "<meta name='description' content='Enterprise API platform for developers.'>"
                        "<script type='application/ld+json'>{\"@type\":\"Organization\"}</script></head>"
                        "<body><main>" + ("Documentation and product overview text. " * 10) + "</main></body></html>"
                    )
                    return HttpSnapshot(url, 200, "text/html", {}, body)
                return HttpSnapshot(url, 404, "text/html", {}, "<html><body>Not Found</body></html>")

        async def _run() -> None:
            t = FakeTransport()
            ready_row = await audit_domain("ready.test", "https://ready.test/", t)  # type: ignore[arg-type]
            dead_row = await audit_domain("dead-example.test", "https://dead-example.test/", t)  # type: ignore[arg-type]
            sub_row = await audit_domain("subonly.test", "https://subonly.test/", t)  # type: ignore[arg-type]

            _validate_row_against_schema(ready_row, ds_schema)
            _validate_row_against_schema(dead_row, ds_schema)
            _validate_row_against_schema(sub_row, ds_schema)

            # every row branch must declare exactly the schema's field set (AGENTS.md rule)
            self.assertEqual(set(ready_row), set(ds_schema["properties"]))
            self.assertEqual(set(dead_row), set(ds_schema["properties"]))
            self.assertEqual(set(sub_row), set(ds_schema["properties"]))

            # root miss + docs subdomain hit -> credited, but the scope is never silent
            self.assertEqual(ready_row["llms_txt_scope"], "root")
            self.assertFalse(ready_row["llms_txt_truncated"])
            self.assertTrue(sub_row["has_llms_txt"])
            self.assertEqual(sub_row["llms_txt_scope"], "docs_subdomain")
            self.assertTrue(sub_row["llms_txt_url"].startswith("https://docs.subonly.test/"))
            self.assertIn("publish_llms_txt_at_root", sub_row["priority_fixes"])
            self.assertFalse(sub_row["served_markdown_variant"])

            self.assertTrue(ready_row["reachable"])
            self.assertEqual(ready_row["readiness_grade"], "A")
            self.assertGreaterEqual(ready_row["ai_readiness_score"], 85)
            self.assertTrue(ready_row["has_llms_txt"])
            self.assertTrue(ready_row["has_llms_full_txt"])
            self.assertTrue(ready_row["markdown_twin_supported"])
            self.assertEqual(ready_row["well_known_manifests"], ["agent-skills"])
            self.assertEqual(ready_row["priority_fixes"], [])

            self.assertFalse(dead_row["reachable"])
            self.assertEqual(dead_row["ai_readiness_score"], 0)
            self.assertEqual(dead_row["error"], "TimeoutError")

        asyncio.run(_run())

        # the timeout row is hand-written in main.py; it must not fall behind the schema either
        main_src = (ACTOR_ROOT / "src" / "main.py").read_text(encoding="utf-8")
        absent = [f for f in ds_schema["properties"] if f'"{f}"' not in main_src]
        self.assertEqual(absent, [], "main.py timeout row is missing schema fields")

    def test_markdown_twin_validator(self) -> None:
        self.assertTrue(validate_markdown_twin("# Welcome\n\nClean agent markdown content here.", "text/markdown"))
        self.assertFalse(validate_markdown_twin("<!doctype html><html><body>Hi</body></html>", "text/html"))


if __name__ == "__main__":
    unittest.main()
