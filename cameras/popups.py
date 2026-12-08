"""Camera pop-ups: which camera shows live on the hub screen, and when.

Each camera can pop up for its own Protect detections (a doorbell ring, a
person, ...; see ``events.py``) and for Home Assistant entities ("Also when").
Admins choose these on the Pop-ups settings page, which saves app state
``popups``::

    {"enabled": true,
     "seconds": 60,
     "cameras": {"<camera_id>": {
         "kinds": ["doorbell", "person"],
         "sounds": {"person": "none"},
         "triggers": [{"entity_id": "binary_sensor.front_door"},
                      {"entity_id": "lock.front_door", "to": "unlocked", "sound": "westminster"},
                      {"entity_id": "lock.gate", "instance": "cabin"}]}}}

A trigger without ``to`` fires on its domain's usual "something happened":
a binary sensor turning on, a lock unlocking, a new ``event.*`` event, or any
other state change. ``instance`` is the Home Assistant instance the entity
belongs to; it's left out for the default instance (``"ha"``).

Each pop-up plays a hub chime (``bdh_sdk.alerts.CHIMES``, or ``"none"``).
Only choices that differ from the defaults are stored: ``sounds`` per
detection kind (see :func:`kind_sound`) and ``sound`` per trigger
(``TRIGGER_SOUND``).

A camera with ``"audience": "admins"`` pops up only on screens with an admin
signed in (``admins_only`` alerts); so does every camera guests can't see
(see ``policy.py``). Without it the pop-up is for everyone.

Until that page is saved, a ring pops up its doorbell camera.

Pop-ups use the doorbell's alert key, so a new trigger while one is showing
just restarts its timer.
"""
import asyncio
import logging
import re
import threading
import time

from django.db import close_old_connections

from . import config

logger = logging.getLogger(__name__)

# Protect detections a camera can pop up for, in display order.
POPUP_KINDS = ("doorbell", "person", "vehicle", "package", "animal", "smoke", "co", "baby", "speaking")
STATE_KEY = "popups"
# State a trigger fires on when it has no ``to``; other domains fire on any change.
DEFAULT_TO = {"binary_sensor": "on", "lock": "unlocked"}

try:
    from bdh_sdk.alerts import CHIMES, SILENT
except ImportError:  # bdh-sdk < 0.17
    CHIMES = ("ding-dong", "soft-bell", "rising-trio", "notify", "westminster", "glass-ping", "low-pulse",
              "knock-knock", "ding-dong-ding", "harp-sweep", "kalimba", "single-ding")
    SILENT = "none"
KIND_SOUNDS = {"doorbell": "ding-dong", "person": "notify", "smoke": "low-pulse", "co": "low-pulse",
               "baby": "soft-bell"}
OTHER_KIND_SOUND = "single-ding"
TRIGGER_SOUND = "knock-knock"
# Who a camera pops up for: everyone (the default, not stored) or only signed-in admins.
EVERYONE, ADMINS = "everyone", "admins"

_OPENINGS = {"door", "garage_door", "opening", "window"}
_NO_STATE = {None, "", "unavailable", "unknown"}
_ENTITY_ID = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")
_INSTANCE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
DEFAULT_INSTANCE = "ha"
_subscriptions = []
_started = False
_generation = 0  # bumped by start/stop so a stale retry gives up
_lock = threading.RLock()
RETRY_FIRST = 5.0
RETRY_MAX = 300.0


def kind_sound(kind):
    """The default chime for a Protect detection kind."""
    return KIND_SOUNDS.get(kind, OTHER_KIND_SOUND)


def _sound(value, default):
    """``value`` if it's a valid choice other than ``default``, else None (use the default)."""
    if value in CHIMES or value == SILENT:
        return None if value == default else value
    return None


def clean(raw):
    """A valid pop-up config from ``raw`` (e.g. a settings page POST); bad parts are dropped."""
    raw = raw if isinstance(raw, dict) else {}
    cameras = {}
    cams = raw.get("cameras")
    for camera_id, cam in (cams.items() if isinstance(cams, dict) else ()):
        if not isinstance(camera_id, str) or not camera_id or len(camera_id) > 100 or not isinstance(cam, dict):
            continue
        kinds = cam.get("kinds") if isinstance(cam.get("kinds"), list) else []
        triggers, seen = [], set()
        for trig in cam.get("triggers") if isinstance(cam.get("triggers"), list) else ():
            entity_id = trig.get("entity_id") if isinstance(trig, dict) else None
            if not isinstance(entity_id, str) or not _ENTITY_ID.match(entity_id):
                continue
            to = trig.get("to")
            to = to.strip()[:64] if isinstance(to, str) else ""
            instance = trig.get("instance")
            if instance in (None, "", DEFAULT_INSTANCE):
                instance = None
            elif not isinstance(instance, str) or not _INSTANCE.match(instance):
                continue
            if (instance, entity_id, to) in seen:
                continue
            seen.add((instance, entity_id, to))
            out = {"entity_id": entity_id, "to": to} if to else {"entity_id": entity_id}
            if instance:
                out["instance"] = instance
            sound = _sound(trig.get("sound"), TRIGGER_SOUND)
            if sound:
                out["sound"] = sound
            triggers.append(out)
        entry = {"kinds": [k for k in POPUP_KINDS if k in kinds], "triggers": triggers}
        given = cam.get("sounds") if isinstance(cam.get("sounds"), dict) else {}
        sounds = {k: s for k in entry["kinds"] if (s := _sound(given.get(k), kind_sound(k)))}
        if sounds:
            entry["sounds"] = sounds
        if cam.get("audience") == ADMINS:
            entry["audience"] = ADMINS
        if entry["kinds"] or entry["triggers"]:
            cameras[camera_id] = entry
    out = {"enabled": raw.get("enabled", True) is not False, "cameras": cameras}
    try:
        out["seconds"] = min(config.POPUP_SECONDS_MAX, max(config.POPUP_SECONDS_MIN, int(raw["seconds"])))
    except (KeyError, TypeError, ValueError):
        pass
    return out


