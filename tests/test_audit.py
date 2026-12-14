import datetime as dt
import json

import boto3
import pytest
from moto import mock_aws

from aws_finops_audit import cli
from aws_finops_audit.checks import REGISTRY
from aws_finops_audit.checks import ec2 as ec2_checks
from aws_finops_audit.context import AuditContext
from aws_finops_audit.pricing import ebs_volume_monthly, gp3_monthly
from aws_finops_audit.runner import run_audit

REGION = "us-east-1"


@pytest.fixture(autouse=True)
def aws_env(monkeypatch):
    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
                 "AWS_DEFAULT_REGION": REGION}.items():
        monkeypatch.setenv(k, v)
    with mock_aws():
        yield


def ctx(**kw):
    kw.setdefault("live_pricing", False)
    kw.setdefault("regions", [REGION])
    return AuditContext(**kw)


def by_check(findings, cid):
    return [f for f in findings if f.check == cid]


def launch(ec2, itype="t3.large", tags=None):
    images = ec2.describe_images(Owners=["amazon"])["Images"]
    ami = next(i["ImageId"] for i in images if i.get("Platform") != "windows")
    spec = [{"ResourceType": "instance", "Tags": tags}] if tags else []
    return ec2.run_instances(ImageId=ami, InstanceType=itype, MinCount=1, MaxCount=1,
                             TagSpecifications=spec)["Instances"][0]


def test_pricing_math():
    assert ebs_volume_monthly({"VolumeType": "gp2", "Size": 100}) == pytest.approx(10.0)
    assert ebs_volume_monthly({"VolumeType": "io1", "Size": 100, "Iops": 1000}) == pytest.approx(77.5)
    assert gp3_monthly(2000, 6000) == pytest.approx(160 + 15)


def test_unattached_volume_and_ignore_tag():
    ec2 = boto3.client("ec2", REGION)
    ec2.create_volume(AvailabilityZone="us-east-1a", Size=500, VolumeType="gp2")
    ec2.create_volume(AvailabilityZone="us-east-1a", Size=50, VolumeType="gp2",
                      TagSpecifications=[{"ResourceType": "volume",
                                          "Tags": [{"Key": "finops:ignore", "Value": "yes"}]}])
    found = REGISTRY["ebs-unattached"].fn(ctx(), REGION)
    assert len(found) == 1
    assert found[0].monthly_savings == pytest.approx(50.0)
    assert found[0].risk == "low"


def test_gp2_to_gp3_attached_only():
    ec2 = boto3.client("ec2", REGION)
    inst = launch(ec2)
    vol = ec2.create_volume(AvailabilityZone=inst["Placement"]["AvailabilityZone"], Size=100, VolumeType="gp2")
    ec2.attach_volume(VolumeId=vol["VolumeId"], InstanceId=inst["InstanceId"], Device="/dev/sdf")
    found = REGISTRY["ebs-gp2-to-gp3"].fn(ctx(), REGION)
    ids = [f.resource_id for f in found]
    assert vol["VolumeId"] in ids
    mine = next(f for f in found if f.resource_id == vol["VolumeId"])
    assert mine.monthly_savings == pytest.approx(2.0)


def test_io1_to_gp3():
    ec2 = boto3.client("ec2", REGION)
    inst = launch(ec2)
    vol = ec2.create_volume(AvailabilityZone=inst["Placement"]["AvailabilityZone"], Size=500,
                            VolumeType="io1", Iops=5000)
    ec2.attach_volume(VolumeId=vol["VolumeId"], InstanceId=inst["InstanceId"], Device="/dev/sdg")
    found = REGISTRY["ebs-io-to-gp3"].fn(ctx(), REGION)
    # io1: 500*0.125 + 5000*0.065 = 387.5 ; gp3: 500*0.08 + 2000*0.005 = 50
    assert found[0].monthly_savings == pytest.approx(337.5)


