"""Commands over a Kinesis Video Streams WebRTC signaling channel.

The bridge connects to the channel as MASTER, each `drive` as a VIEWER. KVS only brokers
the WebRTC handshake (SDP offer/answer, ICE candidates) and hands out TURN servers; the
commands then flow peer to peer, or through KVS TURN when no direct path exists, on two
WebRTC data channels opened by the viewer:

  cmd   unordered, no retransmits: speed commands at 20 Hz (a late one is useless)
  ctl   reliable, ordered: actions (stop, stand_up, ...) from the viewer, status from the robot

A viewer that asks for video (`watch`) also gets the robot's camera, live. It is encrypted between
the two ends (DTLS-SRTP) and not stored. It never sends commands, so it never holds the controls.

Who may connect: the robot gets short-lived AWS credentials from its X.509 certificate
through the AWS IoT credentials provider (role alias), allowed only ConnectAsMaster on this
channel; the operator role is allowed only ConnectAsViewer. See infra/stack.py.

Wire format of the signaling WebSocket, from the official KVS WebRTC JS SDK: JSON
{action, messagePayload (base64 of JSON), recipientClientId?, correlationId?} out,
{messageType, messagePayload, senderClientId?, statusResponse?} in.
"""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import hashlib
import hmac
import json
import logging
import re
import ssl
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional

import boto3
from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCRtpReceiver, RTCSessionDescription
from aiortc.mediastreams import MediaStreamError
from aiortc.rtcconfiguration import RTCIceTransportPolicy
from aiortc.sdp import candidate_from_sdp

from . import protocol
from .live import LiveTrack
from .steps import ms, step

log = logging.getLogger(__name__)
SERVICE = "kinesisvideo"


@dataclass(frozen=True)
class Creds:
    access_key: str
    secret_key: str
    token: Optional[str]


# -- credentials -------------------------------------------------------------------------------
class IotCredentials:
    """Temporary AWS credentials for the robot, from its certificate (IoT credentials provider)."""

    def __init__(self, endpoint: str, role_alias: str, thing: str, cert: str, key: str, ca: str) -> None:
        self.url = f"https://{endpoint}/role-aliases/{urllib.parse.quote(role_alias)}/credentials"
        self.thing = thing
        self._ctx = ssl.create_default_context(cafile=ca)
        self._ctx.load_cert_chain(cert, key)
        self._creds: Optional[Creds] = None
        self._expires = 0.0
        self._lock = threading.Lock()

    def get(self) -> Creds:
        with self._lock:
            if self._creds is None or time.time() > self._expires - 300:
                step(2, "GET %s (mTLS, thing %s)", urllib.parse.urlsplit(self.url).path, self.thing)
                t0 = time.monotonic()
                req = urllib.request.Request(self.url, headers={"x-amzn-iot-thingname": self.thing})
                with urllib.request.urlopen(req, context=self._ctx, timeout=10) as r:  # nosec B310 (always https, see self.url)
                    c = json.loads(r.read())["credentials"]
                self._creds = Creds(c["accessKeyId"], c["secretAccessKey"], c["sessionToken"])
                exp = dt.datetime.strptime(c["expiration"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
                self._expires = exp.timestamp()
                step(3, "temporary credentials, valid for %.0f min (%s)", (self._expires - time.time()) / 60, ms(t0))
            return self._creds


class SessionCredentials:
    """Wraps anything with get_credentials() (a boto3 session, or AssumedRole in __main__)."""

    def __init__(self, session) -> None:
        self._session = session

    def get(self) -> Creds:
        f = self._session.get_credentials().get_frozen_credentials()
        return Creds(f.access_key, f.secret_key, f.token)


# -- SigV4 presigned WebSocket URL ---------------------------------------------------------------
def _q(s: str) -> str:
    return urllib.parse.quote(s, safe="-_.~")


def presign_wss(endpoint: str, region: str, creds: Creds, params: Dict[str, str],
                now: Optional[dt.datetime] = None) -> str:
    """SigV4 query signing for the signaling WebSocket. The session token is part of the
    canonical request (KVS requires it there), as in the official JS SDK."""
    if not endpoint.startswith("wss://") or "?" in endpoint:
        raise ValueError(f"not a bare wss:// endpoint: {endpoint}")
    rest = endpoint[len("wss://"):]
    host, _, path = rest.partition("/")
    path = "/" + path
    now = now or dt.datetime.now(dt.timezone.utc)
    amz_date, date = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    scope = f"{date}/{region}/{SERVICE}/aws4_request"
    q = dict(params)
    q.update({"X-Amz-Algorithm": "AWS4-HMAC-SHA256", "X-Amz-Credential": f"{creds.access_key}/{scope}",
              "X-Amz-Date": amz_date, "X-Amz-Expires": "299", "X-Amz-SignedHeaders": "host"})
    if creds.token:
        q["X-Amz-Security-Token"] = creds.token
    query = "&".join(f"{_q(k)}={_q(v)}" for k, v in sorted(q.items()))
    canonical = "\n".join(["GET", path, query, f"host:{host}\n", "host", hashlib.sha256(b"").hexdigest()])
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])

    def h(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode(), hashlib.sha256).digest()
    k = h(h(h(h(("AWS4" + creds.secret_key).encode(), date), region), SERVICE), "aws4_request")
    sig = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    return f"wss://{host}{path}?{query}&X-Amz-Signature={sig}"


