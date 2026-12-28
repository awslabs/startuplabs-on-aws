# Unitree Go2 teleoperation over Kinesis Video Streams

Drive a [Unitree Go2](https://www.unitree.com/go2) robot dog from a terminal and watch its camera live, with the operator and the robot on different networks. Commands and video travel over an [Amazon Kinesis Video Streams WebRTC](https://docs.aws.amazon.com/kinesisvideostreams-webrtc-dg/latest/devguide/what-is-kvswebrtc.html) signaling channel. [AWS IoT Core](https://docs.aws.amazon.com/iot/latest/developerguide/what-is-aws-iot.html) gives the robot its identity and offers a second command path over MQTT.

It shows three patterns that also apply to other robots and devices:

1. **Low-latency control over WebRTC data channels.** Velocity commands use an unordered channel without retransmission, because a late command is useless. Actions and status use a reliable one.
2. **Device identity without stored AWS keys.** The robot side exchanges its X.509 certificate for 1-hour credentials at the IoT credentials provider. That role can only be the master of its own channel, and the operator role can only be a viewer.
3. **Safety rules next to the robot.** Speed limits, a 0.3 s watchdog and one operator at a time are enforced by the bridge, whatever the operator sends.

You can run it end to end **without a robot**: the `fake` backend records the calls and streams a test pattern.

> This is sample code for demonstration and learning. It is **not production-ready**. It moves a real robot: read [Robot safety](#robot-safety) first. This demo is not affiliated with Unitree Robotics.

## Architecture

![Architecture](docs/architecture/diagram.png)

| Part | Where it runs | What it does |
|---|---|---|
| `drive` | operator's computer | reads the keyboard, sends commands (KVS viewer or MQTT) |
| `watch` | operator's computer | window with the live camera (KVS viewer) |
| `bridge` | a computer next to the robot | KVS master; applies the safety rules and calls Unitree's `SportClient` |

KVS brokers the WebRTC handshake and provides STUN and TURN. After that, commands and video go directly between the two ends, or through KVS TURN when there is no direct path. The media is encrypted in transit and KVS does not store it.

More detail: [sequence diagram](docs/diagrams/seq-kvs-teleop.png) and [path of one command](docs/diagrams/flow-command-path.png). The logs of `bridge`, `drive` and `watch` carry the step numbers of the sequence diagram.

## Prerequisites

- An AWS account and credentials that can deploy with CDK (`cdk bootstrap` done in the Region)
- macOS (tested) or Linux (not tested), Python 3.12, Node.js 22 or later, [`uv`](https://docs.astral.sh/uv/) and [`just`](https://just.systems/)
- Mosquitto, only to run the tests (`brew install mosquitto`)
- For a real robot: a Unitree Go2 and its remote

The defaults are thing name `go2-lab` and Region `sa-east-1`. Change them with `GO2_THING`, `GO2_REGION` and `AWS_PROFILE`.

## Deploy

`infra/cdk.json` lists the IAM roles that may assume the operator role. The default is a role named `Admin`. **Change `operator_roles` to a role that exists in your account**, or the deployment fails.

```bash
just install          # CLI and test dependencies
just install-infra    # CDK app and CLI
just diff
just deploy           # stack go2-teleop-<thing>
just provision        # robot certificate, written to ~/.go2teleop/<thing>/ with mode 600
```

The private key exists only in that directory. If the bridge runs on another computer, copy the directory there.

## Try it without a robot

Use three terminals:

```bash
just bridge-fake both    # bridge with recorded calls and a test pattern as camera
just watch               # live video window
just drive iot           # keyboard, commands over IoT Core (or: just drive, over KVS)
```

The first WebRTC connection takes about 11 s. `just watch --relay` sends the video through KVS TURN even when a direct path exists. The AWS console has a viewer too (Kinesis Video Streams, **Signaling channels**, your channel, **Media playback viewer**); we have not tested it with this demo.

## Drive a real Go2

```bash
brew install portaudio        # Linux: sudo apt install portaudio19-dev
just install webrtc           # adds the community unitree-webrtc-sdk
export UNITREE_CONNECTION_METHOD=LocalSTA UNITREE_ROBOT_IP=<robot ip>
just bridge webrtc both
```

- **Over Wi-Fi**: the bridge and the robot must be on the same network, and that network must allow traffic between devices.
- **Over the Ethernet cable**: set the computer's adapter to `192.168.123.222/24` without a router and use `UNITREE_ROBOT_IP=192.168.123.161`. Internet stays on Wi-Fi.
- **AES key**: some firmware versions (1.1.15 and later) need `UNITREE_AES_KEY`. `just aes-key <email> <serial>` gets it from your own Unitree account.
- **macOS**: if the bridge reports `No route to host`, allow your terminal under Privacy & Security, Local Network.

There is also a `dds` backend for the Go2 EDU wired network, based on `unitree_sdk2_python`. It has no camera support and has not been tried on a robot.

### Keys

| Key | Action |
|---|---|
| arrows | walk forward, back, left and right |
| `a` / `d` | turn left / right |
| `w` / `s` | walk forward / back |
| `+` / `-` | speed, from 0.1 to 1.0 times the limit |
| `u` / `l` | stand up / lie down |
| `b` / `r` | balance stand / recovery stand after a fall |
| `1` to `5` | hello, sit (again to get up), stretch, heart, dance |
| space | stop and take a photo |
| `v` | start or stop recording video |
| `x` | stop |
| `q` | stop and quit |

Photos and videos are saved in `captures/` on the computer that runs the bridge. Git ignores that folder because the images can show people.

## Robot safety

The bridge applies these rules to every command:

- Speed is capped at 0.5 m/s forward, 0.3 m/s sideways and 0.8 rad/s (`--max-vx`, `--max-vy`, `--max-vyaw`).
- With no command for 0.3 s, or when the operator's link drops, it sends `StopMove`.
- One operator session drives at a time. Any authorized operator can stop the robot.
- It never cuts the motors, so the robot does not fall because of a remote command.

What it cannot do:

- **`x` is not an emergency stop.** Keep the Unitree remote in someone's hand and clear at least 2 m around the robot.
- **A built-in move (`1` to `5`) runs to the end.** On the Go2 we tested, the robot accepted `StopMove` during a move and finished the move anyway.
- **The bridge does not reconnect to the robot.** If that link drops, every call fails, `StopMove` included, until you restart the bridge.
- **The picture can freeze.** `watch` shows `NO VIDEO FOR n s` in red after 1 s without frames. Stop driving when you see it.

## Security

| Who | Credential | Allowed |
|---|---|---|
| Robot side | X.509 certificate, exchanged for 1-hour credentials | `ConnectAsMaster` on its own channel; publish its own status; receive its own commands |
| Operator | IAM role, assumed for 1 hour | `ConnectAsViewer` on the channel; publish commands; receive status |

- The operator cannot act as the robot, and the robot cannot act as an operator.
- Anyone who can assume the operator role can drive the robot and see its camera. Keep `operator_roles` short.
- Nothing listens on a public port. `bridge`, `drive` and `watch` only open outbound connections.
- The logs never contain credentials, signed URLs, SDP bodies or TURN passwords.
- `cdk-nag` runs on every synth. It accepts two wildcards, both limited to this robot's topics and client ids; `infra/app.py` gives the reason.

## Cost

You are responsible for the cost of the AWS services used by this demo.

For one robot driven 88 hours a month in `sa-east-1`, with every session relayed by TURN (the worst case), we estimated about 1.83 USD a month for Kinesis Video Streams. A direct connection bills no TURN minutes. Commands over IoT Core are billed per message: one hour of nonstop driving is about 150,000 messages. Check current prices for [Kinesis Video Streams](https://aws.amazon.com/kinesis/video-streams/pricing/) and [IoT Core](https://aws.amazon.com/iot-core/pricing/).

## Tests

```bash
just test           # unit and end-to-end tests: local Mosquitto, fake robot, local signaling
just test-infra     # CDK assertions and cdk-nag
just live-check     # against your deployed stack, with the fake bridge
```

## Clean up

```bash
just revoke         # detach, deactivate and delete the robot certificate
just destroy
```

Run `revoke` first: IoT Core does not delete a policy that is still attached to a certificate.
