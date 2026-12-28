#!/usr/bin/env python3
"""cdk deploy -c thing=go2-lab   (stack go2-teleop-<thing>)"""
import os
import re

import aws_cdk as cdk
from cdk_nag import AwsSolutionsChecks

from stack import Go2TeleopStack


def build(app: cdk.App) -> Go2TeleopStack:
    thing = app.node.try_get_context("thing") or "go2-lab"
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", thing):
        raise SystemExit(f"bad thing name {thing!r}")
    region = app.node.try_get_context("region") or "sa-east-1"
    env = cdk.Environment(account=os.environ.get("CDK_DEFAULT_ACCOUNT"), region=region)
    operator_roles = app.node.try_get_context("operator_roles") or []
    if isinstance(operator_roles, str):
        operator_roles = [r for r in operator_roles.split(",") if r]
    stack = Go2TeleopStack(app, f"go2-teleop-{thing}", thing=thing, env=env, operator_roles=operator_roles,
                           description=f"go2-teleop: AWS IoT Core link for the Unitree Go2 {thing}")
    for k, v in (("Project", "go2-teleop"), ("Environment", "dev"), ("ManagedBy", "CDK")):
        cdk.Tags.of(stack).add(k, v)
    # Granular: only these two wildcards are accepted; any new one still fails synth.
    why = ("Scoped to this one robot's command topics and to operator client ids; each CLI run "
           "picks a random session suffix (go2-op-<session>, go2/<thing>/cmd/<session>), so no fixed ARN exists.")
    def part(value: str, token: str) -> str:
        return token if cdk.Token.is_unresolved(value) else value
    base = (f"arn:<AWS::Partition>:iot:{part(stack.region, '<AWS::Region>')}:"
            f"{part(stack.account, '<AWS::AccountId>')}")
    cdk.Validations.of(stack.operator).acknowledge(*[
        cdk.Acknowledgment(id=f"AwsSolutions::AwsSolutions-IAM5[Resource::{base}:{r}]", reason=why)
        for r in ("client/go2-op-*", f"topic/go2/{thing}/cmd/*")
    ])
    cdk.Validations.of(app).add_plugins(AwsSolutionsChecks(app, verbose=True))
    return stack


if __name__ == "__main__":
    app = cdk.App()
    build(app)
    app.synth()
