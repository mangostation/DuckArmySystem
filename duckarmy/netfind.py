"""Find a real duck's IP from its MAC address, and keep a Windows portproxy pointed at it.

The lab laptop runs a Windows Mobile Hotspot, which cannot reserve IPs, so a duck's
address can change between sessions. WSL cannot see the hotspot adapter, so lookups go
through the Windows neighbour table (powershell.exe) when the Linux one has no entry.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass

_MAC_RE = re.compile(r"^[0-9a-f]{2}([:-][0-9a-f]{2}){5}$", re.I)
_BAD_STATES = {"failed", "incomplete", "unreachable"}


def normalize_mac(mac: str) -> str:
    mac = mac.strip()
    if not _MAC_RE.match(mac):
        raise ValueError(f"not a MAC address: {mac!r}")
    return mac.lower().replace("-", ":")


def parse_ip_neigh(text: str, mac: str) -> list[str]:
    """IPv4 addresses for mac in `ip -4 neigh` output, skipping failed entries."""
    mac = normalize_mac(mac)
    out = []
    for line in text.splitlines():
        parts = line.split()
        if "lladdr" not in parts or parts[-1].lower() in _BAD_STATES:
            continue
        if parts[parts.index("lladdr") + 1].lower() == mac:
            out.append(parts[0])
    return out


def parse_windows_neighbors(text: str, mac: str) -> list[str]:
    """IPv4 addresses for mac in Get-NetNeighbor | ConvertTo-Json output."""
    mac = normalize_mac(mac)
    text = text.strip()
    if not text:
        return []
    rows = json.loads(text)
    if isinstance(rows, dict):
        rows = [rows]
    out = []
    for r in rows:
        state = str(r.get("State", "")).lower()
        lladdr = str(r.get("LinkLayerAddress", "")).lower().replace("-", ":")
        if lladdr == mac and state not in _BAD_STATES and ":" not in str(r.get("IPAddress", "")):
            out.append(str(r["IPAddress"]))
    return out


def _run(cmd: list[str], timeout: float = 15.0) -> str:
    r = subprocess.run(cmd, capture_output=True, timeout=timeout)
    # Windows tools print in the console code page (cp950 here); the data we need is ASCII
    return r.stdout.decode("utf-8", errors="replace")


def _powershell() -> str | None:
    return shutil.which("powershell.exe")


def _ps(script: str, timeout: float = 15.0) -> str:
    ps = _powershell()
    if not ps:
        return ""
    # powershell.exe refuses to start from some WSL paths; run it from the Windows drive
    r = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-Command", script],
                       capture_output=True, timeout=timeout, cwd="/mnt/c")
    return r.stdout.decode("utf-8", errors="replace")


def find_ip(mac: str) -> str | None:
    """The duck's current IPv4 address, or None if no neighbour table knows the MAC."""
    mac = normalize_mac(mac)
    if shutil.which("ip"):
        ips = parse_ip_neigh(_run(["ip", "-4", "neigh"]), mac)
        if ips:
            return ips[0]
    if _powershell():
        script = ("Get-NetNeighbor -AddressFamily IPv4 -LinkLayerAddress '%s' -ErrorAction SilentlyContinue"
                  " | Select-Object IPAddress,LinkLayerAddress,@{n='State';e={\"$($_.State)\"}}"
                  " | ConvertTo-Json" % mac.replace(":", "-"))
        ips = parse_windows_neighbors(_ps(script), mac)
        if ips:
            return ips[0]
    return None


# ---- Windows portproxy -------------------------------------------------------------

@dataclass(frozen=True)
class ProxyRule:
    listen_addr: str
    listen_port: int
    connect_addr: str
    connect_port: int


def parse_portproxy(text: str) -> list[ProxyRule]:
    """Rules from `netsh interface portproxy show v4tov4` (headers are localised; skip them)."""
    rules = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 4 and parts[1].isdigit() and parts[3].isdigit():
            rules.append(ProxyRule(parts[0], int(parts[1]), parts[2], int(parts[3])))
    return rules


