"""Use the API helper provided by the pinned pyustc dependency."""
import json

from pyustc.venue_booking.core.sign import build_sign, md5

__all__ = ["build_sign", "DEVICE_FINGERPRINT"]

DEVICE_FINGERPRINT = md5(json.dumps(
    {"brand": "python", "model": "cli", "screenWidth": 0, "screenHeight": 0},
    separators=(",", ":"),
))
