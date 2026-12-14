"""Price estimates.

Storage, IP, NAT and load balancer prices are AWS list prices for us-east-1
(N. Virginia). Other regions usually cost the same or up to ~30% more, so the
estimates are on the conservative side outside us-east-1.

Instance prices are fetched from the AWS Price List API (read-only, free) when
possible, and otherwise fall back to a small built-in table of common types.
"""
from __future__ import annotations

import json
import threading
from typing import Dict, Optional, Tuple

HOURS_PER_MONTH = 730

# EBS, $ per GB-month
EBS_GB_MONTH = {
    "gp2": 0.10,
    "gp3": 0.08,
    "io1": 0.125,
    "io2": 0.125,
    "st1": 0.045,
    "sc1": 0.015,
    "standard": 0.05,
}
EBS_PIOPS_MONTH = 0.065  # io1/io2 provisioned IOPS, $ per IOPS-month
GP3_IOPS_MONTH = 0.005  # gp3 IOPS above 3,000, $ per IOPS-month
GP3_THROUGHPUT_MONTH = 0.04  # gp3 throughput above 125 MB/s, $ per MB/s-month
GP3_FREE_IOPS = 3000
GP3_FREE_THROUGHPUT = 125

SNAPSHOT_GB_MONTH = 0.05
PUBLIC_IPV4_HOURLY = 0.005
NAT_HOURLY = 0.045
NAT_PER_GB = 0.045
ALB_HOURLY = 0.0225
NLB_HOURLY = 0.0225
CLB_HOURLY = 0.025
LOGS_GB_MONTH = 0.03
S3_STANDARD_GB_MONTH = 0.023
RDS_STORAGE_GB_MONTH = {"gp2": 0.115, "gp3": 0.115, "io1": 0.125, "io2": 0.125, "standard": 0.10}

# Linux on-demand, us-east-1, $ per hour. Fallback only.
EC2_FALLBACK = {
    "t2.micro": 0.0116, "t2.small": 0.023, "t2.medium": 0.0464, "t2.large": 0.0928,
    "t2.xlarge": 0.1856, "t3.micro": 0.0104, "t3.small": 0.0208, "t3.medium": 0.0416,
    "t3.large": 0.0832, "t3.xlarge": 0.1664, "t3.2xlarge": 0.3328, "t3a.medium": 0.0376,
    "t3a.large": 0.0752, "t4g.micro": 0.0084, "t4g.small": 0.0168, "t4g.medium": 0.0336,
    "t4g.large": 0.0672, "m4.large": 0.10, "m4.xlarge": 0.20, "m5.large": 0.096,
    "m5.xlarge": 0.192, "m5.2xlarge": 0.384, "m5.4xlarge": 0.768, "m6i.large": 0.096,
    "m6i.xlarge": 0.192, "m6i.2xlarge": 0.384, "m6g.large": 0.077, "m6g.xlarge": 0.154,
    "m7g.large": 0.0816, "m7i.large": 0.1008, "c5.large": 0.085, "c5.xlarge": 0.17,
    "c5.2xlarge": 0.34, "c6i.large": 0.085, "c6i.xlarge": 0.17, "c6g.large": 0.068,
    "r5.large": 0.126, "r5.xlarge": 0.252, "r5.2xlarge": 0.504, "r6i.large": 0.126,
    "r6i.xlarge": 0.252, "r6g.large": 0.1008,
}

# Single-AZ MySQL/PostgreSQL, us-east-1, $ per hour. Fallback only; approximate.
RDS_FALLBACK = {
    "db.t3.micro": 0.017, "db.t3.small": 0.034, "db.t3.medium": 0.068, "db.t3.large": 0.136,
    "db.t4g.micro": 0.016, "db.t4g.small": 0.032, "db.t4g.medium": 0.065, "db.t4g.large": 0.129,
    "db.m5.large": 0.171, "db.m5.xlarge": 0.342, "db.m5.2xlarge": 0.684, "db.m6g.large": 0.152,
    "db.m6i.large": 0.171, "db.r5.large": 0.25, "db.r5.xlarge": 0.50, "db.r6g.large": 0.225,
}

RDS_ENGINE_NAMES = {
    "mysql": "MySQL",
    "postgres": "PostgreSQL",
    "mariadb": "MariaDB",
    "aurora-mysql": "Aurora MySQL",
    "aurora-postgresql": "Aurora PostgreSQL",
}