# -- channel endpoints and ICE servers ------------------------------------------------------------
@dataclass
class Channel:
    arn: str
    region: str
    wss: str
    https: str


def resolve(channel_arn: str, region: str, creds: Creds, role: str) -> Channel:
    kw = dict(region_name=region, aws_access_key_id=creds.access_key, aws_secret_access_key=creds.secret_key,
              aws_session_token=creds.token)
    kv = boto3.client("kinesisvideo", **kw)
    eps = kv.get_signaling_channel_endpoint(
        ChannelARN=channel_arn,
        SingleMasterChannelEndpointConfiguration={"Protocols": ["WSS", "HTTPS"], "Role": role})["ResourceEndpointList"]
    by = {e["Protocol"]: e["ResourceEndpoint"] for e in eps}
    return Channel(channel_arn, region, by["WSS"], by["HTTPS"])


def ice_servers(ch: Channel, creds: Creds, client_id: Optional[str]) -> List[RTCIceServer]:
    sig = boto3.client("kinesis-video-signaling", region_name=ch.region, endpoint_url=ch.https,
                       aws_access_key_id=creds.access_key, aws_secret_access_key=creds.secret_key,
                       aws_session_token=creds.token)
    kw = {"ChannelARN": ch.arn}
    if client_id:
        kw["ClientId"] = client_id
    servers = [RTCIceServer(urls=f"stun:stun.kinesisvideo.{ch.region}.amazonaws.com:443")]
    for s in sig.get_ice_server_config(**kw)["IceServerList"]:
        # aiortc uses the first TURN url it sees; plain turn over UDP first, then TLS/TCP
        uris = sorted(s["Uris"], key=lambda u: (u.startswith("turns:"), "transport=tcp" in u))
        servers.append(RTCIceServer(urls=uris, username=s["Username"], credential=s["Password"]))
    return servers


def _ice_summary(servers: List[RTCIceServer]) -> str:
    turn = sum(len(s.urls) for s in servers if s.username)
    return f"1 STUN server, {turn} TURN URIs"


def _candidates(sdp: str) -> str:
    """'host 2, srflx 1, relay 2': how many ICE candidates of each type an SDP carries."""
    kinds = re.findall(r"^a=candidate:.* typ (\w+)", sdp, re.M)
    return ", ".join(f"{k} {kinds.count(k)}" for k in dict.fromkeys(kinds)) or "none"


