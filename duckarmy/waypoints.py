"""Waypoints: named points on the Map, kept in a JSON file so they survive a restart.

File format (theta in degrees, like start_pose in the config; null = any heading):
    {"version": 1, "waypoints": [{"id": "3f9a1c", "name": "夾取點", "x": 1.2, "y": 1.5, "theta_deg": 90}]}
"""
from __future__ import annotations

import json
import math
import os
import uuid
from dataclasses import dataclass
from pathlib import Path

MAX_NAME = 30


class WaypointError(Exception):
    pass


@dataclass(frozen=True)
class Waypoint:
    id: str
    name: str
    x: float
    y: float
    theta: float | None = None  # radians, CCW from +x; None = arrive facing any direction

    def to_dict(self) -> dict:
        return {"id": self.id, "name": self.name, "x": self.x, "y": self.y, "theta": self.theta}


class WaypointStore:
    """Waypoints in insertion order. With a path, every change is written to disk at once."""

    def __init__(self, path: Path | None = None, inside=None):
        self.path = Path(path) if path else None
        self._inside = inside  # (x, y) -> bool: the Arena Boundary check
        self._items: dict[str, Waypoint] = {}
        if self.path and self.path.exists():
            self._load()

    # ---------------------------------------------------------------- queries
    def all(self) -> list[Waypoint]:
        return list(self._items.values())

    def get(self, wp_id: str) -> Waypoint:
        try:
            return self._items[wp_id]
        except KeyError:
            raise WaypointError("找不到這個點位（可能已被刪除）") from None

    # ---------------------------------------------------------------- changes
    def add(self, name: str, x: float, y: float, theta: float | None = None) -> Waypoint:
        name = self._check_name(name)
        x, y = float(x), float(y)
        self._check_xy(x, y)
        wp = Waypoint(uuid.uuid4().hex[:6], name, round(x, 3), round(y, 3), self._norm_theta(theta))
        self._items[wp.id] = wp
        self._save()
        return wp

    def rename(self, wp_id: str, name: str) -> Waypoint:
        old = self.get(wp_id)
        wp = Waypoint(old.id, self._check_name(name, exclude=wp_id), old.x, old.y, old.theta)
        self._items[wp_id] = wp
        self._save()
        return wp

    def delete(self, wp_id: str) -> Waypoint:
        wp = self.get(wp_id)
        del self._items[wp_id]
        self._save()
        return wp

    # ---------------------------------------------------------------- checks
    def _check_name(self, name, exclude: str | None = None) -> str:
        name = str(name or "").strip()
        if not name:
            raise WaypointError("點位名稱不能是空的")
        if len(name) > MAX_NAME:
            raise WaypointError(f"點位名稱最多 {MAX_NAME} 個字")
        if any(w.name == name and w.id != exclude for w in self._items.values()):
            raise WaypointError(f"已經有叫「{name}」的點位")
        return name

    def _check_xy(self, x: float, y: float) -> None:
        if not (math.isfinite(x) and math.isfinite(y)):
            raise WaypointError("點位座標無效")
        if self._inside is not None and not self._inside(x, y):
            raise WaypointError("點位在場地邊界外，鴨子走過去會被自動停止")

    @staticmethod
    def _norm_theta(theta) -> float | None:
        if theta is None:
            return None
        theta = float(theta)
        return math.atan2(math.sin(theta), math.cos(theta))

    # ---------------------------------------------------------------- file
    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            for raw in data.get("waypoints", []):
                deg = raw.get("theta_deg")
                wp = Waypoint(str(raw["id"]), str(raw["name"]), float(raw["x"]), float(raw["y"]),
                              None if deg is None else math.radians(float(deg)))
                self._items[wp.id] = wp
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            # never start with an empty list and overwrite the operator's points on the next save
            raise WaypointError(f"點位檔 {self.path} 讀取失敗：{exc}") from exc

    def _save(self) -> None:
        if self.path is None:
            return
        data = {"version": 1, "waypoints": [
            {"id": w.id, "name": w.name, "x": w.x, "y": w.y,
             "theta_deg": None if w.theta is None else round(math.degrees(w.theta), 1)}
            for w in self._items.values()]}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)  # atomic: a crash mid-write never leaves half a file
