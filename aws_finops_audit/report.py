"""Turns findings into a report a founder can read in two minutes."""
from __future__ import annotations

import csv
import io
import json
import os
import shutil
import sys
import textwrap
from collections import defaultdict
from typing import Dict, List, Optional

from . import __version__
from .models import CATEGORIES, RISK_LABELS, RISK_ORDER, Finding

CTA = ("Want these fixed for you? Sift Cloud turns findings like these into reviewed, "
       "ready-to-merge Terraform pull requests: https://sift-cloud.vercel.app")

ESTIMATE_NOTE = ("Estimates use AWS on-demand list prices (us-east-1 for storage and network) and "
                 "don't include discounts you may have. Check each item before acting.")


def money(x: Optional[float], whole: bool = False) -> str:
    if x is None:
        return "review"
    if whole or x >= 100:
        return f"${x:,.0f}"
    return f"${x:,.2f}"


def summarize(findings: List[Finding]) -> Dict:
    priced = [f for f in findings if f.monthly_savings is not None]
    by_risk = defaultdict(float)
    by_cat = defaultdict(float)
    count_cat = defaultdict(int)
    for f in priced:
        by_risk[f.risk] += f.monthly_savings
        by_cat[f.category] += f.monthly_savings
    for f in findings:
        count_cat[f.category] += 1
    total = sum(f.monthly_savings for f in priced)
    return {
        "monthly_savings": round(total, 2),
        "annual_savings": round(total * 12, 2),
        "findings": len(findings),
        "needs_review": len(findings) - len(priced),
        "by_risk": {k: round(by_risk.get(k, 0), 2) for k in RISK_ORDER},
        "by_category": {k: {"monthly_savings": round(by_cat.get(k, 0), 2), "findings": count_cat.get(k, 0)}
                        for k in CATEGORIES if count_cat.get(k)},
    }


class Style:
    def __init__(self, enabled: bool):
        truecolor = os.environ.get("COLORTERM", "") in ("truecolor", "24bit")
        self.on = enabled
        self.lime = "\033[38;2;221;249;91m" if truecolor else "\033[92m"

    def _w(self, code, s):
        return f"{code}{s}\033[0m" if self.on else s

    def bold(self, s): return self._w("\033[1m", s)
    def dim(self, s): return self._w("\033[2m", s)
    def hi(self, s): return self._w("\033[1m" + self.lime, s)


def render_text(findings, meta, top=25, cta=True, color=None) -> str:
    if color is None:
        color = sys.stdout.isatty() and "NO_COLOR" not in os.environ
    st = Style(color)
    width = min(100, shutil.get_terminal_size((100, 24)).columns)
    s = summarize(findings)
    lines = []
    w = lines.append

    w("")
    w(st.bold("Sift · AWS waste audit") + st.dim(f"  v{__version__}"))
    n = meta["regions_scanned"]
    w(st.dim(f"Account {meta['account']} · {n} region{'s' if n != 1 else ''} · {meta['generated_at']}"))
    w(st.dim("Read-only scan. Nothing in your account was changed."))
    w("")
    if not findings:
        w("No waste found by these checks. Nice work.")
    else:
        w("Estimated savings   " + st.hi(f"{money(s['monthly_savings'], True)} / month")
          + st.dim(f"   ({money(s['annual_savings'], True)} / year)"))
        w("")
        for risk in ("low", "medium", "high"):
            amt = s["by_risk"][risk]
            if amt:
                w(f"  {RISK_LABELS[risk] + ' (' + risk + ' risk)':<34}{money(amt, True):>10} / mo")
        w("")
        w(st.bold("Where it's going"))
        for cat, v in sorted(s["by_category"].items(), key=lambda kv: -kv[1]["monthly_savings"]):
            amt = money(v["monthly_savings"], True) if v["monthly_savings"] else "review"
            w(f"  {CATEGORIES[cat]:<34}{amt:>10}   {st.dim(str(v['findings']) + ' found')}")
        w("")

        priced = [f for f in findings if f.monthly_savings is not None]
        review = [f for f in findings if f.monthly_savings is None]
        if priced:
            w(st.bold("Biggest wins first"))
            w("")
            for i, f in enumerate(priced[:top], 1):
                _block(w, st, width, f"{i:>2}", f)
            if len(priced) > top:
                w(st.dim(f"  …and {len(priced) - top} more. Use --top 0 or --format csv to see all."))
                w("")
        if review:
            w(st.bold("Worth a look (no reliable dollar figure yet)"))
            w("")
            for f in review[:top]:
                _block(w, st, width, " •", f)

    if meta.get("warnings"):
        w(st.bold("Not checked"))
        for msg in meta["warnings"]:
            for j, part in enumerate(textwrap.wrap(msg, width - 4)):
                w(("  - " if j == 0 else "    ") + st.dim(part))
        w("")
    for part in textwrap.wrap(ESTIMATE_NOTE, width - 2):
        w(st.dim(part))
    if cta and findings:
        w("")
        for part in textwrap.wrap(CTA, width - 2):
            w(part)
    w("")
    return "\n".join(lines)


