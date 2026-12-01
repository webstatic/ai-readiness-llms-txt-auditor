r"""Async AI-readiness, llms.txt, .well-known manifest, and RFC 9309 AI crawler auditor."""

from __future__ import annotations

import asyncio
import html
import json
import re
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

try:
    from curl_cffi.requests import AsyncSession
except ImportError:
    AsyncSession = None  # type: ignore[assignment]

try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None  # type: ignore[assignment]

AI_SEARCH_BOTS: tuple[str, ...] = (
    "OAI-SearchBot",
    "PerplexityBot",
    "Claude-SearchBot",
    "Applebot-Extended",
)
AI_TRAINING_BOTS: tuple[str, ...] = (
    "GPTBot",
    "ClaudeBot",
    "Google-Extended",
    "CCBot",
)
ALL_AI_BOTS: tuple[str, ...] = AI_SEARCH_BOTS + AI_TRAINING_BOTS

WELL_KNOWN_PROBES: tuple[tuple[str, str], ...] = (
    ("mcp", "/.well-known/mcp.json"),
    ("agent-skills", "/.well-known/agent-skills/index.json"),
    ("ard", "/.well-known/ard.json"),
    ("a2a-agent", "/.well-known/agent.json"),
    ("ai-plugin", "/.well-known/ai-plugin.json"),
)

MD_LINK_RE = re.compile(r"\[[^\]\n]{1,160}\]\((https?://[^)\s]+|/[^)\s]+)\)")
HTML_SIG_RE = re.compile(r"^\s*(?:<!doctype\s+html|<html\b|<head\b|<body\b)", re.IGNORECASE)
JSONLD_SCRIPT_RE = re.compile(
    r"<script[^>]+type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>",
    re.IGNORECASE | re.DOTALL,
)
TITLE_TAG_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
SITEMAP_LINE_RE = re.compile(r"^\s*sitemap\s*:\s*(\S+)", re.IGNORECASE | re.MULTILINE)

# The homepage probe must ask for HTML *strictly preferentially*. Measured 2026-12-01: an Accept
# carrying `text/markdown` without an explicit q competes at q=1.0 with text/html, so
# cloudflare.com / linear.app / resend.com answered the first homepage request with their
# agent-oriented MARKDOWN variant, and every HTML signal (title, meta description, JSON-LD,
# meta noai) came back empty - which then produced false-positive "fix this" hooks.
# Markdown negotiation is tested separately and explicitly by MD_NEGOTIATE_ACCEPT.
HTML_ACCEPT = "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8"
MD_NEGOTIATE_ACCEPT = "text/markdown"


def clip_body(text: str, max_bytes: int) -> tuple[str, bool]:
    """Truncate a body to a budget and report whether it was cut (silence is a measurement lie)."""
    if not text:
        return "", False
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return text, False
    cut = encoded[:max_bytes].decode("utf-8", errors="ignore")
    return cut, True


def extract_markdown_meta(body: str) -> dict[str, Any]:
    """Title + description from an agent-facing Markdown page: YAML front matter first,
    then the first `# ` heading and the first `> ` blockquote."""
    text = (body or "").strip()
    title: str | None = None
    desc: str | None = None
    lines = [ln.strip() for ln in text.splitlines()]

    if lines and lines[0] == "---":
        for ln in lines[1:40]:
            if ln.strip() == "---":
                break
            key, sep, val = ln.partition(":")
            if not sep:
                continue
            k = key.strip().lower()
            v = " ".join(val.strip().strip("\"'").split())
            if k == "title" and v and not title:
                title = v[:300]
            elif k in ("description", "og:description") and v and not desc:
                desc = v[:400]

    for ln in lines:
        if not title and ln.startswith("# "):
            title = " ".join(ln[2:].split())[:300] or None
        if not desc and ln.startswith("> "):
            desc = " ".join(ln[2:].split())[:400] or None
        if title and desc:
            break
    return {"title": title, "description": desc}


# Client-rendered shells: the mount point is an id-only div. Quote styles vary in the wild
# (double, single, and unquoted are all valid HTML5), so detection is quote-tolerant; a
# substring list would only ever match the hard-coded style and silently miss real pages.
SPA_ROOT_IDS: frozenset[str] = frozenset({"root", "__next", "app", "__nuxt", "nuxt"})
SPA_MOUNT_RE = re.compile(
    r"""<[a-zA-Z][a-zA-Z0-9-]*[^>]*?\s+id\s*=\s*(?:"([^"]*)"|'([^']*)'|([A-Za-z0-9_-]+)(?=[\s>/]))""",
    re.IGNORECASE,
)


