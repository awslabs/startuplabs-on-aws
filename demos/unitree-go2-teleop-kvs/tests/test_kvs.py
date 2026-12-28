"""KVS pieces that can be checked offline: URL signing and the master's link-loss rule."""
import datetime as dt
import urllib.parse

from botocore.auth import SigV4QueryAuth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials

from go2teleop import protocol as p
from go2teleop.backends import open_fake
from go2teleop.bridge import Bridge
from go2teleop.kvs import Creds, presign_wss


def test_presign_matches_botocore_sigv4_query_signing():
    now = dt.datetime(2026, 12, 21, 12, 0, 0, tzinfo=dt.timezone.utc)
    creds = Creds("AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY", "token/with+chars=")
    params = {"X-Amz-ChannelARN": "arn:aws:kinesisvideo:sa-east-1:111111111111:channel/go2-teleop-x/123",
              "X-Amz-ClientId": "go2-op-abcd1234"}
    ours = presign_wss("wss://v-1234.kinesisvideo.sa-east-1.amazonaws.com", "sa-east-1", creds, params, now=now)

    req = AWSRequest(method="GET", url="https://v-1234.kinesisvideo.sa-east-1.amazonaws.com/?" +
                     urllib.parse.urlencode(params))
    signer = SigV4QueryAuth(Credentials(creds.access_key, creds.secret_key, creds.token),
                            "kinesisvideo", "sa-east-1", expires=299)
    signer._get_current_timestamp = lambda: now.strftime("%Y%m%dT%H%M%SZ")
    import botocore.auth as ba
    orig = ba.datetime.datetime
    class Fixed(orig):
        @classmethod
        def utcnow(cls):
            return now.replace(tzinfo=None)
        @classmethod
        def now(cls, tz=None):
            return now if tz else now.replace(tzinfo=None)
    ba.datetime.datetime = Fixed
    try:
        signer.add_auth(req)
    finally:
        ba.datetime.datetime = orig
    theirs = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(req.url).query))
    mine = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(ours).query))
    assert ours.startswith("wss://v-1234.kinesisvideo.sa-east-1.amazonaws.com/?")
    assert mine["X-Amz-Security-Token"] == creds.token
    assert mine["X-Amz-Signature"] == theirs["X-Amz-Signature"], (mine, theirs)


def test_viewer_link_lost_stops_only_the_holder():
    clock = [100.0]
    backend = open_fake()
    b = Bridge(backend, "go2-test", clock=lambda: clock[0])
    t = lambda s: p.cmd_topic("go2-test", s)
    b.handle(t("go2-op-a"), p.encode_move(1, 0.3, 0, 0)); b.tick()
    b.session_lost("go2-op-b")          # someone else's link: no effect
    b.tick()
    assert [c[1] for c in backend._c.snapshot()] == ["Move", "Move"]
    b.session_lost("go2-op-a")          # the holder: stop now, lease released
    b.tick()
    assert [c[1] for c in backend._c.snapshot()][-1] == "StopMove"
    assert b.status()["owner"] is None
    assert b.handle(t("go2-op-b"), p.encode_move(1, 0.2, 0, 0))   # another viewer can take over at once
