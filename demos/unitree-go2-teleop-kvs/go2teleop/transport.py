"""MQTT 5 links to AWS IoT Core (or a local broker for development), on awscrt.

  mtls   X.509 certificate of the robot's IoT thing. Used by the bridge.
  sigv4  IAM credentials over WebSockets (port 443). Used by the operator CLI.
  local  plain MQTT with a username and password to a broker on this machine only.
         For tests and offline development; refuses any host that is not loopback.
"""

from __future__ import annotations

import ipaddress
import logging
import threading
from typing import Callable, List, Optional

from awscrt import auth, mqtt5
from awsiot import mqtt5_client_builder

log = logging.getLogger(__name__)
OnMessage = Callable[[str, bytes], None]


class Link:
    def __init__(self, subscriptions: List[str], on_message: OnMessage,
                 on_up: Optional[Callable[[], None]] = None, on_down: Optional[Callable[[], None]] = None) -> None:
        self.subscriptions = subscriptions
        self._on_message = on_message
        self._on_up = on_up
        self._on_down = on_down
        self.connected = threading.Event()
        self.client: Optional[mqtt5.Client] = None
        self.last_error: Optional[str] = None
        self._stopping = False

    # awscrt callbacks ------------------------------------------------------------------------
    def _received(self, data: mqtt5.PublishReceivedData) -> None:
        p = data.publish_packet
        try:
            self._on_message(p.topic, bytes(p.payload or b""))
        except Exception:
            log.exception("message handler failed on %s", p.topic)

    def _success(self, data: mqtt5.LifecycleConnectSuccessData) -> None:
        if self.subscriptions:
            sub = mqtt5.SubscribePacket([mqtt5.Subscription(t, mqtt5.QoS.AT_MOST_ONCE) for t in self.subscriptions])
            self.client.subscribe(sub).add_done_callback(self._subscribed)
        else:
            self._up()

    def _subscribed(self, fut) -> None:
        try:
            suback = fut.result()
            codes = [c.name for c in suback.reason_codes]
            if any(c.value >= 0x80 for c in suback.reason_codes):
                self.last_error = f"subscribe refused: {codes}"
                log.error(self.last_error)
                return
        except Exception as e:
            self.last_error = f"subscribe failed: {e}"
            log.error(self.last_error)
            return
        self._up()

    def _up(self) -> None:
        self.last_error = None
        self.connected.set()
        log.info("MQTT connected%s", f", subscribed to {', '.join(self.subscriptions)}" if self.subscriptions else "")
        if self._on_up:
            self._on_up()

    def _failure(self, data: mqtt5.LifecycleConnectFailureData) -> None:
        self.last_error = f"connect failed: {data.exception}"
        log.warning(self.last_error)

    def _down(self, data: mqtt5.LifecycleDisconnectData) -> None:
        was = self.connected.is_set()
        self.connected.clear()
        self.last_error = f"disconnected: {data.exception}"
        log.log(logging.INFO if self._stopping else logging.WARNING, "MQTT %s", self.last_error)
        if was and self._on_down:
            self._on_down()

    def callbacks(self) -> dict:
        return {
            "on_publish_received": self._received,
            "on_lifecycle_connection_success": self._success,
            "on_lifecycle_connection_failure": self._failure,
            "on_lifecycle_disconnection": self._down,
        }

    # use ----------------------------------------------------------------------------------
    def start(self, client: mqtt5.Client) -> "Link":
        self.client = client
        client.start()
        return self

    def wait(self, timeout: float) -> bool:
        return self.connected.wait(timeout)

    def publish(self, topic: str, payload: bytes, qos: int = 0) -> None:
        if self.client is None:
            raise RuntimeError("link not started")
        self.client.publish(mqtt5.PublishPacket(payload=payload, qos=mqtt5.QoS(qos), topic=topic))

    def publish_wait(self, topic: str, payload: bytes, timeout: float = 2.0) -> bool:
        """QoS 1 publish that waits for the PUBACK; used for the last stop before quitting."""
        if self.client is None:
            return False
        fut = self.client.publish(mqtt5.PublishPacket(payload=payload, qos=mqtt5.QoS.AT_LEAST_ONCE, topic=topic))
        try:
            fut.result(timeout)
            return True
        except Exception as e:
            log.warning("publish to %s not acknowledged: %s", topic, e)
            return False

    def stop(self) -> None:
        self._stopping = True
        if self.client is not None:
            self.client.stop()