def detect_spa_mount(raw_html: str) -> bool:
    """True when the page mounts on an id-only container (`root`, `__next`, `app`, ...).

    Quote styles (double, single, unquoted) all appear in real pages, so this matches the
    attribute, never a literal string.
    """
    for m in SPA_MOUNT_RE.finditer(raw_html or ""):
        token = next((g for g in m.groups() if g), "")
        for ident in token.lower().split():
            if ident in SPA_ROOT_IDS:
                return True
    return False



@dataclass
class HttpSnapshot:
    url: str
    status: int
    content_type: str
    headers: dict[str, str]
    body: str
    error: str | None = None
    truncated: bool = False


def normalize_domain_targets(raw_urls: list[Any], start_urls: list[Any] | None = None) -> list[tuple[str, str]]:
    """Deduplicate inputs into (registrable_host, normalized_https_url) pairs."""
    combined: list[Any] = list(raw_urls or []) + list(start_urls or [])
    seen_domains: set[str] = set()
    results: list[tuple[str, str]] = []

    for item in combined:
        raw = ""
        if isinstance(item, str):
            raw = item.strip()
        elif isinstance(item, dict):
            raw = str(item.get("url") or item.get("website") or item.get("domain") or "").strip()
        if not raw:
            continue
        if "://" not in raw:
            raw = "https://" + raw.lstrip("/")
        sp = urllib.parse.urlsplit(raw)
        host = (sp.hostname or "").lower().strip(".")
        if host.startswith("www."):
            host = host[4:]
        if not host or "." not in host or host in seen_domains:
            continue
        seen_domains.add(host)
        clean_url = urllib.parse.urlunsplit((sp.scheme or "https", sp.netloc or host, sp.path or "/", "", ""))
        results.append((host, clean_url))
    return results


def is_probable_html(body: str, content_type: str = "") -> bool:
    ct_low = (content_type or "").lower()
    if "text/html" in ct_low or "application/xhtml" in ct_low:
        return True
    return bool(HTML_SIG_RE.search((body or "")[:600]))


def validate_llms_txt(body: str, content_type: str = "") -> dict[str, Any]:
    """Validate /llms.txt content while rejecting HTML SPA soft-404 pages."""
    text = (body or "").strip()
    if not text or len(text) < 16 or is_probable_html(text, content_type):
        return {"valid": False, "bytes": 0, "links_count": 0, "has_h1": False}

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return {"valid": False, "bytes": 0, "links_count": 0, "has_h1": False}

    has_h1 = any(ln.startswith("# ") for ln in lines[:8])
    has_section = any(ln.startswith("## ") or ln.startswith("> ") for ln in lines[:25])
    links_count = len(MD_LINK_RE.findall(text))
    if not (has_h1 or has_section or links_count >= 1):
        return {"valid": False, "bytes": 0, "links_count": 0, "has_h1": False}

    return {
        "valid": True,
        "bytes": len(text.encode("utf-8", errors="replace")),
        "links_count": links_count,
        "has_h1": has_h1,
    }


def validate_json_manifest(body: str, content_type: str = "") -> bool:
    """Return True only when body is genuine non-empty JSON object/array, not an HTML fallback."""
    text = (body or "").strip()
    if not text or is_probable_html(text, content_type) or text[0] not in ("{", "["):
        return False
    try:
        parsed = json.loads(text)
    except Exception:
        return False
    if isinstance(parsed, dict):
        return len(parsed) > 0
    if isinstance(parsed, list):
        return len(parsed) > 0
    return False


def validate_markdown_twin(body: str, content_type: str = "") -> bool:
    ct_low = (content_type or "").lower()
    text = (body or "").strip()
    if not text or len(text) < 24 or is_probable_html(text, content_type):
        return False
    if "text/markdown" in ct_low or "text/x-markdown" in ct_low:
        return True
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return any(ln.startswith("# ") for ln in lines[:10])


