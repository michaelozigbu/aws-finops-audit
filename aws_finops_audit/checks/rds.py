from __future__ import annotations

from ..context import days_since, is_non_production, tag_value
from ..models import Finding
from ..pricing import HOURS_PER_MONTH, RDS_STORAGE_GB_MONTH
from .base import check


@check("rds-idle", "Databases with no connections", "compute",
       permissions=("rds:DescribeDBInstances", "cloudwatch:GetMetricStatistics", "pricing:GetProducts"))
def idle_databases(ctx, region):
    rds = ctx.client("rds", region)
    out = []
    for page in rds.get_paginator("describe_db_instances").paginate():
        for db in page["DBInstances"]:
            tags = db.get("TagList", [])
            if db.get("DBInstanceStatus") != "available" or ctx.ignored(tags):
                continue
            if days_since(db.get("InstanceCreateTime")) < ctx.lookback_days:
                continue
            dbid = db["DBInstanceIdentifier"]
            conns = ctx.metric(region, "AWS/RDS", "DatabaseConnections", {"DBInstanceIdentifier": dbid}, "Maximum")
            if len(conns) < ctx.lookback_days - 1 or max(conns) > 0:
                continue
            cls, engine, multi_az = db["DBInstanceClass"], db.get("Engine", ""), db.get("MultiAZ", False)
            hourly, source = ctx.pricing.rds_hourly(cls, engine, multi_az, region)
            monthly = None
            if hourly:
                monthly = hourly * HOURS_PER_MONTH
                if not engine.startswith("aurora"):
                    per_gb = RDS_STORAGE_GB_MONTH.get(db.get("StorageType", "gp2"), 0.115)
                    monthly += db.get("AllocatedStorage", 0) * per_gb * (2 if multi_az else 1)
            extra = " It's tagged non-production." if is_non_production(tags) else ""
            out.append(Finding(
                check="rds-idle", category="compute", region=region,
                resource_id=dbid, resource_name=tag_value(tags, "Name"),
                summary=f"{cls} {engine} database had zero connections for {ctx.lookback_days} days."
                        f"{extra}",
                recommendation="Take a final snapshot and delete it. (Stopping only lasts 7 days "
                               "before AWS restarts it.)",
                monthly_savings=monthly, risk="high",
                confidence="high" if source == "live" else ("medium" if monthly else "low"),
                details={"class": cls, "engine": engine, "multi_az": multi_az, "price_source": source},
            ))
    return out
