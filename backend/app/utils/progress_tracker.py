import time
from typing import Dict, Tuple

# Maps request_id -> (start_time, last_activity_time)
_request_times: Dict[str, Tuple[float, float]] = {}

def start_request_tracking(request_id: str) -> None:
    """Record initial request start time."""
    now = time.time()
    _request_times[request_id] = (now, now)

def update_progress(request_id: str) -> None:
    """Update transition checkpoint activity timestamp."""
    if request_id in _request_times:
        start_t, _ = _request_times[request_id]
        _request_times[request_id] = (start_t, time.time())
    else:
        now = time.time()
        _request_times[request_id] = (now, now)

def get_request_times(request_id: str) -> Tuple[float, float]:
    """Return (start_time, last_activity_time) for request."""
    return _request_times.get(request_id, (time.time(), time.time()))

def clear_progress(request_id: str) -> None:
    """Clean up request references to prevent memory leaks."""
    _request_times.pop(request_id, None)