def read_portproxy(listen_addr: str, listen_port: int) -> ProxyRule | None:
    netsh = shutil.which("netsh.exe")
    if not netsh:
        return None
    for rule in parse_portproxy(_run([netsh, "interface", "portproxy", "show", "v4tov4"])):
        if rule.listen_addr == listen_addr and rule.listen_port == listen_port:
            return rule
    return None


def set_portproxy(listen_addr: str, listen_port: int, connect_addr: str, connect_port: int,
                  exists: bool = True) -> bool:
    """Point the rule at connect_addr (adding it if it does not exist). Needs admin, so
    Windows shows a UAC prompt. Returns True if the rule reads back with the new target.
    """
    verb = "set" if exists else "add"
    args = (f"interface portproxy {verb} v4tov4 listenaddress={listen_addr} listenport={listen_port} "
            f"connectaddress={connect_addr} connectport={connect_port}")
    _ps(f"Start-Process netsh -Verb RunAs -Wait -WindowStyle Hidden -ArgumentList '{args}'",
        timeout=120.0)
    rule = read_portproxy(listen_addr, listen_port)
    return bool(rule and rule.connect_addr == connect_addr and rule.connect_port == connect_port)


# ---- applying to the config --------------------------------------------------------

def locate_ducks(cfg, fix_proxy: bool = True, log=print) -> None:
    """For each duck with a mac: find its IP and update host, or the portproxy target.

    Lookup failures only warn: the configured address is kept, or the duck falls back to
    virtual-only if it has no address at all.
    """
    for d in cfg.ducks:
        if not d.mac:
            continue
        try:
            ip = find_ip(d.mac)
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            ip = None
            log(f"[{d.name}] 用 MAC 找 IP 失敗：{e}")
        if not ip:
            log(f"[{d.name}] 鄰居表裡找不到 MAC {d.mac}（鴨子開機並連上熱點了嗎？）")
            if not d.host:
                d.source = "sim"
                d.mac = None  # nothing to connect to: has_real goes false, the toggle stays on 虛擬
                log(f"[{d.name}] 沒有可用的實機位址，先只用虛擬鴨子")
            continue
        if not d.via_portproxy:
            if d.host != ip:
                log(f"[{d.name}] MAC {d.mac} → {ip}（設定檔原本是 {d.host or '未填'}）")
            else:
                log(f"[{d.name}] MAC {d.mac} → {ip}")
            d.host = ip
            continue
        listen = d.host or "127.0.0.1"
        rule = read_portproxy(listen, d.port)
        if rule and rule.connect_addr == ip and rule.connect_port == d.device_port:
            log(f"[{d.name}] MAC {d.mac} → {ip}，埠轉發 {listen}:{d.port} 已指向它")
            continue
        old = f"{rule.connect_addr}:{rule.connect_port}" if rule else "沒有規則"
        if not fix_proxy:
            log(f"[{d.name}] MAC {d.mac} → {ip}，但埠轉發 {listen}:{d.port} 目前是 {old}，需要更新")
            continue
        log(f"[{d.name}] MAC {d.mac} → {ip}；埠轉發 {listen}:{d.port} 目前是 {old}，"
            f"正在更新（請在 Windows 的 UAC 視窗按「是」）…")
        if set_portproxy(listen, d.port, ip, d.device_port, exists=rule is not None):
            log(f"[{d.name}] 埠轉發已更新為 {ip}:{d.device_port}")
        else:
            log(f"[{d.name}] 埠轉發沒有更新（UAC 被拒絕？）。手動執行（系統管理員）：\n"
                f"  netsh interface portproxy set v4tov4 listenaddress={listen} listenport={d.port} "
                f"connectaddress={ip} connectport={d.device_port}")
