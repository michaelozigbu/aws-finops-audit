"""See what a report looks like without an AWS account.

    pip install "aws-finops-audit[dev]"
    python examples/demo.py

Builds a small fake AWS account in memory (using moto) with typical waste,
then runs the real audit against it. Nothing touches real AWS.
"""
import datetime as dt
import os
import sys

os.environ.update(AWS_ACCESS_KEY_ID="demo", AWS_SECRET_ACCESS_KEY="demo", AWS_DEFAULT_REGION="us-east-1")

import boto3  # noqa: E402
from moto import mock_aws  # noqa: E402

from aws_finops_audit import cli  # noqa: E402
from aws_finops_audit.checks import ebs as ebs_checks  # noqa: E402
from aws_finops_audit.checks import ec2 as ec2_checks  # noqa: E402

R = "us-east-1"


def build_account():
    ec2 = boto3.client("ec2", R)
    cw = boto3.client("cloudwatch", R)
    images = ec2.describe_images(Owners=["amazon"])["Images"]
    ami = next(i["ImageId"] for i in images if i.get("Platform") != "windows")

    def tagged(kind, name, **extra):
        tags = [{"Key": "Name", "Value": name}] + [{"Key": k, "Value": v} for k, v in extra.items()]
        return [{"ResourceType": kind, "Tags": tags}]

    # Leftover disks from a migration
    ec2.create_volume(AvailabilityZone="us-east-1a", Size=1000, VolumeType="gp2",
                      TagSpecifications=tagged("volume", "old-postgres-data"))
    ec2.create_volume(AvailabilityZone="us-east-1b", Size=250, VolumeType="gp2",
                      TagSpecifications=tagged("volume", "jenkins-workspace"))
    # Over-provisioned io1 disk
    ec2.create_volume(AvailabilityZone="us-east-1a", Size=500, VolumeType="io1", Iops=8000,
                      TagSpecifications=tagged("volume", "search-index"))
    # Two forgotten Elastic IPs
    for _ in range(2):
        ec2.allocate_address(Domain="vpc")

    # A staging box that does nothing all day
    staging = ec2.run_instances(ImageId=ami, InstanceType="m5.2xlarge", MinCount=1, MaxCount=1,
                                TagSpecifications=tagged("instance", "staging-api", Environment="staging"))
    # A production app server on gp2
    prod = ec2.run_instances(ImageId=ami, InstanceType="c5.xlarge", MinCount=1, MaxCount=1,
                             TagSpecifications=tagged("instance", "prod-web-1", Environment="production"))
    p = prod["Instances"][0]
    vol = ec2.create_volume(AvailabilityZone=p["Placement"]["AvailabilityZone"], Size=400, VolumeType="gp2",
                            TagSpecifications=tagged("volume", "prod-web-1-data"))
    ec2.attach_volume(VolumeId=vol["VolumeId"], InstanceId=p["InstanceId"], Device="/dev/sdf")

    now = dt.datetime.now(dt.timezone.utc)
    for inst, cpu in ((staging["Instances"][0], 3.1), (p, 61.0)):
        for d in range(14):
            cw.put_metric_data(Namespace="AWS/EC2", MetricData=[{
                "MetricName": "CPUUtilization", "Value": cpu, "Unit": "Percent",
                "Timestamp": now - dt.timedelta(days=d, hours=2),
                "Dimensions": [{"Name": "InstanceId", "Value": inst["InstanceId"]}]}])


def main():
    with mock_aws():
        build_account()
        # Fake resources are brand new; pretend they've been running for months.
        ec2_checks.days_since = lambda _: 120
        ebs_checks.days_since = lambda _: 120
        args = ["--regions", R, "--no-live-pricing", "--checks",
                "ebs-unattached,ebs-gp2-to-gp3,ebs-io-to-gp3,eip-unassociated,ec2-idle"]
        return cli.main(args + sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