def stored():
    """The config saved from the settings page, or None if it was never saved."""
    from . import state

    raw = state.get(STATE_KEY)
    return clean(raw) if isinstance(raw, dict) else None


def _all_cameras():
    from .protect_api import get_protect_cameras

    return [cam for site in get_protect_cameras() for cam in site.get("cameras", [])]


def default_config():
    """The config before the settings page is saved: doorbells pop up on a ring."""
    cameras = {
        cam["camera_id"]: {"kinds": ["doorbell"], "triggers": []}
        for cam in _all_cameras() if cam.get("is_doorbell")
    }
    return clean({"enabled": True, "cameras": cameras})


def current():
    """The pop-up config in effect: saved, else the default."""
    return stored() or default_config()


def save(raw):
    """Save a config from the settings page and apply it now. Returns the cleaned config."""
    from . import state

    cfg = clean(raw)
    state.set(STATE_KEY, cfg)
    reload()
    return cfg


def camera_kinds(camera_id):
    """Protect detection kinds that pop up ``camera_id`` (reads the database)."""
    cfg = stored()
    if cfg is None:
        return ["doorbell"]
    if not cfg["enabled"]:
        return []
    return cfg["cameras"].get(camera_id, {}).get("kinds", [])


def camera_sound(camera_id, kind):
    """The chime ``camera_id`` plays when it pops up for ``kind`` (reads the database)."""
    cfg = stored()
    sounds = (cfg["cameras"].get(camera_id, {}).get("sounds", {}) if cfg else {})
    return sounds.get(kind, kind_sound(kind))


def camera_admins_only(camera_id):
    """Whether ``camera_id`` pops up only on signed-in screens (reads the database).

    Set per camera on the Pop-ups page, and always so for cameras guests
    can't see.
    """
    from . import policy

    cfg = stored()
    if cfg and cfg["cameras"].get(camera_id, {}).get("audience") == ADMINS:
        return True
    return camera_id not in policy.visible_camera_ids()


def matches(trigger, data):
    """True when the HA state change ``data`` (``{old, new, ...}``) should fire ``trigger``."""
    if not isinstance(data, dict) or "new" not in data:
        return False
    old, new = data.get("old"), data.get("new")
    if new == old or new in _NO_STATE:
        return False
    domain = trigger["entity_id"].split(".", 1)[0]
    if domain == "event":
        # The state is the time of the last event, so any new value is a new event.
        return not trigger.get("to")
    if old in _NO_STATE:
        # Coming back from unavailable (e.g. an HA restart) isn't an event.
        return False
    want = trigger.get("to") or DEFAULT_TO.get(domain)
    return want is None or new == want


def _camera_by_id(camera_id):
    for cam in _all_cameras():
        if cam.get("camera_id") == camera_id:
            return cam
    return None


def title_for(data, camera_name):
    data = data if isinstance(data, dict) else {}
    attrs = data.get("attributes") if isinstance(data.get("attributes"), dict) else {}
    label = attrs.get("friendly_name") or camera_name
    new = data.get("new", "on")
    if attrs.get("device_class") in _OPENINGS and new == "on":
        return f"{label} opened"
    if str(data.get("entity_id", "")).startswith("lock.") and new == "unlocked":
        return f"{label} unlocked"
    return label


async def handle(event, trigger, camera_id):
    """Pop up camera ``camera_id`` when ``event`` fires ``trigger``."""
    if not matches(trigger, event.data):
        return
    # Off the event loop: who it's for is read from the database.
    await asyncio.to_thread(_push, event, trigger, camera_id)


_pushes = {}


def prefetch_page():
    """Load the settings the pop-up page reads, as its alert goes out.

    The page arrives about half a second after the push; reading these now
    puts them in the state cache so it doesn't wait on the hub for them.
    """
    from . import policy, state

    return state.prefetch(config.SETTINGS_KEY, policy.STATE_KEY, ("setting", "video_transport"))


def note_push(camera_id, kind, started=None):
    """Remember when this process last pushed ``camera_id``'s pop-up.

    The pop-up page's timing report (``views.popup_timing``) is lined up
    against it on the server's clock, so the display's clock doesn't matter.
    ``started`` is when the triggering event started, if known (epoch s).
    """
    _pushes[camera_id] = (time.time(), kind, started)


