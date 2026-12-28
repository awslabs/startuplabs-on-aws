"""AWS side of go2-teleop.

Commands go over a KVS WebRTC signaling channel (data channels); AWS IoT Core keeps the
robot's identity and a fallback MQTT path.

Robot (X.509 certificate attached to the thing):
  MQTT: connect as client id = thing name (only while attached); subscribe/receive
        go2/<thing>/cmd/*; publish go2/<thing>/status.
  KVS:  exchange the certificate for 1 h credentials of RobotKvsRole through the IoT
        credentials provider (role alias); that role may only ConnectAsMaster on this
        channel, and only for this thing (credentials-iot:ThingName).
Operator (IAM role, assumable only by the named roles of this account):
  KVS:  ConnectAsViewer on this channel.
  MQTT: connect as go2-op-*; publish go2/<thing>/cmd/*; subscribe/receive go2/<thing>/status.
Neither side can act as the other.
"""

from __future__ import annotations

from typing import Sequence

from aws_cdk import CfnOutput, Duration, Stack
from aws_cdk import aws_iam as iam
from aws_cdk import aws_iot as iot
from aws_cdk import aws_kinesisvideo as kvs
from constructs import Construct

KVS_COMMON = ["kinesisvideo:DescribeSignalingChannel", "kinesisvideo:GetSignalingChannelEndpoint",
              "kinesisvideo:GetIceServerConfig"]


class Go2TeleopStack(Stack):
    def __init__(self, scope: Construct, cid: str, *, thing: str, operator_roles: Sequence[str], **kw) -> None:
        super().__init__(scope, cid, **kw)
        arn = f"arn:{self.partition}:iot:{self.region}:{self.account}"
        thing_var = "${iot:Connection.Thing.ThingName}"

        # L1 on purpose: aws-cdk-lib has no L2 for IoT things, IoT policies, role aliases or
        # KVS signaling channels.
        iot.CfnThing(self, "Thing", thing_name=thing)

        channel = kvs.CfnSignalingChannel(
            self, "Channel", name=f"go2-teleop-{thing}", type="SINGLE_MASTER", message_ttl_seconds=60)

        robot_kvs = iam.Role(
            self, "RobotKvsRole",
            role_name=f"go2-teleop-{thing}-robot-kvs",
            description=f"KVS master for the Go2 {thing}, assumed through the IoT credentials provider",
            assumed_by=iam.ServicePrincipal("credentials.iot.amazonaws.com"),
            max_session_duration=Duration.hours(1),
        )
        robot_kvs.add_to_policy(iam.PolicyStatement(
            actions=[*KVS_COMMON, "kinesisvideo:ConnectAsMaster"], resources=[channel.attr_arn],
            conditions={"StringEquals": {"credentials-iot:ThingName": thing}}))

        role_alias = iot.CfnRoleAlias(
            self, "RobotRoleAlias", role_alias=f"go2-teleop-{thing}-robot", role_arn=robot_kvs.role_arn,
            credential_duration_seconds=3600)

        robot_policy = iot.CfnPolicy(
            self, "RobotPolicy",
            policy_name=f"go2-teleop-{thing}-robot",
            policy_document={
                "Version": "2012-10-17",
                "Statement": [
                    {"Effect": "Allow", "Action": "iot:Connect", "Resource": f"{arn}:client/{thing_var}",
                     "Condition": {"Bool": {"iot:Connection.Thing.IsAttached": "true"}}},
                    {"Effect": "Allow", "Action": "iot:Subscribe",
                     "Resource": f"{arn}:topicfilter/go2/{thing_var}/cmd/*"},
                    {"Effect": "Allow", "Action": "iot:Receive", "Resource": f"{arn}:topic/go2/{thing_var}/cmd/*"},
                    {"Effect": "Allow", "Action": "iot:Publish", "Resource": f"{arn}:topic/go2/{thing_var}/status"},
                    {"Effect": "Allow", "Action": "iot:AssumeRoleWithCertificate",
                     "Resource": role_alias.attr_role_alias_arn},
                ],
            },
        )

        if not operator_roles:
            raise ValueError("operator_roles is empty: name at least one IAM role allowed to drive")
        operator = iam.Role(
            self, "OperatorRole",
            role_name=f"go2-teleop-{thing}-operator",
            description=f"Drive the Go2 {thing} (KVS viewer, IoT Core fallback)",
            assumed_by=iam.CompositePrincipal(*[
                iam.ArnPrincipal(f"arn:{self.partition}:iam::{self.account}:role/{r}") for r in operator_roles]),
            max_session_duration=Duration.hours(1),
        )
        operator.add_to_policy(iam.PolicyStatement(
            actions=[*KVS_COMMON, "kinesisvideo:ConnectAsViewer"], resources=[channel.attr_arn]))
        operator.add_to_policy(iam.PolicyStatement(
            actions=["iot:Connect"], resources=[f"{arn}:client/go2-op-*"]))
        operator.add_to_policy(iam.PolicyStatement(
            actions=["iot:Publish"], resources=[f"{arn}:topic/go2/{thing}/cmd/*"]))
        operator.add_to_policy(iam.PolicyStatement(
            actions=["iot:Subscribe"], resources=[f"{arn}:topicfilter/go2/{thing}/status"]))
        operator.add_to_policy(iam.PolicyStatement(
            actions=["iot:Receive"], resources=[f"{arn}:topic/go2/{thing}/status"]))

        CfnOutput(self, "ThingName", value=thing)
        CfnOutput(self, "RobotPolicyName", value=robot_policy.policy_name)
        CfnOutput(self, "OperatorRoleArn", value=operator.role_arn)
        CfnOutput(self, "SignalingChannelArn", value=channel.attr_arn)
        CfnOutput(self, "RobotRoleAliasName", value=role_alias.role_alias)
        self.operator = operator
