"""Entry point behind infra/app.py: parse context, build the stack, synthesize.

No App-level ``Tags.of(app)`` for ``dbops:*`` tags: only the test databases may carry ``dbops:managed`` and
``dbops:simulation``. The stack itself is tagged ``app=dbops-loadsim``.
"""

from __future__ import annotations

import sys

import aws_cdk as cdk
from aws_cdk import cx_api

from .context import LoadsimContext

STACK_ID = "DbOpsLoadsim"


def build_stack(app: cdk.App, ctx: LoadsimContext) -> cdk.Stack:
    from .stack import LoadsimStack

    return LoadsimStack(app, STACK_ID, ctx=ctx)


def main(argv: list[str] | None = None, *, app: cdk.App | None = None) -> cx_api.CloudAssembly:
    app = app or cdk.App()
    try:
        build_stack(app, LoadsimContext.from_app(app))
    except ValueError as exc:
        print(f"DbOps loadsim CDK app: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    return app.synth()
