"""
SENTRA — Final app multiplexed WebSocket (Phase 21).

The single socket the final Flutter spec uses:

    ws://<pi-ip>:8080/ws?token=<jwt>

Envelope both directions (exact app-spec format):
    {"event": "...", "data": {...}}

Server → app push loops (per connected client):
    telemetry          1 Hz   (app spec §4)
    sensor_update      2 Hz   (app spec §6)
    apriltag_detected  on visible-set change (app spec §7)
    person_detected    on tracked-set change (app spec §11)
    navigation_status  1 Hz during autonomous movement (app spec §8/9)
    alert / emergency  instant, from the safety-event listener (app spec §12)

App → server handling:
    control_move / control_stop / control_estop   (§5 — motion controller)
    voice_command                                 (§10 — voice_service)
    camera_status                                 (§11/§17 — rover phone)
    ping → pong                                   (§15 keep-alive)

Token: ?token= JWT (Phase 15 verification); enforcement follows
SENTRA_AUTH_ENFORCED (when off, the socket accepts anonymous viewers).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Optional

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from core import auth as core_auth
from core import config as core_config
from services import compat_map as cm
from services import device_registry, motor_service
from services.connection_manager import connection_manager

router = APIRouter(tags=["WebSocket"])
logger = logging.getLogger(__name__)


async def send_event(ws: WebSocket, event: str, data: dict) -> None:
    await ws.send_text(json.dumps({"event": event, "data": data}))


# Direct-push registry for the multiplexed /ws socket itself (the phase-21
# test also injects fake clients here). push_event fans out to BOTH this set
# and any legacy role-USER sockets, without duplicating a client.
_clients: set = set()


# Event loop captured from whichever context first runs push_event, so sync
# endpoints (no running loop in their thread) can still schedule pushes.
# The phase-21 test also assigns this directly.
_alert_loop = None


def push_event(event: str, data: dict, *, include_rover: bool = False) -> None:
    """Thread-safe push of one event to every connected app client.

    May be called from a sync endpoint (no running loop in this thread —
    Phase 0 fix: that used to raise inside asyncio.get_event_loop() and
    turn the whole request into a 500) or from a background thread. When no
    loop is known yet, remember one for later pushes.
    """
    import asyncio as _aio
    global _alert_loop
    try:
        loop = _aio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is None:
        loop = _alert_loop
    elif _alert_loop is not loop:
        _alert_loop = loop
    if loop is None or loop.is_closed():
        return  # nothing we can schedule onto yet

    payload = json.dumps({"event": event, "data": data})

    async def _send_raw(_ws, _payload: str) -> None:
        await _ws.send_text(_payload)

    # Multiplexed /ws clients first, then any legacy role-USER sockets
    # (skipping duplicates already in _clients).
    targets = list(_clients)
    for ws in connection_manager.get_connections_by_role("USER"):
        if ws not in _clients:
            targets.append(ws)
    if include_rover:
        targets.extend(ws for ws in connection_manager.get_connections_by_role("ROVER")
                       if ws.scope.get("path") == "/ws/rover" and ws not in targets)
    for ws in targets:
        try:
            _aio.run_coroutine_threadsafe(_send_raw(ws, payload), loop)
        except RuntimeError:
            pass  # loop shutting down


# ── Safety events → alert / emergency (instant push) ─────────────────────────

def _on_safety_event(event: dict, notification: dict | None = None) -> None:
    try:
        from services import notification_service
        n = notification or notification_service.from_safety_event(event)
        if n is None:
            return
        push_event("alert", cm.alert_object(n))
        if event.get("severity") == "DANGER":
            push_event("emergency", cm.emergency_object(n))
        if (event.get("type") == "PERSON_UNKNOWN"
                and event.get("detail", {}).get("from_rover") is True):
            from core.state import EVENT_HOLD, get_robot_state
            from routers import compat
            from services import motor_service
            get_robot_state().request_mode(EVENT_HOLD, requested_by="fall_detection")
            motor_service.stop_all("unknown_person_call")
            compat.start_ringing_call(
                cm.ROBOT_ID,
                emergency=True,
                source_alert_id=n["id"] if notification is not None else None,
            )
    except Exception as exc:
        logger.error("compat safety push failed: %s", exc)


# ── App → server handlers ────────────────────────────────────────────────────

def _handle_control_move(data: dict) -> None:
    from services.motion_controller import get_motion_controller
    mc = get_motion_controller()
    try:
        left = float(data.get("left_speed", 0.0)) * 100.0
        right = float(data.get("right_speed", 0.0)) * 100.0
    except (TypeError, ValueError):
        return
    mc.set_wheel_target(left, right, source="app_compat_ws", stream=True)


def _handle_voice_command(data: dict) -> None:
    from services import voice_service
    result = voice_service.execute(str(data.get("command", "")),
                                   target=(data.get("target") or None))
    if not result.get("handled") and result.get("error") == "missing_target":
        push_event("voice_error", result)
    logger.info("voice_command: %s", result)


def _handle_estop() -> None:
    result = motor_service.trigger_estop()
    logger.critical("E-STOP triggered via app compat WS")
    push_event("telemetry", cm.telemetry_event())
    return result


# ── Push loops ───────────────────────────────────────────────────────────────

async def _push_loop(ws: WebSocket, jti: str | None = None) -> None:
    """All periodic pushes for one client in a single task."""
    last_sensors = time.time()
    last_tags_sig = None
    last_persons_sig = None
    last_nav = ""

    while True:
        if jti and device_registry.token_state(jti) != "active":
            await ws.close(code=4401)
            return
        await send_event(ws, "telemetry", cm.telemetry_event())

        now = time.time()
        if now - last_sensors >= 0.5:
            last_sensors = now
            await send_event(ws, "sensor_update", cm.sensor_event())

        # apriltag_detected — only on visible-set change
        from services import apriltag_service
        visible = apriltag_service.get_visible()
        sig = tuple(sorted((d["tag_id"], round(d.get("confidence") or 0, 2))
                           for d in visible))
        if sig != last_tags_sig:
            last_tags_sig = sig
            for det in visible:
                await send_event(ws, "apriltag_detected", cm.apriltag_event(det))

        # person_detected — only on tracked-set change
        from services import person_detection
        tracks = person_detection.get_tracked()
        psig = tuple(sorted((t["person_id"], round(t.get("confidence") or 0, 2),
                             bool(t.get("is_known")), t.get("name") or "")
                            for t in tracks))
        if psig != last_persons_sig:
            last_persons_sig = psig
            for tr in tracks:
                await send_event(ws, "person_detected", cm.person_event(tr))

        # navigation_status — during autonomy (throttled to 1 Hz)
        nav = cm.navigation_event()
        nav_sig = (nav["status"], nav.get("next_waypoint"))
        if nav["status"] != "idle" or nav_sig != last_nav:
            if nav["status"] != "idle" or now - getattr(_push_loop, "_last_nav_at", 0) >= 1.0:
                _push_loop._last_nav_at = now
                last_nav = nav_sig
                await send_event(ws, "navigation_status", nav)

        await asyncio.sleep(1.0)  # telemetry cadence = loop cadence


# ── Connection lifecycle ─────────────────────────────────────────────────────

def _flat_inbound(raw: str) -> tuple[str, dict]:
    msg = json.loads(raw)
    if not isinstance(msg, dict):
        return "", {}
    if "type" in msg:
        return str(msg["type"]), {k: v for k, v in msg.items() if k != "type"}
    if "event" in msg:
        return str(msg["event"]), dict(msg.get("data") or {})
    return "", {}

async def _recv_loop(ws: WebSocket, jti: str | None = None) -> None:
    while True:
        raw = await ws.receive_text()
        if jti and device_registry.token_state(jti) != "active":
            await ws.close(code=4401)
            return
        try:
            event, data = _flat_inbound(raw)
        except json.JSONDecodeError:
            continue

        if event == "ping":
            await send_event(ws, "pong", {})
        elif event == "resync":
            await send_event(ws, "telemetry", cm.telemetry_event())
            await send_event(ws, "sensor_update", cm.sensor_event())
            await send_event(ws, "navigation_status", cm.navigation_event())
            from services import demo_state
            await send_event(ws, "demo_state", demo_state.snapshot())
        elif event == "control_move":
            _handle_control_move(data)
        elif event == "control_stop":
            from services.motion_controller import get_motion_controller
            get_motion_controller().stop("app_compat_ws")
        elif event == "control_estop":
            _handle_estop()
        elif event == "voice_command":
            _handle_voice_command(data)
        elif event == "camera_status":
            logger.info("Rover camera status: %s", data)
            push_event("camera_status", data)  # relay to other clients
        else:
            logger.debug("compat WS unknown event: %s", event)


@router.websocket("/ws")
async def compat_app_socket(websocket: WebSocket):
    token = websocket.query_params.get("token", "").strip()
    if core_auth.AUTH_ENFORCED:
        if not token:
            await websocket.accept()
            await websocket.close(code=4401)
            return
        try:
            ctx = core_auth.verify_token(token)
        except Exception:
            await websocket.accept()
            await websocket.close(code=4401)
            return
        if ctx.kind == "node":
            await websocket.accept()
            await websocket.close(code=4401)
            return
        device_id = ctx.device_id
    else:
        device_id = token or f"anon-{id(websocket)}"

    await connection_manager.connect(websocket, role="USER", user_id=device_id)
    _clients.add(websocket)
    jti = ctx.jti if core_auth.AUTH_ENFORCED else None
    pusher = asyncio.create_task(_push_loop(websocket, jti))
    try:
        from routers import compat
        for call in compat.ringing_calls():
            await send_event(websocket, "call_incoming", call)
        await _recv_loop(websocket, jti)
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.error("/ws error: %s", exc)
    finally:
        pusher.cancel()
        _clients.discard(websocket)
        connection_manager.disconnect(websocket)
