# aws-finops-audit

**Find wasted AWS spend in five minutes, priced in dollars. Read-only, open source, nothing to sign up for.**

Most SaaS companies waste 25–40% of their AWS bill on forgotten disks, idle servers, old snapshots and hidden network fees. This tool lists that waste, puts a monthly dollar figure on each item, and sorts the list so the safest, biggest wins come first.

- **Read-only.** It only calls `Describe*`, `List*` and `Get*` APIs. It can't change, stop or delete anything, and it never reads your data (no S3 objects, no database contents, no secrets).
- **Runs on your machine.** Nothing is sent anywhere except to AWS itself. No telemetry.
- **Small enough to read.** One dependency (`boto3`), about 1,300 lines of Python. Read it before you run it.

```
Sift · AWS waste audit  v0.1.0
Account 123456789012 · 1 region · 2026-12-14 15:02 UTC
Read-only scan. Nothing in your account was changed.

Estimated savings   $1,003 / month   ($12,037 / year)

  Safe quick wins (low risk)              $723 / mo
  Needs a quick look (medium risk)        $280 / mo

Where it's going
  Idle & orphaned resources               $715   5 found
  Compute & databases                     $280   1 found
  Storage upgrades                          $8   1 found

Biggest wins first

 1      $582/mo  low risk · ebs-unattached · us-east-1
                 vol-ad7fca705e48a8c82 (search-index)
                 500 GB io1 disk is not attached to any server (created 120 days ago).
                 → Take a final snapshot, then delete the volume.

 2      $280/mo  medium risk · ec2-idle · us-east-1
                 i-4d6b0849368d40eaa (staging-api)
                 m5.2xlarge server peaked at 3.1% CPU over the last 14 days, with almost no
                 network traffic.
                 → Tagged as non-production. Stop it, or put it on a nights-and-weekends
                   schedule (saves ~65% even if it's still needed).
 ...
```
<sub>Output from the built-in demo account (`python examples/demo.py`), not a real customer.</sub>

---

## Quick start

You need Python 3.10+ and AWS credentials that can read your account, the same ones the AWS CLI uses.

```bash
pip install git+https://github.com/michaelozigbu/aws-finops-audit
aws-finops-audit
```

`sift-audit` is installed too, as a shorter name for the same command.

Using a named profile or AWS SSO:

```bash
aws sso login --profile prod
aws-finops-audit --profile prod
```

Want to see the report first, with no AWS account? Run the demo. It builds a fake account in memory:

```bash
git clone https://github.com/michaelozigbu/aws-finops-audit && cd aws-finops-audit
pip install -e ".[dev]"
python examples/demo.py
```

## Sharing the results

| You want to… | Run |
|---|---|
| Paste into Slack, Notion or a GitHub issue | `aws-finops-audit --format markdown -o audit.md` |
| Open in a spreadsheet for your CFO | `aws-finops-audit --format csv -o audit.csv` |
| Feed another tool | `aws-finops-audit --format json -o audit.json` |
| Hide tiny items | `aws-finops-audit --min-savings 20` |

## What it checks

| Check | Finds | Typical fix | Risk |
|---|---|---|---|
| `ebs-unattached` | Disks not attached to any server | Snapshot, then delete | Low |
| `ebs-gp2-to-gp3` | Disks on older gp2 storage | Change type to gp3 online (20% cheaper per GB) | Low |
| `ebs-io-to-gp3` | io1/io2 disks gp3 could serve | Change type to gp3 with the same IOPS | Medium |
| `ebs-old-snapshots` | Snapshots older than 90 days not used by an AMI | Delete, archive, or set a retention policy | Medium |
| `ec2-idle` | Servers with peak CPU under 10% for 14 days and little network traffic | Stop, downsize, or schedule if non-production | Medium |
| `ec2-stopped` | Servers stopped for 30+ days that still pay for disks | AMI backup, then terminate | Medium |
| `eip-unassociated` | Elastic IPs not attached to anything | Release | Low |
| `nat-idle` | NAT Gateways moving under 1 GB in 14 days | Remove, or share one across environments | Medium |
| `nat-no-s3-endpoint` | Busy NAT Gateways in VPCs without a free S3 gateway endpoint | Add S3/DynamoDB gateway endpoints | Low |
| `elb-idle` | Load balancers with no targets or zero requests | Delete after checking DNS | Low |
| `rds-idle` | Databases with zero connections for 14 days | Final snapshot, then delete | High |
| `s3-no-lifecycle` | Buckets over 100 GB with no lifecycle rules | Expire old versions, tier cold data | Low |
| `logs-no-retention` | CloudWatch log groups that keep everything forever | Set a retention period | Low |

Run `aws-finops-audit --list-checks` to see the same list. Pick checks with `--checks ebs-unattached,eip-unassociated` or skip them with `--skip rds-idle`.

**Risk** describes the fix. **Low** means the change can be undone or touches nothing in use. **Medium** means you should check with the owner first. **High** means data could be lost if you get it wrong.

## Permissions