def _will(will_topic: Optional[str], will_payload: Optional[bytes]) -> Optional[mqtt5.PublishPacket]:
    if not will_topic:
        return None
    return mqtt5.PublishPacket(topic=will_topic, payload=will_payload or b"", qos=mqtt5.QoS.AT_LEAST_ONCE)


def connect_mtls(link: Link, *, endpoint: str, client_id: str, cert: str, key: str, ca: Optional[str],
                 will_topic: Optional[str] = None, will_payload: Optional[bytes] = None) -> Link:
    client = mqtt5_client_builder.mtls_from_path(
        endpoint=endpoint, cert_filepath=cert, pri_key_filepath=key, ca_filepath=ca, client_id=client_id,
        session_behavior=mqtt5.ClientSessionBehaviorType.CLEAN, will=_will(will_topic, will_payload),
        offline_queue_behavior=mqtt5.ClientOperationQueueBehaviorType.FAIL_ALL_ON_DISCONNECT,
        min_reconnect_delay_ms=500, max_reconnect_delay_ms=5000, enable_metrics_collection=False,
        **link.callbacks())
    return link.start(client)


def credentials_from_boto3(session) -> auth.AwsCredentialsProvider:
    """Hand botocore's (auto-refreshing, for role profiles) credentials to awscrt on every connect."""
    def get() -> auth.AwsCredentials:
        c = session.get_credentials()
        if c is None:
            raise RuntimeError("no AWS credentials (set AWS_PROFILE or --profile)")
        f = c.get_frozen_credentials()
        return auth.AwsCredentials(f.access_key, f.secret_key, f.token)
    return auth.AwsCredentialsProvider.new_delegate(get)


def connect_sigv4(link: Link, *, endpoint: str, region: str, client_id: str, session) -> Link:
    client = mqtt5_client_builder.websockets_with_default_aws_signing(
        region=region, credentials_provider=credentials_from_boto3(session), endpoint=endpoint, client_id=client_id,
        session_behavior=mqtt5.ClientSessionBehaviorType.CLEAN,
        offline_queue_behavior=mqtt5.ClientOperationQueueBehaviorType.FAIL_ALL_ON_DISCONNECT,
        min_reconnect_delay_ms=500, max_reconnect_delay_ms=5000, enable_metrics_collection=False,
        **link.callbacks())
    return link.start(client)


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def connect_local(link: Link, *, host: str, port: int, client_id: str, username: str, password: str,
                  will_topic: Optional[str] = None, will_payload: Optional[bytes] = None) -> Link:
    if not _is_loopback(host):
        raise ValueError(f"local mode only talks to a broker on this machine, not {host!r}")
    opts = mqtt5.ClientOptions(
        host_name=host, port=port, session_behavior=mqtt5.ClientSessionBehaviorType.CLEAN,
        offline_queue_behavior=mqtt5.ClientOperationQueueBehaviorType.FAIL_ALL_ON_DISCONNECT,
        min_reconnect_delay_ms=200, max_reconnect_delay_ms=2000,
        disable_metrics=True,  # else awscrt appends SDK metrics to the username
        connect_options=mqtt5.ConnectPacket(keep_alive_interval_sec=10, client_id=client_id, username=username,
                                            password=password, will=_will(will_topic, will_payload)),
        on_publish_callback_fn=link._received,
        on_lifecycle_event_connection_success_fn=link._success,
        on_lifecycle_event_connection_failure_fn=link._failure,
        on_lifecycle_event_disconnection_fn=link._down)
    return link.start(mqtt5.Client(opts))