def ebs_volume_monthly(volume: dict) -> float:
    """Monthly cost of an EBS volume as described by ec2:DescribeVolumes."""
    vtype = volume.get("VolumeType", "gp2")
    size = volume.get("Size", 0)
    cost = size * EBS_GB_MONTH.get(vtype, 0.10)
    iops = volume.get("Iops") or 0
    if vtype in ("io1", "io2"):
        cost += iops * EBS_PIOPS_MONTH
    elif vtype == "gp3":
        cost += max(0, iops - GP3_FREE_IOPS) * GP3_IOPS_MONTH
        cost += max(0, (volume.get("Throughput") or 125) - GP3_FREE_THROUGHPUT) * GP3_THROUGHPUT_MONTH
    return cost


def gp3_monthly(size: int, iops: int) -> float:
    return size * EBS_GB_MONTH["gp3"] + max(0, iops - GP3_FREE_IOPS) * GP3_IOPS_MONTH


class Pricing:
    """Looks up on-demand instance prices, with a cache and a static fallback."""

    def __init__(self, ctx, live: bool = True):
        self._ctx = ctx
        self._live = live
        self._cache: Dict[Tuple, Optional[float]] = {}
        self._lock = threading.Lock()

    def _get_products(self, service: str, filters: Dict[str, str]) -> Optional[float]:
        if not self._live:
            return None
        try:
            client = self._ctx.client("pricing", "us-east-1")
            resp = client.get_products(
                ServiceCode=service,
                Filters=[{"Type": "TERM_MATCH", "Field": k, "Value": v} for k, v in filters.items()],
                MaxResults=10,
            )
            for raw in resp.get("PriceList", []):
                product = json.loads(raw) if isinstance(raw, str) else raw
                for term in product.get("terms", {}).get("OnDemand", {}).values():
                    for dim in term.get("priceDimensions", {}).values():
                        usd = float(dim.get("pricePerUnit", {}).get("USD", 0))
                        if usd > 0:
                            return usd
        except Exception as exc:  # noqa: BLE001 - any failure means "use fallback"
            code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
            if code in ("AccessDeniedException", "AccessDenied", "UnauthorizedOperation"):
                self._ctx.warn(
                    "Live pricing is off: missing pricing:GetProducts. Using built-in "
                    "us-east-1 prices for instances."
                )
                self._live = False
        return None

    def _cached(self, key, fn):
        with self._lock:
            if key in self._cache:
                return self._cache[key]
        value = fn()
        with self._lock:
            self._cache[key] = value
        return value

    def ec2_hourly(self, instance_type: str, region: str, platform: str = "") -> Tuple[Optional[float], str]:
        os_name = "Windows" if (platform or "").lower() == "windows" else "Linux"

        def lookup():
            return self._get_products(
                "AmazonEC2",
                {
                    "instanceType": instance_type,
                    "regionCode": region,
                    "operatingSystem": os_name,
                    "tenancy": "Shared",
                    "preInstalledSw": "NA",
                    "capacitystatus": "Used",
                    "licenseModel": "No License required",
                },
            )

        live = self._cached(("ec2", instance_type, region, os_name), lookup)
        if live:
            return live, "live"
        if os_name == "Linux" and instance_type in EC2_FALLBACK:
            return EC2_FALLBACK[instance_type], "estimate"
        return None, "unknown"

    def rds_hourly(self, instance_class: str, engine: str, multi_az: bool, region: str) -> Tuple[Optional[float], str]:
        engine_name = RDS_ENGINE_NAMES.get(engine)

        def lookup():
            if not engine_name:
                return None
            filters = {
                "instanceType": instance_class,
                "regionCode": region,
                "databaseEngine": engine_name,
            }
            if not engine.startswith("aurora"):
                filters["deploymentOption"] = "Multi-AZ" if multi_az else "Single-AZ"
            return self._get_products("AmazonRDS", filters)

        live = self._cached(("rds", instance_class, engine, multi_az, region), lookup)
        if live:
            return live, "live"
        if engine in ("mysql", "postgres", "mariadb") and instance_class in RDS_FALLBACK:
            base = RDS_FALLBACK[instance_class]
            return (base * 2 if multi_az else base), "estimate"
        return None, "unknown"