The tool works with the AWS managed policy **`ReadOnlyAccess`** or **`ViewOnlyAccess`**. If you prefer the minimum, attach [`iam-policy.json`](iam-policy.json). It has 21 read-only actions and nothing else:

```bash
aws iam create-policy --policy-name SiftAuditReadOnly --policy-document file://iam-policy.json
```

If a permission is missing, the tool skips that check, keeps going, and lists what it couldn't check at the end of the report.

## How the dollar figures are worked out

We'd rather be roughly right and transparent than precise and opaque:

- **Disks, snapshots, IPs, NAT Gateways, load balancers, logs:** AWS on-demand list prices for us-east-1. Other regions usually cost the same or more, so outside us-east-1 the estimates are on the low side.
- **Servers and databases:** live prices from the AWS Price List API (`pricing:GetProducts`). If that isn't allowed, the tool uses a built-in table of common instance types. Use `--no-live-pricing` to skip the lookup.
- **Not included:** Savings Plans, Reserved Instances, credits and EDP discounts. If you have those, your real savings on servers will be smaller.
- **Snapshots:** snapshots are incremental, so the estimate uses the source disk's size as an upper bound unless AWS reports the full snapshot size.
- **Each resource is counted once.** If a disk should be deleted, it isn't also counted as "convert to gp3".
- Every finding has a `confidence` field (`high`/`medium`/`low`) in the JSON and CSV output. Items with no reliable dollar figure appear under **Worth a look**.

## Options

```
--profile NAME            AWS profile to use
--regions a,b             Regions to scan (default: all enabled regions)
--checks / --skip a,b     Choose which checks run
--format text|markdown|json|csv
-o, --output FILE         Write the report to a file
--top N                   Findings shown in text output (0 = all, default 25)
--min-savings DOLLARS     Hide findings worth less than this per month
--fail-over DOLLARS       Exit with code 2 if monthly waste is above this (for CI)
--lookback-days N         Days of CloudWatch metrics to examine (default 14)
--cpu-threshold PCT       Peak CPU below which a server counts as idle (default 10)
--snapshot-age-days N     Flag snapshots older than this (default 90)
--stopped-days N          Flag servers stopped longer than this (default 30)
--log-retention-days N    Retention to suggest for log groups (default 30)
--ignore-tag KEY          Skip resources with this tag key (default finops:ignore)
--no-live-pricing         Don't call the AWS Price List API
--no-cta                  Leave the Sift Cloud line out of the report
```

**Silencing a finding:** tag the resource with `finops:ignore` (any value), for example a disk you keep on purpose.

## Run it on a schedule or in CI

Fail a scheduled job when waste goes above $500/month, and keep the report as an artifact:

```yaml
# .github/workflows/aws-waste.yml
on:
  schedule: [{ cron: "0 7 * * 1" }]   # Mondays
permissions: { id-token: write, contents: read }
jobs:
  audit:
    runs-on: ubuntu-latest
    steps:
      - uses: aws-actions/configure-aws-credentials@v4
        with:
          role-to-assume: arn:aws:iam::123456789012:role/sift-audit-readonly
          aws-region: us-east-1
      - run: pip install git+https://github.com/michaelozigbu/aws-finops-audit
      - run: aws-finops-audit --format markdown -o audit.md --fail-over 500
      - uses: actions/upload-artifact@v4
        if: always()
        with: { name: aws-waste-report, path: audit.md }
```

## FAQ

**Will this slow down or affect my production apps?**
No. It only makes read-only management API calls, the same kind the AWS console makes when you open a page. It doesn't touch your servers, databases or data.

**How long does it take?**
Usually 1–3 minutes for a typical startup account across all regions.

**Does it cost anything to run?**
The tool is free. CloudWatch `GetMetricStatistics` calls cost $0.01 per 1,000 requests. A typical run makes a few hundred, so the cost is well under a cent.

**Why didn't it flag my idle server?**
To avoid false alarms, it skips anything younger than the lookback window, and any server without enough CloudWatch data to be sure.

## Contributing

New checks are welcome. Each check is one function:

```python
from ..models import Finding
from .base import check

@check("ebs-example", "What it finds", "idle", permissions=("ec2:DescribeVolumes",))
def example(ctx, region):
    ec2 = ctx.client("ec2", region)
    ...
    return [Finding(check="ebs-example", category="idle", region=region, resource_id="vol-123",
                    summary="Plain-English description of what's wasteful.",
                    recommendation="Exactly what to do about it.",
                    monthly_savings=12.34, risk="low", confidence="high")]
```

Put it in `aws_finops_audit/checks/`, import it in `checks/__init__.py`, add a [moto](https://github.com/getmoto/moto) test in `tests/`, and add any new permission to `iam-policy.json`. Run the tests with `pytest`.

Guidelines: only read-only APIs; write summaries a non-engineer can follow; prefer a lower, honest estimate over a high one.

## License

MIT. See [LICENSE](LICENSE).

---

Built by **[Sift Cloud](https://sift-cloud.vercel.app)**. *Zero cloud waste, shipped fast.* Want the fixes done for you? We turn findings like these into reviewed, ready-to-merge Terraform pull requests in 72 hours.
