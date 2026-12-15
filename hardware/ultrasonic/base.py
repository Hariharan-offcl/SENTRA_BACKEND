from abc import ABC, abstractmethod

class BaseUltrasonic(ABC):
    """Interface for ultrasonic distance sensors."""

    @abstractmethod
    def initialize(self): pass

    @abstractmethod
    def shutdown(self): pass

    @abstractmethod
    def read_distance(self) -> float | None:
        """Return metres, or None when no valid echo was measured."""
        pass

    @abstractmethod
    def status(self) -> dict: pass
