"""Synthesize the stack and check what each identity may do on which topic."""
import json
import sys
from pathlib import Path

import aws_cdk as cdk
from aws_cdk.assertions import Template

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import build  # noqa: E402

T = "${iot:Connection.Thing.ThingName}"


def synth(thing="go2-test"):
    app = cdk.App(context={"thing": thing, "operator_roles": ["Admin"]})
    stack = build(app)
    asm = app.synth()
    return stack, Template.from_stack(stack), asm


def statements(template, rtype):
    res = template.find_resources(rtype)
    assert len(res) == 1, res
    props = next(iter(res.values()))["Properties"]
    return props


def by_action(stmts):
    out = {}
    for s in stmts:
        acts = s["Action"] if isinstance(s["Action"], list) else [s["Action"]]
        res = s["Resource"] if isinstance(s["Resource"], list) else [s["Resource"]]
        for a in acts:
            out.setdefault(a, []).extend(json.dumps(r) for r in res)
    return out


def test_robot_policy_scoped_to_its_thing():
    _, t, _ = synth()
    doc = statements(t, "AWS::IoT::Policy")["PolicyDocument"]
    acts = by_action(doc["Statement"])
    assert set(acts) == {"iot:Connect", "iot:Subscribe", "iot:Receive", "iot:Publish", "iot:AssumeRoleWithCertificate"}
    assert all(f"client/{T}" in r for r in acts["iot:Connect"])
    assert all(f"topicfilter/go2/{T}/cmd/*" in r for r in acts["iot:Subscribe"])
    assert all(f"topic/go2/{T}/cmd/*" in r for r in acts["iot:Receive"])
    assert all(f"topic/go2/{T}/status" in r for r in acts["iot:Publish"])
    connect = next(s for s in doc["Statement"] if s["Action"] == "iot:Connect")
    assert connect["Condition"] == {"Bool": {"iot:Connection.Thing.IsAttached": "true"}}


def role_statements(t, role_prefix):
    pols = t.find_resources("AWS::IAM::Policy")
    out = []
    for p in pols.values():
        roles = json.dumps(p["Properties"]["Roles"])
        if role_prefix in roles:
            out += p["Properties"]["PolicyDocument"]["Statement"]
    assert out, role_prefix
    return out


def test_operator_cannot_publish_status_or_read_commands():
    _, t, _ = synth()
    acts = by_action(role_statements(t, "OperatorRole"))
    assert set(acts) == {"iot:Connect", "iot:Publish", "iot:Subscribe", "iot:Receive",
                         "kinesisvideo:DescribeSignalingChannel", "kinesisvideo:GetSignalingChannelEndpoint",
                         "kinesisvideo:GetIceServerConfig", "kinesisvideo:ConnectAsViewer"}
    assert all("client/go2-op-*" in r for r in acts["iot:Connect"])
    assert all("topic/go2/go2-test/cmd/*" in r for r in acts["iot:Publish"])
    assert all("topicfilter/go2/go2-test/status" in r for r in acts["iot:Subscribe"])
    assert all("topic/go2/go2-test/status" in r for r in acts["iot:Receive"])
    roles = t.find_resources("AWS::IAM::Role")
    op = next(r["Properties"] for k, r in roles.items() if k.startswith("OperatorRole"))
    assert op["MaxSessionDuration"] == 3600
    trust = json.dumps(op["AssumeRolePolicyDocument"])
    assert ":role/Admin" in trust and ":root" not in trust, trust


def test_kvs_robot_is_master_only_and_bound_to_its_thing():
    _, t, _ = synth()
    t.has_resource_properties("AWS::KinesisVideo::SignalingChannel", {"Name": "go2-teleop-go2-test", "Type": "SINGLE_MASTER"})
    stmts = role_statements(t, "RobotKvsRole")
    acts = by_action(stmts)
    assert set(acts) == {"kinesisvideo:DescribeSignalingChannel", "kinesisvideo:GetSignalingChannelEndpoint",
                         "kinesisvideo:GetIceServerConfig", "kinesisvideo:ConnectAsMaster"}
    assert all(s["Condition"] == {"StringEquals": {"credentials-iot:ThingName": "go2-test"}} for s in stmts)
    assert all("Channel" in json.dumps(s["Resource"]) and "*" not in json.dumps(s["Resource"]) for s in stmts)
    roles = t.find_resources("AWS::IAM::Role")
    rk = next(r["Properties"] for k, r in roles.items() if k.startswith("RobotKvsRole"))
    assert "credentials.iot.amazonaws.com" in json.dumps(rk["AssumeRolePolicyDocument"])
    t.has_resource_properties("AWS::IoT::RoleAlias", {"RoleAlias": "go2-teleop-go2-test-robot", "CredentialDurationSeconds": 3600})


def test_operator_cannot_be_master():
    _, t, _ = synth()
    assert "kinesisvideo:ConnectAsMaster" not in by_action(role_statements(t, "OperatorRole"))


def test_thing_and_outputs():
    _, t, _ = synth("go2-lab")
    t.has_resource_properties("AWS::IoT::Thing", {"ThingName": "go2-lab"})
    outs = t.find_outputs("*")
    assert {"ThingName", "RobotPolicyName", "OperatorRoleArn", "SignalingChannelArn", "RobotRoleAliasName"} <= set(outs)


def test_cdk_nag_clean():
    stack, _, asm = synth()
    errors = [m for m in asm.get_stack_artifact(stack.artifact_id).messages if m.level == "error"]
    assert not errors, [m.entry.data for m in errors]
