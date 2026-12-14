"""Build the stack from fake context and read the synthesized template."""

from __future__ import annotations

import json
from typing import Any

from aws_cdk.assertions import Template
from infra_fakes import make_app
from loadsim_infra.context import LoadsimContext
from loadsim_infra.stack import LoadsimStack


def build(repo_root=None, **overrides) -> tuple[LoadsimStack, Template]:
    app = make_app(**overrides)
    stack = LoadsimStack(app, "DbOpsLoadsim", ctx=LoadsimContext.from_app(app), repo_root=repo_root)
    return stack, Template.from_stack(stack)


def render(value: Any) -> str:
    """Flatten a CloudFormation string expression: Fn::Join parts joined, Ref/GetAtt shown as <token>."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        if "Fn::Join" in value:
            sep, parts = value["Fn::Join"]
            return sep.join(render(p) for p in parts)
        return "<token>"
    raise TypeError(f"unexpected {value!r}")


def resources(t: Template, kind: str) -> dict[str, dict]:
    return t.find_resources(kind)


def secret_named(t: Template, name: str) -> dict:
    for res in resources(t, "AWS::SecretsManager::Secret").values():
        if res["Properties"].get("Name") == name:
            return res
    raise AssertionError(f"no secret named {name}")


def secret_json(t: Template, name: str) -> dict:
    return json.loads(render(secret_named(t, name)["Properties"]["SecretString"]))


def tags(res: dict) -> dict[str, str]:
    return {tag["Key"]: tag["Value"] for tag in res["Properties"].get("Tags", [])}