def _path(pc: RTCPeerConnection) -> str:
    """Which way the data flows. aiortc has no public API for the selected pair."""
    try:
        pair = next(iter(pc.sctp.transport.transport._connection._nominated.values()))
        kinds = (pair.local_candidate.type, pair.remote_candidate.type)
    except Exception:
        return "path unknown"
    return f"{'relayed by KVS TURN' if 'relay' in kinds else 'direct UDP'} (local {kinds[0]}, remote {kinds[1]})"


def _log_state(pc: RTCPeerConnection, who: str = "") -> None:
    state = pc.connectionState
    if state in ("connecting", "connected"):
        step(18, "%s%s%s", who, state, f", {_path(pc)}" if state == "connected" else "")
    else:                                    # the link going away is not a step of the diagram
        log.log(logging.INFO if state == "closed" else logging.WARNING, "%speer connection %s", who, state)


def _enc(obj: dict) -> str:
    return base64.b64encode(json.dumps(obj).encode()).decode()


def _dec(s: str) -> dict:
    return json.loads(base64.b64decode(s))


async def _add_candidate(pc: RTCPeerConnection, c: dict) -> None:
    line = c.get("candidate") or ""
    if not line:
        return
    cand = candidate_from_sdp(line.split(":", 1)[1] if line.startswith("candidate:") else line)
    cand.sdpMid = c.get("sdpMid")
    cand.sdpMLineIndex = c.get("sdpMLineIndex")
    await pc.addIceCandidate(cand)


