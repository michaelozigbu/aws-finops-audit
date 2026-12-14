from __future__ import annotations

from ..context import days_since, name_tag
from ..models import Finding
from ..pricing import ALB_HOURLY, CLB_HOURLY, HOURS_PER_MONTH, NAT_HOURLY, NAT_PER_GB, NLB_HOURLY, PUBLIC_IPV4_HOURLY
from .base import check


@check("eip-unassociated", "Unused Elastic IPs", "idle", permissions=("ec2:DescribeAddresses",))
def unassociated_eips(ctx, region):
    ec2 = ctx.client("ec2", region)
    out = []
    for a in ec2.describe_addresses().get("Addresses", []):
        if a.get("AssociationId") or a.get("InstanceId") or a.get("NetworkInterfaceId"):
            continue
        if ctx.ignored(a.get("Tags")):
            continue
        out.append(Finding(
            check="eip-unassociated", category="idle", region=region,
            resource_id=a.get("AllocationId") or a.get("PublicIp"), resource_name=name_tag(a.get("Tags")),
            summary=f"Public IP {a.get('PublicIp')} is reserved but not attached to anything.",
            recommendation="Release the Elastic IP (unless a partner has it allow-listed).",
            monthly_savings=PUBLIC_IPV4_HOURLY * HOURS_PER_MONTH, risk="low", confidence="high",
            details={"public_ip": a.get("PublicIp")},
        ))
    return out


def _nat_gateways(ctx, region):
    ec2 = ctx.client("ec2", region)
    for page in ec2.get_paginator("describe_nat_gateways").paginate(
        Filters=[{"Name": "state", "Values": ["available"]}]
    ):
        for nat in page["NatGateways"]:
            if not ctx.ignored(nat.get("Tags")):
                yield nat


def _nat_bytes(ctx, region, nat_id):
    dims = {"NatGatewayId": nat_id}
    out_dest = ctx.metric(region, "AWS/NATGateway", "BytesOutToDestination", dims, "Sum")
    out_src = ctx.metric(region, "AWS/NATGateway", "BytesOutToSource", dims, "Sum")
    return out_dest, out_src


@check("nat-idle", "Idle NAT Gateways", "network",
       permissions=("ec2:DescribeNatGateways", "cloudwatch:GetMetricStatistics"))
def idle_nat(ctx, region):
    out = []
    for nat in _nat_gateways(ctx, region):
        if days_since(nat.get("CreateTime")) < ctx.lookback_days:
            continue
        out_dest, out_src = _nat_bytes(ctx, region, nat["NatGatewayId"])
        if len(out_dest) < ctx.lookback_days - 1:
            continue
        total_gb = (sum(out_dest) + sum(out_src)) / 1e9
        if total_gb >= 1:
            continue
        out.append(Finding(
            check="nat-idle", category="network", region=region,
            resource_id=nat["NatGatewayId"], resource_name=name_tag(nat.get("Tags")),
            summary=f"NAT Gateway moved only {total_gb * 1000:.0f} MB in {ctx.lookback_days} days "
                    f"but is billed every hour.",
            recommendation="Remove it and its route, or share one NAT across non-production subnets.",
            monthly_savings=NAT_HOURLY * HOURS_PER_MONTH, risk="medium", confidence="high",
            details={"vpc_id": nat.get("VpcId"), "gb_in_window": round(total_gb, 3)},
        ))
    return out


@check("nat-no-s3-endpoint", "NAT traffic without a free S3 endpoint", "network",
       permissions=("ec2:DescribeNatGateways", "ec2:DescribeVpcEndpoints", "cloudwatch:GetMetricStatistics"))