def test_eip_and_snapshot():
    ec2 = boto3.client("ec2", REGION)
    ec2.allocate_address(Domain="vpc")
    vol = ec2.create_volume(AvailabilityZone="us-east-1a", Size=200, VolumeType="gp3")
    snap = ec2.create_snapshot(VolumeId=vol["VolumeId"])
    c = ctx(snapshot_age_days=0)
    eips = REGISTRY["eip-unassociated"].fn(c, REGION)
    assert eips and eips[0].monthly_savings == pytest.approx(3.65)
    snaps = REGISTRY["ebs-old-snapshots"].fn(c, REGION)
    mine = [f for f in snaps if f.resource_id == snap["SnapshotId"]]
    assert mine and mine[0].monthly_savings == pytest.approx(10.0)
    assert mine[0].details["orphaned"] is False


def test_idle_instance_with_metrics(monkeypatch):
    ec2 = boto3.client("ec2", REGION)
    inst = launch(ec2, "m5.xlarge", tags=[{"Key": "Environment", "Value": "staging"}])
    cw = boto3.client("cloudwatch", REGION)
    now = dt.datetime.now(dt.timezone.utc)
    for d in range(14):
        cw.put_metric_data(Namespace="AWS/EC2", MetricData=[{
            "MetricName": "CPUUtilization", "Value": 2.5, "Unit": "Percent",
            "Timestamp": now - dt.timedelta(days=d, hours=1),
            "Dimensions": [{"Name": "InstanceId", "Value": inst["InstanceId"]}]}])
    monkeypatch.setattr(ec2_checks, "days_since", lambda _: 100)
    found = REGISTRY["ec2-idle"].fn(ctx(), REGION)
    assert len(found) == 1
    f = found[0]
    assert f.monthly_savings == pytest.approx(0.192 * 730)
    assert "schedule" in f.recommendation


def test_idle_instance_skipped_without_metrics(monkeypatch):
    ec2 = boto3.client("ec2", REGION)
    launch(ec2)
    monkeypatch.setattr(ec2_checks, "days_since", lambda _: 100)
    assert REGISTRY["ec2-idle"].fn(ctx(), REGION) == []


def test_full_run_sorted_and_never_crashes():
    ec2 = boto3.client("ec2", REGION)
    ec2.create_volume(AvailabilityZone="us-east-1a", Size=1000, VolumeType="gp2")
    ec2.allocate_address(Domain="vpc")
    c = ctx()
    findings = run_audit(c, [REGION], list(REGISTRY))
    priced = [f.monthly_savings for f in findings if f.monthly_savings is not None]
    assert priced == sorted(priced, reverse=True)
    assert findings[0].check == "ebs-unattached"


def test_cli_json_and_fail_over(capsys):
    ec2 = boto3.client("ec2", REGION)
    ec2.create_volume(AvailabilityZone="us-east-1a", Size=1000, VolumeType="gp2")
    code = cli.main(["--regions", REGION, "--format", "json", "--no-live-pricing", "--fail-over", "50"])
    out = json.loads(capsys.readouterr().out)
    assert code == 2
    assert out["summary"]["monthly_savings"] >= 100
    assert out["meta"]["regions"] == [REGION]


def test_cli_text_and_markdown(capsys):
    boto3.client("ec2", REGION).allocate_address(Domain="vpc")
    assert cli.main(["--regions", REGION, "--no-live-pricing", "--no-color"]) == 0
    text = capsys.readouterr().out
    assert "Estimated savings" in text and "Read-only" in text
    assert cli.main(["--regions", REGION, "--no-live-pricing", "--format", "markdown", "--no-cta"]) == 0
    md = capsys.readouterr().out
    assert md.startswith("# AWS waste audit") and "sift-cloud" not in md


def test_dedupe_keeps_biggest_saving():
    from aws_finops_audit.models import Finding
    from aws_finops_audit.runner import dedupe
    mk = lambda c, s: Finding(c, "idle", REGION, "vol-1", "x", "y", s, "low", "high")  # noqa: E731
    out = dedupe([mk("ebs-unattached", 100.0), mk("ebs-io-to-gp3", 80.0), mk("note", None)])
    assert [f.check for f in out] == ["ebs-unattached", "note"]


def test_unknown_check(capsys):
    assert cli.main(["--checks", "nope"]) == 1
