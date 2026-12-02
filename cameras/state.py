"""The app's state, with reads cached for a few seconds when they go to the hub.

In a container every ``app_state`` read is a round trip to the hub broker
(about 80 ms), and a pop-up page alone used to make three (issue #98). The app
runs in one process and saves its own state here, so a short cache stays in
step with its own writes; a change made from elsewhere shows up within
``TTL`` seconds. In-process (tests, no broker) reads are not cached.
"""
import copy
import os
import threading
import time

from bdh_sdk.storage import app_state

APP_ID = "cameras"
TTL = 5.0
_MISSING = object()
_lock = threading.Lock()
_cache = {}  # key -> (monotonic expiry, value or _MISSING)


def _cached():
    return bool(os.environ.get("BDH_BROKER_URL"))


def get(key, default=None):
    if not _cached():
        return app_state(APP_ID).get(key, default)
    now = time.monotonic()
    with _lock:
        hit = _cache.get(key)
    if hit and hit[0] > now:
        value = hit[1]
    else:
        value = app_state(APP_ID).get(key, _MISSING)
        with _lock:
            _cache[key] = (now + TTL, value)
    return default if value is _MISSING else copy.deepcopy(value)


def set(key, value):
    with _lock:
        _cache.pop(key, None)
    app_state(APP_ID).set(key, value)
    with _lock:
        _cache.pop(key, None)


def forget():
    with _lock:
        _cache.clear()
