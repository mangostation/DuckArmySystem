import json

import pytest

from duckarmy import netfind
from duckarmy.config import parse_config
from duckarmy.netfind import (ProxyRule, locate_ducks, normalize_mac, parse_ip_neigh,
                              parse_portproxy, parse_windows_neighbors)

MAC = "b0:8c:b3:34:f9:8e"


def test_normalize_mac():
    assert normalize_mac("B0-8C-B3-34-F9-8E") == MAC
    with pytest.raises(ValueError):
        normalize_mac("b0:8c:b3")


def test_parse_ip_neigh_skips_failed():
    text = ("192.168.137.182 dev eth0 lladdr b0:8c:b3:34:f9:8e FAILED\n"
            "192.168.137.157 dev eth0 lladdr b0:8c:b3:34:f9:8e REACHABLE\n"
            "192.168.137.1 dev eth0 lladdr 11:22:33:44:55:66 STALE\n"
            "192.168.137.9 dev eth0 INCOMPLETE\n")
    assert parse_ip_neigh(text, MAC) == ["192.168.137.157"]


def test_parse_windows_neighbors():
    rows = [{"IPAddress": "192.168.137.182", "LinkLayerAddress": "00-00-00-00-00-00", "State": "Incomplete"},
            {"IPAddress": "192.168.137.157", "LinkLayerAddress": "B0-8C-B3-34-F9-8E", "State": "Permanent"}]
    assert parse_windows_neighbors(json.dumps(rows), MAC) == ["192.168.137.157"]
    assert parse_windows_neighbors(json.dumps(rows[1]), MAC) == ["192.168.137.157"]  # one row: an object
    assert parse_windows_neighbors("", MAC) == []


def test_parse_portproxy_ignores_localised_headers():
    text = ("\r\n接聽 ipv4:             連線到 ipv4:\r\n\r\n位址            連接埠      位址            連接埠\r\n"
            "--------------- ----------  --------------- ----------\r\n"
            "127.0.0.1       28081       192.168.137.182 8081\r\n")
    assert parse_portproxy(text) == [ProxyRule("127.0.0.1", 28081, "192.168.137.182", 8081)]


def _cfg(**duck):
    return parse_config({"duck": [{"name": "wd1", "model": "wonderduck", "start_pose": [0.4, 0.4, 90], **duck}]})


def test_locate_sets_host(monkeypatch):
    monkeypatch.setattr(netfind, "find_ip", lambda mac: "192.168.137.157")
    cfg = _cfg(mac="B0-8C-B3-34-F9-8E")
    assert cfg.ducks[0].source == "real"
    locate_ducks(cfg, log=lambda *_: None)
    assert cfg.ducks[0].host == "192.168.137.157"


def test_locate_not_found_without_host_falls_back_to_virtual(monkeypatch):
    monkeypatch.setattr(netfind, "find_ip", lambda mac: None)
    cfg = _cfg(mac=MAC)
    locate_ducks(cfg, log=lambda *_: None)
    d = cfg.ducks[0]
    assert d.source == "sim" and not d.has_real


def test_locate_updates_stale_portproxy(monkeypatch):
    calls = []
    monkeypatch.setattr(netfind, "find_ip", lambda mac: "192.168.137.157")
    monkeypatch.setattr(netfind, "read_portproxy",
                        lambda a, p: ProxyRule(a, p, "192.168.137.182", 8081))
    monkeypatch.setattr(netfind, "set_portproxy", lambda *a, **k: calls.append(a) or True)
    cfg = _cfg(mac=MAC, via_portproxy=True, host="127.0.0.1", port=28081)
    locate_ducks(cfg, log=lambda *_: None)
    assert calls == [("127.0.0.1", 28081, "192.168.137.157", 8081)]
    assert cfg.ducks[0].host == "127.0.0.1"  # still connects through the proxy

    calls.clear()
    locate_ducks(cfg, fix_proxy=False, log=lambda *_: None)
    assert calls == []