def nat_without_s3_endpoint(ctx, region):
    ec2 = ctx.client("ec2", region)
    out = []
    checked_vpcs = {}
    for nat in _nat_gateways(ctx, region):
        vpc = nat.get("VpcId")
        if vpc not in checked_vpcs:
            eps = ec2.describe_vpc_endpoints(Filters=[
                {"Name": "vpc-id", "Values": [vpc]},
                {"Name": "service-name", "Values": [f"com.amazonaws.{region}.s3"]},
            ]).get("VpcEndpoints", [])
            checked_vpcs[vpc] = any(e.get("VpcEndpointType") == "Gateway" for e in eps)
        if checked_vpcs[vpc]:
            continue
        out_dest, out_src = _nat_bytes(ctx, region, nat["NatGatewayId"])
        if not out_dest:
            continue
        days = max(1, len(out_dest))
        monthly_gb = (sum(out_dest) + sum(out_src)) / 1e9 / days * 30
        processing = monthly_gb * NAT_PER_GB
        if processing < 20:
            continue
        out.append(Finding(
            check="nat-no-s3-endpoint", category="network", region=region,
            resource_id=nat["NatGatewayId"], resource_name=name_tag(nat.get("Tags")),
            summary=f"NAT Gateway processes ~{monthly_gb:,.0f} GB/month (~${processing:,.0f}/month in "
                    f"processing fees) and VPC {vpc} has no free S3 gateway endpoint. Any S3 "
                    f"traffic in that is paying the fee.",
            recommendation="Add S3 and DynamoDB gateway endpoints to the private route tables. They're "
                           "free and need no app changes. Use VPC Flow Logs to see how much traffic moves.",
            monthly_savings=None, risk="low", confidence="low",
            details={"vpc_id": vpc, "monthly_gb": round(monthly_gb, 1),
                     "monthly_processing_cost": round(processing, 2)},
        ))
    return out


@check("elb-idle", "Idle load balancers", "idle",
       permissions=("elasticloadbalancing:DescribeLoadBalancers", "elasticloadbalancing:DescribeTargetGroups",
                    "elasticloadbalancing:DescribeTargetHealth", "elasticloadbalancing:DescribeTags",
                    "cloudwatch:GetMetricStatistics"))
def idle_load_balancers(ctx, region):
    out = []
    elbv2 = ctx.client("elbv2", region)
    for page in elbv2.get_paginator("describe_load_balancers").paginate():
        for lb in page["LoadBalancers"]:
            lb_type = lb.get("Type")
            if lb_type not in ("application", "network"):
                continue
            arn = lb["LoadBalancerArn"]
            tags = elbv2.describe_tags(ResourceArns=[arn])["TagDescriptions"][0].get("Tags", [])
            if ctx.ignored(tags) or days_since(lb.get("CreatedTime")) < ctx.lookback_days:
                continue
            tgs = elbv2.describe_target_groups(LoadBalancerArn=arn).get("TargetGroups", [])
            targets = 0
            for tg in tgs:
                targets += len(elbv2.describe_target_health(TargetGroupArn=tg["TargetGroupArn"])
                               .get("TargetHealthDescriptions", []))
            reason = None
            if targets == 0:
                reason = "has no registered targets"
            elif lb_type == "application":
                dim = arn.split(":loadbalancer/")[-1]
                reqs = ctx.metric(region, "AWS/ApplicationELB", "RequestCount", {"LoadBalancer": dim}, "Sum")
                if len(reqs) >= ctx.lookback_days - 1 and sum(reqs) == 0:
                    reason = f"received zero requests in {ctx.lookback_days} days"
            if not reason:
                continue
            hourly = ALB_HOURLY if lb_type == "application" else NLB_HOURLY
            out.append(Finding(
                check="elb-idle", category="idle", region=region,
                resource_id=lb["LoadBalancerName"], resource_name=name_tag(tags),
                summary=f"{lb_type.title()} load balancer {reason}.",
                recommendation="Check DNS records still pointing at it, then delete it.",
                monthly_savings=hourly * HOURS_PER_MONTH, risk="low", confidence="high",
                details={"type": lb_type, "targets": targets},
            ))

    elb = ctx.client("elb", region)
    for page in elb.get_paginator("describe_load_balancers").paginate():
        for lb in page["LoadBalancerDescriptions"]:
            if lb.get("Instances"):
                continue
            if days_since(lb.get("CreatedTime")) < ctx.lookback_days:
                continue
            out.append(Finding(
                check="elb-idle", category="idle", region=region,
                resource_id=lb["LoadBalancerName"],
                summary="Classic load balancer has no instances behind it.",
                recommendation="Check DNS records still pointing at it, then delete it.",
                monthly_savings=CLB_HOURLY * HOURS_PER_MONTH, risk="low", confidence="high",
                details={"type": "classic"},
            ))
    return out
