from __future__ import annotations

import datetime as dt
import re

from ..context import days_since, is_non_production, name_tag, tag_value
from ..models import Finding
from ..pricing import HOURS_PER_MONTH, ebs_volume_monthly
from .base import check

_REASON_DATE = re.compile(r"\((\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) GMT\)")


@check("ec2-idle", "Idle EC2 instances", "compute",
       permissions=("ec2:DescribeInstances", "cloudwatch:GetMetricStatistics", "pricing:GetProducts"))
def idle_instances(ctx, region):
    ec2 = ctx.client("ec2", region)
    out = []
    pages = ec2.get_paginator("describe_instances").paginate(
        Filters=[{"Name": "instance-state-name", "Values": ["running"]}]
    )
    for page in pages:
        for res in page["Reservations"]:
            for inst in res["Instances"]:
                tags = inst.get("Tags")
                if ctx.ignored(tags) or days_since(inst.get("LaunchTime")) < ctx.lookback_days:
                    continue
                iid = inst["InstanceId"]
                cpu = ctx.metric(region, "AWS/EC2", "CPUUtilization", {"InstanceId": iid}, "Maximum")
                if len(cpu) < ctx.lookback_days - 1:
                    continue  # not enough data to be sure
                peak = max(cpu)
                if peak >= ctx.cpu_threshold:
                    continue
                net_in = ctx.metric(region, "AWS/EC2", "NetworkIn", {"InstanceId": iid}, "Sum")
                net_out = ctx.metric(region, "AWS/EC2", "NetworkOut", {"InstanceId": iid}, "Sum")
                daily_gb = (sum(net_in) + sum(net_out)) / 1e9 / max(1, ctx.lookback_days)
                if daily_gb > 5:
                    continue  # low CPU but busy network: probably a proxy or gateway

                itype = inst["InstanceType"]
                hourly, source = ctx.pricing.ec2_hourly(itype, region, inst.get("Platform", ""))
                monthly = hourly * HOURS_PER_MONTH if hourly else None
                asg = tag_value(tags, "aws:autoscaling:groupName")
                if asg:
                    rec = f"Part of Auto Scaling group '{asg}'. Lower its minimum/desired capacity."
                elif is_non_production(tags):
                    rec = ("Tagged as non-production. Stop it, or put it on a nights-and-weekends "
                           "schedule (saves ~65% even if it's still needed).")
                else:
                    rec = "Confirm with the owner, then stop it or move to a smaller size."
                out.append(Finding(
                    check="ec2-idle", category="compute", region=region,
                    resource_id=iid, resource_name=name_tag(tags),
                    summary=f"{itype} server peaked at {peak:.1f}% CPU over the last "
                            f"{ctx.lookback_days} days, with "
                            + ("almost no network traffic." if daily_gb < 0.01
                               else f"~{daily_gb:.2f} GB/day of network traffic."),
                    recommendation=rec,
                    monthly_savings=monthly, risk="medium",
                    confidence="high" if source == "live" else ("medium" if monthly else "low"),
                    details={"instance_type": itype, "peak_cpu": round(peak, 2),
                             "daily_network_gb": round(daily_gb, 3), "price_source": source},
                ))
    return out


def _stopped_since(inst):
    m = _REASON_DATE.search(inst.get("StateTransitionReason", "") or "")
    if not m:
        return None
    return dt.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc)


@check("ec2-stopped", "Long-stopped EC2 instances", "idle",
       permissions=("ec2:DescribeInstances", "ec2:DescribeVolumes"))
def stopped_instances(ctx, region):
    ec2 = ctx.client("ec2", region)
    out = []
    pages = ec2.get_paginator("describe_instances").paginate(
        Filters=[{"Name": "instance-state-name", "Values": ["stopped"]}]
    )
    for page in pages:
        for res in page["Reservations"]:
            for inst in res["Instances"]:
                if ctx.ignored(inst.get("Tags")):
                    continue
                since = _stopped_since(inst)
                stopped_days = days_since(since) if since else None
                if stopped_days is None or stopped_days < ctx.stopped_days:
                    continue
                vol_ids = [b["Ebs"]["VolumeId"] for b in inst.get("BlockDeviceMappings", []) if "Ebs" in b]
                if not vol_ids:
                    continue
                vols = ec2.describe_volumes(VolumeIds=vol_ids)["Volumes"]
                cost = sum(ebs_volume_monthly(v) for v in vols)
                total_gb = sum(v["Size"] for v in vols)
                if cost < 0.5:
                    continue
                out.append(Finding(
                    check="ec2-stopped", category="idle", region=region,
                    resource_id=inst["InstanceId"], resource_name=name_tag(inst.get("Tags")),
                    summary=f"{inst['InstanceType']} server has been stopped for {stopped_days} days, "
                            f"but its {total_gb} GB of disks are still billed.",
                    recommendation="If nobody needs it, create an AMI as a backup, then terminate it.",
                    monthly_savings=cost, risk="medium", confidence="high",
                    details={"stopped_days": stopped_days, "disk_gb": total_gb},
                ))
    return out
