"""CloudFront in front of the private host, the optional WAF, and the stack outputs."""

from __future__ import annotations

import json

import pytest
from loadsim_infra.context import LoadsimContext
from infra_fakes import make_app
from stack_helpers import build, resources

CACHING_DISABLED = "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"
ALL_VIEWER_EXCEPT_HOST_HEADER = "b689b0a8-53d0-40ab-baf2-68738e2966ac"


@pytest.fixture(scope="module")
def synth():
    return build()


def _dist(t):
    (res,) = resources(t, "AWS::CloudFront::Distribution").values()
    return res["Properties"]["DistributionConfig"]


def test_distribution_vpc_origin_to_host_8501(synth):
    _, t = synth
    (vo,) = resources(t, "AWS::CloudFront::VpcOrigin").values()
    cfg = vo["Properties"]["VpcOriginEndpointConfig"]
    assert cfg["HTTPPort"] == 8501 and cfg["OriginProtocolPolicy"] == "http-only"
    instance_id = next(iter(resources(t, "AWS::EC2::Instance")))
    assert instance_id in json.dumps(cfg["Arn"])


def test_distribution_behaviour(synth):
    _, t = synth
    d = _dist(t)
    b = d["DefaultCacheBehavior"]
    assert b["ViewerProtocolPolicy"] == "redirect-to-https"
    assert b["CachePolicyId"] == CACHING_DISABLED
    assert b["OriginRequestPolicyId"] == ALL_VIEWER_EXCEPT_HOST_HEADER
    assert sorted(b["AllowedMethods"]) == sorted(["GET", "HEAD", "OPTIONS", "PUT", "PATCH", "POST", "DELETE"])
    assert d["PriceClass"] == "PriceClass_100" and d["IPV6Enabled"] is True and d["Enabled"] is True


def test_no_waf_by_default(synth):
    _, t = synth
    assert resources(t, "AWS::WAFv2::WebACL") == {}
    assert "WebACLId" not in _dist(t)


def test_waf_requires_us_east_1():
    with pytest.raises(ValueError, match="us-east-1"):
        LoadsimContext.from_app(make_app(wafRateLimit="true"))


def test_waf_in_us_east_1():
    _, t = build(region="us-east-1", wafRateLimit="true")
    (acl,) = resources(t, "AWS::WAFv2::WebACL").values()
    p = acl["Properties"]
    assert p["Scope"] == "CLOUDFRONT"
    (rule,) = p["Rules"]
    assert rule["Statement"]["RateBasedStatement"] == {"Limit": 2000, "AggregateKeyType": "IP"}
    acl_id = next(iter(resources(t, "AWS::WAFv2::WebACL")))
    assert acl_id in json.dumps(_dist(t)["WebACLId"])


def test_outputs(synth):
    _, t = synth
    outputs = t.to_json()["Outputs"]
    for name in ("UiUrl", "RdsEndpoint", "RdsInstanceId", "EnvironmentSecretName", "UiSecretName", "HostInstanceId"):
        assert name in outputs, name
    assert "https://" in json.dumps(outputs["UiUrl"]["Value"])
