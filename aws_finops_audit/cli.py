from __future__ import annotations

import argparse
import sys

from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError, ProfileNotFound

from . import __version__
from .checks import REGISTRY
from .context import AuditContext, utcnow
from .models import CATEGORIES
from .report import render_csv, render_json, render_markdown, render_text, summarize
from .runner import run_audit

FORMATS = {"text": render_text, "markdown": render_markdown, "json": render_json, "csv": render_csv}


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="aws-finops-audit",
        description="Find wasted AWS spend in minutes. Read-only: it never changes anything.",
    )
    p.add_argument("--profile", help="AWS profile to use (default: your normal AWS credentials)")
    p.add_argument("--regions", help="Comma-separated regions to scan (default: all enabled regions)")
    p.add_argument("--checks", help="Comma-separated check IDs to run (default: all). See --list-checks")
    p.add_argument("--skip", help="Comma-separated check IDs to skip")
    p.add_argument("--format", choices=FORMATS, default="text", help="Output format (default: text)")
    p.add_argument("-o", "--output", help="Write the report to a file instead of the terminal")
    p.add_argument("--top", type=int, default=25, help="Findings to show in text output; 0 = all (default: 25)")
    p.add_argument("--min-savings", type=float, default=0.0,
                   help="Hide findings worth less than this many $ per month")
    p.add_argument("--fail-over", type=float, metavar="DOLLARS",
                   help="Exit with code 2 if monthly waste is over this amount (for CI)")

    t = p.add_argument_group("thresholds")
    t.add_argument("--lookback-days", type=int, default=14, help="Days of metrics to examine (default: 14)")
    t.add_argument("--cpu-threshold", type=float, default=10.0,
                   help="Peak CPU %% below which a server counts as idle (default: 10)")
    t.add_argument("--snapshot-age-days", type=int, default=90, help="Flag snapshots older than this (default: 90)")
    t.add_argument("--stopped-days", type=int, default=30, help="Flag servers stopped longer than this (default: 30)")
    t.add_argument("--log-retention-days", type=int, default=30, help="Retention to suggest for logs (default: 30)")
    t.add_argument("--ignore-tag", default="finops:ignore",
                   help="Skip resources carrying this tag key (default: finops:ignore)")

    o = p.add_argument_group("other")
    o.add_argument("--no-live-pricing", action="store_true", help="Don't call the AWS Price List API")
    o.add_argument("--no-cta", action="store_true", help="Leave the Sift Cloud line out of the report")
    o.add_argument("--no-color", action="store_true", help="Plain text output")
    o.add_argument("--workers", type=int, default=8, help="Parallel API workers (default: 8)")
    o.add_argument("--list-checks", action="store_true", help="List the available checks and exit")
    o.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p


def _split(value):
    return [v.strip() for v in value.split(",") if v.strip()] if value else []


def list_checks() -> str:
    rows = [f"{'ID':<22}{'CATEGORY':<28}WHAT IT FINDS"]
    for c in REGISTRY.values():
        rows.append(f"{c.id:<22}{CATEGORIES[c.category]:<28}{c.title}")
    return "\n".join(rows)


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.list_checks:
        print(list_checks())
        return 0

    selected = _split(args.checks) or list(REGISTRY)
    unknown = [c for c in selected + _split(args.skip) if c not in REGISTRY]
    if unknown:
        print(f"Unknown check(s): {', '.join(unknown)}. Run with --list-checks.", file=sys.stderr)
        return 1
    selected = [c for c in selected if c not in set(_split(args.skip))]

    ctx = AuditContext(
        profile=args.profile, lookback_days=args.lookback_days, cpu_threshold=args.cpu_threshold,
        snapshot_age_days=args.snapshot_age_days, stopped_days=args.stopped_days,
        log_retention_days=args.log_retention_days, ignore_tag=args.ignore_tag,
        live_pricing=not args.no_live_pricing, regions=_split(args.regions),
    )
    interactive = sys.stderr.isatty()
    try:
        account = ctx.client("sts", ctx.session().region_name or "us-east-1").get_caller_identity()["Account"]
        regions = ctx.regions or ctx.enabled_regions()
        ctx.regions = regions
    except (NoCredentialsError, ProfileNotFound) as e:
        print(f"Couldn't find AWS credentials ({e}).\n"
              "Run `aws configure` or `aws sso login`, or pass --profile.", file=sys.stderr)
        return 1
    except (ClientError, BotoCoreError) as e:
        print(f"Couldn't connect to AWS: {e}", file=sys.stderr)
        return 1

    if interactive:
        print(f"Scanning account {account} across {len(regions)} regions (read-only)…", file=sys.stderr)
    findings = run_audit(ctx, regions, selected, workers=args.workers, progress=interactive)
    if args.min_savings:
        findings = [f for f in findings if f.monthly_savings is None or f.monthly_savings >= args.min_savings]

    meta = {
        "tool": "aws-finops-audit", "version": __version__, "account": account,
        "regions_scanned": len(regions), "regions": regions, "checks": selected,
        "generated_at": utcnow().strftime("%Y-%m-%d %H:%M UTC"), "warnings": ctx.warnings,
    }
    if args.format == "text":
        color = False if (args.no_color or args.output) else None
        body = render_text(findings, meta, top=args.top or len(findings) or 1, cta=not args.no_cta, color=color)
    elif args.format == "markdown":
        body = render_markdown(findings, meta, cta=not args.no_cta)
    else:
        body = FORMATS[args.format](findings, meta)

    if args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(body)
        if interactive:
            print(f"Report written to {args.output}", file=sys.stderr)
    else:
        sys.stdout.write(body if body.endswith("\n") else body + "\n")

    if args.fail_over is not None and summarize(findings)["monthly_savings"] > args.fail_over:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