def _rule_matches_root(pattern: str) -> bool:
    p = pattern.strip()
    if not p:
        return False
    if p in ("/", "/*", "*"):
        return True
    if p.startswith("/$"):
        return True
    return False


def parse_robots_ai_policy(robots_txt: str) -> dict[str, Any]:
    """Evaluate root crawlability across 8 AI search and training bots using RFC 9309 group matching."""
    groups: list[tuple[list[str], list[tuple[str, str]]]] = []
    current_agents: list[str] = []
    current_rules: list[tuple[str, str]] = []

    for raw_line in (robots_txt or "").splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        field, _, val = line.partition(":")
        f_low = field.strip().lower()
        v_clean = val.strip()
        if f_low == "user-agent":
            if current_rules:
                groups.append((current_agents, current_rules))
                current_agents = []
                current_rules = []
            current_agents.append(v_clean.lower())
        elif f_low in ("allow", "disallow"):
            if not current_agents:
                continue
            current_rules.append((f_low, v_clean))

    if current_agents:
        groups.append((current_agents, current_rules))

    def _is_bot_allowed(bot_name: str) -> bool:
        b_low = bot_name.lower()
        specific_rules: list[tuple[str, str]] = []
        wildcard_rules: list[tuple[str, str]] = []
        for agents, rules in groups:
            if any(a == b_low or (a != "*" and b_low.startswith(a)) for a in agents):
                specific_rules.extend(rules)
            elif "*" in agents:
                wildcard_rules.extend(rules)

        active_rules = specific_rules if specific_rules else wildcard_rules
        best_len = -1
        allowed = True
        for directive, pat in active_rules:
            if not pat:
                if directive == "disallow" and best_len < 0:
                    allowed = True
                continue
            if _rule_matches_root(pat):
                pat_len = len(pat)
                if pat_len > best_len or (pat_len == best_len and directive == "allow"):
                    best_len = pat_len
                    allowed = directive == "allow"
        return allowed

    allowed_bots: list[str] = []
    blocked_bots: list[str] = []
    for bot in ALL_AI_BOTS:
        if _is_bot_allowed(bot):
            allowed_bots.append(bot)
        else:
            blocked_bots.append(bot)

    sitemaps = [m.strip() for m in SITEMAP_LINE_RE.findall(robots_txt or "") if m.strip()]
    search_allowed = all(b in allowed_bots for b in AI_SEARCH_BOTS)
    training_allowed = all(b in allowed_bots for b in AI_TRAINING_BOTS)

    return {
        "allowed_ai_bots": allowed_bots,
        "blocked_ai_bots": blocked_bots,
        "ai_search_bots_allowed": search_allowed,
        "ai_training_bots_allowed": training_allowed,
        "sitemap_urls": sitemaps,
    }


