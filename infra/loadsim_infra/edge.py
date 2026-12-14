"""The shareable HTTPS link: CloudFront in front of the private host, through a CloudFront VPC origin.

People without AWS accounts open ``https://<id>.cloudfront.net`` and sign in with the UI's own password. Nothing is
cached (Streamlit is all dynamic, over a WebSocket). An optional WAF rate limit needs a CLOUDFRONT-scope web ACL,
which AWS only creates in us-east-1, so ``wafRateLimit=true`` is refused elsewhere (context.py).
"""

from __future__ import annotations

import aws_cdk as cdk
from aws_cdk import aws_cloudfront as cloudfront
from aws_cdk import aws_cloudfront_origins as origins
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_wafv2 as wafv2
from constructs import Construct

from .context import LoadsimContext
from .host import UI_PORT

WAF_RATE_LIMIT = 2000   # requests per IP per 5 minutes
READ_TIMEOUT = cdk.Duration.seconds(60)   # the most CloudFront allows without a quota increase


class UiDistribution(Construct):
    """Exposes ``distribution`` and ``web_acl`` (None unless wafRateLimit)."""

    def __init__(self, scope: Construct, construct_id: str, *, ctx: LoadsimContext, host: ec2.Instance) -> None:
        super().__init__(scope, construct_id)
        origin = origins.VpcOrigin.with_ec2_instance(
            host, http_port=UI_PORT, protocol_policy=cloudfront.OriginProtocolPolicy.HTTP_ONLY,
            vpc_origin_name="dbops-loadsim-ui", read_timeout=READ_TIMEOUT)

        self.web_acl = self._web_acl() if ctx.waf_rate_limit else None
        self.distribution = cloudfront.Distribution(
            self, "Distribution",
            comment="DB Ops load simulator UI",
            default_behavior=cloudfront.BehaviorOptions(
                origin=origin,
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                cache_policy=cloudfront.CachePolicy.CACHING_DISABLED,
                origin_request_policy=cloudfront.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
                allowed_methods=cloudfront.AllowedMethods.ALLOW_ALL,
            ),
            price_class=cloudfront.PriceClass.PRICE_CLASS_100,
            enable_ipv6=True,
            web_acl_id=self.web_acl.attr_arn if self.web_acl else None,
        )

    def _web_acl(self) -> wafv2.CfnWebACL:
        visibility = wafv2.CfnWebACL.VisibilityConfigProperty(
            cloud_watch_metrics_enabled=True, sampled_requests_enabled=True, metric_name="dbops-loadsim-ui")
        return wafv2.CfnWebACL(
            self, "WebAcl", scope="CLOUDFRONT", name="dbops-loadsim-ui",
            default_action=wafv2.CfnWebACL.DefaultActionProperty(allow={}),
            visibility_config=visibility,
            rules=[wafv2.CfnWebACL.RuleProperty(
                name="RateLimitPerIp", priority=0,
                action=wafv2.CfnWebACL.RuleActionProperty(block={}),
                statement=wafv2.CfnWebACL.StatementProperty(rate_based_statement=wafv2.CfnWebACL.RateBasedStatementProperty(
                    limit=WAF_RATE_LIMIT, aggregate_key_type="IP")),
                visibility_config=wafv2.CfnWebACL.VisibilityConfigProperty(
                    cloud_watch_metrics_enabled=True, sampled_requests_enabled=True, metric_name="rate-limit-per-ip"),
            )],
        )
