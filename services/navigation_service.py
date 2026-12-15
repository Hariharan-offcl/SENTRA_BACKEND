"""
SENTRA — Navigation service (Phase 9).

Generic "go to location X" engine — the docking state machine generalized to
any mapped tag (docking stays separate with its tighter alignment semantics).

NAVIGATION mode (owner "navigation_service"):
    SEEK      rotate until the target tag is visible (timeout → abort)
    APPROACH  bearing-steered drive; slow near; ARRIVED when tag distance
              ≤ NAV_ARRIVE_M; tag lost > DOCK_TAG_LOST_GRACE_S → SEEK
    ARRIVED   stop → STANDBY, NAVIGATION event pushed to /ws/alerts

Voice ("SENTRA KITCHEN") → voice_service resolves "kitchen" via the tag map →
navigation_service.go_to(tag_id) drives this engine. Safety gate active
throughout; manual takeover / e-stop / mode change cancels.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Optional

from core import config as core_config
from core.state import get_robot_state, NAVIGATION, STANDBY
from services import safety_events

logger = logging.getLogger(__name__)

ENGINE_TICK_S = 0.1
BLOCK_RETRY_WINDOW_S = 3.0

_lock = threading.RLock()
_session: Optional[dict] = None
_engine_thread: threading.Thread | None = None
_engine_stop = threading.Event()


def _log_event(detail: dict, severity: str = "INFO") -> None:
    try:
        safety_events.report("NAVIGATION", detail, severity=severity)
    except Exception:
        pass


def _latest_detection(tag_id: int, max_age_s: float) -> Optional[dict]:
    from services import apriltag_service
    det = apriltag_service.get_last_seen(tag_id)
    if det and (time.time() - det["timestamp"]) <= max_age_s:
        return det
    return None


# ── Session API ──────────────────────────────────────────────────────────────

def _plan_hops(target_name: str, tag_id: int) -> tuple[list[dict], Optional[str]]:
    """Phase 5 (P11): plan the hop list through the taught route graph.
    Returns (hops, current_location_name). Falls back to a single direct hop
    whenever the graph can't help (no current fix, no path, stale edges) —
    a sparse graph must never make go_to refuse."""
    from services import tag_map, route_graph, localization_service, rover_perception
    direct = [{"name": target_name, "tag_id": int(tag_id)}]
    require_taught = rover_perception.configured()
    try:
        localization = localization_service.get_localization()
        loc = localization.get("last_known") or {}
        if require_taught and not localization.get("localized_recently"):
            loc = {}
        current = loc.get("name")
    except Exception:
        current = None
    visible = _latest_detection(tag_id, max_age_s=1.0)
    fallback = direct if not require_taught or visible else []
    if not current or current == target_name:
        return fallback, current
    path = route_graph.find_path(current, target_name, taught_only=require_taught)
    if not path or len(path) < 2:
        return fallback, current
    hops = []
    for previous, name in zip(path, path[1:]):
        t = tag_map.find_by_name(name)
        if t is None:
            return fallback, current
        hops.append({"name": name, "tag_id": int(t["tag_id"]),
                      "motion": route_graph.segment(previous, name)})
    if not hops:
        return fallback, current
    return hops, current


def go_to(tag_id: int, target_name: str, source: str = "voice", search_person: bool = False) -> dict:
    """Start navigating to the location bound to tag_id. When the taught
    route graph knows a path from the current location, the session walks it
    hop by hop (P11); otherwise it is the original direct per-tag nav."""
    global _session
    st = get_robot_state()
    if st.is_estop_active():
        return {"ok": False, "error": "estop_latched"}
    hops, prev_node = _plan_hops(target_name, tag_id)
    if not hops:
        return {"ok": False, "error": "no_confirmed_route_or_visible_target"}
    result = st.request_mode(NAVIGATION, requested_by="navigation_service")
    if not result.get("accepted"):
        return {"ok": False, "error": f"mode_unavailable ({st.get_mode()})"}

    with _lock:
        _session = {
            "id": f"nav-{int(time.time())}",
            "state": "REPLAY_SEGMENT" if hops[0].get("motion") else "SEEK",
            "tag_id": int(hops[0]["tag_id"]),
            "target": hops[0]["name"],
            "final_target": target_name,
            "source": source,
            "started_at": time.time(),
            "state_started_at": time.time(),
            "blocked_since": None,
            "search_direction": 1,
            "hops": hops,
            "hop_index": 0,
            "prev_node": prev_node,
            "completed_hops": [],
            "search_person": search_person,
        }
    hop_desc = " → ".join(h["name"] for h in hops)
    logger.info("Navigation %s: go to '%s' via %s%s",
                _session["id"], target_name, source,
                f" | hops: {hop_desc}" if len(hops) > 1 else "")
    _log_event({"event": "started", "target": target_name, "tag_id": tag_id,
                "source": source,
                "hops": [h["name"] for h in hops] if len(hops) > 1 else None})
    return {"ok": True, "session": status()}


def cancel(reason: str = "cancelled") -> dict:
    global _session
    with _lock:
        had = _session is not None
        if _session:
            _session["ended_reason"] = reason
            _session = None
    from services.motor_service import stop_all
    stop_all("nav_cancel")
    st = get_robot_state()
    if st.get_mode() == NAVIGATION:
        st.request_mode(STANDBY, requested_by="navigation_service")
    if had:
        logger.info("Navigation cancelled (%s)", reason)
        _log_event({"event": "cancelled", "reason": reason})
    return {"ok": True, "was_active": had}


def status() -> Optional[dict]:
    with _lock:
        if _session is None:
            return None
        sess = dict(_session)
        sess["age_s"] = round(time.time() - sess["started_at"], 1)
        sess["hop_index"] = sess.get("hop_index", 0)
        sess["hop_count"] = len(sess.get("hops") or [])
        sess["final_target"] = sess.get("final_target") or sess["target"]
        return sess


# ── State handlers (mirror docking semantics, looser arrival) ───────────────

def _set_state(sess: dict, new_state: str) -> None:
    with _lock:
        if _session and _session["id"] == sess["id"]:
            _session["state"] = new_state
            _session["state_started_at"] = time.time()
            _session["blocked_since"] = None
    logger.info("Nav %s: %s → %s", sess["id"], sess["state"], new_state)


def _handle_gate_refusal(sess: dict) -> None:
    from services.motor_service import stop_all
    stop_all("nav_gate")
    now = time.time()
    with _lock:
        if _session and _session["id"] == sess["id"]:
            if _session["blocked_since"] is None:
                _session["blocked_since"] = now
            blocked_for = now - _session["blocked_since"]
        else:
            blocked_for = 0.0
    if blocked_for > BLOCK_RETRY_WINDOW_S and sess["state"] == "APPROACH":
        _set_state(sess, "SEEK")


def _state_seek(sess: dict) -> None:
    from services.motor_service import apply_wheel_speeds
    if time.time() - sess["state_started_at"] > core_config.NAV_SEARCH_TIMEOUT_S:
        logger.warning("Nav %s: search timed out — entering recovery scan", sess["id"])
        _log_event({"event": "search_timeout", "target": sess["target"],
                    "recovery": True}, severity="WARNING")
        cancel("search_timeout")
        return
    det = _latest_detection(sess["tag_id"], max_age_s=core_config.PATROL_CONFIRM_FRESH_S)
    if det is not None:
        _set_state(sess, "APPROACH")
        return
    direction = 1 if sess.get("search_direction", 1) > 0 else -1
    duty = core_config.DOCK_SEARCH_TURN_DUTY
    decision = apply_wheel_speeds(direction * duty, -direction * duty,
                                  owner="navigation_service", mode=NAVIGATION)
    if not decision.get("applied"):
        _handle_gate_refusal(sess)




def _state_recovery_scan(sess: dict) -> None:
    """Prompt 24 — Strategy 2: self-rescue when the target tag is not visible.

    Phase A  Slow 360° rotation scanning for ANY known tag.
    Phase B  Drive forward briefly then rescan (up to MAX_RECOVERY_ATTEMPTS times).
    Phase C  Give up: stop motors, fire ROBOT_LOST alert, end session.

    The safety layer remains fully active throughout — ultrasonic + cliff IR
    will halt motors exactly as during normal autonomous operation.
    """
    from services import rover_perception
    from services.motor_service import apply_wheel_speeds, stop_all
    if rover_perception.configured():
        _robot_lost(sess)
        return

    # ── Initialise recovery sub-state on first entry ──────────────────────
    if "recovery" not in sess:
        sess["recovery"] = {
            "phase": "A",          # A = scan, B = forward burst
            "attempt": 0,
            "scan_start": time.time(),
            "forward_start": None,
        }
    r = sess["recovery"]

    # ── Phase A: slow 360° scan ───────────────────────────────────────────
    if r["phase"] == "A":
        # First check whether ANY known tag is now visible.
        try:
            from services import localization_service
            loc = localization_service.get_localization()
            last = loc.get("last_known") or {}
            if last.get("tag_id") is not None and last.get("confidence", 0) >= 2:
                recovered_tag = int(last["tag_id"])
                recovered_name = last.get("name", "unknown")
                logger.info("Nav %s: recovery found tag %s (%s) — resuming navigation",
                            sess["id"], recovered_tag, recovered_name)
                _log_event({"event": "recovery_success", "recovered_at": recovered_name,
                            "target": sess["target"]})
                # Re-route from recovered location to original target
                from services import tag_map, route_graph
                target_tag = sess.get("tag_id")
                target_name = sess.get("final_target") or sess.get("target")
                hops_new, _ = _plan_hops(target_name, target_tag)
                with _lock:
                    if _session and _session["id"] == sess["id"]:
                        _session["hops"] = hops_new
                        _session["hop_index"] = 0
                        _session["tag_id"] = hops_new[0]["tag_id"]
                        _session["target"] = hops_new[0]["name"]
                        _session.pop("recovery", None)
                _set_state(sess, "SEEK")
                return
        except Exception as exc:
            logger.debug("Nav recovery: localization check failed: %s", exc)

        # Still scanning: rotate slowly
        elapsed = time.time() - r["scan_start"]
        if elapsed < 8.0:  # ~8 s ≈ slow 360° at half speed
            duty = core_config.RECOVERY_SCAN_DUTY
            direction = 1 if sess.get("search_direction", 1) > 0 else -1
            apply_wheel_speeds(direction * duty, -direction * duty,
                               owner="navigation_service", mode=NAVIGATION)
            return
        # Scan complete — no tag found → Phase B (or give up)
        if r["attempt"] >= core_config.MAX_RECOVERY_ATTEMPTS:
            _robot_lost(sess)
            return
        r["phase"] = "B"
        r["forward_start"] = time.time()
        stop_all("recovery_scan_done")
        logger.info("Nav %s: recovery scan attempt %d — driving forward",
                    sess["id"], r["attempt"] + 1)

    # ── Phase B: drive forward briefly, then rescan ───────────────────────
    if r["phase"] == "B":
        elapsed_fwd = time.time() - (r["forward_start"] or time.time())
        if elapsed_fwd < core_config.RECOVERY_FORWARD_S:
            # Slow forward movement; safety layer blocks if obstacle detected
            decision = apply_wheel_speeds(
                core_config.RECOVERY_SCAN_DUTY,
                core_config.RECOVERY_SCAN_DUTY,
                owner="navigation_service", mode=NAVIGATION,
            )
            if not decision.get("applied"):
                # Obstacle blocked forward movement — skip to rescan immediately
                r["phase"] = "A"
                r["attempt"] += 1
                r["scan_start"] = time.time()
            return
        # Forward burst complete → back to Phase A for a fresh scan
        stop_all("recovery_forward_done")
        r["attempt"] += 1
        r["phase"] = "A"
        r["scan_start"] = time.time()


def _robot_lost(sess: dict) -> None:
    """Phase C: recovery failed — stop and alert the caregiver."""
    global _session
    from services.motor_service import stop_all
    stop_all("robot_lost")
    last_known = "unknown location"
    try:
        from services import localization_service
        loc = localization_service.get_localization()
        name = (loc.get("last_known") or {}).get("name")
        if name:
            last_known = name
    except Exception:
        pass
    description = (f"Robot cannot find landmarks near {last_known} "
                   f"— manual assist needed to drive it near an AprilTag")
    logger.warning("Nav %s: ROBOT_LOST — %s", sess["id"], description)
    _log_event({"event": "robot_lost", "last_known": last_known,
                "target": sess.get("target")}, severity="WARNING")
    try:
        safety_events.report("ROBOT_LOST",
                             {"description": description,
                              "last_known": last_known,
                              "target": sess.get("target")},
                             severity="WARNING")
    except Exception as exc:
        logger.error("Nav: failed to push ROBOT_LOST alert: %s", exc)
    with _lock:
        _session = None
    st = get_robot_state()
    if st.get_mode() == NAVIGATION:
        st.request_mode(STANDBY, requested_by="navigation_service")

def _state_approach(sess: dict) -> None:
    from services.motor_service import apply_wheel_speeds
    if time.time() - sess["state_started_at"] > core_config.NAV_APPROACH_TIMEOUT_S:
        logger.warning("Nav %s: approach timed out", sess["id"])
        _log_event({"event": "approach_timeout", "target": sess["target"]}, severity="WARNING")
        cancel("approach_timeout")
        return
    det = _latest_detection(sess["tag_id"], max_age_s=core_config.DOCK_TAG_LOST_GRACE_S)
    if det is None:
        from services import rover_perception
        if rover_perception.configured():
            _robot_lost(sess)
            return
        logger.warning("Nav %s: tag lost -> re-seeking", sess["id"])
        _set_state(sess, "SEEK")
        return

    distance = det.get("distance_m")
    bearing = det.get("bearing_deg") or 0.0
    if distance is not None and distance <= core_config.NAV_ARRIVE_M:
        _arrived(sess)
        return

    duty = (core_config.DOCK_NEAR_DUTY if distance is not None
            and distance < core_config.DOCK_SLOW_M else core_config.DOCK_APPROACH_DUTY)
    steer = max(-40.0, min(40.0, bearing * core_config.DOCK_STEER_GAIN))
    from services.sensor_fusion import get_speed_decision
    left, right, _tier, _reason = get_speed_decision(duty - steer, duty + steer)
    decision = apply_wheel_speeds(left, right,
                                  owner="navigation_service", mode=NAVIGATION)
    if not decision.get("applied"):
        _handle_gate_refusal(sess)
    else:
        with _lock:
            if _session and _session["id"] == sess["id"]:
                _session["blocked_since"] = None


def _state_replay_segment(sess: dict) -> None:
    """Play bounded taught wheel instructions, then re-acquire the next tag."""
    from services.motor_service import apply_wheel_speeds, stop_all
    motion = sess["hops"][sess["hop_index"]]["motion"]
    elapsed = time.time() - sess["state_started_at"]
    if _latest_detection(sess["tag_id"], max_age_s=0.7):
        stop_all("segment_tag_seen")
        _set_state(sess, "APPROACH")
        return
    for step in motion:
        elapsed -= step["seconds"]
        if elapsed <= 0:
            decision = apply_wheel_speeds(step["left"], step["right"],
                                          owner="navigation_service", mode=NAVIGATION)
            if not decision.get("applied"):
                cancel("taught_segment_blocked")
            return
    _robot_lost(sess)


def _get_tracked_person(person_id=None):
    from services.person_detection import get_tracked
    tracked = get_tracked()
    return next((person for person in tracked if person["age_s"] < 1.0
                 and (person_id is None or person["person_id"] == person_id)), None)


def _state_person_search(sess: dict) -> None:
    from services.motor_service import apply_wheel_speeds
    if time.time() - sess["state_started_at"] > core_config.NAV_SEARCH_TIMEOUT_S:
        logger.warning("Nav %s: person search timed out", sess["id"])
        _log_event({"event": "person_search_timeout"}, severity="WARNING")
        cancel("person_search_timeout")
        return

    person = _get_tracked_person(sess.get("person_id"))
    if person is not None and person["age_s"] < 1.0:
        with _lock:
            if _session and _session["id"] == sess["id"]:
                _session["person_id"] = person["person_id"]
        logger.info("Nav %s: Person detected, transitioning to CENTER_PERSON", sess["id"])
        _set_state(sess, "CENTER_PERSON")
        return

    # Slowly rotate to search
    duty = max(20.0, core_config.DOCK_SEARCH_TURN_DUTY * 0.8)
    decision = apply_wheel_speeds(duty, -duty, owner="navigation_service", mode=NAVIGATION)
    if not decision.get("applied"):
        _handle_gate_refusal(sess)


def _state_center_person(sess: dict) -> None:
    from services.motor_service import apply_wheel_speeds
    if time.time() - sess["state_started_at"] > core_config.NAV_APPROACH_TIMEOUT_S:
        logger.warning("Nav %s: center person timed out", sess["id"])
        cancel("center_person_timeout")
        return

    person = _get_tracked_person(sess.get("person_id"))
    if person is None or person["age_s"] > 2.0:
        logger.warning("Nav %s: person lost -> re-seeking", sess["id"])
        from services.motor_service import stop_all
        stop_all("person_lost")
        _set_state(sess, "PERSON_SEARCH")
        return

    x, y, w, h = person["bbox"]
    center_x = x + (w / 2.0)
    frame_width = float(person.get("frame_width") or 640.0)
    margin = frame_width * 0.15
    mid = frame_width / 2.0

    if center_x < (mid - margin):
        # LEFT -> rotate left
        from services.sensor_fusion import get_speed_decision
        left, right, _, _ = get_speed_decision(-20.0, 20.0)
        decision = apply_wheel_speeds(left, right, owner="navigation_service", mode=NAVIGATION)
        if not decision.get("applied"):
            _handle_gate_refusal(sess)
    elif center_x > (mid + margin):
        # RIGHT -> rotate right
        from services.sensor_fusion import get_speed_decision
        left, right, _, _ = get_speed_decision(20.0, -20.0)
        decision = apply_wheel_speeds(left, right, owner="navigation_service", mode=NAVIGATION)
        if not decision.get("applied"):
            _handle_gate_refusal(sess)
    else:
        # CENTER -> stop rotation, proceed to APPROACH
        from services.motor_service import stop_all
        stop_all("center_achieved")
        _set_state(sess, "APPROACH_PERSON")


def _state_approach_person(sess: dict) -> None:
    from services.motor_service import apply_wheel_speeds, stop_all
    if time.time() - sess["state_started_at"] > core_config.NAV_APPROACH_TIMEOUT_S:
        logger.warning("Nav %s: approach person timed out", sess["id"])
        cancel("approach_person_timeout")
        return

    person = _get_tracked_person(sess.get("person_id"))
    if person is None or person["age_s"] > 2.0:
        logger.warning("Nav %s: person lost -> stopping and re-seeking", sess["id"])
        stop_all("person_lost")
        _set_state(sess, "PERSON_SEARCH")
        return

    from core.safety import get_safety_layer
    sensors = get_safety_layer().read_sensors()
    front = sensors.get("front_distance_m")

    # Stop when safe distance is reached
    safe_dist = core_config.FRONT_OBSTACLE_STOP_M + 0.15
    if front is not None and front <= safe_dist:
        _set_state(sess, "PERSON_REACHED")
        return

    # Check centering drift, if they moved horizontally, go back to centering
    x, y, w, h = person["bbox"]
    center_x = x + (w / 2.0)
    frame_width = float(person.get("frame_width") or 640.0)
    margin = frame_width * 0.25 # Slightly looser margin while moving forward
    mid = frame_width / 2.0
    if center_x < (mid - margin) or center_x > (mid + margin):
        stop_all("person_drifted")
        _set_state(sess, "CENTER_PERSON")
        return

    # Move forward only when safe
    from services.sensor_fusion import get_speed_decision
    left, right, _, _ = get_speed_decision(30.0, 30.0)
    decision = apply_wheel_speeds(left, right, owner="navigation_service", mode=NAVIGATION)
    if not decision.get("applied"):
        _handle_gate_refusal(sess)


def _state_person_reached(sess: dict) -> None:
    from services.motor_service import stop_all
    stop_all("person_reached")
    _set_state(sess, "FOLLOWING")
    with _lock:
        if _session and _session["id"] == sess["id"]:
            _session["person_lost_since"] = None
    _log_event({"event": "person_reached", "target": sess.get("target"),
                "next_state": "FOLLOWING"})


def _state_following(sess: dict) -> None:
    from services.motor_service import apply_wheel_speeds, stop_all
    person = _get_tracked_person(sess.get("person_id"))
    now = time.time()
    if person is None or person.get("age_s", 99) > 1.0:
        with _lock:
            if _session and _session["id"] == sess["id"]:
                lost_at = _session.get("person_lost_since")
                if lost_at is None:
                    lost_at = now
                    _session["person_lost_since"] = lost_at
            else:
                lost_at = now
        stop_all("follow_person_missing")
        if now - lost_at >= core_config.FOLLOW_LOST_TIMEOUT_S:
            _set_state(sess, "PERSON_SEARCH")
        return
    with _lock:
        if _session and _session["id"] == sess["id"]:
            _session["person_lost_since"] = None
    from core.safety import get_safety_layer
    front = get_safety_layer().read_sensors().get("front_distance_m")
    if isinstance(front, (int, float)) and front < core_config.FOLLOW_MIN_DIST_M:
        stop_all("follow_too_close")
        return
    x, _y, w, _h = person["bbox"]
    center_x = x + w / 2.0
    frame_width = float(person.get("frame_width") or 640.0)
    margin = frame_width * 0.15
    mid = frame_width / 2.0
    if center_x < mid - margin:
        requested = (-18.0, 18.0)
    elif center_x > mid + margin:
        requested = (18.0, -18.0)
    elif front is not None and front > core_config.FOLLOW_MAX_DIST_M:
        requested = (20.0, 20.0)
    else:
        stop_all("follow_distance_maintained")
        return
    from services.sensor_fusion import get_speed_decision
    left, right, _, _ = get_speed_decision(*requested)
    decision = apply_wheel_speeds(left, right, owner="navigation_service", mode=NAVIGATION)
    if not decision.get("applied"):
        _handle_gate_refusal(sess)


def _arrived(sess: dict) -> None:
    """Phase 5 (P11): arrival at the CURRENT hop. Intermediate hops advance
    the session to the next hop (teaching the driven edge into the graph);
    the final hop ends the session like the old single-hop arrival."""
    global _session
    with _lock:
        if _session is None or _session["id"] != sess["id"]:
            return
        hops = _session.get("hops") or []
        i = _session.get("hop_index", 0)
        hop = hops[i] if i < len(hops) else {
            "name": _session["target"], "tag_id": _session["tag_id"]}
        _session["completed_hops"].append(hop["name"])
        completed = _session["completed_hops"]
        prev_node = (_session.get("prev_node")
                     if len(completed) == 1 else completed[-2])
        next_i = i + 1
        advance = next_i < len(hops)
        if advance:
            nxt = hops[next_i]
            _session["hop_index"] = next_i
            _session["tag_id"] = nxt["tag_id"]
            _session["target"] = nxt["name"]
            _session["state"] = "REPLAY_SEGMENT" if nxt.get("motion") else "SEEK"
            _session["state_started_at"] = time.time()
            _session["blocked_since"] = None
            _session["prev_node"] = hop["name"]
        else:
            final = _session.get("final_target") or hop["name"]
            # After final arrival, if search_person flag is set, transition to search.
            # We assume voice command sets this flag, but we'll default to it here if it's a person search.
            if _session.get("search_person"):
                _session["state"] = "PERSON_SEARCH"
                _session["state_started_at"] = time.time()
                _session["blocked_since"] = None
                do_search = True
            else:
                _session = None
                do_search = False
    # Teach the edge we just drove (auto-learning, never raises).
    from services import route_graph
    route_graph.observe_traversal(prev_node, hop["name"])

    from services.motor_service import stop_all
    stop_all("nav_done")
    if advance:
        logger.info("Nav: hop arrived at '%s' +' next hop '%s'",
                    hop["name"], nxt["name"])
        _log_event({"event": "hop", "arrived": hop["name"],
                    "next": nxt["name"]})
        return
    if do_search:
        logger.info("Nav: ARRIVED at '%s'. Starting PERSON_SEARCH", final)
        _log_event({"event": "arrived", "target": final, "tag_id": hop["tag_id"]})
        return
        
    st = get_robot_state()
    if st.get_mode() == NAVIGATION:
        st.request_mode(STANDBY, requested_by="navigation_service")
    logger.info("Nav: ARRIVED at '%s' (tag %s)", final, hop["tag_id"])
    _log_event({"event": "arrived", "target": final, "tag_id": hop["tag_id"]})


# ── Engine ───────────────────────────────────────────────────────────────────

def _engine_loop() -> None:
    handlers = {
        "REPLAY_SEGMENT": _state_replay_segment,
        "SEEK": _state_seek,
        "RECOVERY_SCAN": _state_recovery_scan,
        "APPROACH": _state_approach, 
        "PERSON_SEARCH": _state_person_search, 
        "CENTER_PERSON": _state_center_person,
        "APPROACH_PERSON": _state_approach_person,
        "PERSON_REACHED": _state_person_reached,
        "FOLLOWING": _state_following,
    }
    logger.info("Navigation engine started (tick=%.2fs)", ENGINE_TICK_S)
    while not _engine_stop.is_set():
        sess = status()
        if sess is None:
            _engine_stop.wait(ENGINE_TICK_S)
            continue
        st = get_robot_state()
        if st.is_estop_active() or st.get_mode() != NAVIGATION:
            reason = "estop" if st.is_estop_active() else f"mode_changed_to_{st.get_mode()}"
            cancel(reason)
            continue
        handler = handlers.get(sess["state"])
        if handler:
            try:
                handler(sess)
            except Exception as exc:
                logger.error("Nav %s error: %s", sess["id"], exc)
                cancel("engine_error")
        _engine_stop.wait(ENGINE_TICK_S)
    logger.info("Navigation engine stopped")


def start_engine() -> None:
    global _engine_thread
    if _engine_thread is not None and _engine_thread.is_alive():
        return
    _engine_stop.clear()
    _engine_thread = threading.Thread(target=_engine_loop, name="sentra-nav", daemon=True)
    _engine_thread.start()


def stop_engine() -> None:
    _engine_stop.set()
