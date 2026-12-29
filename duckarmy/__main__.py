"""Command line entry points.

  python -m duckarmy serve --config config/real.toml   # Controller + web map (+ built-in virtual ducks)
  python -m duckarmy demo  --config config/sim.toml    # same as serve; sim.toml has only virtual ducks
  python -m duckarmy sim   --config config/sim.toml    # standalone Simulated Ducks on 18081+
  python -m duckarmy probe 192.168.149.1 [--watch]     # read-only device check
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import time

import aiohttp
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from .config import load_config
from .fleet import Fleet
from .netfind import find_ip, locate_ducks, normalize_mac
from .geometry import yaw_from_quat
from .recorder import Recorder, _redact
from .sim import SimDuck
from .web.server import WebServer


async def _forever() -> None:
    await asyncio.Event().wait()


async def start_sims(cfg, realistic: bool, firmware: str | None = None) -> list[SimDuck]:
    """Standalone Simulated Ducks (e.g. as a reference for the in-house ducks' firmware)."""
    sims = []
    for i, d in enumerate(cfg.ducks):
        port = 18081 + i
        sim = SimDuck(d.name, d.start_pose, port, host="127.0.0.1", seed=i, realistic=realistic,
                      firmware=firmware or d.firmware)
        await sim.start()
        sims.append(sim)
        print(f"模擬鴨子 {d.name} 於 ws://127.0.0.1:{port}/control")
    return sims


async def cmd_serve(args) -> None:
    cfg = load_config(args.config)
    await asyncio.to_thread(locate_ducks, cfg)
    recorder = Recorder(cfg.log_dir)
    fleet = Fleet(cfg, recorder, sim_realistic=not args.ideal)
    await fleet.start()
    web = WebServer(fleet)
    await web.start(cfg.web.host, cfg.web.port)
    print(f"主控台：http://{cfg.web.host}:{cfg.web.port}   紀錄檔：{recorder.session_path}")
    print(f"點位檔：{cfg.waypoints_path}（{len(fleet.waypoints.all())} 個點位）")
    try:
        await _forever()
    finally:
        await fleet.close()
        await web.stop()


async def cmd_sim(args) -> None:
    cfg = load_config(args.config)
    sims = await start_sims(cfg, not args.ideal, args.firmware)
    try:
        await _forever()
    finally:
        for s in sims:
            await s.stop()


async def cmd_probe(args) -> None:
    """Read-only: never sends input or actions, so it cannot move the duck."""
    base = f"http://{args.host}:{args.port}"
    timeout = aiohttp.ClientTimeout(total=5)
    async with aiohttp.ClientSession(timeout=timeout) as http:
        for path in ("/health", "/capabilities", "/camera-metadata"):
            try:
                async with http.get(base + path) as r:
                    print(f"GET {path} -> {r.status} {await r.text()}")
            except Exception as exc:  # noqa: BLE001
                print(f"GET {path} 失敗：{exc!r}")

    url = f"ws://{args.host}:{args.port}/control"  # like Studio: no ?client
    try:
        await _probe_control(url, args)
    except ConnectionClosed as exc:
        print(f"/control 連線被鴨子關閉：{exc}\n"
              "這台韌體同時只允許一條控制連線：請先關閉所有 Studio 網頁或其他主控端。")
    except (OSError, asyncio.TimeoutError) as exc:
        print(f"無法連線 {url}：{exc}\n確認同一網段（WSL2 預設 NAT 連不到鴨子熱點，見 README 步驟 0）。")


async def _probe_control(url: str, args) -> None:
    status_times: list[float] = []
    last_status: dict = {}
    async with connect(url, open_timeout=5, close_timeout=2) as ws:
        end = time.monotonic() + args.seconds
        while time.monotonic() < end:
            try:
                raw = await asyncio.wait_for(ws.recv(), max(0.01, end - time.monotonic()))
            except asyncio.TimeoutError:
                break
            msg = json.loads(raw)
            kind = msg.get("type")
            if kind == "lease":
                print("lease.controls:", json.dumps(msg.get("controls"), ensure_ascii=False))
                print("lease 欄位:", sorted(msg))
            elif kind == "status":
                status_times.append(time.monotonic())
                if not last_status:
                    print("首個 status:", json.dumps(_redact(msg["status"]), ensure_ascii=False, indent=2))
                last_status = msg["status"]
            elif kind not in ("controls",):
                print("其他訊息:", json.dumps(_redact(msg), ensure_ascii=False))
        if len(status_times) > 1:
            hz = (len(status_times) - 1) / (status_times[-1] - status_times[0])
            print(f"status 推送頻率 ≈ {hz:.1f} Hz（{len(status_times)} 則 / {args.seconds}s）")
        for k in ("current_velocity", "imu_quat", "imu_gyro"):
            print(f"{k}: {'有' if k in last_status else '缺少'}")

        if args.watch:
            print("\n持續顯示（Ctrl-C 結束）。對照：轉動整隻鴨子 vs 只轉頭，看 yaw 是否跟著變。")
            last_print = 0.0
            async for raw in ws:
                msg = json.loads(raw)
                if msg.get("type") != "status":
                    continue
                s = msg["status"]
                if time.monotonic() - last_print < 0.5:
                    continue
                last_print = time.monotonic()
                q = s.get("imu_quat")
                yaw = f"{math.degrees(yaw_from_quat(q)):7.1f}°" if q else "   —   "
                print(f"yaw {yaw}  vel {s.get('current_velocity')}  head {s.get('head_positions')}"
                      f"  gyro {s.get('imu_gyro')}")


async def cmd_locate(args) -> None:
    if args.mac:
        ip = await asyncio.to_thread(find_ip, normalize_mac(args.mac))
        print(ip or f"找不到 MAC {args.mac}")
        return
    cfg = load_config(args.config)
    await asyncio.to_thread(locate_ducks, cfg, not args.check)


def main() -> None:
    p = argparse.ArgumentParser(prog="duckarmy")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("serve", "sim", "demo"):
        sp = sub.add_parser(name)
        sp.add_argument("--config", required=True)
        sp.add_argument("--ideal", action="store_true", help="模擬鴨子無打滑、無漂移")
        sp.add_argument("--firmware", choices=("studio", "doc"), default=None,
                        help="模擬鴨子的韌體：照 Studio 對應的目前韌體（studio）或照舊版接口文件（doc）；"
                             "預設跟設定檔每隻鴨子的 firmware 相同")
    pr = sub.add_parser("probe", help="唯讀檢查一隻鴨子（不送任何指令）")
    pr.add_argument("host")
    pr.add_argument("--port", type=int, default=8081)
    pr.add_argument("--seconds", type=float, default=3.0)
    pr.add_argument("--watch", action="store_true")
    lo = sub.add_parser("locate", help="用 MAC 找鴨子的 IP，並更新 Windows 埠轉發")
    g = lo.add_mutually_exclusive_group(required=True)
    g.add_argument("--config", help="處理設定檔裡所有有 mac 的鴨子")
    g.add_argument("--mac", help="只查這個 MAC 的 IP")
    lo.add_argument("--check", action="store_true", help="只檢查，不更新埠轉發")
    args = p.parse_args()
    runner = {"serve": cmd_serve, "sim": cmd_sim, "probe": cmd_probe, "locate": cmd_locate,
              "demo": cmd_serve}[args.cmd]
    try:
        asyncio.run(runner(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
