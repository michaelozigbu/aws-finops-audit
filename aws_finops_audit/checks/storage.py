from __future__ import annotations

from botocore.exceptions import ClientError

from ..context import days_since
from ..models import Finding
from ..pricing import LOGS_GB_MONTH, S3_STANDARD_GB_MONTH
from .base import check


def _bucket_region(s3, name):
    loc = s3.get_bucket_location(Bucket=name).get("LocationConstraint")
    if not loc:
        return "us-east-1"
    return "eu-west-1" if loc == "EU" else loc


@check("s3-no-lifecycle", "Large S3 buckets with no lifecycle rules", "retention", scope="global",
       permissions=("s3:ListAllMyBuckets", "s3:GetBucketLocation", "s3:GetLifecycleConfiguration",
                    "s3:GetBucketVersioning", "cloudwatch:GetMetricStatistics"))
def s3_no_lifecycle(ctx, _region):
    s3 = ctx.client("s3", "us-east-1")
    out = []
    for b in s3.list_buckets().get("Buckets", []):
        name = b["Name"]
        try:
            region = _bucket_region(s3, name)
            if ctx.regions and region not in ctx.regions:
                continue
            try:
                s3.get_bucket_lifecycle_configuration(Bucket=name)
                continue  # has rules
            except ClientError as e:
                if e.response["Error"]["Code"] != "NoSuchLifecycleConfiguration":
                    raise
            sizes = ctx.metric(region, "AWS/S3", "BucketSizeBytes",
                               {"BucketName": name, "StorageType": "StandardStorage"}, "Average", days=3)
            if not sizes:
                continue
            gb = max(sizes) / 1e9
            if gb < ctx.min_s3_gb:
                continue
            versioned = s3.get_bucket_versioning(Bucket=name).get("Status") == "Enabled"
            cost = gb * S3_STANDARD_GB_MONTH
            vnote = " Versioning is on, so old versions pile up forever." if versioned else ""
            out.append(Finding(
                check="s3-no-lifecycle", category="retention", region=region, resource_id=name,
                summary=f"{gb:,.0f} GB in S3 Standard (~${cost:,.0f}/month) with no lifecycle rules.{vnote}",
                recommendation="Add rules to abort incomplete uploads after 7 days, expire old versions, "
                               "and move rarely read data to Intelligent-Tiering. Savings depend on how "
                               "often the data is read.",
                monthly_savings=None, risk="low", confidence="low",
                details={"size_gb": round(gb, 1), "monthly_cost": round(cost, 2), "versioned": versioned},
            ))
        except ClientError as e:
            ctx.warn(f"Skipped bucket {name}: {e.response['Error']['Code']}")
    return out


@check("logs-no-retention", "CloudWatch log groups kept forever", "retention",
       permissions=("logs:DescribeLogGroups",))
def logs_no_retention(ctx, region):
    logs = ctx.client("logs", region)
    out = []
    target = ctx.log_retention_days
    for page in logs.get_paginator("describe_log_groups").paginate():
        for g in page["logGroups"]:
            if g.get("retentionInDays"):
                continue
            gb = g.get("storedBytes", 0) / 1e9
            if gb < ctx.min_log_gb:
                continue
            age = days_since(g.get("creationTime"))
            if age <= target:
                continue
            cost = gb * LOGS_GB_MONTH
            # Assumes logs arrive at a steady rate: keeping `target` days keeps target/age of the data.
            savings = cost * (1 - target / age)
            out.append(Finding(
                check="logs-no-retention", category="retention", region=region,
                resource_id=g["logGroupName"],
                summary=f"Log group stores {gb:,.1f} GB and never deletes anything (~${cost:,.2f}/month).",
                recommendation=f"Set retention to {target} days, or longer if compliance requires it.",
                monthly_savings=savings, risk="low", confidence="low",
                details={"stored_gb": round(gb, 2), "age_days": age},
            ))
    return out
