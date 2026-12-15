"""
SENTRA — Final Flutter app compatibility mapping (Phase 21).

Translates internal backend state into the shapes of the app's final API spec
(docs §14 in the app spec: robot objects, alert objects, people, locations,
routes) and back. Used by routers/compat.py and ws_handlers/compat_ws.py.

Internal contracts (APIS.md, Phases 0-20) are untouched — this is a pure
adapter layer. IDs are synthetic and stable:
    robot    "sentra-01" (SENTRA_COMPAT_ROBOT_ID)
    location "loc-{tag_id}"
    route    "route-{name}"
    person   person_key from the registry
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timezone

from core.state import get_robot_state
from config import settings

ROBOT_ID = os.getenv("SENTRA_COMPAT_ROBOT_ID", "sentra-01")

# internal mode → app-facing mode (app spec §3a)
MODE_TO_APP = {
    "STANDBY": "idle",
    "MANUAL": "manual",
    "PATROL": "patrol",
    "NAVIGATION": "auto",
    "FOLLOW_PERSON": "auto",
    "RETURN_TO_DOCK": "docking",
    "EMERGENCY_STOP": "idle",
    "EVENT_HOLD": "idle",
    "CALL_REPOSITION": "manual",
}
# app-facing mode → internal mode ("mapping" drives manually like manual)
APP_TO_MODE = {
    "idle": "STANDBY",
    "manual": "MANUAL",
    "mapping": "MANUAL",
    "patrol": "PATROL",
    "auto": "NAVIGATION",
    "docking": "RETURN_TO_DOCK",
}

# internal safety event type → app alert type (app spec §12)
EVENT_TO_ALERT_TYPE = {
    "FALL": "fall",
    "PERSON_UNKNOWN": "unknown_person",
    "PERSON": "unknown_person",
    "OBSTACLE": "obstacle",
    "CLIFF": "obstacle",
    "ESTOP": "estop",
    "TIMEOUT": "connection",
    "MODE_MISMATCH": "connection",
}

# internal severity → app severity
SEV_TO_APP = {"DANGER": "critical", "WARNING": "warning", "INFO": "info"}
APP_ROLE_TO_INTERNAL = {"admin": "OWNER", "user": "GUARD"}
INTERNAL_ROLE_TO_APP = {"OWNER": "admin", "GUARD": "user", "GUEST": "user"}


def iso(epoch: float | None) -> str | None:
    """Epoch seconds → ISO-8601 UTC 'Z' string (app spec timestamps)."""
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat().replace(
        "+00:00", "Z")


def app_mode() -> str:
    return MODE_TO_APP.get(get_robot_state().get_mode(), "idle")


def operating_mode() -> str:
    from routers import compat
    from services import mapping_service, navigation_service
    mode = get_robot_state().get_mode()
    call_type = compat.active_call_type()
    if mode == "EMERGENCY_STOP":
        return "EMERGENCY_STOP"
    if call_type == "emergency" or mode == "EVENT_HOLD":
        return "EVENT_CALL"
    if call_type == "manual":
        return "MANUAL_CALL"
    if mode == "MANUAL" and mapping_service.get_session() is not None:
        return "MAP_BUILDING"
    if mode == "NAVIGATION" and (navigation_service.status() or {}).get("source") == "patrol":
        return "AUTO_PATROL"
    return {"MANUAL": "MANUAL_PATROL", "PATROL": "AUTO_PATROL",
            "NAVIGATION": "NAVIGATING", "FOLLOW_PERSON": "NAVIGATING",
            "RETURN_TO_DOCK": "NAVIGATING"}.get(mode, "IDLE")


def battery_percent() -> float:
    return 100.0


def current_location_name() -> str | None:
    from services import localization_service
    last = localization_service.get_localization().get("last_known")
    return (last or {}).get("name") or None


def robot_object() -> dict:
    """App spec §3a robot object for this (single) unit."""
    st = get_robot_state()
    try:
        from ws_handlers.app_ws import _rover_state
        last = _rover_state.get("last_heartbeat", 0.0)
        status = "online" if last and time.time() - float(last) < 5.0 else "offline"
    except Exception:
        status = "online"
    return {
        "id": ROBOT_ID,
        "name": settings.unit_name,
        "status": status,
        "battery_level": battery_percent(),
        "current_mode": app_mode(),
        "last_seen": iso(time.time()),
    }


def user_object(device_id: str, app_role: str, robot_id: str | None = None,
                username: str | None = None) -> dict:
    return {
        "id": device_id,
        "username": username or device_id,
        "role": app_role,
        "robot_id": robot_id,
    }


def location_object(tag: dict) -> dict:
    """tag_map entry → app location object (spec §7a)."""
    return {
        "id": f"loc-{tag['tag_id']}",
        "tag_id": tag["tag_id"],
        "name": tag["name"],
        "description": tag.get("notes", "") or "",
        "created_at": iso(tag.get("created_at")),
    }


def route_object(name: str, waypoints: list[str], loop: bool = True) -> dict:
    """patrol route (name-keyed) → app route object (spec §8a)."""
    # Waypoints are stored as tag names; the app speaks in location ids.
    from services import tag_map
    ids = []
    for wp in waypoints:
        tag = tag_map.find_by_name(wp) if wp else None
        ids.append(f"loc-{tag['tag_id']}" if tag else wp)
    return {
        "id": f"route-{name}",
        "name": name,
        "waypoints": ids,
        "is_looping": bool(loop),
        "loop": bool(loop),
    }


def person_object(record: dict) -> dict:
    """person_registry record → app person object (spec §13a).
    Phase 3: image_url points at the /media static mount of the recognition
    snapshot dir (the old /media/faces/... prefix never matched any mount)."""
    snap = record.get("snapshot_path")
    return {
        "id": record["person_key"],
        "name": record["name"],
        "notes": record.get("notes", "") or "",
        "registered_at": iso(record.get("created_at")),
        "image_url": f"/media/{os.path.basename(snap)}" if snap else None,
    }


def alert_object(n: dict) -> dict:
    """notification dict → app alert object (spec §12a)."""
    etype = n.get("event_type", "")
    atype = EVENT_TO_ALERT_TYPE.get(etype, "connection")
    if atype == "connection":
        # Unknown event types (e.g. MANUAL/test notifications): derive from
        # the title's keywords, else fall back to "connection".
        title = (n.get("title") or "").lower()
        if "fall" in title:
            atype = "fall"
        elif "unknown person" in title or "unrecognized" in title:
            atype = "unknown_person"
        elif "obstacle" in title or "cliff" in title or "hazard" in title:
            atype = "obstacle"
        elif "stop" in title:
            atype = "estop"
        elif "battery" in title:
            atype = "battery"
    return {
        "id": n["id"],
        "type": atype,
        "severity": SEV_TO_APP.get(n.get("severity", "INFO"), "info"),
        "robot_id": ROBOT_ID,
        "robot_name": settings.unit_name,
        "timestamp": iso(n.get("created_at")) or n.get("timestamp"),
        "description": n.get("description", ""),
        "location": n.get("location"),
        "last_tag": n.get("last_tag"),
        "safety": n.get("safety"),
        "confidence": None,
        "status": "dismissed" if n.get("acknowledged") else "active",
        # Phase 3: real snapshot URL when the event carried one (unknown-person
        # events); the REST route serves the same bytes with auth.
        "image_url": (f"/media/{n['image_file']}"
                      if n.get("image_file") else None),
    }


def emergency_object(n: dict) -> dict:
    """notification dict → app `emergency` event data (spec §12)."""
    return {
        "type": EVENT_TO_ALERT_TYPE.get(n.get("event_type", ""), "connection"),
        "location": n.get("location"),
        "message": n.get("title", "") + " — " + (n.get("description") or ""),
    }


def telemetry_event() -> dict:
    """App spec §4 telemetry event data."""
    st = get_robot_state()
    from services import demo_state
    from services import event_bus
    state = demo_state.snapshot()
    return {
        "battery_percent": battery_percent(),
        "mode": app_mode(),
        "operating_mode": operating_mode(),
        "connection_status": "connected",
        "is_emergency": bool(st.is_estop_active()),
        "current_location": current_location_name(),
        "demo_state": state,
        "event_bus": event_bus.stats(),
    }


def sensor_event() -> dict:
    """App spec §6 sensor_update event data (2 Hz)."""
    from services import sensor_service
    snap = sensor_service.get_snapshot()
    imu = snap.get("imu") or {}
    enc = (snap.get("wheel_encoders") or {}).get("speed_mps") or {}
    g = 9.81  # internal IMU reports g; the app expects m/s²
    return {
        "front_distance": snap.get("front_distance_m"),
        "rear_distance": snap.get("rear_distance_m"),
        "cliff_sensors": [bool(snap.get("left_cliff")),
                          bool(snap.get("right_cliff")), False, False],
        "imu": {
            "pitch": imu.get("pitch", 0.0),
            "roll": imu.get("roll", 0.0),
            "yaw": imu.get("yaw", 0.0),
            "accel_x": (imu.get("ax", 0.0) or 0.0) * g,
            "accel_y": (imu.get("ay", 0.0) or 0.0) * g,
            "accel_z": (imu.get("az", 0.0) or 0.0) * g,
        },
        "left_encoder_speed": enc.get("left_mps", 0.0),
        "right_encoder_speed": enc.get("right_mps", 0.0),
    }


def apriltag_event(det: dict) -> dict:
    """App spec §7 apriltag_detected event data."""
    return {
        "tag_id": det.get("tag_id"),
        "timestamp": det.get("timestamp"),
        "confidence": round(det.get("confidence") or 0.0, 3),
        "distance": det.get("distance_m"),
        "bearing": det.get("bearing_deg"),
    }


def person_event(track: dict) -> dict:
    """App spec §11 person_detected event data."""
    return {
        "is_known": bool(track.get("is_known")),
        "person_id": str(track.get("person_id")),
        "name": track.get("name") if track.get("is_known") else None,
        "confidence": track.get("confidence"),
        "image_url": None,
    }


_NAV_STATE_TO_APP = {
    "SEEK": "searching_tag",
    "APPROACH": "moving",
    "ALIGN": "moving",
    "ARRIVED": "arrived",
    "DOCKED": "arrived",
    "ABORT": "error",
    "PERSON_SEARCH": "searching_person",
    "CENTER_PERSON": "centering_person",
    "APPROACH_PERSON": "approaching_person",
    "FOLLOWING": "following",
}


def navigation_event() -> dict:
    """App spec §8 navigation_status from nav / patrol / dock sessions."""
    app = {
        "status": "idle",
        "current_location": current_location_name(),
        "target_location": None,
        "next_waypoint": None,
        "progress_percent": 0.0,
        "obstacle_state": "CLEAR",
        "patrol_state": "IDLE",
        "waypoint_index": 0,
        "waypoint_count": 0,
    }

    from services import patrol_service
    ps = patrol_service.status()
    sess = ps.get("session")
    if ps.get("active") and sess:
        app["patrol_state"] = "PAUSED" if sess.get("paused") else "RUNNING"
        wps = sess.get("waypoints") or []
        idx = sess.get("index", 0)
        app["waypoint_index"] = idx
        app["waypoint_count"] = len(wps)
        app["progress_percent"] = round(100.0 * idx / len(wps), 1) if wps else 0.0
        app["next_waypoint"] = sess.get("current_waypoint") or (
            wps[idx] if idx < len(wps) else None)
        app["target_location"] = app["next_waypoint"]

    from services import navigation_service
    nav = navigation_service.status()
    if nav:
        app["status"] = _NAV_STATE_TO_APP.get(nav.get("state", ""), "moving")
        if nav.get("target"):
            app["next_waypoint"] = nav.get("target")
        app["target_location"] = nav.get("final_target") or app["next_waypoint"]
        return app

    if ps.get("active") and sess:
        app["status"] = "blocked" if sess.get("blocked") else "moving"
        return app

    from services import docking_service
    dock = docking_service.status()
    if dock:
        app["status"] = _NAV_STATE_TO_APP.get(dock.get("state", ""), "moving")
        app["next_waypoint"] = "Dock"
        return app
    return app


def camera_status() -> dict:
    """App spec §11 camera status (rover phone is the only vision source).
    Phase 1 fix: stream liveness comes from the call service's node frame
    freshness (the old `frames_seen` key never existed in vision stats)."""
    from services import call_service
    streaming = (call_service.node_frame is not None
                 and (time.time() - call_service.node_last_seen) < 5.0)
    return {"is_streaming": bool(streaming), "stream_url": None}
