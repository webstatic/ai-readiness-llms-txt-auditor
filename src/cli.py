r"""Local CLI runner for ai-readiness-llms-txt-auditor."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from .auditor import AuditHttpTransport, audit_domain, normalize_domain_targets


async def _run_cli(args: argparse.Namespace) -> int:
    targets = normalize_domain_targets(args.urls)
    transport = AuditHttpTransport(timeout_secs=args.timeout)
    rows = await asyncio.gather(*(
        audit_domain(
            dom,
            u,
            transport,
            check_well_known=not args.skip_well_known,
            check_markdown_twin=not args.skip_md_twin,
        )
        for dom, u in targets
    ))
    print(json.dumps(rows, indent=2, ensure_ascii=False))
    return 0


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Audit domains for llms.txt, MCP manifests, and AI crawler rules.")
    parser.add_argument("urls", nargs="+", help="Domains or URLs to audit")
    parser.add_argument("--timeout", type=float, default=12.0)
    parser.add_argument("--skip-well-known", action="store_true")
    parser.add_argument("--skip-md-twin", action="store_true")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(_run_cli(args)))


if __name__ == "__main__":
    main()
