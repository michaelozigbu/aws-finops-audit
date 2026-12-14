from __future__ import annotations

from ..context import days_since, name_tag
from ..models import Finding
from ..pricing import EBS_GB_MONTH, SNAPSHOT_GB_MONTH, ebs_volume_monthly, gp3_monthly
from .base import check


@check("ebs-unattached", "Unattached EBS volumes", "idle", permissions=("ec2:DescribeVolumes",))
def unattached_volumes(ctx, region):
    ec2 = ctx.client("ec2", region)
    out = []
    pages = ec2.get_paginator("describe_volumes").paginate(
        Filters=[{"Name": "status", "Values": ["available"]}]
    )
    for page in pages:
        for v in page["Volumes"]:
            if ctx.ignored(v.get("Tags")):
                continue
            age = days_since(v.get("CreateTime"))
            out.append(Finding(
                check="ebs-unattached", category="idle", region=region,
                resource_id=v["VolumeId"], resource_name=name_tag(v.get("Tags")),
                summary=f"{v['Size']} GB {v['VolumeType']} disk is not attached to any server "
                        f"(created {age} days ago).",
                recommendation="Take a final snapshot, then delete the volume.",
                monthly_savings=ebs_volume_monthly(v), risk="low", confidence="high",
                details={"size_gb": v["Size"], "type": v["VolumeType"], "age_days": age},
            ))
    return out


def _gp2_baseline_iops(size: int) -> int:
    return min(max(100, 3 * size), 16000)


@check("ebs-gp2-to-gp3", "gp2 disks that should be gp3", "storage", permissions=("ec2:DescribeVolumes",))
def gp2_to_gp3(ctx, region):
    ec2 = ctx.client("ec2", region)
    out = []
    pages = ec2.get_paginator("describe_volumes").paginate(
        Filters=[{"Name": "volume-type", "Values": ["gp2"]}, {"Name": "status", "Values": ["in-use"]}]
    )
    for page in pages:
        for v in page["Volumes"]:
            if ctx.ignored(v.get("Tags")):
                continue
            size = v["Size"]
            iops = _gp2_baseline_iops(size)
            savings = size * EBS_GB_MONTH["gp2"] - gp3_monthly(size, iops)
            if savings < 0.5:
                continue
            note = ""
            if size > 170:
                note = (" gp2 disks this size can burst to 250 MB/s; gp3 starts at 125 MB/s. "
                        "Check VolumeReadBytes/VolumeWriteBytes and add throughput if needed.")
            iops_note = f" with {iops:,} IOPS to match today" if iops > 3000 else ""
            out.append(Finding(
                check="ebs-gp2-to-gp3", category="storage", region=region,
                resource_id=v["VolumeId"], resource_name=name_tag(v.get("Tags")),
                summary=f"{size} GB disk is on older gp2 storage. gp3 costs 20% less per GB.",
                recommendation=f"Change the volume type to gp3{iops_note}. Online, no downtime.{note}",
                monthly_savings=savings, risk="low", confidence="high" if size <= 170 else "medium",
                details={"size_gb": size, "gp2_baseline_iops": iops},
            ))
    return out


@check("ebs-io-to-gp3", "Provisioned-IOPS disks that fit gp3", "storage", permissions=("ec2:DescribeVolumes",))
def io_to_gp3(ctx, region):
    ec2 = ctx.client("ec2", region)
    out = []
    pages = ec2.get_paginator("describe_volumes").paginate(
        Filters=[{"Name": "volume-type", "Values": ["io1", "io2"]}, {"Name": "status", "Values": ["in-use"]}]
    )
    for page in pages:
        for v in page["Volumes"]:
            if ctx.ignored(v.get("Tags")):
                continue
            iops = v.get("Iops") or 0
            if iops > 16000 or v["Size"] > 16384:
                continue
            savings = ebs_volume_monthly(v) - gp3_monthly(v["Size"], iops)
            if savings < 1:
                continue
            out.append(Finding(
                check="ebs-io-to-gp3", category="storage", region=region,
                resource_id=v["VolumeId"], resource_name=name_tag(v.get("Tags")),
                summary=f"{v['Size']} GB {v['VolumeType']} disk with {iops:,} provisioned IOPS. "
                        f"gp3 can deliver the same IOPS for much less.",
                recommendation=f"Change to gp3 with {iops:,} IOPS. Online, no downtime. Keep io1/io2 only "
                               "if the workload needs sub-millisecond latency guarantees.",
                monthly_savings=savings, risk="medium", confidence="high",
                details={"size_gb": v["Size"], "type": v["VolumeType"], "iops": iops},
            ))
    return out


@check("ebs-old-snapshots", "Old EBS snapshots", "idle",
       permissions=("ec2:DescribeSnapshots", "ec2:DescribeImages", "ec2:DescribeVolumes"))
def old_snapshots(ctx, region):
    ec2 = ctx.client("ec2", region)
    ami_snapshots = set()
    for page in ec2.get_paginator("describe_images").paginate(Owners=["self"]):
        for img in page["Images"]:
            for bdm in img.get("BlockDeviceMappings", []):
                sid = bdm.get("Ebs", {}).get("SnapshotId")
                if sid:
                    ami_snapshots.add(sid)
    live_volumes = set()
    for page in ec2.get_paginator("describe_volumes").paginate():
        live_volumes.update(v["VolumeId"] for v in page["Volumes"])

    out = []
    for page in ec2.get_paginator("describe_snapshots").paginate(OwnerIds=["self"]):
        for s in page["Snapshots"]:
            if s["SnapshotId"] in ami_snapshots or ctx.ignored(s.get("Tags")):
                continue
            age = days_since(s.get("StartTime"))
            if age < ctx.snapshot_age_days:
                continue
            full_bytes = s.get("FullSnapshotSizeInBytes")
            size_gb = full_bytes / 1e9 if full_bytes else s.get("VolumeSize", 0)
            orphaned = s.get("VolumeId") not in live_volumes
            why = "its source disk no longer exists" if orphaned else "the source disk still exists"
            out.append(Finding(
                check="ebs-old-snapshots", category="idle", region=region,
                resource_id=s["SnapshotId"], resource_name=name_tag(s.get("Tags")),
                summary=f"Snapshot is {age} days old and {why} "
                        f"({s.get('VolumeSize', 0)} GB source disk).",
                recommendation="If it isn't a required backup, delete it, or move it to the "
                               "snapshot archive tier (75% cheaper). Better: set a Data Lifecycle "
                               "Manager or AWS Backup retention policy.",
                # Snapshots are incremental, so source-disk size is an upper bound.
                monthly_savings=size_gb * SNAPSHOT_GB_MONTH,
                risk="medium", confidence="medium" if full_bytes else "low",
                details={"age_days": age, "volume_size_gb": s.get("VolumeSize"), "orphaned": orphaned,
                         "estimate": "upper bound" if not full_bytes else "full snapshot size"},
            ))
    return out
