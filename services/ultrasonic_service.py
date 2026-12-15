import time
import threading
import logging

from hardware.manager import hardware_manager
from hardware.ultrasonic.physical import PhysicalUltrasonic
from core import config as core_config

logger = logging.getLogger(__name__)

_h = None
_stop = threading.Event()
_thread = None
ULTRASONIC_FRONT_TRIGGER_GPIO = 24
ULTRASONIC_FRONT_ECHO_GPIO = 25
ULTRASONIC_REAR_TRIGGER_GPIO = 5
ULTRASONIC_REAR_ECHO_GPIO = 6


def _init_hardware() -> None:
    """Compatibility initializer that claims ultrasonic pins on the shared GPIO handle."""
    global _h
    from core.simulation import activate_once
    activate_once()
    from core import config as core_config
    if core_config.SIMULATION:
        _h = None
        return
    try:
        from hardware.gpio_manager import gpio_manager
        h = gpio_manager.chip
        if h is None:
            _h = None
            return
        ok = (
            gpio_manager.claim_output(ULTRASONIC_FRONT_TRIGGER_GPIO, owner="ultrasonic.service", initial=0)
            and gpio_manager.claim_input(ULTRASONIC_FRONT_ECHO_GPIO, owner="ultrasonic.service")
            and gpio_manager.claim_output(ULTRASONIC_REAR_TRIGGER_GPIO, owner="ultrasonic.service", initial=0)
            and gpio_manager.claim_input(ULTRASONIC_REAR_ECHO_GPIO, owner="ultrasonic.service")
        )
        _h = h if ok else None
    except Exception as exc:
        logger.warning("Ultrasonic GPIO compatibility init failed: %s", exc)
        _h = None

def _ultrasonic_loop():
    from services.telemetry_service import _US_SIM
    
    # Wait for HAL to be ready
    while getattr(hardware_manager, "ultrasonic_front", None) is None:
        time.sleep(0.5)
        
    front_sensor = hardware_manager.ultrasonic_front
    rear_sensor = hardware_manager.ultrasonic_rear
    front_available = core_config.SIMULATION or isinstance(front_sensor, PhysicalUltrasonic)
    rear_available = core_config.SIMULATION or isinstance(rear_sensor, PhysicalUltrasonic)
    
    while not _stop.is_set():
        try:
            front = front_sensor.read_distance()
            rear = rear_sensor.read_distance()
            
            _US_SIM.update({
                "front_distance_m": front if front_available else None,
                "rear_distance_m": rear if rear_available else None,
                "last_read": time.time(),
            })
        except Exception as e:
            logger.error(f"Ultrasonic read error: {e}")
            
        _stop.wait(0.2)

def start_monitoring():
    global _thread
    if _thread is None or not _thread.is_alive():
        _stop.clear()
        _thread = threading.Thread(target=_ultrasonic_loop, daemon=True)
        _thread.start()


def stop_monitoring():
    _stop.set()
    if _thread is not None:
        _thread.join(timeout=0.5)