def extract_html_signals(raw_html: str, headers: dict[str, str]) -> dict[str, Any]:
    title: str | None = None
    meta_desc: str | None = None
    meta_noai = False
    jsonld_types: set[str] = set()
    llms_link_href: str | None = None
    md_alt_href: str | None = None
    visible_chars = 0
    has_spa_marker = False

    x_robots = (headers.get("x-robots-tag") or "").lower()
    if "noai" in x_robots or "noimageai" in x_robots:
        meta_noai = True

    ct = (headers.get("content-type") or "").lower()
    is_plain_doc = not is_probable_html(raw_html, ct) and ("markdown" in ct or "text/plain" in ct)
    served_markdown = "markdown" in ct and not is_probable_html(raw_html, ct)
    if is_plain_doc:
        # The server content-negotiated its agent-facing Markdown variant: it has no <title>,
        # no JSON-LD and no SPA shell. Read the front matter / headings instead, or the row
        # reports missing SEO metadata and invents a fix that the site already satisfies.
        md = extract_markdown_meta(raw_html)
        return {
            "title": md["title"],
            "meta_description": md["description"],
            "meta_noai_directive": meta_noai,
            "jsonld_types": [],
            "llms_link_href": None,
            "md_alt_href": None,
            "thin_spa_shell": False,
            "served_markdown_variant": served_markdown,
        }

    if BeautifulSoup is not None:
        soup = BeautifulSoup(raw_html or "", "lxml")
        if soup.title and soup.title.string:
            title = " ".join(html.unescape(soup.title.string).split())[:300] or None
        for meta in soup.find_all("meta"):
            m_name = str(meta.get("name") or meta.get("property") or "").lower()
            m_content = str(meta.get("content") or "").strip()
            if m_name in ("description", "og:description") and m_content and not meta_desc:
                meta_desc = " ".join(m_content.split())[:400]
            if m_name in ("robots", "googlebot") and ("noai" in m_content.lower() or "noimageai" in m_content.lower()):
                meta_noai = True
        for link in soup.find_all("link"):
            rels = [str(r).lower() for r in (link.get("rel") or [])]
            l_type = str(link.get("type") or "").lower()
            href = str(link.get("href") or "").strip()
            if not href:
                continue
            if "llms-txt" in rels and not llms_link_href:
                llms_link_href = href
            if "alternate" in rels and "markdown" in l_type and not md_alt_href:
                md_alt_href = href
        for sc in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
            _collect_jsonld_types(sc.string or sc.get_text() or "", jsonld_types)
        body_el = soup.body or soup
        for tag in body_el.find_all(["script", "style", "noscript"]):
            tag.decompose()
        visible_chars = len(" ".join(body_el.get_text(" ", strip=True).split()))
    else:
        t_m = TITLE_TAG_RE.search(raw_html or "")
        if t_m:
            title = " ".join(html.unescape(t_m.group(1)).split())[:300] or None
        for blob in JSONLD_SCRIPT_RE.findall(raw_html or ""):
            _collect_jsonld_types(blob, jsonld_types)
        stripped = re.sub(r"<(?:script|style)[^>]*>.*?</(?:script|style)>", " ", raw_html or "", flags=re.I | re.S)
        text_only = re.sub(r"<[^>]+>", " ", stripped)
        visible_chars = len(" ".join(text_only.split()))

    has_spa_marker = detect_spa_mount(raw_html)
    thin_spa = bool(raw_html) and visible_chars < 160 and has_spa_marker

    return {
        "title": title,
        "meta_description": meta_desc,
        "meta_noai_directive": meta_noai,
        "jsonld_types": sorted(jsonld_types),
        "llms_link_href": llms_link_href,
        "md_alt_href": md_alt_href,
        "thin_spa_shell": thin_spa,
        "served_markdown_variant": False,
    }


def _collect_jsonld_types(raw_json: str, out: set[str]) -> None:
    try:
        data = json.loads((raw_json or "").strip())
    except Exception:
        return

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            t_val = node.get("@type")
            if isinstance(t_val, str) and t_val.strip():
                out.add(t_val.strip())
            elif isinstance(t_val, list):
                for item in t_val:
                    if isinstance(item, str) and item.strip():
                        out.add(item.strip())
            for v in node.values():
                _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(data)


def compute_readiness_score(
    *,
    reachable: bool,
    has_llms_txt: bool,
    llms_txt_links_count: int,
    llms_txt_at_root: bool = True,
    has_llms_full_txt: bool,
    markdown_twin_supported: bool,
    well_known_manifests: list[str],
    has_robots_txt: bool,
    ai_search_bots_allowed: bool,
    blocked_ai_bots: list[str],
    meta_noai_directive: bool,
    has_sitemap_xml: bool,
    jsonld_types: list[str],
    thin_spa_shell: bool,
    has_title_and_desc: bool,
) -> tuple[int, str, list[str]]:
    if not reachable:
        return 0, "F", ["domain_unreachable"]

    score = 0
    fixes: list[str] = []

    if ai_search_bots_allowed and not meta_noai_directive:
        score += 22
    else:
        blocked_search = [b for b in blocked_ai_bots if b in AI_SEARCH_BOTS]
        if blocked_search:
            fixes.append(f"unblock_ai_search_bots:{','.join(blocked_search)}")
        if meta_noai_directive:
            fixes.append("remove_meta_noai_for_public_pages")

    if has_robots_txt:
        score += 6
    else:
        fixes.append("publish_explicit_robots_txt")

    if has_llms_txt:
        score += 24
        if llms_txt_links_count >= 3:
            score += 4
        if not llms_txt_at_root:
            fixes.append("publish_llms_txt_at_root")
    else:
        fixes.append("publish_llms_txt_index")

    if has_llms_full_txt:
        score += 8

    if markdown_twin_supported:
        score += 10
    else:
        fixes.append("enable_markdown_twin_or_accept_negotiation")

    if well_known_manifests:
        score += min(12, 8 + 2 * len(well_known_manifests))
    else:
        fixes.append("add_well_known_agent_or_mcp_manifest")

    if jsonld_types:
        score += 10
    else:
        fixes.append("add_jsonld_structured_data")

    if has_sitemap_xml:
        score += 6
    else:
        fixes.append("expose_valid_sitemap_xml")

    if has_title_and_desc:
        score += 4
    else:
        fixes.append("complete_title_and_meta_description")

    if thin_spa_shell:
        score = max(0, score - 18)
        fixes.insert(0, "prerender_thin_spa_shell_for_http_agents")

    score = max(0, min(100, score))
    if score >= 80:
        grade = "A"
    elif score >= 65:
        grade = "B"
    elif score >= 45:
        grade = "C"
    elif score >= 25:
        grade = "D"
    else:
        grade = "F"
    return score, grade, fixes


