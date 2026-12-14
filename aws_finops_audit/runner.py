from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Sequence

from botocore.exceptions import ClientError, EndpointConnectionError

from .checks import REGISTRY
from .models import Finding

DENIED = {"AccessDenied", "AccessDeniedException", "UnauthorizedOperation", "UnauthorizedAccess",
          "AuthFailure", "OptInRequired"}


def _run_one(ctx, check, region) -> List[Finding]:
    try:
        return check.fn(ctx, region) or []
    except EndpointConnectionError:
        return []  # service not offered in this region
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        where = "" if check.scope == "global" else f" in {region}"
        if code in DENIED:
            ctx.warn(f"Skipped '{check.id}'{where}: missing permission ({', '.join(check.permissions)}).")
        else:
            ctx.warn(f"Skipped '{check.id}'{where}: {code or e}.")
        return []
    except Exception as e:  # noqa: BLE001 - one broken check must not stop the audit
        where = "" if check.scope == "global" else f" in {region}"
        ctx.warn(f"Skipped '{check.id}'{where}: {type(e).__name__}: {e}")
        return []


def run_audit(ctx, regions: Sequence[str], check_ids: Sequence[str], workers: int = 8,
              progress: bool = False) -> List[Finding]:
    jobs = []
    for cid in check_ids:
        chk = REGISTRY[cid]
        if chk.scope == "global":
            jobs.append((chk, "global"))
        else:
            jobs.extend((chk, r) for r in regions)

    findings: List[Finding] = []
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_run_one, ctx, chk, region) for chk, region in jobs]
        for fut in as_completed(futures):
            findings.extend(fut.result())
            done += 1
            if progress:
                sys.stderr.write(f"\r  Scanning… {done}/{len(jobs)} checks")
                sys.stderr.flush()
    if progress:
        sys.stderr.write("\r" + " " * 40 + "\r")
    findings = dedupe(findings)
    findings.sort(key=lambda f: (f.monthly_savings is None, -(f.monthly_savings or 0)))
    return findings


def dedupe(findings: List[Finding]) -> List[Finding]:
    """Count each resource's savings once: keep its biggest priced finding.

    For example, a disk that should be deleted shouldn't also be counted as
    "convert to gp3". Unpriced (review) findings are always kept.
    """
    best = {}
    for f in findings:
        if f.monthly_savings is None:
            continue
        key = (f.region, f.resource_id)
        if key not in best or f.monthly_savings > best[key].monthly_savings:
            best[key] = f
    keep = set(id(f) for f in best.values())
    return [f for f in findings if f.monthly_savings is None or id(f) in keep]
