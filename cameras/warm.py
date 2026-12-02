"""Start a pop-up's go2rtc streams as it is pushed (issue #98).

go2rtc only connects to the camera when someone watches, and that connect
takes 0.6-0.85 s of the pop-up's start. Watching the streams briefly from
here as the alert goes out overlaps it with the alert reaching the screen
and the pop-up page loading. The watch ends by itself after ``SECONDS``;
nothing stays connected between pop-ups.
"""
import logging
import threading
import time
import urllib.parse
import urllib.request

from . import config

logger = logging.getLogger(__name__)

SECONDS = 8


def popup_streams(camera):
    """The streams the pop-up page plays: low quality first, then the full one."""
    from .views import listen_stream_name

    names = [f"{camera['stream_name']}_low"] if camera.get("rtsp_url_low") else []
    return names + [listen_stream_name(camera)]


def _watch(go2rtc_url, name, seconds):
    url = f"{go2rtc_url}/api/stream.mp4?src={urllib.parse.quote(name, safe='')}"
    deadline = time.monotonic() + seconds
    try:
        with urllib.request.urlopen(url, timeout=seconds) as resp:
            while time.monotonic() < deadline and resp.read(65536):
                pass
    except OSError:
        pass
    except Exception:
        logger.exception("Couldn't warm go2rtc stream %s", name)


def _warm(camera, camera_id, seconds):
    try:
        if camera is None:
            from .popups import _camera_by_id

            camera = _camera_by_id(camera_id)
            if camera is None:
                return
        go2rtc_url = config.go2rtc_url()
        names = popup_streams(camera)
    except Exception:
        logger.exception("Couldn't warm pop-up streams")
        return
    for name in names:
        threading.Thread(target=_watch, args=(go2rtc_url, name, seconds),
                         name=f"warm-{name}", daemon=True).start()


def warm(camera=None, camera_id=None, seconds=SECONDS):
    """Watch a camera's pop-up streams for ``seconds``, without waiting.

    Pass the camera (from ``get_protect_cameras``) or its id.
    """
    thread = threading.Thread(target=_warm, args=(camera, camera_id, seconds), name="warm", daemon=True)
    thread.start()
    return thread