class AuditHttpTransport:
    """Lightweight async HTTP client with curl_cffi primary and stdlib fallback."""

    def __init__(self, *, timeout_secs: float = 12.0) -> None:
        self.timeout_secs = timeout_secs

    async def fetch(self, url: str, *, accept: str | None = None, max_bytes: int = 350_000) -> HttpSnapshot:
        req_headers = {
            "Accept": accept or HTML_ACCEPT,
            "Accept-Language": "en-US,en;q=0.9",
        }
        if AsyncSession is not None:
            try:
                async with AsyncSession(impersonate="chrome", timeout=self.timeout_secs) as session:
                    resp = await session.get(url, headers=req_headers, allow_redirects=True)
                    hdrs = {str(k).lower(): str(v) for k, v in (resp.headers or {}).items()}
                    ct = hdrs.get("content-type", "")
                    body, truncated = clip_body(resp.text or "", max_bytes)
                    return HttpSnapshot(
                        url=str(resp.url or url),
                        status=int(resp.status_code),
                        content_type=ct,
                        headers=hdrs,
                        body=body,
                        truncated=truncated,
                    )
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"
        else:
            last_err = None

        def _stdlib_get() -> HttpSnapshot:
            req = urllib.request.Request(
                url,
                headers={
                    **req_headers,
                    "User-Agent": "Mozilla/5.0 (compatible; MyceliaReadinessAuditor/0.1)",
                },
            )
            with urllib.request.urlopen(req, timeout=self.timeout_secs) as r:
                raw_bytes = r.read(max_bytes + 4)
                hdrs = {k.lower(): v for k, v in r.headers.items()}
                ct = hdrs.get("content-type", "")
                text = raw_bytes.decode("utf-8", errors="replace")
                body, truncated = clip_body(text, max_bytes)
                return HttpSnapshot(
                    url=str(r.geturl() or url),
                    status=int(getattr(r, "status", 200)),
                    content_type=ct,
                    headers=hdrs,
                    body=body,
                    truncated=truncated or len(raw_bytes) > max_bytes,
                )

        try:
            return await asyncio.to_thread(_stdlib_get)
        except Exception as exc:
            return HttpSnapshot(
                url=url,
                status=0,
                content_type="",
                headers={},
                body="",
                error=last_err or f"{type(exc).__name__}: {exc}",
            )


