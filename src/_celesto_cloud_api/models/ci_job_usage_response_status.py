from enum import StrEnum


class CIJobUsageResponseStatus(StrEnum):
    EXPIRED = "expired"
    PARTIAL = "partial"
    PENDING = "pending"
    PROCESSING = "processing"
    READY = "ready"
    UNAVAILABLE = "unavailable"

    def __str__(self) -> str:
        return str(self.value)
