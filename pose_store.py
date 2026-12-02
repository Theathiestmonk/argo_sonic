"""Last known robot pose, one file per map, kept across restarts and reboots.

Written by `nav_lifecycle.py track` while SLAM runs; read by argo_sonic_nav.py
to tell slam_toolbox where to start localizing. A record is tied to the exact
posegraph it was measured in: re-mapping under the same name discards it.
"""
import json
import os
import time
from pathlib import Path


def pose_path(map_base):
    p = Path(map_base)
    return p.parent / "poses" / f"{p.name}.json"


def _map_stamp(map_base):
    try:
        return os.path.getmtime(f"{map_base}.posegraph")
    except OSError:
        return None


def save(map_base, x, y, yaw):
    stamp = _map_stamp(map_base)
    if stamp is None:
        return False
    path = pose_path(map_base)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump({"x": x, "y": y, "yaw": yaw, "map_stamp": stamp, "saved_at": time.time()}, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)       # atomic: a power cut never leaves half a file
    return True


def load(map_base):
    try:
        with open(pose_path(map_base)) as f:
            d = json.load(f)
        if d["map_stamp"] != _map_stamp(map_base):
            return None
        return float(d["x"]), float(d["y"]), float(d["yaw"]), float(d["saved_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