async def audit_domain(
    domain: str,
    input_url: str,
    transport: AuditHttpTransport,
    *,
    check_well_known: bool = True,
    check_markdown_twin: bool = True,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    home = await transport.fetch(input_url)
    if (home.error or home.status == 0) and not urllib.parse.urlsplit(input_url).netloc.startswith("www."):
        www_url = f"https://www.{domain}/"
        home_retry = await transport.fetch(www_url)
        if not home_retry.error and home_retry.status > 0:
            home = home_retry

    reachable = (home.error is None) and (200 <= home.status < 500)
    if not reachable:
        score, grade, fixes = compute_readiness_score(
            reachable=False,
            has_llms_txt=False,
            llms_txt_links_count=0,
            has_llms_full_txt=False,
            markdown_twin_supported=False,
            well_known_manifests=[],
            has_robots_txt=False,
            ai_search_bots_allowed=False,
            blocked_ai_bots=[],
            meta_noai_directive=False,
            has_sitemap_xml=False,
            jsonld_types=[],
            thin_spa_shell=False,
            has_title_and_desc=False,
        )
        return {
            "domain": domain,
            "input_url": input_url,
            "final_url": None,
            "reachable": False,
            "http_status": home.status if home.status > 0 else None,
            "title": None,
            "meta_description": None,
            "ai_readiness_score": score,
            "readiness_grade": grade,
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
            "priority_fixes": fixes,
            "elapsed_ms": int((time.perf_counter() - t0) * 1000),
            "error": home.error or f"http_{home.status}",
        }

    final_sp = urllib.parse.urlsplit(home.url or input_url)
    origin = f"{final_sp.scheme or 'https'}://{final_sp.netloc or domain}"
    html_sig = extract_html_signals(home.body, home.headers)

    probe_map: dict[str, asyncio.Task[HttpSnapshot]] = {
        "robots": asyncio.create_task(transport.fetch(f"{origin}/robots.txt", accept="text/plain")),
        "llms": asyncio.create_task(transport.fetch(f"{origin}/llms.txt", accept="text/markdown,text/plain")),
        "llms_full": asyncio.create_task(transport.fetch(f"{origin}/llms-full.txt", accept="text/markdown,text/plain")),
        "sitemap": asyncio.create_task(transport.fetch(f"{origin}/sitemap.xml", accept="application/xml,text/xml")),
    }
    if html_sig["llms_link_href"]:
        linked_llms = urllib.parse.urljoin(origin + "/", html_sig["llms_link_href"])
        probe_map["llms_linked"] = asyncio.create_task(transport.fetch(linked_llms, accept="text/markdown,text/plain"))

    if check_markdown_twin:
        md_target = urllib.parse.urljoin(origin + "/", html_sig["md_alt_href"]) if html_sig["md_alt_href"] else f"{origin}/index.md"
        probe_map["md_url"] = asyncio.create_task(transport.fetch(md_target, accept="text/markdown,text/plain"))
        probe_map["md_neg"] = asyncio.create_task(transport.fetch(home.url or f"{origin}/", accept=MD_NEGOTIATE_ACCEPT))

    if check_well_known:
        for wk_label, wk_path in WELL_KNOWN_PROBES:
            probe_map[f"wk:{wk_label}"] = asyncio.create_task(
                transport.fetch(f"{origin}{wk_path}", accept="application/json")
            )

    await asyncio.gather(*probe_map.values(), return_exceptions=True)

    def _res(key: str) -> HttpSnapshot | None:
        t = probe_map.get(key)
        if t is None or t.cancelled():
            return None
        try:
            return t.result()
        except Exception:
            return None

    robots_snap = _res("robots")
    has_robots = bool(
        robots_snap and robots_snap.status == 200 and robots_snap.body and not is_probable_html(robots_snap.body, robots_snap.content_type)
    )
    robots_policy = parse_robots_ai_policy(robots_snap.body if has_robots and robots_snap else "")

    llms_snap = _res("llms")
    llms_info = validate_llms_txt(llms_snap.body if llms_snap and llms_snap.status == 200 else "", llms_snap.content_type if llms_snap else "")
    llms_url_found = f"{origin}/llms.txt" if llms_info["valid"] else None
    llms_src = llms_snap
    llms_scope = "root" if llms_info["valid"] else None
    if not llms_info["valid"]:
        linked_snap = _res("llms_linked")
        if linked_snap and linked_snap.status == 200:
            alt_info = validate_llms_txt(linked_snap.body, linked_snap.content_type)
            if alt_info["valid"]:
                llms_info = alt_info
                llms_url_found = linked_snap.url
                llms_src = linked_snap
                llms_scope = "linked"
    if not llms_info["valid"] and not domain.startswith("docs."):
        # A root miss is not "this brand publishes nothing for agents": anthropic.com,
        # langchain.com and stripe.com were all measured serving llms.txt on the docs
        # subdomain only. One conditional request, only on misses; the scope is reported in
        # `llms_txt_scope` so the credit is never silent.
        docs_snap = await transport.fetch(f"https://docs.{domain}/llms.txt", accept="text/markdown,text/plain")
        docs_info = validate_llms_txt(docs_snap.body if docs_snap.status == 200 else "", docs_snap.content_type)
        if docs_info["valid"]:
            llms_info = docs_info
            llms_url_found = docs_snap.url or f"https://docs.{domain}/llms.txt"
            llms_src = docs_snap
            llms_scope = "docs_subdomain"

    llms_full_snap = _res("llms_full")
    llms_full_info = validate_llms_txt(
        llms_full_snap.body if llms_full_snap and llms_full_snap.status == 200 else "",
        llms_full_snap.content_type if llms_full_snap else "",
    )

    md_supported = False
    if check_markdown_twin:
        for md_key in ("md_url", "md_neg"):
            ms = _res(md_key)
            if ms and ms.status == 200 and validate_markdown_twin(ms.body, ms.content_type):
                md_supported = True
                break

    wk_found: list[str] = []
    if check_well_known:
        for wk_label, _ in WELL_KNOWN_PROBES:
            ws = _res(f"wk:{wk_label}")
            if ws and ws.status == 200 and validate_json_manifest(ws.body, ws.content_type):
                wk_found.append(wk_label)

    sm_snap = _res("sitemap")
    has_sitemap = bool(robots_policy["sitemap_urls"]) or bool(
        sm_snap and sm_snap.status == 200 and ("<urlset" in (sm_snap.body or "")[:1200].lower() or "<sitemapindex" in (sm_snap.body or "")[:1200].lower())
    )

    score, grade, fixes = compute_readiness_score(
        reachable=True,
        has_llms_txt=bool(llms_info["valid"]),
        llms_txt_links_count=int(llms_info["links_count"]),
        llms_txt_at_root=(llms_scope != "docs_subdomain"),
        has_llms_full_txt=bool(llms_full_info["valid"]),
        markdown_twin_supported=md_supported,
        well_known_manifests=wk_found,
        has_robots_txt=has_robots,
        ai_search_bots_allowed=bool(robots_policy["ai_search_bots_allowed"]),
        blocked_ai_bots=list(robots_policy["blocked_ai_bots"]),
        meta_noai_directive=bool(html_sig["meta_noai_directive"]),
        has_sitemap_xml=has_sitemap,
        jsonld_types=list(html_sig["jsonld_types"]),
        thin_spa_shell=bool(html_sig["thin_spa_shell"]),
        has_title_and_desc=bool(html_sig["title"] and html_sig["meta_description"]),
    )

    return {
        "domain": domain,
        "input_url": input_url,
        "final_url": home.url or input_url,
        "reachable": True,
        "http_status": home.status,
        "title": html_sig["title"],
        "meta_description": html_sig["meta_description"],
        "ai_readiness_score": score,
        "readiness_grade": grade,
        "has_llms_txt": bool(llms_info["valid"]),
        "llms_txt_url": llms_url_found,
        "llms_txt_scope": llms_scope,
        "llms_txt_bytes": int(llms_info["bytes"]),
        "llms_txt_truncated": bool(llms_src and llms_src.truncated),
        "llms_txt_links_count": int(llms_info["links_count"]),
        "llms_txt_has_h1": bool(llms_info["has_h1"]),
        "has_llms_full_txt": bool(llms_full_info["valid"]),
        "llms_full_txt_bytes": int(llms_full_info["bytes"]),
        "llms_full_txt_truncated": bool(llms_full_snap and llms_full_snap.truncated),
        "markdown_twin_supported": md_supported,
        "served_markdown_variant": bool(html_sig["served_markdown_variant"]),
        "well_known_manifests": wk_found,
        "has_robots_txt": has_robots,
        "ai_search_bots_allowed": bool(robots_policy["ai_search_bots_allowed"]),
        "ai_training_bots_allowed": bool(robots_policy["ai_training_bots_allowed"]),
        "blocked_ai_bots": list(robots_policy["blocked_ai_bots"]),
        "allowed_ai_bots": list(robots_policy["allowed_ai_bots"]),
        "meta_noai_directive": bool(html_sig["meta_noai_directive"]),
        "has_sitemap_xml": has_sitemap,
        "jsonld_types": list(html_sig["jsonld_types"]),
        "thin_spa_shell": bool(html_sig["thin_spa_shell"]),
        "priority_fixes": fixes,
        "elapsed_ms": int((time.perf_counter() - t0) * 1000),
        "error": None,
    }