def last_push(camera_id):
    """``(pushed, kind, started)`` from the last :func:`note_push` for the camera, or None."""
    return _pushes.get(camera_id)


def _push(event, trigger, camera_id):
    close_old_connections()
    try:
        cam = _camera_by_id(camera_id)
        if cam is None:
            logger.warning("Event %s: no camera %r", event.topic, camera_id)
            return
        from bdh_sdk import alerts

        prefetch_page()
        alerts.push(alerts.Alert(
            app="cameras",
            key=f"doorbell:{cam['camera_id']}",
            title=title_for(event.data, cam.get("name") or ""),
            embed_url=f"/cameras/popup/{cam['camera_id']}/",
            ttl=config.popup_seconds(),
            sound=trigger.get("sound", TRIGGER_SOUND),
            admins_only=camera_admins_only(cam["camera_id"]),
        ))
        note_push(cam["camera_id"], "trigger")
    except Exception:
        logger.exception("Event pop-up for %s failed", event.topic)
    finally:
        close_old_connections()


def _targets():
    """``(topic pattern, handler kwargs)`` for every trigger in effect."""
    cfg = stored()
    if cfg is None or not cfg["enabled"]:
        return []
    return [
        (f"{trig.get('instance') or DEFAULT_INSTANCE}/state/{trig['entity_id']}",
         {"trigger": trig, "camera_id": camera_id})
        for camera_id, cam in cfg["cameras"].items()
        for trig in cam["triggers"]
    ]


def start():
    """Subscribe to every trigger's event topic. If the settings can't be read
    yet (the hub is still starting), keep trying in the background. Never
    raises: the first attempt goes through the same guard as the retries."""
    global _started, _generation
    with _lock:
        _started = True
        _generation += 1
        generation = _generation
    if _guarded_attempt(generation, first=True):
        return
    threading.Thread(target=_retry, args=(generation,), name="cameras-popups-retry", daemon=True).start()


def _retry(generation):
    """Keep trying to subscribe, backing off to :data:`RETRY_MAX`, until it works or pop-ups are
    stopped or reloaded."""
    wait = RETRY_FIRST
    while True:
        time.sleep(wait)
        if _guarded_attempt(generation):
            return
        wait = min(wait * 2, RETRY_MAX)


def _guarded_attempt(generation, first=False):
    """One attempt that can never raise, so neither :func:`start` (or a settings save's
    :func:`reload`) nor the retry thread can be ended by it. Anything it raises is logged by type,
    never its text, and the next attempt runs after the usual backoff; a dead thread would leave
    pop-ups off until a settings save or app restart."""
    try:
        return _attempt(generation, first)
    except Exception as exc:  # noqa: BLE001 - keep retrying; never log upstream text
        (logger.error if first else logger.warning)(
            "Pop-ups: subscribing failed (%s); retrying", type(exc).__name__)
        return False


def _attempt(generation, first=False):
    """Subscribe once; True when there's nothing left to retry (subscribed, stopped or reloaded)."""
    try:
        with _lock:
            if generation != _generation or not _started:
                return True  # stopped or reloaded meanwhile
            return _subscribe(first)
    finally:
        _close_connections()  # never turns a done attempt into a retry (that would subscribe twice)


def _close_connections():
    try:
        close_old_connections()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Pop-ups: closing database connections failed (%s)", type(exc).__name__)


def _subscribe(first=False):
    """Subscribe to the current triggers; False (retry) only if the settings couldn't be read.

    Reading the settings is the call that goes to the hub, so it's what a restarting hub breaks
    and what is retried. ``events.subscribe`` only registers the handler in this process (the SDK
    keeps the hub's subscription up to date itself, retrying as needed), so a trigger it refuses
    is skipped and logged, never retried: retrying wouldn't help, and it would risk a second
    handler for the triggers already registered."""
    try:
        targets = _targets()
    except Exception as err:  # noqa: BLE001 - the hub may be starting; never log upstream text
        if first:
            logger.error("Could not read the pop-up settings (%s); retrying", type(err).__name__)
        else:
            logger.warning("Could not read the pop-up settings (%s)", type(err).__name__)
        return False
    if not targets:
        return True
    try:
        from bdh_sdk import events
    except ImportError:
        logger.warning("bdh_sdk.events not available; no event pop-ups")
        return True
    for pattern, kwargs in targets:
        try:
            _subscriptions.append(events.subscribe(pattern, lambda e, kw=kwargs: handle(e, **kw)))
        except ValueError as err:
            logger.warning("Pop-ups: %s", err)
        except Exception as err:  # noqa: BLE001 - a local registration bug; never log upstream text
            logger.error("Pop-ups: a trigger couldn't be registered (%s); skipped", type(err).__name__)
    logger.info("Camera pop-ups for %d event topic(s)", len(_subscriptions))
    return True


def stop():
    global _started, _generation
    with _lock:
        _started = False
        _generation += 1
        while _subscriptions:
            _subscriptions.pop().cancel()


def reload():
    """Re-subscribe after the settings change (only where pop-ups were started)."""
    if _started:
        stop()
        start()
