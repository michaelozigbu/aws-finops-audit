from __future__ import annotations

import datetime as dt
import threading
from typing import Dict, Iterable, List, Optional

import boto3
from botocore.config import Config

from . import __version__
from .pricing import Pricing

DEV_ENV_VALUES = {"dev", "development", "staging", "stage", "qa", "test", "testing", "sandbox", "uat", "demo"}


class AuditContext:
    """Shared settings, AWS clients (one session per thread) and collected warnings."""

    def __init__(
        self,
        profile: Optional[str] = None,
        lookback_days: int = 14,
        cpu_threshold: float = 10.0,
        snapshot_age_days: int = 90,
        stopped_days: int = 30,
        log_retention_days: int = 30,
        min_log_gb: float = 1.0,
        min_s3_gb: float = 100.0,
        ignore_tag: str = "finops:ignore",
        live_pricing: bool = True,
        regions: Optional[List[str]] = None,
    ):
        self.profile = profile
        self.lookback_days = lookback_days
        self.cpu_threshold = cpu_threshold
        self.snapshot_age_days = snapshot_age_days
        self.stopped_days = stopped_days
        self.log_retention_days = log_retention_days
        self.min_log_gb = min_log_gb
        self.min_s3_gb = min_s3_gb
        self.ignore_tag = ignore_tag
        self.regions = regions or []
        self.warnings: List[str] = []
        self._wlock = threading.Lock()
        self._local = threading.local()
        self._config = Config(
            retries={"max_attempts": 10, "mode": "adaptive"},
            user_agent_extra=f"aws-finops-audit/{__version__}",
        )
        self.pricing = Pricing(self, live=live_pricing)

    # --- AWS access -------------------------------------------------------
    def session(self) -> boto3.session.Session:
        s = getattr(self._local, "session", None)
        if s is None:
            s = boto3.session.Session(profile_name=self.profile)
            self._local.session = s
            self._local.clients = {}
        return s

    def client(self, service: str, region: str):
        session = self.session()
        key = (service, region)
        clients: Dict = self._local.clients
        if key not in clients:
            clients[key] = session.client(service, region_name=region, config=self._config)
        return clients[key]

    def enabled_regions(self) -> List[str]:
        ec2 = self.client("ec2", self.session().region_name or "us-east-1")
        resp = ec2.describe_regions(AllRegions=False)
        return sorted(r["RegionName"] for r in resp["Regions"])

    # --- helpers ----------------------------------------------------------
    def warn(self, message: str) -> None:
        with self._wlock:
            if message not in self.warnings:
                self.warnings.append(message)

    def ignored(self, tags: Optional[Iterable[dict]]) -> bool:
        if not self.ignore_tag:
            return False
        return any(t.get("Key") == self.ignore_tag for t in (tags or []))

    def metric(self, region: str, namespace: str, name: str, dims: Dict[str, str], stat: str,
               days: Optional[int] = None, period: int = 86400) -> List[float]:
        """Daily datapoints for a CloudWatch metric over the lookback window."""
        days = days or self.lookback_days
        end = utcnow()
        start = end - dt.timedelta(days=days)
        cw = self.client("cloudwatch", region)
        resp = cw.get_metric_statistics(
            Namespace=namespace,
            MetricName=name,
            Dimensions=[{"Name": k, "Value": v} for k, v in dims.items()],
            StartTime=start,
            EndTime=end,
            Period=period,
            Statistics=[stat],
        )
        return [p[stat] for p in resp.get("Datapoints", [])]


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def days_since(when) -> int:
    if when is None:
        return 0
    if isinstance(when, (int, float)):  # epoch milliseconds
        when = dt.datetime.fromtimestamp(when / 1000, tz=dt.timezone.utc)
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    return max(0, (utcnow() - when).days)


def tag_value(tags: Optional[Iterable[dict]], key: str) -> Optional[str]:
    for t in tags or []:
        if t.get("Key", "").lower() == key.lower():
            return t.get("Value")
    return None


def name_tag(tags) -> Optional[str]:
    return tag_value(tags, "Name")


def is_non_production(tags) -> bool:
    for key in ("Environment", "env", "Env", "stage", "Stage"):
        v = tag_value(tags, key)
        if v and v.strip().lower() in DEV_ENV_VALUES:
            return True
    return False
