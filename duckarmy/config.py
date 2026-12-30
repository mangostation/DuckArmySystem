"""System configuration, loaded from a TOML file (see config/*.toml)."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

from .geometry import Pose
from .netfind import normalize_mac

DUCK_MODELS = ("wonderduck", "inhouse", "sim")
YAW_SOURCES = ("imu_quat", "velocity")
MAX_LINEAR_SPEED = {"studio": 0.40, "doc": 0.30}  # m/s: Studio clamps to 0.40, the doc says 0.30
# In-house ducks report their own limits in lease.limits; the driver checks against those at Arm
MAX_LINEAR_SPEED_INHOUSE = 1.0


@dataclass
class DuckConfig:
    name: str
    model: str
    start_pose: Pose
    # Real duck address; leave host out for a duck that is virtual-only (e.g. not built yet).
    host: str | None = None
    port: int = 8081
    # The duck's Wi-Fi MAC. When given, the controller looks the IP up at start-up
    # (duckarmy/netfind.py), since the hotspot cannot reserve addresses.
    mac: str | None = None
    # host:port is a Windows portproxy listener; keep its target at <IP found by mac>:device_port
    via_portproxy: bool = False
    device_port: int = 8081
    # "real" or "sim" (the built-in Simulated Duck). Defaults to real when a host is given.
    # The operator can switch it at run time from the web map.
    source: str = ""
    # set_speed limits: a full stick deflection is assumed to equal these speeds.
    linear_speed: float = 0.10  # m/s, Studio allows [0, 0.40]
    turn_speed: float = 0.30  # rad/s, WonderDuck allows [0, 1.00]
    # Stick sign calibration. left_x = lateral_stick_sign * vy / linear_speed,
    # right_x = turn_stick_sign * omega / turn_speed. Defaults assume +stick means right.
    lateral_stick_sign: float = -1.0
    turn_stick_sign: float = -1.0
    # Dead-reckoning calibration: multiplies status.current_velocity [forward, lateral, turn].
    # Use a negative value if the duck reports that axis with the opposite sign.
    velocity_scale: tuple[float, float, float] = (1.0, 1.0, 1.0)
    yaw_source: str = "imu_quat"
    # Send center_head after arming. Only the doc firmware has it; ignored for studio.
    center_head_on_arm: bool = False
    # Protocol dialect, see protocol.FIRMWARES: "studio" (current firmware, the reference) or "doc"
    firmware: str = "studio"

    @property
    def has_real(self) -> bool:
        return bool(self.host or self.mac)

    @property
    def can_strafe(self) -> bool:
        """In-house ducks only walk forward/back and turn (docs/inhouse-duck-api.md)."""
        return self.model != "inhouse"

    def control_url_for(self, host: str, port: int) -> str:
        # Studio connects without ?client; the doc's examples use client=app
        query = "?client=app" if self.firmware == "doc" else ""
        return f"ws://{host}:{port}/control{query}"

    @property
    def control_url(self) -> str:
        """The real duck's control URL."""
        if not self.host:
            raise ValueError(f"duck {self.name} has no real host")
        return self.control_url_for(self.host, self.port)

    @property
    def http_base(self) -> str:
        return f"http://{self.host}:{self.port}"


@dataclass
class ArenaConfig:
    width: float = 2.0
    height: float = 2.0
    boundary_margin: float = 0.10

    def inside_boundary(self, x: float, y: float) -> bool:
        m = self.boundary_margin
        return m <= x <= self.width - m and m <= y <= self.height - m


@dataclass
class WebConfig:
    host: str = "127.0.0.1"
    port: int = 8000


@dataclass
class SystemConfig:
    arena: ArenaConfig
    web: WebConfig
    ducks: list[DuckConfig] = field(default_factory=list)
    log_dir: Path = Path("logs")
    # Waypoints file (JSON); None keeps them in memory only. load_config resolves a relative
    # waypoints_file against the config file's folder, so real.toml and sim.toml share one file.
    waypoints_path: Path | None = None

    def duck(self, name: str) -> DuckConfig:
        for d in self.ducks:
            if d.name == name:
                return d
        raise KeyError(name)


def _parse_pose(raw) -> Pose:
    """start_pose = [x, y, theta_deg]  (degrees in the file, radians in code)."""
    x, y, deg = raw
    return Pose(float(x), float(y), math.radians(float(deg)))


def parse_config(data: dict, base_dir: Path | None = None) -> SystemConfig:
    arena = ArenaConfig(**data.get("arena", {}))
    web = WebConfig(**data.get("web", {}))
    ducks: list[DuckConfig] = []
    for raw in data.get("duck", []):
        raw = dict(raw)
        raw["start_pose"] = _parse_pose(raw["start_pose"])
        if "velocity_scale" in raw:
            raw["velocity_scale"] = tuple(float(v) for v in raw["velocity_scale"])
        if raw.get("mac"):
            raw["mac"] = normalize_mac(raw["mac"])
        duck = DuckConfig(**raw)
        if not duck.source:
            duck.source = "real" if duck.has_real else "sim"
        if duck.source not in ("real", "sim"):
            raise ValueError(f"duck {duck.name}: source must be real or sim")
        if duck.source == "real" and not duck.has_real:
            raise ValueError(f"duck {duck.name}: source = real needs a host or mac")
        if duck.via_portproxy and not duck.mac:
            raise ValueError(f"duck {duck.name}: via_portproxy needs a mac")
        if duck.model not in DUCK_MODELS:
            raise ValueError(f"duck {duck.name}: model must be one of {DUCK_MODELS}")
        if duck.firmware not in ("studio", "doc"):
            raise ValueError(f"duck {duck.name}: firmware must be studio or doc")
        if duck.yaw_source not in YAW_SOURCES:
            raise ValueError(f"duck {duck.name}: yaw_source must be one of {YAW_SOURCES}")
        max_lin = MAX_LINEAR_SPEED_INHOUSE if duck.model == "inhouse" else MAX_LINEAR_SPEED[duck.firmware]
        if not (0 < duck.linear_speed <= max_lin and 0 < duck.turn_speed <= 1.0):
            raise ValueError(f"duck {duck.name}: linear_speed (0,{max_lin:.2f}], turn_speed (0,1.00]")
        if not arena.inside_boundary(duck.start_pose.x, duck.start_pose.y):
            raise ValueError(f"duck {duck.name}: start_pose is outside the arena boundary")
        ducks.append(duck)
    names = [d.name for d in ducks]
    if len(set(names)) != len(names):
        raise ValueError("duck names must be unique")
    log_dir = Path(data.get("log_dir", "logs"))
    if base_dir is not None and not log_dir.is_absolute():
        log_dir = base_dir / log_dir
    wp = data.get("waypoints_file")
    return SystemConfig(arena=arena, web=web, ducks=ducks, log_dir=log_dir,
                        waypoints_path=Path(wp) if wp else None)


def load_config(path: str | Path) -> SystemConfig:
    path = Path(path)
    with path.open("rb") as f:
        data = tomllib.load(f)
    cfg = parse_config(data)  # relative log_dir resolves against the working directory
    wp = cfg.waypoints_path or Path("waypoints.json")
    cfg.waypoints_path = wp if wp.is_absolute() else path.parent / wp
    return cfg