def _block(w, st, width, idx, f: Finding):
    name = f" ({f.resource_name})" if f.resource_name else ""
    savings = money(f.monthly_savings) + "/mo" if f.monthly_savings is not None else "review"
    head = f"{idx}  {st.hi(f'{savings:>11}')}  {f.risk} risk · {f.check} · {f.region}"
    w(head)
    pad = "    " + " " * 13
    w(pad + st.bold(f.resource_id) + st.dim(name))
    for part in textwrap.wrap(f.summary, width - len(pad)):
        w(pad + part)
    for j, part in enumerate(textwrap.wrap(f.recommendation, width - len(pad) - 2)):
        w(pad + ("→ " if j == 0 else "  ") + st.dim(part))
    w("")


def render_markdown(findings, meta, cta=True) -> str:
    s = summarize(findings)
    out = io.StringIO()
    p = lambda x="": out.write(x + "\n")  # noqa: E731
    p("# AWS waste audit")
    p()
    n = meta["regions_scanned"]
    p(f"Account `{meta['account']}` · {n} region{'s' if n != 1 else ''} · {meta['generated_at']}  ")
    p("Read-only scan. Nothing was changed.")
    p()
    p(f"**Estimated savings: {money(s['monthly_savings'], True)} / month "
      f"({money(s['annual_savings'], True)} / year)**")
    p()
    p("| Risk | Monthly | Annual |")
    p("|---|---:|---:|")
    for risk in ("low", "medium", "high"):
        amt = s["by_risk"][risk]
        if amt:
            p(f"| {RISK_LABELS[risk]} ({risk}) | {money(amt, True)} | {money(amt * 12, True)} |")
    p()
    p("## By category")
    p()
    p("| Category | Monthly | Findings |")
    p("|---|---:|---:|")
    for cat, v in sorted(s["by_category"].items(), key=lambda kv: -kv[1]["monthly_savings"]):
        p(f"| {CATEGORIES[cat]} | {money(v['monthly_savings'], True) if v['monthly_savings'] else 'review'} "
          f"| {v['findings']} |")
    p()
    p("## Findings")
    p()
    p("| # | Monthly | Risk | Region | Resource | What we found | What to do |")
    p("|---:|---:|---|---|---|---|---|")
    for i, f in enumerate(findings, 1):
        res = f"`{f.resource_id}`" + (f" ({f.resource_name})" if f.resource_name else "")
        p(f"| {i} | {money(f.monthly_savings)} | {f.risk} | {f.region} | {res} | "
          f"{_md(f.summary)} | {_md(f.recommendation)} |")
    p()
    if meta.get("warnings"):
        p("## Not checked")
        p()
        for msg in meta["warnings"]:
            p(f"- {msg}")
        p()
    p(f"_{ESTIMATE_NOTE}_")
    if cta and findings:
        p()
        p(CTA)
    return out.getvalue()


def _md(s: str) -> str:
    return s.replace("|", "\\|").replace("\n", " ")


def render_json(findings, meta) -> str:
    return json.dumps({"meta": meta, "summary": summarize(findings),
                       "findings": [f.to_dict() for f in findings]}, indent=2, default=str)


def render_csv(findings, meta) -> str:
    buf = io.StringIO()
    fields = ["monthly_savings", "annual_savings", "risk", "confidence", "category", "check", "region",
              "resource_id", "resource_name", "summary", "recommendation"]
    wr = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
    wr.writeheader()
    for f in findings:
        wr.writerow(f.to_dict())
    return buf.getvalue()
