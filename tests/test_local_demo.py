import asyncio
import time
from unittest.mock import patch

from core.safety import SafetyLayer
from core.state import MANUAL, RobotState


def test_directional_clearance_and_bounded_cliff_retreat():
    robot = RobotState()
    robot.request_mode(MANUAL, requested_by="test")
    safety = SafetyLayer()
    sensor = {"front_distance_m": 0.1, "rear_distance_m": 1.0,
              "cliff_valid": True, "left_cliff": False,
              "ultrasonic_sample_at": time.time(), "cliff_sample_at": time.time()}
    writes = []
    safety.wire(lambda left, right: writes.append((left, right)), lambda: dict(sensor))
    with patch("core.safety.get_robot_state", return_value=robot):
        assert not safety.check_and_apply("test", MANUAL, 20, 0)["applied"]
        assert safety.check_and_apply("test", MANUAL, -20, -20)["applied"]
        sensor["left_cliff"] = True
        assert safety.check_and_apply("test", MANUAL, -20, -20)["applied"]
        assert writes[-1] == (-15, -15)
        safety._cliff_retreat_started -= 1
        assert not safety.check_and_apply("test", MANUAL, -20, -20)["applied"]
        assert writes[-1] == (0, 0)
        sensor.update(left_cliff=False, rear_distance_m=None)
        assert not safety.check_and_apply("test", MANUAL, -20, -20)["applied"]


def test_emergency_invite_uses_the_caregiver_accept_registry():
    from routers import compat
    from services import emergency_call

    session = {"session_id": "EMG-demo", "started_at": time.time(),
               "state": "RINGING", "reason": "FALL", "evidence": {}}
    with patch.object(compat, "_calls", {}), patch.object(compat, "_schedule_call_expiry"), \
         patch.object(emergency_call, "ack"):
        asyncio.run(emergency_call._broadcast("invite", session))
        response = compat.call_accept(session["session_id"])
        assert response.status_code == 200
        assert compat._calls[session["session_id"]]["status"] == "active"


def test_taught_segments_are_directional(tmp_path):
    from services import route_graph

    with patch.object(route_graph, "_path", str(tmp_path / "routes.json")), \
         patch.object(route_graph, "_edges", []):
        motion = [{"left": 20, "right": 20, "seconds": 1.0}]
        route_graph.teach_segment("Hall", "Kitchen", motion)
        route_graph.load()
        assert route_graph.find_path("Hall", "Kitchen", taught_only=True) == ["Hall", "Kitchen"]
        assert route_graph.find_path("Kitchen", "Hall", taught_only=True) is None
        assert route_graph.segment("Hall", "Kitchen") == motion
