"""Resolve Vancouver time on Python installations with optional time-zone data.

Inputs: system or packaged time-zone data.
Outputs: Vancouver time-zone rules or a fixed UTC−07:00 offset.
Errors: unavailable or invalid data triggers fallback.
"""

from datetime import timedelta, timezone, tzinfo
from importlib.resources import files
from io import BytesIO
import sys
from threading import Lock
from zoneinfo import ZoneInfo


_VANCOUVER_KEY = "America/Vancouver"
_FIXED_VANCOUVER = timezone(timedelta(hours=-7), "Vancouver")
_warning_lock = Lock()
_warned = False


def vancouver_tz() -> tzinfo:
    """Inputs: none. Outputs: Vancouver rules or a fixed UTC−07:00 offset.
    Errors: none. When both lookups fail, warn once and return the fixed offset.
    """
    global _warned
    try:
        return ZoneInfo(_VANCOUVER_KEY)
    except Exception:
        # An unreadable or invalid system zone file can also prevent lookup.
        pass

    try:
        data = files("tzdata.zoneinfo.America").joinpath("Vancouver").read_bytes()
        return ZoneInfo.from_file(BytesIO(data), key=_VANCOUVER_KEY)
    except Exception:
        # The package is optional, and its data may be unreadable or invalid.
        pass

    with _warning_lock:
        if not _warned:
            _warned = True
            try:
                print("Warning: Vancouver time-zone data unavailable. Using fixed UTC-07:00.",
                      file=sys.stderr)
            except Exception:
                # Startup still works if stderr is unavailable.
                pass
    return _FIXED_VANCOUVER
