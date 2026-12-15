"""Ingest observations from the camera phone without streaming images to the Pi."""

from __future__ import annotations

import base64
import math
import threading
import time
import uuid
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, FiniteFloat

from services import apriltag_service, localization_service, person_detection, safety_events

_lock = threading.Lock()
_owner = None
_last_frame = 0.0
_sequence = -1
_configured = False


class Tag(BaseModel):
    id: int = Field(ge=0, le=9999)
    x: FiniteFloat
    side: FiniteFloat = Field(gt=0)


class Person(BaseModel):
    bbox: tuple[FiniteFloat, FiniteFloat, FiniteFloat, FiniteFloat]
    confidence: FiniteFloat = Field(ge=0, le=1)


class Observation(BaseModel):
    sequence: int = Field(ge=0)
    width: int = Field(gt=0, le=2048)
    height: int = Field(gt=0, le=2048)
    tags: list[Tag] = Field(default_factory=list, max_length=24)
    persons: list[Person] = Field(default_factory=list, max_length=8)
    event: Literal["FALL", "PERSON_UNKNOWN"] | None = None
    snapshot: str | None = Field(default=None, max_length=2_000_000)


def configuration() -> dict:
    from services import person_recognition, person_registry
    return {
        "family": apriltag_service.FAMILY_NAME,
        "match_threshold": person_recognition.MATCH_THRESH,
        "faces": [{"id": key, "embedding": vector}
                  for key, _name, vector in person_registry.all_embeddings()],
    }


def connect(owner) -> None:
    global _owner, _last_frame, _sequence, _configured
    with _lock:
        _configured = True
        if _owner is not owner:
            _owner, _last_frame, _sequence = owner, 0.0, -1


def disconnect(owner) -> None:
    global _owner, _last_frame
    with _lock:
        if _owner is owner:
            _owner, _last_frame = None, 0.0


def on_device_connected() -> bool:
    with _lock:
        return _owner is not None


def fresh() -> bool:
    with _lock:
        return _owner is not None and time.monotonic() - _last_frame < 2.0


def configured() -> bool:
    with _lock:
        return _configured


def _tag_data(tag: Tag, width: int, height: int, frame_id: str, now: float) -> dict:
    focal_length = width / (2 * math.tan(math.radians(apriltag_service.CAM_HFOV_DEG) / 2))
    return {
        "tag_id": tag.id, "timestamp": now, "frame_id": frame_id,
        "source": "on_device", "image_w": width, "image_h": height,
        "distance_m": round(apriltag_service.TAG_SIZE_M * focal_length / tag.side, 3),
        "bearing_deg": round(math.degrees(math.atan2(tag.x - width / 2, focal_length)), 1),
        "confidence": min(1.0, tag.side / (width * 0.2)),
        "orientation_deg": None,
    }


def ingest(owner, observation: Observation) -> None:
    global _last_frame, _sequence
    with _lock:
        if _owner is not owner or observation.sequence <= _sequence:
            return
        _sequence = observation.sequence
        _last_frame = time.monotonic()
    now = time.time()
    frame_id = f"rover-{id(owner)}-{observation.sequence}"
    detections = [_tag_data(tag, observation.width, observation.height, frame_id, now)
                  for tag in observation.tags if tag.side >= 4]
    apriltag_service.record_detections(detections, frame_id, now)
    from services import mapping_service
    mapping_service.on_frame(None, frame_id)
    if person_detection.PERSON_ENABLED:
        persons = [{"bbox": list(person.bbox), "confidence": person.confidence}
                   for person in observation.persons if min(person.bbox[2:]) > 0]
        person_detection._process_detections(persons, frame_id, source="on_device",
                                             dimensions=(observation.height, observation.width))
    if observation.event:
        _report_event(observation)


def _report_event(observation: Observation) -> None:
    from core.state import EVENT_HOLD, get_robot_state
    from services import call_service, emergency_call, fall_detection, motor_service, person_recognition
    event = observation.event
    if event == "FALL" and not fall_detection.FALL_ENABLED:
        return
    if event == "PERSON_UNKNOWN" and not person_recognition.RECOG_ENABLED:
        return
    get_robot_state().request_mode(EVENT_HOLD, requested_by="fall_detection")
    motor_service.stop_all("phone_perception_event")
    location = localization_service.get_localization().get("last_known") or {}
    evidence = {"from_rover": True, "source": "on_device", "tag_id": location.get("tag_id")}
    if observation.snapshot:
        try:
            jpeg = base64.b64decode(observation.snapshot, validate=True)
            if call_service.is_valid_jpeg(jpeg):
                directory = Path(person_recognition.SNAPSHOT_DIR)
                directory.mkdir(parents=True, exist_ok=True)
                name = f"{event.lower()}_{uuid.uuid4().hex}.jpg"
                (directory / name).write_bytes(jpeg)
                evidence["snapshot"] = name
        except (ValueError, OSError):
            pass  # a missing attachment must never suppress the alert
    event_record = safety_events.report(event, evidence, severity="DANGER",
                                        location=location.get("name") or "unknown")
    if event == "FALL" and event_record:
        emergency_call.on_fall_confirmed(event_record["detail"])
