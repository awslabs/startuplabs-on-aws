"""Finding and checking the robot's Wi-Fi address, without a robot."""
import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
import robot_net  # noqa: E402


def test_only_wifi_interfaces_with_an_address():
    assert robot_net.wifi_ips({"wlan0": "", "wlan1": "10.0.0.7\n", "wwan0": "100.64.0.1"}) == {"wlan1": "10.0.0.7"}
    assert robot_net.wifi_ips({"wlan0": "0.0.0.0", "wlan1": None}) == {} and robot_net.wifi_ips(None) == {}


def test_check_open_and_closed_port():
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
        assert robot_net.check("127.0.0.1", port) == ""
    assert "port is closed" in robot_net.check("127.0.0.1", port)


def test_ip_command(monkeypatch, capsys):
    monkeypatch.setattr(robot_net, "ask_robot", lambda ip: {"wlan0": "", "wlan1": "10.0.0.7", "wwan0": ""})
    assert robot_net.main(["ip"]) == 0 and "just robot-check 10.0.0.7" in capsys.readouterr().out
    monkeypatch.setattr(robot_net, "ask_robot", lambda ip: {"wlan0": "", "wlan1": "", "wwan0": ""})
    assert robot_net.main(["ip"]) == 1 and "no Wi-Fi address yet" in capsys.readouterr().err