class _LoopThread:
    def __init__(self, name: str) -> None:
        self.loop = asyncio.new_event_loop()
        self._t = threading.Thread(target=self.loop.run_forever, name=name, daemon=True)
        self._t.start()

    def run(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def stop(self) -> None:
        if not self._t.is_alive():
            return

        async def cancel_all() -> None:
            tasks = asyncio.all_tasks() - {asyncio.current_task()}
            for t in tasks:
                t.cancel()
            await asyncio.wait(tasks, timeout=2) if tasks else None
        try:
            self.run(cancel_all()).result(3)
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._t.join(timeout=5)


# -- master (robot side) ---------------------------------------------------------------------------
class KvsMaster:
    """Answers every viewer, feeds their data channel messages to Bridge.handle, sends status."""

    def __init__(self, bridge, channel_arn: str, region: str, creds, status: Callable[[], dict]) -> None:
        self.bridge = bridge
        self.thing = bridge.thing
        self.channel_arn = channel_arn
        self.region = region
        self.creds = creds
        self.status = status
        self.connected = threading.Event()
        self.last_error: Optional[str] = None
        self.viewers: Dict[str, RTCPeerConnection] = {}
        self._pending: Dict[str, list] = {}
        self._stop = False
        self._lt = _LoopThread("go2-kvs-master")
        self._task = self._lt.run(self._run())

    async def _run(self) -> None:
        from websockets.asyncio.client import connect
        delay = 1.0
        while not self._stop:
            try:
                c = self.creds.get()
                t0 = time.monotonic()
                step(4, "GetSignalingChannelEndpoint(MASTER), GetIceServerConfig")
                ch = resolve(self.channel_arn, self.region, c, "MASTER")
                self._ice = ice_servers(ch, c, None)
                step(5, "wss and https endpoints, %s (%s)", _ice_summary(self._ice), ms(t0))
                url = presign_wss(ch.wss, self.region, c, {"X-Amz-ChannelARN": ch.arn})
                t0 = time.monotonic()
                step(6, "ConnectAsMaster: opening the signaling wss")
                async with connect(url, max_size=2**20) as ws:
                    self._ws = ws
                    self.connected.set()
                    self.last_error = None
                    delay = 1.0
                    step(6, "ConnectAsMaster: open (%s), waiting for operators", ms(t0))
                    async for raw in ws:
                        await self._on_signal(raw)
            except Exception as e:  # reconnect whatever happened; viewers keep their peer links
                self.last_error = f"signaling: {e}"
                log.warning(self.last_error)
            self.connected.clear()
            if not self._stop:
                log.info("signaling closed, reconnecting in %.0f s", delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)

    async def _on_signal(self, raw) -> None:
        if not raw:
            return
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        kind, sender = msg.get("messageType"), msg.get("senderClientId")
        if kind == "GO_AWAY":
            await self._ws.close()
            return
        if kind == "STATUS_RESPONSE" or not msg.get("messagePayload") or not sender:
            if msg.get("statusResponse"):
                log.warning("signaling status: %s", msg["statusResponse"])
            return
        payload = _dec(msg["messagePayload"])
        if kind == "SDP_OFFER":
            await self._answer(sender, payload)
        elif kind == "ICE_CANDIDATE":
            pc = self.viewers.get(sender)
            if pc is None or pc.remoteDescription is None:
                self._pending.setdefault(sender, []).append(payload)
            else:
                await _add_candidate(pc, payload)

    async def _answer(self, viewer: str, offer: dict) -> None:
        try:
            protocol.check_session(viewer)
        except ValueError:
            log.warning("refusing viewer with an unusable client id %r", viewer)
            return
        step(14, "SDP_OFFER from %s (candidates: %s)", viewer, _candidates(offer.get("sdp", "")))
        t0 = time.monotonic()
        old = self.viewers.pop(viewer, None)
        if old:
            await old.close()
        pc = RTCPeerConnection(RTCConfiguration(iceServers=self._ice))
        self.viewers[viewer] = pc
        topic = protocol.cmd_topic(self.thing, viewer)
        video: List[LiveTrack] = []

        @pc.on("datachannel")
        def on_channel(channel) -> None:
            @channel.on("message")
            def on_message(m) -> None:
                self.bridge.handle(topic, m.encode() if isinstance(m, str) else bytes(m))
            if channel.label == "ctl":
                asyncio.ensure_future(self._status_loop(viewer, pc, channel))

        @pc.on("connectionstatechange")
        async def on_state() -> None:
            _log_state(pc, f"{viewer}: ")
            if pc.connectionState in ("failed", "closed", "disconnected"):
                self.bridge.session_lost(viewer)
            if pc.connectionState in ("failed", "closed"):
                while video:
                    video.pop().stop()
                    log.info("live video to %s ended", viewer)
            if pc.connectionState in ("failed", "closed") and self.viewers.get(viewer) is pc:
                del self.viewers[viewer]
                await pc.close()

        step(15, "new peer connection for %s, gathering ICE candidates", viewer)
        await pc.setRemoteDescription(RTCSessionDescription(sdp=offer["sdp"], type=offer["type"]))
        if any(t.kind == "video" for t in pc.getTransceivers()):
            self._add_video(viewer, pc, video)
        for c in self._pending.pop(viewer, []):
            await _add_candidate(pc, c)
        await pc.setLocalDescription(await pc.createAnswer())   # aiortc gathers all candidates here
        d = pc.localDescription
        step(15, "answer ready (candidates: %s; %s)", _candidates(d.sdp), ms(t0))
        await self._ws.send(json.dumps({"action": "SDP_ANSWER", "recipientClientId": viewer,
                                        "messagePayload": _enc({"type": d.type, "sdp": d.sdp})}))
        step(16, "SDP_ANSWER to %s", viewer)

    def _add_video(self, viewer: str, pc: RTCPeerConnection, video: List[LiveTrack]) -> None:
        if self.bridge.camera is None:
            log.warning("%s asked for video, but this backend has no camera", viewer)
            return
        try:
            track = LiveTrack(self.bridge.camera)
        except Exception as e:                       # the viewer still gets the status
            log.warning("no live video for %s: %s: %s", viewer, type(e).__name__, e)
            return
        video.append(track)
        pc.addTrack(track)
        log.info("live video to %s", viewer)

    async def _status_loop(self, viewer: str, pc: RTCPeerConnection, ch) -> None:
        first = True
        while self.viewers.get(viewer) is pc and pc.connectionState not in ("failed", "closed"):
            if ch.readyState == "open":
                try:
                    ch.send(json.dumps(self.status()))
                    step(19, "ctl: status to %s%s", viewer, ", then one every 1 s" if first else "",
                         level=logging.INFO if first else logging.DEBUG)
                    first = False
                except Exception as e:
                    log.debug("status to %s failed: %s", viewer, e)
            await asyncio.sleep(1.0)

    def stop(self) -> None:
        self._stop = True

        async def close_all():
            for pc in list(self.viewers.values()):
                await pc.close()
            ws = getattr(self, "_ws", None)
            if ws is not None:
                await ws.close()
        try:
            self._lt.run(close_all()).result(5)
        except Exception:
            pass
        self._lt.stop()


# -- viewer (operator side), same interface as transport.Link -------------------------------------
class KvsViewer:
    def __init__(self, channel_arn: str, region: str, creds, client_id: str,
                 on_message: Callable[[str, bytes], None], on_frame: Optional[Callable[[object], None]] = None,
                 relay: bool = False) -> None:
        """on_frame: ask for the robot's video and call back with each frame.
        relay: connect only through KVS TURN, never directly."""
        self._on_frame = on_frame
        self._policy = RTCIceTransportPolicy.RELAY if relay else RTCIceTransportPolicy.ALL
        self.channel_arn = channel_arn
        self.region = region
        self.creds = creds
        self.client_id = protocol.check_session(client_id)
        self._on_message = on_message
        self.connected = threading.Event()
        self.last_error: Optional[str] = "connecting"
        self._cmd = self._ctl = None
        self._pc: Optional[RTCPeerConnection] = None
        self._stop = False
        self._lt = _LoopThread("go2-kvs-viewer")
        self._task = self._lt.run(self._run())

    async def _run(self) -> None:
        delay = 1.0
        while not self._stop:
            try:
                await self._session()
                delay = 1.0
            except Exception as e:
                self.last_error = f"{type(e).__name__}: {e}"
                if not self._stop:
                    log.warning("viewer session ended: %s", self.last_error)
            self.connected.clear()
            if self._pc is not None:
                await self._pc.close()
                self._pc = None
            if not self._stop:
                await asyncio.sleep(delay)
                delay = min(delay * 2, 15.0)

    async def _session(self) -> None:
        from websockets.asyncio.client import connect
        c = self.creds.get()
        t0 = t_start = time.monotonic()
        step(10, "GetSignalingChannelEndpoint(VIEWER), GetIceServerConfig")
        ch = resolve(self.channel_arn, self.region, c, "VIEWER")
        ice = ice_servers(ch, c, self.client_id)
        step(10, "wss and https endpoints, %s (%s)", _ice_summary(ice), ms(t0))
        pc = RTCPeerConnection(RTCConfiguration(iceServers=ice, iceTransportPolicy=self._policy))
        self._pc = pc
        if self._on_frame:
            codecs = RTCRtpReceiver.getCapabilities("video").codecs
            pc.addTransceiver("video", direction="recvonly").setCodecPreferences(
                [c for c in codecs if c.mimeType.lower() in ("video/h264", "video/rtx")])

        @pc.on("track")
        def on_track(track) -> None:
            asyncio.ensure_future(self._frames(track))

        self._cmd = pc.createDataChannel("cmd", ordered=False, maxRetransmits=0)
        self._ctl = pc.createDataChannel("ctl")
        done = asyncio.get_running_loop().create_future()

        @self._ctl.on("open")
        def on_open() -> None:
            self.last_error = None
            self.connected.set()
            step(18, "data channels open, ready to drive (%s since step 10)", ms(t_start))

        got_status = False

        @self._ctl.on("message")
        def on_status(m) -> None:
            nonlocal got_status
            step(19, "ctl: status received%s", "" if got_status else ", then one every 1 s",
                 level=logging.DEBUG if got_status else logging.INFO)
            got_status = True
            self._on_message("status", m.encode() if isinstance(m, str) else bytes(m))

        @pc.on("connectionstatechange")
        def on_state() -> None:
            _log_state(pc)
            if pc.connectionState in ("failed", "closed") and not done.done():
                done.set_exception(ConnectionError(f"peer connection {pc.connectionState}"))

        url = presign_wss(ch.wss, self.region, c, {"X-Amz-ChannelARN": ch.arn, "X-Amz-ClientId": self.client_id})
        t0 = time.monotonic()
        step(11, "ConnectAsViewer: opening the signaling wss as %s", self.client_id)
        async with connect(url, max_size=2**20) as ws:
            step(11, "ConnectAsViewer: open (%s)", ms(t0))
            t0 = time.monotonic()
            step(12, "data channels cmd (unreliable) and ctl (reliable), gathering ICE candidates")
            await pc.setLocalDescription(await pc.createOffer())
            d = pc.localDescription
            step(12, "offer ready (candidates: %s; %s)", _candidates(d.sdp), ms(t0))
            await ws.send(json.dumps({"action": "SDP_OFFER", "messagePayload": _enc({"type": d.type, "sdp": d.sdp})}))
            step(13, "SDP_OFFER sent, waiting for the bridge (15 s at most)")
            t0 = time.monotonic()
            answered = False
            deadline = time.monotonic() + 15
            while not answered:
                raw = await asyncio.wait_for(ws.recv(), timeout=max(0.1, deadline - time.monotonic()))
                if not raw:
                    continue
                msg = json.loads(raw)
                if msg.get("statusResponse"):
                    raise ConnectionError(f"signaling: {msg['statusResponse']}")
                if msg.get("messageType") == "SDP_ANSWER":
                    a = _dec(msg["messagePayload"])
                    step(17, "SDP_ANSWER (candidates: %s; %s)", _candidates(a["sdp"]), ms(t0))
                    await pc.setRemoteDescription(RTCSessionDescription(sdp=a["sdp"], type=a["type"]))
                    answered = True
                elif msg.get("messageType") == "ICE_CANDIDATE" and pc.remoteDescription is not None:
                    await _add_candidate(pc, _dec(msg["messagePayload"]))
        await done     # the peer link carries on without the signaling socket

    async def _frames(self, track) -> None:
        try:
            while True:
                self._on_frame(await track.recv())
        except MediaStreamError:
            log.info("the video track ended")

    # Link interface used by drive ------------------------------------------------------------
    def wait(self, timeout: float) -> bool:
        return self.connected.wait(timeout)

    def publish(self, topic: str, payload: bytes, qos: int = 0) -> None:
        ch = self._cmd if qos == 0 else self._ctl
        if ch is not None and ch.readyState == "open":
            self._lt.loop.call_soon_threadsafe(ch.send, payload.decode())

    def publish_wait(self, topic: str, payload: bytes, timeout: float = 2.0) -> bool:
        ch = self._ctl
        if ch is None or ch.readyState != "open":
            return False

        async def send_and_flush() -> bool:
            ch.send(payload.decode())
            end = time.monotonic() + timeout
            while ch.bufferedAmount and time.monotonic() < end:
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.2)    # let SCTP put it on the wire
            return ch.bufferedAmount == 0
        try:
            return self._lt.run(send_and_flush()).result(timeout + 1)
        except Exception:
            return False

    def stop(self) -> None:
        self._stop = True
        if self._pc is not None:
            try:
                self._lt.run(self._pc.close()).result(5)
            except Exception:
                pass
        self._lt.stop()
