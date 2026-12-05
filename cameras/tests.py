import json
import threading
import unittest
from contextlib import contextmanager
import urllib.request
import urllib.parse
from django.test import SimpleTestCase, TestCase, Client, override_settings, tag
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test.testcases import LiveServerThread
from django.contrib.auth.models import User
from django.utils.functional import classproperty
from unittest.mock import ANY, AsyncMock, patch, MagicMock, call
from .views import get_go2rtc_streams, _register_streams_with_go2rtc
from django.core.cache import cache as django_cache
from .protect_api import (
    get_protect_cameras, clear_cache, _camera_name_to_stream_name,
    _fetch_cameras_from_site, _is_ptz_camera, ptz_goto_preset,
    PTZ_DEFAULT_PRESETS, CACHE_KEY_PREFIX, INCOMPLETE_CACHE_TTL,
)


def protect_settings(sites):
    """``override_settings`` kwargs that configure ``sites`` like the numbered app settings."""
    out = {}
    for i in range(1, 10):
        site = sites[i - 1] if i <= len(sites) else {}
        for field in ("host", "api_key", "name", "username", "password"):
            default = f"Site {i}" if field == "name" else ""
            out[f"BDH_CAMERAS_PROTECT_{field.upper()}_{i}"] = site.get(field, default)
    return out


def _sites_from_test_settings():
    """Stand-in for ``config.protect_sites`` that reads :func:`protect_settings` overrides."""
    from django.conf import settings as dj

    out = []
    for i in range(1, 10):
        def get(field, i=i):
            return getattr(dj, f"BDH_CAMERAS_PROTECT_{field.upper()}_{i}", "")
        if get("host") and get("api_key"):
            out.append({"id": str(i), "host": get("host"), "api_key": get("api_key"),
                        "name": get("name") or f"Site {i}", "username": get("username"),
                        "password": get("password")})
    return out


from . import config as _config_mod  # noqa: E402

_real_protect_sites = _config_mod.protect_sites
_sites_patch = patch.object(_config_mod, "protect_sites", _sites_from_test_settings)


def setUpModule():
    # The real sites come from app state and the vault (see NvrSettingsTests);
    # the rest of this file configures sites with ``protect_settings``.
    _sites_patch.start()


def tearDownModule():
    _sites_patch.stop()


# --- Protect API helper tests ---

class CameraNameToStreamNameTests(TestCase):
    """Tests for the stream name conversion helper."""

    def test_spaces_become_underscores(self):
        self.assertEqual(_camera_name_to_stream_name("Front Door"), "front_door")

    def test_hyphens_become_underscores(self):
        self.assertEqual(_camera_name_to_stream_name("Back-Yard"), "back_yard")

    def test_mixed_formatting(self):
        self.assertEqual(
            _camera_name_to_stream_name("Front Door - Cam 1"),
            "front_door___cam_1",
        )

    def test_already_lowercase(self):
        self.assertEqual(_camera_name_to_stream_name("garage"), "garage")


# --- Protect API fetch tests ---

# Mock camera list from GET /v1/cameras
MOCK_CAMERAS_RESPONSE = [
    {'id': 'cam_front', 'name': 'Front Door', 'state': 'CONNECTED'},
    {'id': 'cam_back', 'name': 'Backyard', 'state': 'CONNECTED'},
]

# Mock RTSPS stream responses from GET/POST /v1/cameras/{id}/rtsps-stream
MOCK_RTSPS_FRONT = {
    'high': 'rtsps://192.168.10.1:7441/abc123high',
    'medium': None,
    'low': 'rtsps://192.168.10.1:7441/abc123low',
}
MOCK_RTSPS_BACK = {
    'high': 'rtsps://192.168.10.1:7441/xyz789high',
    'medium': None,
    'low': 'rtsps://192.168.10.1:7441/xyz789low',
}
MOCK_RTSPS_EMPTY = {'high': None, 'medium': None, 'low': None}


def _make_mock_response(json_data, status_code=200):
    """Create a mock response object."""
    resp = MagicMock()
    resp.json.return_value = json_data
    resp.status_code = status_code
    resp.raise_for_status = MagicMock()
    return resp


def _make_ptz_not_supported_response():
    """Create a 400 response for non-PTZ cameras."""
    return _make_mock_response(
        {'error': 'Camera is not a type of PTZ'}, status_code=400,
    )


def _mock_get_side_effect(url, **kwargs):
    """Route mocked GET requests to correct responses."""
    if url.endswith('/cameras'):
        return _make_mock_response(MOCK_CAMERAS_RESPONSE)
    elif 'cam_front/rtsps-stream' in url:
        return _make_mock_response(MOCK_RTSPS_FRONT)
    elif 'cam_back/rtsps-stream' in url:
        return _make_mock_response(MOCK_RTSPS_BACK)
    return _make_mock_response(MOCK_RTSPS_EMPTY)


def _mock_post_non_ptz(url, **kwargs):
    """POST mock: all cameras return 400 (not PTZ)."""
    if '/ptz/' in url:
        return _make_ptz_not_supported_response()
    return _make_mock_response({}, status_code=200)


@override_settings(
    **protect_settings([{'host': '192.168.10.1', 'api_key': 'test_api_key', 'name': 'Test Site'}]),
)
class FetchCamerasFromSiteTests(TestCase):
    """Tests for _fetch_cameras_from_site."""

    def setUp(self):
        # clear_cache() only covers configured sites; these tests probe
        # unconfigured hosts, so wipe everything (incl. cached PTZ answers).
        django_cache.clear()

    @patch('cameras.protect_api.requests.post')
    @patch('cameras.protect_api.requests.get')
    def test_returns_cameras_sorted_by_name(self, mock_get, mock_post):
        """Cameras are returned sorted alphabetically."""
        mock_get.side_effect = _mock_get_side_effect
        mock_post.side_effect = _mock_post_non_ptz

        cameras = _fetch_cameras_from_site('192.168.10.1', 'test_api_key')

        self.assertEqual(len(cameras), 2)
        self.assertEqual(cameras[0]['name'], 'Backyard')
        self.assertEqual(cameras[1]['name'], 'Front Door')

    @patch('cameras.protect_api.requests.post')
    @patch('cameras.protect_api.requests.get')
    def test_returns_rtsps_urls(self, mock_get, mock_post):
        """RTSPS URLs are returned from the API."""
        mock_get.side_effect = _mock_get_side_effect
        mock_post.side_effect = _mock_post_non_ptz

        cameras = _fetch_cameras_from_site('192.168.10.1', 'test_api_key')

        front_door = next(c for c in cameras if c['name'] == 'Front Door')
        self.assertEqual(front_door['rtsp_url'], 'rtsps://192.168.10.1:7441/abc123high')
        self.assertEqual(front_door['rtsp_url_low'], 'rtsps://192.168.10.1:7441/abc123low')

    @patch('cameras.protect_api.requests.post')
    @patch('cameras.protect_api.requests.get')
    def test_audio_flags_and_talkback(self, mock_get, mock_post):
        """Mic/speaker flags come from Protect; only speaker cameras get a talkback target."""
        def get_side_effect(url, **kwargs):
            if url.endswith('/cameras'):
                return _make_mock_response([
                    {'id': 'door', 'name': 'Door', 'state': 'CONNECTED',
                     'featureFlags': {'hasMic': True, 'hasSpeaker': True}},
                    {'id': 'yard', 'name': 'Yard', 'state': 'CONNECTED',
                     'featureFlags': {'hasMic': True}},
                    {'id': 'muted', 'name': 'Muted', 'state': 'CONNECTED', 'isMicEnabled': False,
                     'featureFlags': {'hasMic': True}},
                ])
            return _make_mock_response(MOCK_RTSPS_FRONT)

        def post_side_effect(url, **kwargs):
            if '/ptz/' in url:
                return _make_ptz_not_supported_response()
            if url.endswith('/talkback-session'):
                self.assertIn('/cameras/door/', url)
                return _make_mock_response({'url': 'rtp://192.168.10.232:7004',
                                            'codec': 'opus', 'samplingRate': 24000})
            return _make_mock_response(MOCK_RTSPS_FRONT)

        mock_get.side_effect = get_side_effect
        mock_post.side_effect = post_side_effect

        cams = {c['camera_id']: c for c in _fetch_cameras_from_site('192.168.10.1', 'k')}
        self.assertEqual({k: (c['has_mic'], c['has_speaker']) for k, c in cams.items()},
                         {'door': (True, True), 'yard': (True, False), 'muted': (False, False)})
        self.assertEqual(cams['door']['talkback'],
                         {'url': 'rtp://192.168.10.232:7004', 'codec': 'opus', 'rate': 24000})
        self.assertIsNone(cams['yard']['talkback'])

    @patch('cameras.protect_api.requests.post')
    @patch('cameras.protect_api.requests.get')
    def test_creates_stream_when_none_exists(self, mock_get, mock_post):
        """Creates RTSPS stream via POST when GET returns null URLs."""
        def get_side_effect(url, **kwargs):
            if url.endswith('/cameras'):
                return _make_mock_response([
                    {'id': 'cam1', 'name': 'New Cam', 'state': 'CONNECTED'},
                ])
            return _make_mock_response(MOCK_RTSPS_EMPTY)

        def post_side_effect(url, **kwargs):
            if '/ptz/' in url:
                return _make_ptz_not_supported_response()
            return _make_mock_response({
                'high': 'rtsps://192.168.10.1:7441/newstream',
                'medium': None, 'low': None,
            })

        mock_get.side_effect = get_side_effect
        mock_post.side_effect = post_side_effect

        cameras = _fetch_cameras_from_site('192.168.10.1', 'test_api_key')

        self.assertEqual(len(cameras), 1)
        self.assertEqual(cameras[0]['rtsp_url'], 'rtsps://192.168.10.1:7441/newstream')
        # No low URL available in this case
        self.assertEqual(cameras[0]['rtsp_url_low'], '')

    @patch('cameras.protect_api.requests.post')
    @patch('cameras.protect_api.requests.get')
    def test_skips_cameras_without_rtsps_url(self, mock_get, mock_post):
        """Cameras where RTSPS stream creation fails are excluded."""
        import requests as req_lib

        def get_side_effect(url, **kwargs):
            if url.endswith('/cameras'):
                return _make_mock_response([
                    {'id': 'cam1', 'name': 'Broken Cam', 'state': 'CONNECTED'},
                ])
            return _make_mock_response(MOCK_RTSPS_EMPTY)

        mock_get.side_effect = get_side_effect
        mock_post.side_effect = req_lib.RequestException("Failed")

        cameras = _fetch_cameras_from_site('192.168.10.1', 'test_api_key')

        self.assertEqual(cameras, [])

    @patch('cameras.protect_api.requests.get')
    def test_returns_none_on_request_failure(self, mock_get):
        """Returns None when the camera list request fails."""
        import requests
        mock_get.side_effect = requests.RequestException("Connection refused")

        result = _fetch_cameras_from_site('192.168.10.1', 'test_api_key')

        self.assertIsNone(result)

    def test_returns_none_when_not_configured(self):
        """Returns None when host/key are empty."""
        result = _fetch_cameras_from_site('', '')

        self.assertIsNone(result)

    @patch('cameras.protect_api.requests.post')
    @patch('cameras.protect_api.requests.get')
    def test_generates_stream_name(self, mock_get, mock_post):
        """Stream names are generated from camera names."""
        mock_get.side_effect = _mock_get_side_effect
        mock_post.side_effect = _mock_post_non_ptz

        cameras = _fetch_cameras_from_site('192.168.10.1', 'test_api_key')

        front_door = next(c for c in cameras if c['name'] == 'Front Door')
        self.assertEqual(front_door['stream_name'], 'front_door')

    @patch('cameras.protect_api.requests.post')
    @patch('cameras.protect_api.requests.get')
    def test_stream_name_prefixed_with_site_name(self, mock_get, mock_post):
        """Stream names include site prefix to avoid cross-site collisions."""
        mock_get.side_effect = _mock_get_side_effect
        mock_post.side_effect = _mock_post_non_ptz

        cameras = _fetch_cameras_from_site(
            '192.168.10.1', 'test_api_key', site_name='Sun Peaks',
        )

        front_door = next(c for c in cameras if c['name'] == 'Front Door')
        self.assertEqual(front_door['stream_name'], 'sun_peaks_front_door')

    @patch('cameras.protect_api.requests.post')
    @patch('cameras.protect_api.requests.get')
    def test_handles_dict_format_cameras(self, mock_get, mock_post):
        """Handles response where cameras is a dict keyed by ID."""
        def get_side_effect(url, **kwargs):
            if url.endswith('/cameras'):
                return _make_mock_response({
                    'cam1': {'id': 'cam1', 'name': 'Garage', 'state': 'CONNECTED'},
                })
            return _make_mock_response({
                'high': 'rtsps://192.168.10.1:7441/garageAlias',
                'medium': None, 'low': 'rtsps://192.168.10.1:7441/garageAliaslow',
            })

        mock_get.side_effect = get_side_effect
        mock_post.side_effect = _mock_post_non_ptz

        cameras = _fetch_cameras_from_site('192.168.10.1', 'test_api_key')

        self.assertEqual(len(cameras), 1)
        self.assertEqual(cameras[0]['name'], 'Garage')
        self.assertEqual(cameras[0]['rtsp_url_low'], 'rtsps://192.168.10.1:7441/garageAliaslow')

    @patch('cameras.protect_api.requests.post')
    @patch('cameras.protect_api.requests.get')
    def test_sends_api_key_header(self, mock_get, mock_post):
        """Verifies the API key is sent in the X-API-KEY header."""
        mock_get.side_effect = lambda url, **kwargs: _make_mock_response([])
        mock_get.return_value = _make_mock_response([])

        _fetch_cameras_from_site('192.168.10.1', 'test_api_key')

        first_call = mock_get.call_args_list[0]
        self.assertEqual(first_call.kwargs['headers']['X-API-KEY'], 'test_api_key')
        self.assertIn('/cameras', first_call.args[0])

    @patch('cameras.protect_api.requests.post')
    @patch('cameras.protect_api.requests.get')
    def test_strips_enable_srtp_from_url(self, mock_get, mock_post):
        """Strips ?enableSrtp from RTSPS URLs — go2rtc handles TLS natively."""
        def get_side_effect(url, **kwargs):
            if url.endswith('/cameras'):
                return _make_mock_response([
                    {'id': 'cam1', 'name': 'Cam', 'state': 'CONNECTED'},
                ])
            return _make_mock_response({
                'high': 'rtsps://192.168.10.1:7441/stream1?enableSrtp',
                'medium': None, 'low': 'rtsps://192.168.10.1:7441/stream1low?enableSrtp',
            })

        mock_get.side_effect = get_side_effect
        mock_post.side_effect = _mock_post_non_ptz

        cameras = _fetch_cameras_from_site('192.168.10.1', 'test_api_key')

        self.assertEqual(cameras[0]['rtsp_url'], 'rtsps://192.168.10.1:7441/stream1')
        self.assertEqual(cameras[0]['rtsp_url_low'], 'rtsps://192.168.10.1:7441/stream1low')

    @patch('cameras.protect_api.requests.post')
    @patch('cameras.protect_api.requests.get')
    def test_skips_cameras_without_id(self, mock_get, mock_post):
        """Cameras missing an ID field are skipped."""
        def get_side_effect(url, **kwargs):
            if url.endswith('/cameras'):
                return _make_mock_response([
                    {'name': 'No ID Cam', 'state': 'CONNECTED'},
                ])
            return _make_mock_response(MOCK_RTSPS_EMPTY)

        mock_get.side_effect = get_side_effect

        cameras = _fetch_cameras_from_site('192.168.10.1', 'test_api_key')

        self.assertEqual(cameras, [])


# --- Cache tests ---

@override_settings(
    **protect_settings([{'host': '192.168.10.1', 'api_key': 'test_api_key', 'name': 'Test Site'}]),
)
class ProtectCachingTests(TestCase):
    """Tests for the camera list caching."""

    def setUp(self):
        clear_cache()

    @patch('cameras.protect_api._fetch_cameras_from_site_ex')
    def test_caches_result(self, mock_fetch):
        """Second call uses cached result, doesn't re-fetch."""
        mock_fetch.return_value = ([{'name': 'Cam1', 'stream_name': 'cam1', 'rtsp_url': 'rtsps://x', 'rtsp_url_low': 'rtsps://x_low'}], True)

        result1 = get_protect_cameras()
        result2 = get_protect_cameras()

        mock_fetch.assert_called_once()
        self.assertEqual(result1, result2)

    @patch('cameras.protect_api._fetch_cameras_from_site_ex')
    def test_returns_empty_list_on_failure(self, mock_fetch):
        """Returns site with empty cameras when fetch fails (returns None)."""
        mock_fetch.return_value = (None, False)

        result = get_protect_cameras()

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['cameras'], [])

    def test_clear_cache(self):
        """clear_cache resets the internal cache."""
        cache_key = f'{CACHE_KEY_PREFIX}192.168.10.1'
        django_cache.set(cache_key, {'cameras': [{'name': 'test'}]}, 300)

        clear_cache()

        self.assertIsNone(django_cache.get(cache_key))

    @override_settings(**protect_settings([]))
    def test_returns_empty_list_when_no_sites(self):
        """Returns empty list when no sites are configured."""
        result = get_protect_cameras()

        self.assertEqual(result, [])


# --- go2rtc fallback stream tests ---

class GetGo2rtcStreamsTests(TestCase):
    """Tests for the go2rtc fallback stream fetcher."""

    @patch("cameras.views.urllib.request.urlopen")
    def test_returns_sorted_streams(self, mock_urlopen):
        """Streams are returned sorted alphabetically with display names."""
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps({
            "front_door": [{"url": "rtsp://..."}],
            "backyard": [{"url": "rtsp://..."}],
            "driveway": [{"url": "rtsp://..."}],
        }).encode()
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_urlopen.return_value = mock_response

        streams = get_go2rtc_streams("http://localhost:1984")

        self.assertEqual(len(streams), 3)
        self.assertEqual(streams[0]["name"], "backyard")
        self.assertEqual(streams[0]["display_name"], "Backyard")
        self.assertEqual(streams[1]["name"], "driveway")
        self.assertEqual(streams[2]["name"], "front_door")
        self.assertEqual(streams[2]["display_name"], "Front Door")

    @patch("cameras.views.urllib.request.urlopen")
    def test_returns_empty_on_connection_error(self, mock_urlopen):
        """Returns empty list when go2rtc is unreachable."""
        mock_urlopen.side_effect = OSError("Connection refused")

        streams = get_go2rtc_streams("http://localhost:1984")

        self.assertEqual(streams, [])

    @patch("cameras.views.urllib.request.urlopen")
    def test_returns_empty_on_invalid_json(self, mock_urlopen):
        """Returns empty list when go2rtc returns invalid JSON."""
        mock_response = MagicMock()
        mock_response.read.return_value = b"not json"
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_urlopen.return_value = mock_response

        streams = get_go2rtc_streams("http://localhost:1984")

        self.assertEqual(streams, [])


# --- View tests ---

@override_settings(
    GO2RTC_URL='http://localhost:1984',
    **protect_settings([{'host': '192.168.10.1', 'api_key': 'test_api_key', 'name': 'Test Site'}]),
)
class CameraFeedViewWithProtectTests(TestCase):
    """Tests for camera_feed_view when Protect is configured."""

    def setUp(self):
        self.client = Client()
        clear_cache()

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_view_returns_200(self, mock_cameras, mock_register):
        """Camera page returns 200."""
        mock_cameras.return_value = [{'name': 'Test Site', 'host': '192.168.10.1', 'cameras': []}]

        response = self.client.get("/cameras/")

        self.assertEqual(response.status_code, 200)

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_view_uses_protect_cameras(self, mock_cameras, mock_register):
        """Streams come from Protect API, not go2rtc fallback."""
        mock_cameras.return_value = [{
            'name': 'Test Site', 'host': '192.168.10.1',
            'cameras': [
                {'name': 'Front Door', 'stream_name': 'front_door',
                 'rtsp_url': 'rtsps://x', 'rtsp_url_low': 'rtsps://x_low',
                 'camera_id': 'cam1', 'is_ptz': False, 'ptz_presets': 0},
            ],
        }]

        response = self.client.get("/cameras/")

        sites = response.context['sites']
        self.assertEqual(len(sites), 1)
        self.assertEqual(sites[0]['name'], 'Test Site')
        self.assertEqual(len(sites[0]['streams']), 1)
        self.assertEqual(sites[0]['streams'][0]['display_name'], 'Front Door')

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_view_registers_streams_with_go2rtc(self, mock_cameras, mock_register):
        """Discovered cameras are registered with go2rtc."""
        cameras = [
            {'name': 'Front Door', 'stream_name': 'front_door',
             'rtsp_url': 'rtsps://x', 'rtsp_url_low': 'rtsps://x_low',
             'camera_id': 'cam1', 'is_ptz': False, 'ptz_presets': 0},
        ]
        mock_cameras.return_value = [{
            'name': 'Test Site', 'host': '192.168.10.1', 'cameras': cameras,
        }]

        self.client.get("/cameras/")

        mock_register.assert_called_once_with('http://localhost:1984', cameras)

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_view_shows_no_cameras_message(self, mock_cameras, mock_register):
        """Shows 'No Cameras Available' when Protect returns no cameras."""
        mock_cameras.return_value = [{'name': 'Test Site', 'host': '192.168.10.1', 'cameras': []}]

        response = self.client.get("/cameras/")

        self.assertContains(response, "No Cameras Available")

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_view_renders_camera_streams(self, mock_cameras, mock_register):
        """Renders video-stream elements for each discovered camera."""
        mock_cameras.return_value = [{
            'name': 'Test Site', 'host': '192.168.10.1',
            'cameras': [
                {'name': 'Front Door', 'stream_name': 'front_door',
                 'rtsp_url': 'rtsps://x', 'rtsp_url_low': 'rtsps://x_low',
                 'camera_id': 'cam1', 'is_ptz': False, 'ptz_presets': 0},
                {'name': 'Backyard', 'stream_name': 'backyard',
                 'rtsp_url': 'rtsps://y', 'rtsp_url_low': 'rtsps://y_low',
                 'camera_id': 'cam2', 'is_ptz': False, 'ptz_presets': 0},
            ],
        }]

        response = self.client.get("/cameras/")
        content = response.content.decode()

        # Camera names are displayed
        self.assertContains(response, "Front Door")
        self.assertContains(response, "Backyard")
        # Live cameras hold off the hub screensaver while open
        self.assertContains(response, '<meta name="bdh-screensaver" content="off">')
        # Uses the correct video-stream custom element (not video-rtc)
        self.assertIn("<video-stream", content)
        self.assertNotIn("<video-rtc", content)

        with patch("cameras.config.keep_open", return_value=False):
            response = self.client.get("/cameras/")
        self.assertNotContains(response, 'name="bdh-screensaver"')
        # Stream names stored as data attributes for dynamic URL construction
        self.assertIn('data-stream-name="front_door"', content)
        self.assertIn('data-stream-name="backyard"', content)
        # Low-quality flag is set
        self.assertIn('data-has-low="true"', content)
        # Properties set via JS using dynamic go2rtc base URL
        self.assertIn('el.dataset.streamName', content)
        # Loads the correct JS module (video-stream.js, not video-rtc.js)
        self.assertIn('video-stream.js', content)
        self.assertNotIn('video-rtc.js', content)
        # Each camera card has a touch overlay div for fullscreen
        self.assertEqual(content.count('class="cam-touch-overlay"'), 2)
        # WebRTC-only first (no MSE warm-up -> no mid-start source swap /
        # black flash), with MSE as the fallback mode.
        self.assertIn('data-mode="webrtc/tcp"', content)
        self.assertIn('data-fallback-mode="mse"', content)

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_stream_mode_webrtc_with_mse_fallback(self, mock_cameras, mock_register):
        """Tiles start WebRTC-only and fall back to MSE.

        Running MSE and WebRTC in parallel ('webrtc,mse,mp4') made go2rtc
        show MSE frames first and then swap the <video> source to WebRTC,
        blanking every tile mid-start.
        """
        mock_cameras.return_value = [{
            'name': 'Test', 'host': '192.168.10.1',
            'cameras': [
                {'name': 'Cam', 'stream_name': 'cam',
                 'rtsp_url': 'rtsps://x', 'rtsp_url_low': 'rtsps://x_low',
                 'camera_id': 'c1', 'is_ptz': False, 'ptz_presets': 0},
            ],
        }]

        response = self.client.get("/cameras/")
        content = response.content.decode()

        self.assertIn('data-mode="webrtc/tcp"', content)
        self.assertIn('data-fallback-mode="mse"', content)
        self.assertNotIn('data-mode="webrtc,mse', content)
        self.assertIn('function startStream(el, src)', content)

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_video_transport_setting(self, mock_cameras, mock_register):
        """TCP by default; the advanced setting switches every stream to UDP-first."""
        mock_cameras.return_value = [{
            'name': 'Test', 'host': '192.168.10.1',
            'cameras': [
                {'name': 'Cam', 'stream_name': 'cam',
                 'rtsp_url': 'rtsps://x', 'rtsp_url_low': 'rtsps://x_low',
                 'camera_id': 'c1', 'is_ptz': False, 'ptz_presets': 0},
            ],
        }]
        from . import config
        real = config.app_setting
        with patch("cameras.config.app_setting", side_effect=lambda app, key, *a, **kw:
                   "udp" if key == "video_transport" else real(app, key, *a, **kw)):
            page = self.client.get("/cameras/").content.decode()
            popup = self.client.get("/cameras/popup/c1/").content.decode()
        for html in (page, popup):
            self.assertIn('data-mode="webrtc"', html)
            self.assertNotIn('webrtc/tcp', html)
        # Fullscreen high-res copies the tile's mode instead of hard-coding one
        self.assertIn('hi.dataset.mode = low.dataset.mode', page)

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_stats_overlay_per_card(self, mock_cameras, mock_register):
        """Each card has its own stats box, toggled by a three-finger tap."""
        mock_cameras.return_value = [{
            'name': 'Test', 'host': '192.168.10.1',
            'cameras': [
                {'name': n, 'stream_name': n.lower(),
                 'rtsp_url': 'rtsps://x', 'rtsp_url_low': 'rtsps://x_low',
                 'camera_id': n, 'is_ptz': False, 'ptz_presets': 0}
                for n in ('A', 'B')
            ],
        }]
        html = self.client.get("/cameras/").content.decode()
        self.assertEqual(html.count('class="cam-stats"'), 2)
        self.assertIn('e.touches.length === 3', html)

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_view_includes_fullscreen_overlay_and_js(self, mock_cameras, mock_register):
        """Touch overlay and fullscreen JS are present in the rendered page."""
        mock_cameras.return_value = [{
            'name': 'Test Site', 'host': '192.168.10.1',
            'cameras': [
                {'name': 'Front Door', 'stream_name': 'front_door',
                 'rtsp_url': 'rtsps://x', 'rtsp_url_low': 'rtsps://x_low',
                 'camera_id': 'cam1', 'is_ptz': False, 'ptz_presets': 0},
            ],
        }]

        response = self.client.get("/cameras/")
        content = response.content.decode()

        # Touch overlay div sits above video for tap handling
        self.assertIn('class="cam-touch-overlay"', content)
        # Fullscreen toggle JS wired to the overlay
        self.assertIn('requestFullscreen', content)
        self.assertIn('exitFullscreen', content)
        self.assertIn('.cam-touch-overlay', content)
        # Stream quality management JS
        self.assertIn('fullscreenchange', content)
        self.assertIn('stopStreams', content)


MULTI_SITE_CAMERAS = [
    {
        'name': 'Sun Peaks', 'host': '192.168.10.1',
        'cameras': [
            {'name': 'Front Door', 'stream_name': 'sp_front_door',
             'rtsp_url': 'rtsps://x', 'rtsp_url_low': 'rtsps://x_low',
             'camera_id': 'cam1', 'is_ptz': False, 'ptz_presets': 0},
        ],
    },
    {
        'name': 'Mercer Island', 'host': '192.168.1.26',
        'cameras': [
            {'name': 'Driveway', 'stream_name': 'mi_driveway',
             'rtsp_url': 'rtsps://y', 'rtsp_url_low': 'rtsps://y_low',
             'camera_id': 'cam2', 'is_ptz': False, 'ptz_presets': 0},
        ],
    },
]


def _cam(name, cid, **extra):
    cam = {'name': name, 'stream_name': cid, 'rtsp_url': 'rtsps://x',
           'rtsp_url_low': 'rtsps://x_low', 'camera_id': cid,
           'is_ptz': False, 'ptz_presets': 0}
    cam.update(extra)
    return cam


@override_settings(
    GO2RTC_URL='http://localhost:1984',
    **protect_settings([{'host': '192.168.10.1', 'api_key': 'k', 'name': 'Sun Peaks'}]),
)
class HeroLayoutTests(TestCase):
    """Sites with enough cameras feature the doorbell as a large hero tile."""

    def setUp(self):
        self.client = Client()
        clear_cache()

    def _get(self, cameras):
        with patch("cameras.views._register_streams_with_go2rtc"), \
                patch("cameras.views.get_protect_cameras") as mock_cameras:
            mock_cameras.return_value = [
                {'name': 'Sun Peaks', 'host': '192.168.10.1', 'cameras': cameras},
            ]
            return self.client.get("/cameras/")

    def test_doorbell_moved_first_as_hero(self):
        cams = [_cam(n, f"c{i}") for i, n in enumerate(['Backyard', 'Garage', 'Hot Tub', 'Side Yard'])]
        cams.insert(2, _cam('Front Bell', 'bell', is_doorbell=True))
        response = self._get(cams)
        site = response.context['sites'][0]
        self.assertTrue(site['hero'])
        self.assertEqual(
            [s['display_name'] for s in site['streams']],
            ['Front Bell', 'Backyard', 'Garage', 'Hot Tub', 'Side Yard'],
        )
        content = response.content.decode()
        self.assertIn(' has-hero"', content)
        self.assertEqual(content.count('cam-card hero'), 1)

    def test_doorbell_matched_by_name(self):
        names = ['Backyard', 'Doorbell Camera', 'Garage', 'Hot Tub', 'Side Yard']
        response = self._get([_cam(n, f"c{i}") for i, n in enumerate(names)])
        self.assertEqual(response.context['sites'][0]['streams'][0]['display_name'], 'Doorbell Camera')

    def test_first_camera_is_hero_without_doorbell(self):
        names = ['Backyard', 'Garage', 'Hot Tub', 'Side Yard', 'Shed']
        response = self._get([_cam(n, f"c{i}") for i, n in enumerate(names)])
        site = response.context['sites'][0]
        self.assertTrue(site['hero'])
        self.assertEqual([s['display_name'] for s in site['streams']], names)

    def test_small_site_has_no_hero(self):
        names = ['Doorbell', 'Garage', 'Hot Tub']
        response = self._get([_cam(n, f"c{i}") for i, n in enumerate(names)])
        site = response.context['sites'][0]
        self.assertFalse(site['hero'])
        self.assertEqual([s['display_name'] for s in site['streams']], names)
        content = response.content.decode()
        self.assertNotIn(' has-hero"', content)
        self.assertNotIn('cam-card hero', content)


@override_settings(
    GO2RTC_URL='http://localhost:1984',
    **protect_settings([
        {'host': '192.168.10.1', 'api_key': 'key1', 'name': 'Sun Peaks'},
        {'host': '192.168.1.26', 'api_key': 'key2', 'name': 'Mercer Island'},
    ]),
)
class CameraFeedViewAuthFilterTests(TestCase):
    """Until the Guests page is saved, guests see only the first site; admins see all."""

    def setUp(self):
        self.client = Client()
        clear_cache()
        self.user = User.objects.create_user(
            username='testuser', password='testpass', is_staff=True,
        )

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_anonymous_sees_only_first_site(self, mock_cameras, mock_register):
        """Unauthenticated users only see the primary (first) site."""
        mock_cameras.return_value = MULTI_SITE_CAMERAS

        response = self.client.get("/cameras/")

        sites = response.context['sites']
        self.assertEqual(len(sites), 1)
        self.assertEqual(sites[0]['name'], 'Sun Peaks')

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_anonymous_does_not_see_second_site(self, mock_cameras, mock_register):
        """Unauthenticated users do not see secondary site cameras."""
        mock_cameras.return_value = MULTI_SITE_CAMERAS

        response = self.client.get("/cameras/")
        content = response.content.decode()

        self.assertNotContains(response, 'Mercer Island')
        self.assertNotIn('mi_driveway', content)

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_anonymous_no_site_tabs(self, mock_cameras, mock_register):
        """With only one visible site, no tab bar is shown."""
        mock_cameras.return_value = MULTI_SITE_CAMERAS

        response = self.client.get("/cameras/")
        content = response.content.decode()

        self.assertNotIn('class="site-tabs"', content)

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_authenticated_sees_all_sites(self, mock_cameras, mock_register):
        """Signed-in admins see all configured sites."""
        mock_cameras.return_value = MULTI_SITE_CAMERAS
        self.client.login(username='testuser', password='testpass')

        response = self.client.get("/cameras/")

        sites = response.context['sites']
        self.assertEqual(len(sites), 2)
        self.assertEqual(sites[0]['name'], 'Sun Peaks')
        self.assertEqual(sites[1]['name'], 'Mercer Island')

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_authenticated_sees_site_tabs(self, mock_cameras, mock_register):
        """Signed-in admins see the site tab bar with both sites."""
        mock_cameras.return_value = MULTI_SITE_CAMERAS
        self.client.login(username='testuser', password='testpass')

        response = self.client.get("/cameras/")
        content = response.content.decode()

        self.assertIn('class="site-tabs"', content)
        self.assertContains(response, 'Sun Peaks')
        self.assertContains(response, 'Mercer Island')

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_authenticated_only_registers_visible_streams(self, mock_cameras, mock_register):
        """Only streams for visible sites are registered with go2rtc."""
        mock_cameras.return_value = MULTI_SITE_CAMERAS

        # Anonymous: only first site's streams registered
        self.client.get("/cameras/")

        self.assertEqual(mock_register.call_count, 1)
        registered_cameras = mock_register.call_args[0][1]
        stream_names = [c['stream_name'] for c in registered_cameras]
        self.assertIn('sp_front_door', stream_names)
        self.assertNotIn('mi_driveway', stream_names)


@override_settings(
    GO2RTC_URL='http://localhost:1984',
    **protect_settings([]),
)
class CameraFeedViewFallbackTests(TestCase):
    """Tests for camera_feed_view when Protect is NOT configured (fallback)."""

    def setUp(self):
        self.client = Client()

    @patch("cameras.views.get_go2rtc_streams")
    def test_falls_back_to_go2rtc(self, mock_streams):
        """Uses go2rtc stream list when Protect is not configured."""
        mock_streams.return_value = [
            {'name': 'manual_cam', 'display_name': 'Manual Cam'},
        ]

        response = self.client.get("/cameras/")

        self.assertEqual(response.status_code, 200)
        sites = response.context['sites']
        self.assertEqual(len(sites), 1)
        self.assertEqual(sites[0]['name'], 'Cameras')
        self.assertEqual(len(sites[0]['streams']), 1)
        self.assertEqual(sites[0]['streams'][0]['name'], 'manual_cam')


# --- Stream registration tests ---

class RegisterStreamsTests(TestCase):
    """Tests for _register_streams_with_go2rtc."""

    def setUp(self):
        from . import views
        views._wanted.clear()
        self.addCleanup(views._wanted.clear)

    @patch("cameras.views.urllib.request.urlopen")
    def test_registers_missing_streams(self, mock_urlopen):
        """Registers both high and low streams that don't exist in go2rtc."""
        # First call: GET existing streams (empty)
        get_resp = MagicMock()
        get_resp.read.return_value = json.dumps({}).encode()
        get_resp.__enter__ = lambda s: s
        get_resp.__exit__ = MagicMock(return_value=False)

        # PUT calls for high and low streams
        put_resp = MagicMock()
        put_resp.__enter__ = lambda s: s
        put_resp.__exit__ = MagicMock(return_value=False)

        put_resp2 = MagicMock()
        put_resp2.__enter__ = lambda s: s
        put_resp2.__exit__ = MagicMock(return_value=False)

        mock_urlopen.side_effect = [get_resp, put_resp, put_resp2]

        cameras = [
            {'name': 'Front Door', 'stream_name': 'front_door',
             'rtsp_url': 'rtsps://host:7441/abc',
             'rtsp_url_low': 'rtsps://host:7441/abc_low'},
        ]

        _register_streams_with_go2rtc('http://localhost:1984', cameras)

        # Three calls: GET streams + PUT high + PUT low
        self.assertEqual(mock_urlopen.call_count, 3)

    @patch("cameras.views.urllib.request.urlopen")
    def test_skips_existing_streams(self, mock_urlopen):
        """Does not re-register streams already in go2rtc."""
        get_resp = MagicMock()
        get_resp.read.return_value = json.dumps({
            "front_door": [{"url": "rtsps://host:7441/abc"}],
            "front_door_low": [{"url": "rtsps://host:7441/abc_low"}],
        }).encode()
        get_resp.__enter__ = lambda s: s
        get_resp.__exit__ = MagicMock(return_value=False)
        mock_urlopen.return_value = get_resp

        cameras = [
            {'name': 'Front Door', 'stream_name': 'front_door',
             'rtsp_url': 'rtsps://host:7441/abc',
             'rtsp_url_low': 'rtsps://host:7441/abc_low'},
        ]

        _register_streams_with_go2rtc('http://localhost:1984', cameras)

        # Only one call: GET streams (no PUTs needed)
        self.assertEqual(mock_urlopen.call_count, 1)

    @patch("cameras.views._put_stream")
    @patch("cameras.views.urllib.request.urlopen")
    def test_reregisters_stream_when_url_changes(self, mock_urlopen, mock_put):
        """A rotated RTSPS token replaces the stale source in go2rtc."""
        get_resp = MagicMock()
        get_resp.read.return_value = json.dumps({
            "front_door": {"producers": [{"url": "rtsps://host:7441/old"}]},
            "front_door_low": {"producers": [{"url": "rtsps://host:7441/abc_low"}]},
        }).encode()
        get_resp.__enter__ = lambda s: s
        get_resp.__exit__ = MagicMock(return_value=False)
        mock_urlopen.return_value = get_resp

        cameras = [
            {'name': 'Front Door', 'stream_name': 'front_door',
             'rtsp_url': 'rtsps://host:7441/new',
             'rtsp_url_low': 'rtsps://host:7441/abc_low'},
        ]

        _register_streams_with_go2rtc('http://localhost:1984', cameras)

        mock_put.assert_called_once_with(
            'http://localhost:1984', 'front_door', 'rtsps://host:7441/new',
        )

    @patch("cameras.views.urllib.request.urlopen")
    def test_handles_go2rtc_unreachable(self, mock_urlopen):
        """Gracefully handles go2rtc being unreachable."""
        mock_urlopen.side_effect = OSError("Connection refused")

        cameras = [
            {'name': 'Front Door', 'stream_name': 'front_door',
             'rtsp_url': 'rtsps://host:7441/abc',
             'rtsp_url_low': 'rtsps://host:7441/abc_low'},
        ]

        # Should not raise
        _register_streams_with_go2rtc('http://localhost:1984', cameras)

    AEC = ('rtsps://host:7441/abc#media=video', 'http://127.0.0.1:12200/aec.ts?cam=front_door')

    def _sync(self, listing):
        from .views import _sync_streams
        get_resp = MagicMock()
        get_resp.read.return_value = json.dumps(listing).encode()
        get_resp.__enter__ = lambda s: s
        get_resp.__exit__ = MagicMock(return_value=False)
        with patch("cameras.views.urllib.request.urlopen", return_value=get_resp), \
                patch("cameras.views._put_stream") as put:
            _sync_streams('http://localhost:1984', {'front_door_aec': self.AEC})
        return put

    def test_live_stream_listed_without_its_options_is_left_alone(self):
        """While watched, go2rtc lists ``…#media=video`` as ``…``. Re-PUTting
        it then orphaned the live stream and cold-started a second Protect and
        echo-canceller session under the doorbell pop-up."""
        live = {'front_door_aec': {
            'producers': [{'url': 'rtsps://host:7441/abc'}, {'url': self.AEC[1]}],
            'consumers': [{'format_name': 'webrtc'}]}}
        self._sync(live).assert_not_called()
        live['front_door_aec']['consumers'] = []  # options dropped, nobody watching
        self._sync(live).assert_not_called()

    def test_watched_stream_waits_until_idle_to_get_a_new_source(self):
        rotated = {'front_door_aec': {
            'producers': [{'url': 'rtsps://host:7441/old#media=video'}, {'url': self.AEC[1]}],
            'consumers': [{'format_name': 'webrtc'}]}}
        self._sync(rotated).assert_not_called()
        rotated['front_door_aec']['consumers'] = []
        self._sync(rotated).assert_called_once_with('http://localhost:1984', 'front_door_aec', self.AEC)

    @patch("cameras.views.urllib.request.urlopen")
    def test_config_file_disabled_is_not_a_failure(self, mock_urlopen):
        """go2rtc's 'config file disabled' 400 means the stream was created."""
        import io
        from .views import _put_stream

        def http_400(body):
            def raise_(*_a, **_k):
                raise urllib.error.HTTPError(
                    'u', 400, 'Bad Request', {}, io.BytesIO(body))
            return raise_

        mock_urlopen.side_effect = http_400(b'config file disabled\n')
        with self.assertNoLogs('cameras.views', level='WARNING'):
            _put_stream('http://localhost:1984', 'front_door', 'rtsps://x')

        mock_urlopen.side_effect = http_400(b'invalid source\n')
        with self.assertLogs('cameras.views', level='WARNING'):
            _put_stream('http://localhost:1984', 'front_door', 'rtsps://x')


class StreamKeeperTests(TestCase):
    """go2rtc has no config file, so a restart forgets every stream; the
    keeper must put back the ones page loads registered."""

    CAMS = [
        {'name': 'Front Door', 'stream_name': 'front_door',
         'rtsp_url': 'rtsps://host:7441/abc',
         'rtsp_url_low': 'rtsps://host:7441/abc_low'},
        {'name': 'Hot Tub', 'stream_name': 'hot_tub',
         'rtsp_url': 'rtsps://host:7441/tub', 'rtsp_url_low': ''},
    ]
    URL = 'http://localhost:1984'

    def setUp(self):
        from . import views
        self.views = views
        views._wanted.clear()
        self.addCleanup(views._wanted.clear)
        sites = patch("cameras.views.config.protect_sites", return_value=[])
        self.protect_sites = sites.start()
        self.addCleanup(sites.stop)

    def _listing(self, data):
        resp = MagicMock()
        resp.read.return_value = json.dumps(data).encode()
        resp.__enter__ = lambda s: s
        resp.__exit__ = MagicMock(return_value=False)
        return resp

    def _all_present(self):
        return {
            'front_door': {'producers': [{'url': 'rtsps://host:7441/abc'}]},
            'front_door_low': {'producers': [{'url': 'rtsps://host:7441/abc_low'}]},
            'hot_tub': {'producers': [{'url': 'rtsps://host:7441/tub'}]},
        }

    @patch("cameras.views._put_stream")
    @patch("cameras.views.urllib.request.urlopen")
    def test_restores_streams_after_go2rtc_restart(self, mock_urlopen, mock_put):
        mock_urlopen.return_value = self._listing(self._all_present())
        _register_streams_with_go2rtc(self.URL, self.CAMS)
        mock_put.assert_not_called()

        # go2rtc restarted: its stream list is empty.
        mock_urlopen.return_value = self._listing({})
        with self.assertLogs('cameras.views', level='WARNING'):
            self.views.keep_streams_once()

        self.assertCountEqual(
            [c.args for c in mock_put.call_args_list],
            [(self.URL, 'front_door', 'rtsps://host:7441/abc'),
             (self.URL, 'front_door_low', 'rtsps://host:7441/abc_low'),
             (self.URL, 'hot_tub', 'rtsps://host:7441/tub')],
        )

    @patch("cameras.views._put_stream")
    @patch("cameras.views.urllib.request.urlopen")
    def test_restores_only_the_missing_stream(self, mock_urlopen, mock_put):
        mock_urlopen.return_value = self._listing(self._all_present())
        _register_streams_with_go2rtc(self.URL, self.CAMS)

        partial = self._all_present()
        del partial['hot_tub']
        mock_urlopen.return_value = self._listing(partial)
        with self.assertLogs('cameras.views', level='WARNING'):
            self.views.keep_streams_once()
        mock_put.assert_called_once_with(self.URL, 'hot_tub', 'rtsps://host:7441/tub')

    @patch("cameras.views._put_stream")
    @patch("cameras.views.urllib.request.urlopen")
    def test_no_puts_when_everything_present(self, mock_urlopen, mock_put):
        mock_urlopen.return_value = self._listing(self._all_present())
        _register_streams_with_go2rtc(self.URL, self.CAMS)
        with self.assertNoLogs('cameras.views', level='WARNING'):
            self.views.keep_streams_once()
        mock_put.assert_not_called()

    @patch("cameras.views._put_stream")
    @patch("cameras.views.urllib.request.urlopen")
    def test_mic_camera_gets_opus_audio_source(self, mock_urlopen, mock_put):
        cam = dict(self.CAMS[0], has_mic=True)
        hi = {'url': 'rtsps://host:7441/abc'}
        opus = {'url': 'ffmpeg:rtsps://host:7441/abc_low#audio=opus'}
        low = {'producers': [{'url': 'rtsps://host:7441/abc_low'}]}

        # Only the video source is registered: re-PUT with both sources.
        mock_urlopen.return_value = self._listing(
            {'front_door': {'producers': [hi]}, 'front_door_low': low})
        _register_streams_with_go2rtc(self.URL, [cam])
        mock_put.assert_called_once_with(
            self.URL, 'front_door',
            ('rtsps://host:7441/abc', 'ffmpeg:rtsps://host:7441/abc_low#audio=opus'))

        # Both sources present: nothing to do.
        mock_put.reset_mock()
        mock_urlopen.return_value = self._listing(
            {'front_door': {'producers': [hi, opus]}, 'front_door_low': low})
        _register_streams_with_go2rtc(self.URL, [cam])
        mock_put.assert_not_called()

    @patch("cameras.views.urllib.request.urlopen")
    def test_put_stream_sends_every_source(self, mock_urlopen):
        from .views import _put_stream
        _put_stream(self.URL, 'cam', ('rtsps://h/a', 'ffmpeg:rtsps://h/b#audio=opus'))
        url = mock_urlopen.call_args.args[0].full_url
        self.assertEqual(
            url,
            f'{self.URL}/api/streams?name=cam&src=rtsps%3A%2F%2Fh%2Fa'
            '&src=ffmpeg%3Artsps%3A%2F%2Fh%2Fb%23audio%3Dopus')

    @patch("cameras.views._put_stream")
    @patch("cameras.views.urllib.request.urlopen")
    def test_waits_while_go2rtc_is_down(self, mock_urlopen, mock_put):
        """No PUT storm (and no warning per stream) while go2rtc is restarting."""
        mock_urlopen.return_value = self._listing(self._all_present())
        _register_streams_with_go2rtc(self.URL, self.CAMS)

        mock_urlopen.side_effect = OSError("Connection refused")
        self.views.keep_streams_once()
        mock_put.assert_not_called()

    @patch("cameras.views._put_stream")
    @patch("cameras.views.urllib.request.urlopen")
    def test_keeps_latest_source_after_token_rotation(self, mock_urlopen, mock_put):
        mock_urlopen.return_value = self._listing(self._all_present())
        _register_streams_with_go2rtc(self.URL, self.CAMS)
        rotated = [dict(self.CAMS[1], rtsp_url='rtsps://host:7441/tub2')]
        _register_streams_with_go2rtc(self.URL, rotated)
        mock_put.reset_mock()

        mock_urlopen.return_value = self._listing({})
        with self.assertLogs('cameras.views', level='WARNING'):
            self.views.keep_streams_once()
        self.assertIn((self.URL, 'hot_tub', 'rtsps://host:7441/tub2'),
                      [c.args for c in mock_put.call_args_list])
        self.assertNotIn((self.URL, 'hot_tub', 'rtsps://host:7441/tub'),
                         [c.args for c in mock_put.call_args_list])

    @patch("cameras.views._put_stream")
    @patch("cameras.views.urllib.request.urlopen")
    def test_registers_protect_cameras_without_a_page_load(self, mock_urlopen, mock_put):
        """After an app update nothing is remembered and the open wall display
        never reloads; the keeper must still register every Protect camera."""
        self.protect_sites.return_value = [{'host': 'nvr'}]
        mock_urlopen.return_value = self._listing({})
        with patch("cameras.views.get_protect_cameras",
                   return_value=[{'cameras': self.CAMS}, {'cameras': [], 'ok': False}]), \
             patch("cameras.views.config.go2rtc_url", return_value=self.URL), \
             self.assertLogs('cameras.views', level='WARNING'):
            self.views.keep_streams_once()

        self.assertCountEqual(
            [c.args for c in mock_put.call_args_list],
            [(self.URL, 'front_door', 'rtsps://host:7441/abc'),
             (self.URL, 'front_door_low', 'rtsps://host:7441/abc_low'),
             (self.URL, 'hot_tub', 'rtsps://host:7441/tub')],
        )

    @patch("cameras.views._put_stream")
    @patch("cameras.views.urllib.request.urlopen")
    def test_protect_failure_still_restores_remembered_streams(self, mock_urlopen, mock_put):
        mock_urlopen.return_value = self._listing(self._all_present())
        _register_streams_with_go2rtc(self.URL, self.CAMS)
        self.protect_sites.return_value = [{'host': 'nvr'}]
        mock_urlopen.return_value = self._listing({})
        with patch("cameras.views.get_protect_cameras", side_effect=RuntimeError("nvr down")), \
             self.assertLogs('cameras.views', level='WARNING'):
            self.views.keep_streams_once()
        self.assertEqual(mock_put.call_count, 3)

    def test_keeper_starts_once(self):
        self.views._keeper_started = False
        self.addCleanup(setattr, self.views, '_keeper_started', False)
        with patch("cameras.views.threading.Thread") as thread:
            self.views.start_stream_keeper()
            self.views.start_stream_keeper()
        thread.assert_called_once()
        self.assertTrue(thread.call_args.kwargs['daemon'])


# --- PTZ API tests ---

class PtzDetectionTests(TestCase):
    """Tests for PTZ camera detection via safe slot 1000 probe."""

    def setUp(self):
        # clear_cache() only covers configured sites; these tests probe
        # unconfigured hosts, so wipe everything (incl. cached PTZ answers).
        django_cache.clear()

    @patch('cameras.protect_api.requests.post')
    def test_probe_result_is_cached(self, mock_post):
        """A camera is probed once; later refreshes reuse the answer."""
        mock_post.return_value = _make_ptz_not_supported_response()

        self.assertFalse(_is_ptz_camera('192.168.10.1', 'key', 'cam_fixed'))
        self.assertFalse(_is_ptz_camera('192.168.10.1', 'key', 'cam_fixed'))

        self.assertEqual(mock_post.call_count, 1)

    @patch('cameras.protect_api.requests.post')
    def test_detects_ptz_camera(self, mock_post):
        """Returns True when camera responds 404 (preset not found = PTZ)."""
        mock_post.return_value = _make_mock_response(
            {'error': "Entity 'preset' not found"}, status_code=404,
        )

        result = _is_ptz_camera('192.168.10.1', 'key', 'cam_ptz')

        self.assertTrue(result)
        self.assertIn('/ptz/goto/1000', mock_post.call_args.args[0])

    @patch('cameras.protect_api.requests.post')
    def test_detects_non_ptz_camera(self, mock_post):
        """Returns False when camera responds 400 (not a PTZ camera)."""
        mock_post.return_value = _make_ptz_not_supported_response()

        result = _is_ptz_camera('192.168.10.1', 'key', 'cam_fixed')

        self.assertFalse(result)

    @patch('cameras.protect_api.requests.post')
    def test_returns_none_on_network_error(self, mock_post):
        """Returns None (unknown) when request fails."""
        import requests
        mock_post.side_effect = requests.RequestException("Timeout")

        result = _is_ptz_camera('192.168.10.1', 'key', 'cam1')

        self.assertIsNone(result)

    @patch('cameras.protect_api.requests.post')
    def test_detects_ptz_from_camera_type_without_probe(self, mock_post):
        """A camera type containing "PTZ" is PTZ without an API call."""
        result = _is_ptz_camera('192.168.10.1', 'key', 'cam1', 'UVC G5 PTZ')

        self.assertTrue(result)
        mock_post.assert_not_called()

    @patch('cameras.protect_api.time.sleep')
    @patch('cameras.protect_api.requests.post')
    def test_retries_when_rate_limited(self, mock_post, mock_sleep):
        """A 429 is retried rather than treated as "not PTZ"."""
        mock_post.side_effect = [
            _make_mock_response({}, status_code=429),
            _make_mock_response(
                {'error': "Entity 'preset' not found"}, status_code=404,
            ),
        ]

        result = _is_ptz_camera('192.168.10.1', 'key', 'cam_ptz')

        self.assertTrue(result)
        self.assertEqual(mock_post.call_count, 2)
        mock_sleep.assert_called_once()


@override_settings(
    **protect_settings([{'host': '192.168.10.1', 'api_key': 'test_api_key', 'name': 'Test Site'}]),
)
class PtzGotoPresetTests(TestCase):
    """Tests for ptz_goto_preset."""

    def setUp(self):
        clear_cache()
        # Populate cache so _find_site_for_camera can find the host
        cache_key = f'{CACHE_KEY_PREFIX}192.168.10.1'
        django_cache.set(cache_key, [
            {'camera_id': 'cam_ptz', 'name': 'PTZ Cam'},
            {'camera_id': 'cam_fixed', 'name': 'Fixed Cam'},
        ], 300)

    @patch('cameras.protect_api.requests.post')
    def test_returns_true_on_success(self, mock_post):
        """Returns True when goto returns 204."""
        mock_post.return_value = _make_mock_response({}, status_code=204)

        result = ptz_goto_preset('cam_ptz', 2)

        self.assertTrue(result)

    @patch('cameras.protect_api.requests.post')
    def test_returns_false_on_failure(self, mock_post):
        """Returns False when goto returns non-204."""
        mock_post.return_value = _make_ptz_not_supported_response()

        result = ptz_goto_preset('cam_fixed', 0)

        self.assertFalse(result)

    @patch('cameras.protect_api.requests.post')
    def test_returns_false_on_network_error(self, mock_post):
        """Returns False on network error."""
        import requests
        mock_post.side_effect = requests.RequestException("Timeout")

        result = ptz_goto_preset('cam_ptz', 0)

        self.assertFalse(result)

    @override_settings(**protect_settings([]))
    def test_returns_false_when_not_configured(self):
        """Returns False when Protect is not configured."""
        result = ptz_goto_preset('cam1', 0)

        self.assertFalse(result)


class FetchCamerasWithPtzTests(TestCase):
    """Tests for auto-detected PTZ info in _fetch_cameras_from_site results."""

    def setUp(self):
        # clear_cache() only covers configured sites; these tests probe
        # unconfigured hosts, so wipe everything (incl. cached PTZ answers).
        django_cache.clear()

    @patch('cameras.protect_api.requests.post')
    @patch('cameras.protect_api.requests.get')
    def test_non_ptz_cameras_have_is_ptz_false(self, mock_get, mock_post):
        """Non-PTZ cameras (400 on probe) have is_ptz=False."""
        mock_get.side_effect = _mock_get_side_effect
        mock_post.side_effect = _mock_post_non_ptz

        cameras = _fetch_cameras_from_site('192.168.10.1', 'test_api_key')

        for cam in cameras:
            self.assertFalse(cam['is_ptz'])
            self.assertEqual(cam['ptz_presets'], 0)

    @patch('cameras.protect_api.requests.post')
    @patch('cameras.protect_api.requests.get')
    def test_ptz_camera_auto_detected(self, mock_get, mock_post):
        """Camera responding 404 to slot 1000 probe is detected as PTZ."""
        def get_side_effect(url, **kwargs):
            if url.endswith('/cameras'):
                return _make_mock_response([
                    {'id': 'cam_ptz', 'name': 'Hot Tub', 'state': 'CONNECTED'},
                ])
            return _make_mock_response({
                'high': 'rtsps://192.168.10.1:7441/hottub',
                'medium': None, 'low': 'rtsps://192.168.10.1:7441/hottublow',
            })

        def post_side_effect(url, **kwargs):
            if '/ptz/goto/1000' in url:
                return _make_mock_response(
                    {'error': "Entity 'preset' not found"}, status_code=404,
                )
            return _make_mock_response({}, status_code=200)

        mock_get.side_effect = get_side_effect
        mock_post.side_effect = post_side_effect

        cameras = _fetch_cameras_from_site('192.168.10.1', 'test_api_key')

        self.assertEqual(len(cameras), 1)
        self.assertTrue(cameras[0]['is_ptz'])
        self.assertEqual(cameras[0]['ptz_presets'], PTZ_DEFAULT_PRESETS)
        self.assertEqual(cameras[0]['camera_id'], 'cam_ptz')

    @patch('cameras.protect_api.requests.post')
    @patch('cameras.protect_api.requests.get')
    def test_mixed_ptz_and_non_ptz(self, mock_get, mock_post):
        """Only cameras responding 404 to probe are marked PTZ."""
        mock_get.side_effect = _mock_get_side_effect

        def post_side_effect(url, **kwargs):
            # Front Door is PTZ, Backyard is not
            if 'cam_front/ptz/goto/1000' in url:
                return _make_mock_response(
                    {'error': "Entity 'preset' not found"}, status_code=404,
                )
            if '/ptz/' in url:
                return _make_ptz_not_supported_response()
            return _make_mock_response({}, status_code=200)

        mock_post.side_effect = post_side_effect

        cameras = _fetch_cameras_from_site('192.168.10.1', 'test_api_key')

        front = next(c for c in cameras if c['name'] == 'Front Door')
        back = next(c for c in cameras if c['name'] == 'Backyard')
        self.assertTrue(front['is_ptz'])
        self.assertEqual(front['ptz_presets'], PTZ_DEFAULT_PRESETS)
        self.assertFalse(back['is_ptz'])
        self.assertEqual(back['ptz_presets'], 0)

    @patch('cameras.protect_api.requests.post')
    @patch('cameras.protect_api.requests.get')
    def test_cameras_include_camera_id(self, mock_get, mock_post):
        """Cameras include their Protect camera_id."""
        mock_get.side_effect = _mock_get_side_effect
        mock_post.side_effect = _mock_post_non_ptz

        cameras = _fetch_cameras_from_site('192.168.10.1', 'test_api_key')

        self.assertEqual(cameras[0]['camera_id'], 'cam_back')
        self.assertEqual(cameras[1]['camera_id'], 'cam_front')

    @override_settings(
        **protect_settings([{'host': '192.168.10.1', 'api_key': 'k', 'name': 'S'}]),
    )
    @patch('cameras.protect_api.time.sleep')
    @patch('cameras.protect_api.requests.post')
    @patch('cameras.protect_api.requests.get')
    def test_rate_limited_result_cached_briefly(self, mock_get, mock_post, _):
        """A partial (rate-limited) camera list is cached with the short TTL."""
        def get_side_effect(url, **kwargs):
            if 'cam_back/rtsps-stream' in url:
                return _make_mock_response({}, status_code=429)
            return _mock_get_side_effect(url, **kwargs)

        def post_side_effect(url, **kwargs):
            if 'cam_back/rtsps-stream' in url:
                return _make_mock_response({}, status_code=429)
            return _mock_post_non_ptz(url, **kwargs)

        def raise_on_error(resp):
            import requests
            if resp.status_code >= 400:
                resp.raise_for_status.side_effect = requests.HTTPError("429")
            return resp

        mock_get.side_effect = lambda url, **kw: raise_on_error(get_side_effect(url, **kw))
        mock_post.side_effect = lambda url, **kw: raise_on_error(post_side_effect(url, **kw))

        with patch('cameras.protect_api.django_cache') as mock_cache:
            mock_cache.get.return_value = None
            sites = get_protect_cameras()

        self.assertEqual([c['name'] for c in sites[0]['cameras']], ['Front Door'])
        ttl = mock_cache.set.call_args.args[2]
        self.assertEqual(ttl, INCOMPLETE_CACHE_TTL)


# --- PTZ View tests ---

@override_settings(
    GO2RTC_URL='http://localhost:1984',
    **protect_settings([{'host': '192.168.10.1', 'api_key': 'test_api_key', 'name': 'Test Site'}]),
)
class PtzGotoViewTests(TestCase):
    """Tests for the ptz_goto view endpoint."""

    def setUp(self):
        self.client = Client()
        p = patch('cameras.views.get_protect_cameras', return_value=[{'name': 'Home', 'cameras': [
            {'camera_id': 'cam_ptz'}, {'camera_id': 'cam_fixed'}]}])
        p.start()
        self.addCleanup(p.stop)

    @patch('cameras.views.ptz_goto_preset')
    def test_successful_goto(self, mock_goto):
        """Returns success JSON on valid request."""
        mock_goto.return_value = True

        response = self.client.post(
            '/cameras/ptz/goto/',
            data=json.dumps({'camera_id': 'cam_ptz', 'slot': 2}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        mock_goto.assert_called_once_with('cam_ptz', 2)

    @patch('cameras.views.ptz_goto_preset')
    def test_failed_goto(self, mock_goto):
        """Returns success=false when goto fails."""
        mock_goto.return_value = False

        response = self.client.post(
            '/cameras/ptz/goto/',
            data=json.dumps({'camera_id': 'cam_fixed', 'slot': 0}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['success'])

    def test_rejects_get(self):
        """GET requests are rejected (POST only)."""
        response = self.client.get('/cameras/ptz/goto/')

        self.assertEqual(response.status_code, 405)

    def test_rejects_missing_fields(self):
        """Missing camera_id or slot returns 400."""
        response = self.client.post(
            '/cameras/ptz/goto/',
            data=json.dumps({'camera_id': 'cam1'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)

    def test_rejects_invalid_json(self):
        """Invalid JSON returns 400."""
        response = self.client.post(
            '/cameras/ptz/goto/',
            data='not json',
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)


class ParseTalkbackTests(SimpleTestCase):
    def parse(self, **over):
        from .protect_api import _parse_talkback
        return _parse_talkback({'url': 'rtp://192.168.1.135:7004', 'codec': 'opus',
                                'samplingRate': 24000, **over})

    def test_usable_session(self):
        self.assertEqual(self.parse(),
                         {'url': 'rtp://192.168.1.135:7004', 'codec': 'opus', 'rate': 24000})

    def test_rejects_what_go2rtc_would_refuse(self):
        for over in ({'codec': 'aac'}, {'samplingRate': 44100}, {'url': 'rtp://8.8.8.8:7004'},
                     {'url': 'rtp://192.168.1.135:0'}, {'url': 'rtp://192.168.1.999:7004'},
                     {'url': 'udp://192.168.1.135:7004'}, {'url': None}):
            with self.subTest(over=over):
                self.assertIsNone(self.parse(**over))

    def test_rejects_non_dict(self):
        from .protect_api import _parse_talkback
        self.assertIsNone(_parse_talkback(['x']))


class GetTalkbackTests(TestCase):
    SESSION = {'url': 'rtp://192.168.1.135:7004', 'codec': 'opus', 'samplingRate': 24000}

    def setUp(self):
        django_cache.clear()
        self.addCleanup(django_cache.clear)

    def _resp(self, data):
        resp = MagicMock()
        resp.json.return_value = data
        return resp

    @patch('cameras.protect_api._request')
    def test_cached_until_refresh(self, mock_request):
        from .protect_api import _get_talkback
        mock_request.return_value = self._resp(self.SESSION)
        first = _get_talkback('nvr', 'k', 'cam1')
        self.assertEqual(_get_talkback('nvr', 'k', 'cam1'), first)
        self.assertEqual(mock_request.call_count, 1)
        _get_talkback('nvr', 'k', 'cam1', refresh=True)
        self.assertEqual(mock_request.call_count, 2)
        self.assertEqual(mock_request.call_args.args[1],
                         'https://nvr/proxy/protect/integration/v1/cameras/cam1/talkback-session')

    @patch('cameras.protect_api._request')
    def test_failures_are_not_cached(self, mock_request):
        import requests
        from .protect_api import _get_talkback
        mock_request.side_effect = requests.ConnectionError('down')
        with self.assertLogs('cameras.protect_api', level='WARNING'):
            self.assertIsNone(_get_talkback('nvr', 'k', 'cam1'))
        mock_request.side_effect = None
        mock_request.return_value = self._resp({'codec': 'aac'})
        with self.assertLogs('cameras.protect_api', level='WARNING'):
            self.assertIsNone(_get_talkback('nvr', 'k', 'cam1'))
        mock_request.return_value = self._resp(self.SESSION)
        self.assertIsNotNone(_get_talkback('nvr', 'k', 'cam1'))


class TalkPrepareViewTests(TestCase):
    URL = '/cameras/api/talk/prepare/'
    TALKBACK = {'url': 'rtp://192.168.1.135:7004', 'codec': 'opus', 'rate': 24000}
    SITES = [
        {'name': 'Home', 'cameras': [{'camera_id': 'door', 'stream_name': 'front_door'}]},
        {'name': 'Cabin', 'cameras': [{'camera_id': 'cabin', 'stream_name': 'cabin_door'}]},
    ]

    def setUp(self):
        from . import views
        views._wanted.clear()
        self.addCleanup(views._wanted.clear)
        self.wanted = views._wanted
        for target, kw in (('cameras.views.get_protect_cameras', {'return_value': self.SITES}),
                           ('cameras.views._sync_streams', {}),
                           ('cameras.views.config.go2rtc_url', {'return_value': 'http://h:11900'})):
            p = patch(target, **kw)
            setattr(self, target.rsplit('.', 1)[1], p.start())
            self.addCleanup(p.stop)

    def _camera(self, camera_id):
        cam = next(c for s in self.SITES for c in s['cameras'] if c['camera_id'] == camera_id)
        return dict(cam, has_speaker=True, talkback=self.TALKBACK)

    def test_rejects_get(self):
        self.assertEqual(self.client.get(self.URL + '?camera=door').status_code, 405)

    @patch('cameras.views.refresh_talkback')
    def test_registers_talk_stream(self, mock_refresh):
        mock_refresh.side_effect = self._camera
        response = self.client.post(self.URL + '?camera=door')
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body['port'], 80)
        from .routing import redeem_talk
        self.assertEqual(redeem_talk(body['stream']), 'front_door_talk')
        source = 'talkback:rtp://192.168.1.135:7004?codec=opus&rate=24000'
        self.assertEqual(self.wanted['http://h:11900']['front_door_talk'], source)
        self._sync_streams.assert_called_once_with('http://h:11900', {'front_door_talk': source})

    @patch('cameras.views.refresh_talkback', return_value=None)
    def test_unavailable_is_404(self, mock_refresh):
        for query in ('?camera=door', ''):
            with self.subTest(query=query):
                self.assertEqual(self.client.post(self.URL + query).status_code, 404)
        self._sync_streams.assert_not_called()

    @patch('cameras.views.refresh_talkback')
    def test_guests_only_talk_to_first_site(self, mock_refresh):
        mock_refresh.side_effect = self._camera
        self.assertEqual(self.client.post(self.URL + '?camera=cabin').status_code, 404)
        mock_refresh.assert_not_called()
        self.assertEqual(self.client.post(self.URL + '?camera=door').status_code, 200)

        user = User.objects.create_user('staff', password='pw', is_staff=True)
        self.client.force_login(user)
        self.assertEqual(self.client.post(self.URL + '?camera=cabin').status_code, 200)

    @patch('cameras.views.refresh_talkback')
    def test_port_is_the_pages(self, mock_refresh):
        """The kiosk talks to the app's own port, not go2rtc's or aec's."""
        mock_refresh.side_effect = self._camera
        for host, port in (('testserver:9105', 9105), ('testserver', 80)):
            with self.subTest(host=host):
                response = self.client.post(self.URL + '?camera=door', HTTP_HOST=host)
                self.assertEqual(response.json()['port'], port)


class Go2rtcScriptTests(TestCase):
    """go2rtc's player is served by the app (browsers can't reach go2rtc)."""

    def setUp(self):
        from . import views
        views._scripts.clear()
        self.addCleanup(views._scripts.clear)

    @patch('cameras.views.config.go2rtc_url', return_value='http://127.0.0.1:11900')
    @patch('cameras.views.urllib.request.urlopen')
    def test_serves_and_caches_the_player(self, mock_open, _url):
        mock_open.return_value.__enter__.return_value.read.return_value = b'export class VideoRTC {}'
        for _ in range(2):
            resp = self.client.get('/cameras/go2rtc/video-rtc.js')
            self.assertEqual((resp.status_code, resp.content), (200, b'export class VideoRTC {}'))
            self.assertEqual(resp['Content-Type'], 'application/javascript')
        mock_open.assert_called_once_with('http://127.0.0.1:11900/video-rtc.js', timeout=5)

    @patch('cameras.views.urllib.request.urlopen')
    def test_only_the_player(self, mock_open):
        for name in ('api', 'index.html', 'stream.html'):
            self.assertEqual(self.client.get(f'/cameras/go2rtc/{name}').status_code, 404)
        mock_open.side_effect = urllib.error.URLError('down')
        self.assertEqual(self.client.get('/cameras/go2rtc/video-stream.js').status_code, 502)
        mock_open.assert_called_once()


class EchoCancelStreamTests(SimpleTestCase):
    """With the bdh-aec sidecar set, two-way cameras are heard through <stream>_aec."""
    CAM = {'stream_name': 'front_door', 'rtsp_url': 'rtsps://nvr/hi', 'rtsp_url_low': 'rtsps://nvr/lo',
           'has_mic': True, 'has_speaker': True,
           'talkback': {'url': 'rtp://10.0.0.5:7004', 'codec': 'opus', 'rate': 24000}}

    def setUp(self):
        from . import views
        self.views = views
        views._wanted.clear()
        self.addCleanup(views._wanted.clear)

    def test_off_by_default(self):
        with patch('cameras.views.config.aec_url', return_value=''):
            wanted = self.views._remember_streams('http://g', [self.CAM])
            self.assertEqual(self.views.listen_stream_name(self.CAM), 'front_door')
        self.assertNotIn('front_door_aec', wanted)

    def test_two_way_cameras_get_an_aec_stream(self):
        mic_only = dict(self.CAM, stream_name='yard', talkback=None)
        with patch('cameras.views.config.aec_url', return_value='http://h:11911'):
            wanted = self.views._remember_streams('http://g', [self.CAM, mic_only])
            self.assertEqual(self.views.listen_stream_name(self.CAM), 'front_door_aec')
            self.assertEqual(self.views.listen_stream_name(mic_only), 'yard')
        self.assertEqual(wanted['front_door_aec'],
                         ('rtsps://nvr/hi#media=video', 'http://h:11911/aec.ts?cam=front_door'))
        self.assertNotIn('yard_aec', wanted)


class RtcDiagViewTests(TestCase):
    """The WebRTC-fallback diagnostics endpoint logs what the browser saw."""

    def test_logs_stats(self):
        body = {'src': 'driveway_low', 'reason': 'timeout', 'stats': [{'framesDecoded': 0}]}
        with self.assertLogs('cameras.views', 'WARNING') as logs:
            response = self.client.post('/cameras/diag/rtc/', data=json.dumps(body),
                                        content_type='application/json')
        self.assertEqual(response.status_code, 204)
        self.assertIn('"framesDecoded":0', logs.output[0])
        self.assertIn('"src":"driveway_low"', logs.output[0])

    def test_rejects_oversized_body(self):
        body = json.dumps({'pad': 'x' * 20000})
        response = self.client.post('/cameras/diag/rtc/', data=body, content_type='application/json')
        self.assertEqual(response.status_code, 413)

    def test_rejects_non_object(self):
        for body in ('not json', '[1, 2]'):
            response = self.client.post('/cameras/diag/rtc/', data=body, content_type='application/json')
            self.assertEqual(response.status_code, 400)

    def test_logs_stream_events(self):
        body = {'maxStreams': 2, 'events': [{'k': 'gap', 's': 'driveway_low', 'ms': 900, 'pf': 1}]}
        with self.assertLogs('cameras.views', 'WARNING') as logs:
            response = self.client.post('/cameras/diag/events/', data=json.dumps(body),
                                        content_type='application/json')
        self.assertEqual(response.status_code, 204)
        self.assertIn('Stream events', logs.output[0])
        self.assertIn('"ms":900', logs.output[0])


class PopupTimingTests(TestCase):
    """A pop-up reports how long each stage of its start took (issue #98)."""

    def setUp(self):
        from cameras import popups
        popups._pushes.clear()
        self.addCleanup(popups._pushes.clear)

    def _post(self, body):
        with self.assertLogs('cameras.views', 'WARNING') as logs:
            response = self.client.post('/cameras/diag/popup/', data=json.dumps(body),
                                        content_type='application/json')
        self.assertEqual(response.status_code, 204)
        return logs.output[0]

    def test_lines_the_page_up_with_the_push_on_the_server_clock(self):
        from cameras import popups
        # The page's navigation started 1.5 s after the push and it posted
        # 4 s into its life; its own clock never comes into it.
        with patch('cameras.popups.time.time', return_value=1000.0):
            popups.note_push('door1', 'doorbell', started=998.0)
        with patch('cameras.views.time.time', return_value=1005.5):
            line = self._post({'cam': 'door1', 'sent': 4000,
                               't': {'shown': 3700, 'ws': 1100, 'html': 800, 'answer': 1900, 'lowshown': 2100}})
        self.assertIn('Popup timing', line)
        self.assertIn('"push_ms":1500', line)
        self.assertIn('"event_push_ms":2000', line)
        self.assertIn('"kind":"doorbell"', line)
        self.assertIn('push>nav 1500 | html 800 > ws 1100 > answer 1900 > lowshown 2100 > shown 3700', line)

    def test_report_without_a_recent_push_still_logs_its_stages(self):
        from cameras import popups
        with patch('cameras.popups.time.time', return_value=1000.0):
            popups.note_push('door1', 'person')
        with patch('cameras.views.time.time', return_value=2000.0):
            line = self._post({'cam': 'door1', 'sent': 3000, 't': {'html': 700, 'bogus': True}})
        self.assertNotIn('push_ms', line)
        self.assertIn('"summary":"html 700"', line)

    def test_report_names_its_poster_and_trial(self):
        # The #109 A/B joins each report to the ring that opened it by trial id.
        with patch('cameras.views.time.time', return_value=2000.25):
            line = self._post({'cam': 'door1', 'sent': 900, 'poster': 'blur', 'trial': 'ab-7',
                               't': {'html': 300, 'handoff': 850, 'shown': 851}})
        self.assertIn('"recv":2000.25', line)
        self.assertIn('[poster=blur trial=ab-7] html 300 > handoff 850 > shown 851', line)
        with patch('cameras.views.time.time', return_value=2010.0):
            line = self._post({'cam': 'door1', 'sent': 10900, 'poster': 'none', 'trial': 'ab-7',
                               'why': 'perf', 'perf': {'fps': 59.8, 'dropped': 0}})
        self.assertIn('[poster=none trial=ab-7] perf fps 59.8 dropped 0', line)

    def _fake_alerts(self, push):
        import contextlib
        import sys
        import types
        fake = types.ModuleType('bdh_sdk.alerts')
        fake.Alert = lambda **kw: kw
        fake.push = push
        stack = contextlib.ExitStack()
        stack.enter_context(patch.dict(sys.modules, {'bdh_sdk.alerts': fake}))
        stack.enter_context(patch('bdh_sdk.alerts', fake, create=True))
        return stack

    def test_ring_push_is_noted_for_the_timing_report(self):
        import asyncio
        from cameras import popups
        with self._fake_alerts(MagicMock()):
            asyncio.run(ev_mod._push_popup('cam1', 'Front', 45, 'person',
                                           started=datetime(2026, 1, 1, tzinfo=dt_tz.utc)))
        pushed, kind, started = popups.last_push('cam1')
        self.assertEqual(kind, 'person')
        self.assertEqual(started, datetime(2026, 1, 1, tzinfo=dt_tz.utc).timestamp())

    def test_failed_push_is_not_noted(self):
        import asyncio
        from cameras import popups
        with self._fake_alerts(MagicMock(side_effect=RuntimeError('down'))), \
                self.assertLogs('cameras.events', 'ERROR'):
            asyncio.run(ev_mod._push_popup('cam1', 'Front', 45))
        self.assertIsNone(popups.last_push('cam1'))

# --- PTZ template tests ---

@override_settings(
    GO2RTC_URL='http://localhost:1984',
    **protect_settings([{'host': '192.168.10.1', 'api_key': 'test_api_key', 'name': 'Test Site'}]),
)
class PtzTemplateTests(TestCase):
    """Tests for PTZ controls in the camera template."""

    def setUp(self):
        self.client = Client()
        clear_cache()

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_ptz_buttons_shown_for_ptz_camera(self, mock_cameras, mock_register):
        """PTZ preset buttons appear for PTZ cameras."""
        mock_cameras.return_value = [{
            'name': 'Test Site', 'host': '192.168.10.1',
            'cameras': [
                {
                    'name': 'Hot Tub', 'stream_name': 'hot_tub',
                    'rtsp_url': 'rtsps://x', 'rtsp_url_low': 'rtsps://x_low',
                    'camera_id': 'cam_ptz', 'is_ptz': True, 'ptz_presets': 4,
                },
            ],
        }]

        response = self.client.get("/cameras/")
        content = response.content.decode()

        self.assertIn('class="ptz-controls"', content)
        self.assertIn('class="ptz-btn"', content)
        # 4 preset buttons labeled 1-4
        self.assertEqual(content.count('class="ptz-btn"'), 4)
        self.assertIn('data-camera-id="cam_ptz"', content)

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_no_ptz_buttons_for_non_ptz_camera(self, mock_cameras, mock_register):
        """Non-PTZ cameras do not get PTZ buttons."""
        mock_cameras.return_value = [{
            'name': 'Test Site', 'host': '192.168.10.1',
            'cameras': [
                {
                    'name': 'Front Door', 'stream_name': 'front_door',
                    'rtsp_url': 'rtsps://x', 'rtsp_url_low': 'rtsps://x_low',
                    'camera_id': 'cam_front', 'is_ptz': False, 'ptz_presets': 0,
                },
            ],
        }]

        response = self.client.get("/cameras/")
        content = response.content.decode()

        self.assertNotIn('class="ptz-controls"', content)
        self.assertNotIn('class="ptz-btn"', content)

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_ptz_js_sends_to_correct_endpoint(self, mock_cameras, mock_register):
        """PTZ JavaScript posts to the ptz_goto URL."""
        mock_cameras.return_value = [{
            'name': 'Test Site', 'host': '192.168.10.1',
            'cameras': [
                {
                    'name': 'Hot Tub', 'stream_name': 'hot_tub',
                    'rtsp_url': 'rtsps://x', 'rtsp_url_low': 'rtsps://x_low',
                    'camera_id': 'cam_ptz', 'is_ptz': True, 'ptz_presets': 2,
                },
            ],
        }]

        response = self.client.get("/cameras/")
        content = response.content.decode()

        self.assertIn('/cameras/ptz/goto/', content)
        self.assertIn('X-CSRFToken', content)


# --- Multi-site tab tests ---

@override_settings(
    GO2RTC_URL='http://localhost:1984',
    **protect_settings([
        {'host': '192.168.10.1', 'api_key': 'key1', 'name': 'Sun Peaks'},
        {'host': '192.168.1.26', 'api_key': 'key2', 'name': 'Mercer Island'},
    ]),
)
class MultiSiteTabTests(TestCase):
    """Tests for tabbed multi-site camera display.

    All tests use an authenticated user since only authenticated users
    can see multiple sites (anonymous users see only the first site).
    """

    def setUp(self):
        self.client = Client()
        clear_cache()
        self.user = User.objects.create_user(
            username='testuser', password='testpass', is_staff=True,
        )
        self.client.login(username='testuser', password='testpass')

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_tabs_shown_for_multiple_sites(self, mock_cameras, mock_register):
        """Tab buttons appear when multiple sites are configured."""
        mock_cameras.return_value = [
            {'name': 'Sun Peaks', 'host': '192.168.10.1', 'cameras': []},
            {'name': 'Mercer Island', 'host': '192.168.1.26', 'cameras': []},
        ]

        response = self.client.get("/cameras/")
        content = response.content.decode()

        self.assertIn('class="site-tab', content)
        self.assertIn('Sun Peaks', content)
        self.assertIn('Mercer Island', content)

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_no_tabs_for_single_site(self, mock_cameras, mock_register):
        """Tab buttons are hidden when only one site is configured."""
        mock_cameras.return_value = [
            {'name': 'Sun Peaks', 'host': '192.168.10.1', 'cameras': []},
        ]

        response = self.client.get("/cameras/")
        content = response.content.decode()

        self.assertNotIn('class="site-tab', content)

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_each_site_has_own_panel(self, mock_cameras, mock_register):
        """Each site gets its own camera grid panel."""
        mock_cameras.return_value = [
            {
                'name': 'Sun Peaks', 'host': '192.168.10.1',
                'cameras': [
                    {'name': 'Front Door', 'stream_name': 'front_door',
                     'rtsp_url': 'rtsps://x', 'rtsp_url_low': 'rtsps://x_low',
                     'camera_id': 'c1', 'is_ptz': False, 'ptz_presets': 0},
                ],
            },
            {
                'name': 'Mercer Island', 'host': '192.168.1.26',
                'cameras': [
                    {'name': 'Garage', 'stream_name': 'garage',
                     'rtsp_url': 'rtsps://y', 'rtsp_url_low': 'rtsps://y_low',
                     'camera_id': 'c2', 'is_ptz': False, 'ptz_presets': 0},
                ],
            },
        ]

        response = self.client.get("/cameras/")
        content = response.content.decode()

        self.assertIn('data-site="0"', content)
        self.assertIn('data-site="1"', content)
        self.assertIn('Front Door', content)
        self.assertIn('Garage', content)

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_site_param_opens_that_tab(self, mock_cameras, mock_register):
        """?site= opens a tab by name or index; unknown values open the first."""
        mock_cameras.return_value = [
            {'name': 'Sun Peaks', 'host': '192.168.10.1', 'cameras': []},
            {'name': 'Mercer Island', 'host': '192.168.1.26', 'cameras': []},
        ]
        for query, expected in [('', 0), ('?site=mercer_island', 1), ('?site=Mercer-Island', 1),
                                ('?site=1', 1), ('?site=5', 0), ('?site=nowhere', 0)]:
            response = self.client.get("/cameras/" + query)
            self.assertEqual(response.context['active_site'], expected, query)
            self.assertIn(f'class="site-tab active" data-site="{expected}"', response.content.decode())

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_reload_reopens_the_last_picked_tab(self, mock_cameras, mock_register):
        """The hub reloads idle pages after updates; the tab picked last (cookie) reopens,
        ?site= still wins, and a stale cookie falls back to the first tab."""
        mock_cameras.return_value = [
            {'name': 'Sun Peaks', 'host': '192.168.10.1', 'cameras': []},
            {'name': 'Mercer Island', 'host': '192.168.1.26', 'cameras': []},
        ]
        for cookie, query, expected in [('mercer_island', '', 1), ('mercer_island', '?site=sun_peaks', 0),
                                        ('gone', '', 0)]:
            self.client.cookies['cameras_site'] = cookie
            response = self.client.get("/cameras/" + query)
            self.assertEqual(response.context['active_site'], expected, (cookie, query))
        self.assertIn('data-site-name="Mercer Island"', response.content.decode())

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_sites_passed_in_context(self, mock_cameras, mock_register):
        """Context contains sites list with correct structure."""
        mock_cameras.return_value = [
            {
                'name': 'Sun Peaks', 'host': '192.168.10.1',
                'cameras': [
                    {'name': 'Cam1', 'stream_name': 'cam1',
                     'rtsp_url': 'rtsps://x', 'rtsp_url_low': 'rtsps://x_low',
                     'camera_id': 'c1', 'is_ptz': False, 'ptz_presets': 0},
                ],
            },
            {
                'name': 'Mercer Island', 'host': '192.168.1.26',
                'cameras': [],
            },
        ]

        response = self.client.get("/cameras/")

        sites = response.context['sites']
        self.assertEqual(len(sites), 2)
        self.assertEqual(sites[0]['name'], 'Sun Peaks')
        self.assertEqual(len(sites[0]['streams']), 1)
        self.assertEqual(sites[1]['name'], 'Mercer Island')
        self.assertEqual(len(sites[1]['streams']), 0)

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_registers_all_sites_with_go2rtc(self, mock_cameras, mock_register):
        """Cameras from all sites are registered with go2rtc."""
        cams1 = [
            {'name': 'Cam1', 'stream_name': 'cam1',
             'rtsp_url': 'rtsps://x', 'rtsp_url_low': 'rtsps://x_low',
             'camera_id': 'c1', 'is_ptz': False, 'ptz_presets': 0},
        ]
        cams2 = [
            {'name': 'Cam2', 'stream_name': 'cam2',
             'rtsp_url': 'rtsps://y', 'rtsp_url_low': 'rtsps://y_low',
             'camera_id': 'c2', 'is_ptz': False, 'ptz_presets': 0},
        ]
        mock_cameras.return_value = [
            {'name': 'Site 1', 'host': '192.168.10.1', 'cameras': cams1},
            {'name': 'Site 2', 'host': '192.168.1.26', 'cameras': cams2},
        ]

        self.client.get("/cameras/")

        self.assertEqual(mock_register.call_count, 2)
        mock_register.assert_any_call('http://localhost:1984', cams1)
        mock_register.assert_any_call('http://localhost:1984', cams2)


# --- Selenium smoke tests ---

GO2RTC_CI_URL = 'http://localhost:1984'


def _go2rtc_available():
    """Check if go2rtc is running on localhost:1984."""
    try:
        req = urllib.request.Request(f'{GO2RTC_CI_URL}/api/streams')
        with urllib.request.urlopen(req, timeout=3):
            return True
    except Exception:
        return False


class WebsocketFront:
    """A port in front of the live server that also serves the app's websockets.

    The live server is WSGI only, but pages reach go2rtc through the app's
    websocket routes (cameras.routing). Requests asking for a websocket go to
    an in-thread websockets server running those routes (behind channels'
    auth, like the hub); everything else is piped to the live server. In this
    process, so tests' patches apply.

    ``connections_override`` is the live server's: with SQLite in memory, a
    second connection to the shared database fails with "table is locked"
    while the live server writes, so the websockets' DB calls (channels'
    session lookup, the app's checks) use the live server's connection too.
    """

    def __init__(self, backend_port, connections_override=None):
        import asyncio
        import threading
        self.backend_port = backend_port
        self.connections_override = connections_override or {}
        self.loop = asyncio.new_event_loop()
        ready = threading.Event()
        self.thread = threading.Thread(target=self._run, args=(ready,), daemon=True)
        self.thread.start()
        ready.wait(10)

    def _run(self, ready):
        import asyncio
        from websockets.asyncio.server import serve
        asyncio.set_event_loop(self.loop)

        async def start():
            from channels.db import database_sync_to_async
            from django.db import connections

            # The same executor thread every later database_sync_to_async
            # call from this loop runs in.
            def share():
                for alias, conn in self.connections_override.items():
                    connections[alias] = conn
            await database_sync_to_async(share)()
            self.ws = await serve(self._websocket, "127.0.0.1", 0)
            self.front = await asyncio.start_server(self._connection, "127.0.0.1", 0)
            self.port = self.front.sockets[0].getsockname()[1]
            self.ws_port = list(self.ws.sockets)[0].getsockname()[1]
        self.loop.run_until_complete(start())
        ready.set()
        self.loop.run_forever()

    def stop(self):
        async def close():
            self.front.close()
            self.ws.close()
        import asyncio
        asyncio.run_coroutine_threadsafe(close(), self.loop).result(10)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(10)

    async def _connection(self, reader, writer):
        import asyncio
        try:
            head = await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
            writer.close()
            return
        port = self.ws_port if b"upgrade: websocket" in head.lower() else self.backend_port
        try:
            up_reader, up_writer = await asyncio.open_connection("127.0.0.1", port)
        except OSError:
            writer.close()
            return
        up_writer.write(head)

        async def pipe(src, dst):
            try:
                while data := await src.read(65536):
                    dst.write(data)
                    await dst.drain()
            except (ConnectionError, asyncio.CancelledError):
                pass
            finally:
                try:
                    dst.close()
                except Exception:
                    pass
        await asyncio.gather(pipe(reader, up_writer), pipe(up_reader, writer))

    async def _websocket(self, conn):
        """Run the matching app route as ASGI over the websockets connection."""
        import asyncio
        from channels.auth import AuthMiddlewareStack
        from channels.routing import URLRouter
        from websockets.exceptions import ConnectionClosed
        from .routing import websocket_urlpatterns

        path, _, query = conn.request.path.partition("?")
        scope = {"type": "websocket", "path": path, "raw_path": path.encode(),
                 "query_string": query.encode(), "headers": [
                     (k.lower().encode("latin1"), v.encode("latin1")) for k, v in conn.request.headers.raw_items()],
                 "subprotocols": [], "client": ("127.0.0.1", 0), "server": ("127.0.0.1", self.port)}
        inbox = asyncio.Queue()
        await inbox.put({"type": "websocket.connect"})

        async def pump():
            try:
                async for message in conn:
                    key = "text" if isinstance(message, str) else "bytes"
                    await inbox.put({"type": "websocket.receive", key: message})
            except ConnectionClosed:
                pass
            await inbox.put({"type": "websocket.disconnect", "code": conn.close_code or 1000})

        async def send(message):
            if message["type"] == "websocket.send":
                await conn.send(message["text"] if message.get("text") is not None else message["bytes"])
            elif message["type"] == "websocket.close":
                await conn.close(message.get("code", 1000))

        app = AuthMiddlewareStack(URLRouter(websocket_urlpatterns))
        pumping = asyncio.ensure_future(pump())
        try:
            await app(scope, inbox.get, send)
        except (ValueError, ConnectionClosed):  # no route / client gone
            pass
        finally:
            pumping.cancel()
            await conn.close()


_serial = threading.local()
_SERIAL_LOCK = threading.Lock()


def _serial_app(app):
    """``app``, one request at a time.

    The live server's request threads share the in-memory SQLite connection,
    and Django's transaction state on it isn't thread-safe: a hub heartbeat's
    savepoint failing ("SQL statements in progress") while a poster request
    read the session left it broken for every later test (#118 b20).
    """
    def serial(environ, start_response):
        with _SERIAL_LOCK:
            _serial.held = True
            try:
                return app(environ, start_response)
            finally:
                _serial.held = False
    return serial


@contextmanager
def _serial_released():
    """Let other requests run while this one waits (a slow fake, say)."""
    if not getattr(_serial, 'held', False):
        yield
        return
    _SERIAL_LOCK.release()
    try:
        yield
    finally:
        _SERIAL_LOCK.acquire()


class _SerialLiveServerThread(LiveServerThread):
    def _create_server(self, connections_override=None):
        server = super()._create_server(connections_override=connections_override)
        set_app = server.set_app
        server.set_app = lambda app: set_app(_serial_app(app))
        return server


class WebsocketLiveServerTestCase(StaticLiveServerTestCase):
    """The live server, with the app's websockets (see :class:`WebsocketFront`)."""

    server_thread_class = _SerialLiveServerThread

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.ws_front = WebsocketFront(cls.server_thread.port, cls.server_thread.connections_override)
        cls.addClassCleanup(cls.ws_front.stop)

    @classproperty
    def live_server_url(cls):
        return f"http://{cls.host}:{cls.ws_front.port}"


@tag('selenium')
@override_settings(
    GO2RTC_URL=GO2RTC_CI_URL,
    **protect_settings([]),
)
class CameraStreamSeleniumTests(WebsocketLiveServerTestCase):
    """Selenium smoke tests verifying video-stream elements load via go2rtc.

    Requires go2rtc running on localhost:1984 (provided in CI by Docker
    service container).  Tests register a synthetic ffmpeg test stream
    and verify the camera page renders functional video-stream elements
    with the correct data-mode attribute.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if not _go2rtc_available():
            raise unittest.SkipTest('go2rtc not available on localhost:1984')

        cls.driver = cls._start_driver()
        cls.driver.implicitly_wait(5)
        cls._register_test_stream()

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, 'driver'):
            cls.driver.quit()
        super().tearDownClass()

    @staticmethod
    def _start_driver(attempts=3):
        """Start Chrome and check its renderer answers a first navigation.

        A fresh headless Chrome sometimes never answers its first page load
        ("Timed out receiving message from renderer"), which by default
        hangs for 300s and fails the test. Start another browser instead.
        """
        from selenium import webdriver
        from selenium.common.exceptions import TimeoutException
        from tests.selenium_helpers import get_chrome_options

        for attempt in range(attempts):
            driver = webdriver.Chrome(options=get_chrome_options())
            driver.set_page_load_timeout(60)
            try:
                driver.get('about:blank')
                return driver
            except TimeoutException:
                driver.quit()
                if attempt == attempts - 1:
                    raise

    @classmethod
    def _register_test_stream(cls):
        """Register a synthetic test stream in go2rtc via its API.

        Uses ffmpeg's lavfi testsrc filter with H264 encoding, which is
        built into the go2rtc Docker image. This provides a real video
        stream without needing physical cameras.
        """
        source = 'ffmpeg:virtual?video#video=h264'
        encoded = urllib.parse.quote(source, safe='')
        url = f'{GO2RTC_CI_URL}/api/streams?name=test_cam&src={encoded}'
        req = urllib.request.Request(url, method='PUT', data=b'')
        with urllib.request.urlopen(req, timeout=10):
            pass

    def _wait_for_grid_video(self, timeout=20):
        """Wait for the grid to show frames before the step under test.

        The initial page load isn't what these tests time, and a cold
        go2rtc producer on a slow CI runner can take >10s to deliver.
        """
        from selenium.webdriver.support.ui import WebDriverWait

        WebDriverWait(self.driver, timeout).until(
            lambda d: d.execute_script("""
                const els = document.querySelectorAll('video-stream');
                for (const el of els) {
                    const v = el.querySelector('video') || el.video;
                    if (v && v.readyState >= 2) return true;
                }
                return false;
            """),
            "No grid video reached readyState >= 2",
        )

    def setUp(self):
        self.driver.get('about:blank')
        self._reset_browser()

    def _reset_browser(self):
        """Forget every cookie and the live server's storage.

        Not ``delete_all_cookies()``: WebDriver scopes it to the current
        page's domain, and on about:blank (where setUp, tearDown and every
        cleanup are) it deletes nothing. The Cameras page's site tab cookie
        then reopened the next test on another tab (the tab-return flake).
        """
        self.driver.execute_cdp_cmd('Network.clearBrowserCookies', {})
        self.driver.execute_cdp_cmd('Storage.clearDataForOrigin', {
            'origin': self.live_server_url, 'storageTypes': 'local_storage,session_storage'})

    def test_each_test_starts_with_a_clean_browser(self):
        """The class of the tab-return flake: state a page stores (the site
        tab cookie, stream filters in localStorage) must not reach the next
        test, though setUp runs on about:blank."""
        self.driver.get(f'{self.live_server_url}/no-such-page/')  # any page on the origin
        self.driver.execute_script(
            "document.cookie = 'cameras_site=second_site; path=/; max-age=3600';"
            "localStorage.setItem('cameras.onlyStreams', 'x');")
        self.driver.get('about:blank')
        self.setUp()
        self.assertEqual(self.driver.execute_cdp_cmd('Network.getAllCookies', {})['cookies'], [])
        self.driver.get(f'{self.live_server_url}/no-such-page/')  # any page on the origin
        self.assertEqual(self.driver.execute_script("return localStorage.length"), 0)
        self.driver.get('about:blank')

    def tearDown(self):
        # Leave the camera page before Django flushes the DB: its timers keep
        # hitting the live server, and a request racing the flush on the shared
        # in-memory SQLite connection breaks it for every later test.
        self.driver.get('about:blank')
        super().tearDown()

    def test_camera_page_renders_video_streams_with_correct_mode(self):
        """video-stream elements start WebRTC-only with an MSE fallback."""
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait
        from selenium.webdriver.support import expected_conditions as EC

        self.driver.get(f'{self.live_server_url}/cameras/')

        # Wait for at least one video-stream element
        WebDriverWait(self.driver, 10).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, 'video-stream'))
        )

        elements = self.driver.find_elements(By.CSS_SELECTOR, 'video-stream')
        self.assertGreater(len(elements), 0, "No video-stream elements found")

        for el in elements:
            mode = el.get_attribute('data-mode')
            self.assertEqual(
                mode, 'webrtc/tcp',
                f"Expected data-mode='webrtc/tcp', got '{mode}'",
            )
            self.assertEqual(el.get_attribute('data-fallback-mode'), 'mse')

    def test_reload_keeps_the_picked_site_tab(self):
        """The hub reloads idle pages after an update; the site tab picked before it stays open."""
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        sites = [
            {'name': 'Sun Peaks', 'host': '192.168.10.1', 'cameras': []},
            {'name': 'Mercer Island', 'host': '192.168.1.26', 'cameras': []},
        ]
        active = "return document.querySelector('.site-tab.active')?.dataset.site"
        with patch('cameras.policy.is_admin', return_value=True), \
                patch('cameras.config.protect_sites', return_value=[{'name': s['name']} for s in sites]), \
                patch('cameras.views.get_protect_cameras', return_value=sites), \
                patch('cameras.views._register_streams_with_go2rtc'):
            self.driver.get(f'{self.live_server_url}/cameras/')
            self.assertEqual(self.driver.execute_script(active), '0')
            self.driver.find_element(By.CSS_SELECTOR, '.site-tab[data-site="1"]').click()
            WebDriverWait(self.driver, 5).until(lambda d: d.execute_script(active) == '1')
            self.driver.refresh()
            WebDriverWait(self.driver, 10).until(
                lambda d: d.execute_script("return document.readyState") == 'complete')
            self.assertEqual(self.driver.execute_script(active), '1')

    def test_video_stream_custom_element_loads(self):
        """video-stream.js loads from go2rtc and registers the custom element.

        Verifies the full chain: Django renders the page, the browser fetches
        video-stream.js from go2rtc, and the custom element class registers.
        If go2rtc is unreachable or video-stream.js fails to load, this test
        catches it.
        """
        from selenium.webdriver.support.ui import WebDriverWait

        self.driver.get(f'{self.live_server_url}/cameras/')

        # Wait for the custom element to be defined (video-stream.js loaded)
        is_defined = WebDriverWait(self.driver, 15).until(
            lambda d: d.execute_script(
                "return customElements.get('video-stream') !== undefined"
            )
        )
        self.assertTrue(is_defined, "video-stream custom element not registered")

    def test_video_receives_data_within_timeout(self):
        """Video stream starts receiving data within 10 seconds.

        After the page loads, go2rtc should negotiate a connection (MSE or
        WebRTC) and begin delivering frames.  We verify by checking that the
        video element has a non-zero readyState (HAVE_METADATA or higher)
        and currentTime is advancing, which proves actual media data arrived.
        """
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        self.driver.get(f'{self.live_server_url}/cameras/')

        # Wait for video-stream custom element to be defined
        WebDriverWait(self.driver, 15).until(
            lambda d: d.execute_script(
                "return customElements.get('video-stream') !== undefined"
            )
        )

        # Wait for at least one video element inside a video-stream to have
        # readyState >= 2 (HAVE_CURRENT_DATA) which means frames are arriving
        has_data = WebDriverWait(self.driver, 10).until(
            lambda d: d.execute_script("""
                const els = document.querySelectorAll('video-stream');
                for (const el of els) {
                    const v = el.querySelector('video') || el.video;
                    if (v && v.readyState >= 2) return true;
                }
                return false;
            """)
        )
        self.assertTrue(has_data, "No video element reached readyState >= 2 within 10s")

    def test_fullscreen_enter_stream_loads_quickly(self):
        """After entering fullscreen, the high-res stream connects within 8s.

        This is the key regression test for the safeDisconnect() fix.  Before
        the fix, ondisconnect() setting video.src='' caused an async video
        error that killed the new WebSocket, resulting in a 15-second delay
        before RECONNECT_TIMEOUT triggered a retry.

        The test clicks the fullscreen overlay, waits for the fullscreen API
        to engage, then verifies a new WebSocket reaches OPEN state within
        5 seconds.  We check WebSocket state rather than video.readyState
        because Chrome headless may not render video in fullscreen mode, but
        the WS connection — which is what safeDisconnect protects — is
        fully testable.  If the race condition regresses, the WS gets killed
        and won't reopen for 15s, causing this test to time out.
        """
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait
        import time

        self.driver.get(f'{self.live_server_url}/cameras/')

        # Wait for video-stream custom element and initial stream data
        WebDriverWait(self.driver, 15).until(
            lambda d: d.execute_script(
                "return customElements.get('video-stream') !== undefined"
            )
        )
        self._wait_for_grid_video()

        # Find test_cam — it's registered in go2rtc by setUpClass and the
        # view falls back to the go2rtc stream list (UNIFI_PROTECT_SITES=[]).
        test_cam = self.driver.find_element(
            By.CSS_SELECTOR, 'video-stream[data-stream-name="test_cam"]'
        )
        card = test_cam.find_element(By.XPATH, '..')
        overlay = card.find_element(By.CSS_SELECTOR, '.cam-touch-overlay')
        overlay.click()

        # Verify fullscreen engaged (or skip if browser blocks it)
        try:
            WebDriverWait(self.driver, 3).until(
                lambda d: d.execute_script(
                    "return document.fullscreenElement !== null"
                )
            )
        except Exception:
            self.skipTest("Browser did not enter fullscreen")

        # The critical assertion: the fullscreen stream must connect
        # within 5 seconds.  The old bug caused the new WS to
        # be killed by the stale onclose/video-error handlers, leaving ws
        # null until RECONNECT_TIMEOUT (15s) fired.
        start = time.time()
        ws_open = WebDriverWait(self.driver, 5).until(
            lambda d: d.execute_script("""
                const fs = document.fullscreenElement;
                if (!fs) return false;
                const el = fs.querySelector('video-stream');
                if (!el) return false;
                // video-rtc closes and nulls ws once WebRTC wins, so
                // either transport being up counts as connected.
                return el.pcState === WebSocket.OPEN ||
                    (!!el.ws && el.ws.readyState === WebSocket.OPEN);
            """)
        )
        elapsed = time.time() - start
        self.assertTrue(
            ws_open,
            f"Fullscreen stream did not connect within 5s "
            f"(took {elapsed:.1f}s) — safeDisconnect may be broken"
        )

    def test_admin_grid_hides_replay_media(self):
        """Admin-only replay players stay hidden until fullscreen replay.

        A stray `.cam-card video` rule once out-ranked the hide rule, laying
        two empty <video>s over each live stream; Android WebView paints a
        play-button placeholder on those, so signed-in users saw no video.
        """
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait
        from selenium.webdriver.support import expected_conditions as EC

        cams = [{'name': 'Test Site', 'host': '192.168.10.1', 'cameras': [
            {'name': 'Test Cam', 'stream_name': 'test_cam', 'rtsp_url': 'rtsps://x',
             'rtsp_url_low': '', 'camera_id': 'cam1', 'is_ptz': False, 'ptz_presets': 0},
        ]}]
        with patch('cameras.policy.is_admin', return_value=True), \
                patch('cameras.config.protect_sites', return_value=[{'name': 'Test Site'}]), \
                patch('cameras.views.get_protect_cameras', return_value=cams), \
                patch('cameras.views._register_streams_with_go2rtc'), \
                patch('cameras.views._cached_poster', return_value=None):
            self.driver.get(f'{self.live_server_url}/cameras/')
            WebDriverWait(self.driver, 10).until(
                EC.presence_of_element_located((By.CSS_SELECTOR, '.cam-card video.cam-replay'))
            )
            shown = self.driver.execute_script("""
                return [...document.querySelectorAll('.cam-card video, .cam-card img')]
                    .filter(el => !el.closest('video-stream') && !el.matches('.cam-poster'))
                    .filter(el => el.getClientRects().length > 0)
                    .map(el => el.outerHTML.slice(0, 80));
            """)
        self.assertEqual(shown, [])

    FAKE_BRIDGE = """
        window.__talkCalls = [];
        window.BDHDisplay = {
            info() { return '{}'; },
            reload() {},
            talkStart(stream, port) { window.__talkCalls.push(['start', stream, port]); return 's1'; },
            talkStop() { window.__talkCalls.push(['stop']); },
            listenHold(why, s) { (window.__holds = window.__holds || []).push([why, s]); return s > 0; },
        };
    """

    def _patch_talk_cams(self, bridge=True, mic_only=False, **cam_extra):
        """One two-way (or mic-only) camera door1 on test_cam."""
        talkback = {'url': 'rtp://192.168.1.135:7004', 'codec': 'opus', 'rate': 24000}
        cam = {'name': 'Front Door', 'stream_name': 'test_cam', 'rtsp_url': 'rtsps://x',
               'rtsp_url_low': '', 'camera_id': 'door1', 'is_ptz': False, 'ptz_presets': 0,
               'has_mic': True, 'has_speaker': not mic_only,
               'talkback': None if mic_only else talkback}
        cam.update(cam_extra)
        cams = [{'name': 'Test Site', 'host': '192.168.10.1', 'cameras': [cam]}]
        for p in (
            patch('cameras.config.protect_sites', return_value=[{'name': 'Test Site'}]),
            patch('cameras.views.get_protect_cameras', return_value=cams),
            patch('cameras.views._register_streams_with_go2rtc'),
            patch('cameras.views._cached_poster', return_value=None),
            patch('cameras.views.refresh_talkback', return_value=dict(cam, talkback=talkback)),
            patch('cameras.views._sync_streams'),
            patch('cameras.routing.issue_talk', return_value='tk1'),
        ):
            p.start()
            self.addCleanup(p.stop)
        if bridge:
            script = self.driver.execute_cdp_cmd(
                'Page.addScriptToEvaluateOnNewDocument', {'source': self.FAKE_BRIDGE})
            self.addCleanup(self.driver.execute_cdp_cmd,
                            'Page.removeScriptToEvaluateOnNewDocument', script)

    def _open_talk_page(self, bridge=True, mic_only=False):
        """Camera page in fullscreen on the door1 camera."""
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        self._patch_talk_cams(bridge, mic_only)
        self.driver.get(f'{self.live_server_url}/cameras/')
        card = WebDriverWait(self.driver, 10).until(
            lambda d: d.find_element(By.CSS_SELECTOR, '.cam-card[data-camera-id="door1"]'))
        card.find_element(By.CSS_SELECTOR, '.cam-touch-overlay').click()
        try:
            WebDriverWait(self.driver, 3).until(
                lambda d: d.execute_script("return document.fullscreenElement === arguments[0]", card))
        except Exception:
            self.skipTest('Browser did not enter fullscreen')
        return card

    def _page_port(self):
        """Talk goes to the page's own port (the app relays it to go2rtc)."""
        return urllib.parse.urlsplit(self.live_server_url).port

    def _shown(self, card, selector):
        return self.driver.execute_script(
            "const el = arguments[0].querySelector(arguments[1]);"
            "return !!el && el.getClientRects().length > 0;", card, selector)

    def test_talk_button_needs_kiosk_bridge(self):
        """A plain browser gets sound but no talk button (no native mic path)."""
        card = self._open_talk_page(bridge=False)
        self.assertFalse(self._shown(card, '.cam-talk'))
        self.assertTrue(self._shown(card, '.cam-spk'))

    def test_talk_button_needs_speaker(self):
        card = self._open_talk_page(mic_only=True)
        self.assertFalse(self._shown(card, '.cam-talk'))
        self.assertTrue(self._shown(card, '.cam-spk'))

    def test_talk_tap_starts_native_talk_and_unmutes(self):
        """Talk opens muted, a tap unmutes and starts the bridge; native
        callbacks drive the UI, and leaving fullscreen stops talking."""
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        card = self._open_talk_page()
        spk = card.find_element(By.CSS_SELECTOR, '.cam-spk')
        self.assertEqual(spk.get_attribute('aria-pressed'), 'false',
                         'two-way cameras must open muted')
        self.assertTrue(self._shown(card, '.cam-talk'))

        card.find_element(By.CSS_SELECTOR, '.cam-talk').click()
        WebDriverWait(self.driver, 5).until(
            lambda d: d.execute_script("return window.__talkCalls.length > 0"))
        self.assertEqual(self.driver.execute_script("return window.__talkCalls"),
                         [['start', 'tk1', self._page_port()]])
        self.assertEqual(spk.get_attribute('aria-pressed'), 'true')
        self.assertEqual(card.get_attribute('data-talk'), 'connecting')

        self.driver.execute_script("bdhTalk.state('talking', '', 's1'); bdhTalk.level(-10)")
        self.assertEqual(card.get_attribute('data-talk'), 'talking')
        self.assertTrue(self._shown(card, '.cam-talk-pill'))
        self.assertTrue(self._shown(card, '.cam-talk-ring'))
        # A late callback from an older session must not end this one
        self.driver.execute_script("bdhTalk.state('stopped', '', 'old')")
        self.assertEqual(card.get_attribute('data-talk'), 'talking')

        self.driver.execute_script("document.exitFullscreen()")
        WebDriverWait(self.driver, 3).until(
            lambda d: d.execute_script("return window.__talkCalls.length === 2"))
        self.assertEqual(self.driver.execute_script("return window.__talkCalls[1]"), ['stop'])
        self.assertIsNone(card.get_attribute('data-talk'))

    def test_talk_error_shows_generic_toast(self):
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        card = self._open_talk_page()
        card.find_element(By.CSS_SELECTOR, '.cam-talk').click()
        WebDriverWait(self.driver, 5).until(
            lambda d: d.execute_script("return window.__talkCalls.length > 0"))
        self.driver.execute_script("bdhTalk.state('error', 'permission denied', 's1')")
        toast = card.find_element(By.CSS_SELECTOR, '.cam-talk-toast')
        self.assertTrue(self._shown(card, '.cam-talk-toast.show'))
        self.assertEqual(toast.text, "Can't access the microphone")
        self.assertIsNone(card.get_attribute('data-talk'))
        self.assertEqual(self.driver.execute_script("return window.__talkCalls[1]"), ['stop'])

    def test_talk_prepare_failure_shows_toast(self):
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        card = self._open_talk_page()
        with patch('cameras.views.refresh_talkback', return_value=None):
            card.find_element(By.CSS_SELECTOR, '.cam-talk').click()
            WebDriverWait(self.driver, 5).until(
                lambda d: d.execute_script(
                    "return !!document.querySelector('.cam-talk-toast.show')"))
        calls = self.driver.execute_script("return window.__talkCalls")
        self.assertNotIn('start', [c[0] for c in calls])
        self.assertIsNone(card.get_attribute('data-talk'))

    def _open_unlock_page(self):
        """Admin camera page in fullscreen on door1, mapped to a door; returns (card, unlock mock)."""
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        cam = {'name': 'Front Door', 'stream_name': 'test_cam', 'rtsp_url': 'rtsps://x',
               'rtsp_url_low': '', 'camera_id': 'door1', 'is_ptz': False, 'ptz_presets': 0}
        cams = [{'id': '1', 'name': 'Test Site', 'host': '192.168.10.1', 'cameras': [cam]}]
        site = {'id': '1', 'name': 'Test Site', 'host': '192.168.10.1', 'access_host': '192.168.10.1',
                'access_token': 't', 'access_pin': 'ab' * 32,
                'door_map': {'door1': {'id': 'd1', 'name': 'Front Door'}}}
        patches = (
            patch('cameras.policy.is_admin', return_value=True),
            patch('cameras.config.protect_sites', return_value=[site]),
            patch('cameras.views.get_protect_cameras', return_value=cams),
            patch('cameras.views._register_streams_with_go2rtc'),
            patch('cameras.views._cached_poster', return_value=None),
            patch('cameras.views._notify_unlock'),
            patch('cameras.views.access_api.unlock', return_value=True),
        )
        for p in patches:
            mock = p.start()
            self.addCleanup(p.stop)
        django_cache.clear()
        self.driver.get(f'{self.live_server_url}/cameras/')
        card = WebDriverWait(self.driver, 10).until(
            lambda d: d.find_element(By.CSS_SELECTOR, '.cam-card[data-camera-id="door1"]'))
        card.find_element(By.CSS_SELECTOR, '.cam-touch-overlay').click()
        try:
            WebDriverWait(self.driver, 3).until(
                lambda d: d.execute_script("return document.fullscreenElement === arguments[0]", card))
        except Exception:
            self.skipTest('Browser did not enter fullscreen')
        WebDriverWait(self.driver, 3).until(lambda d: self._shown(card, '.cam-unlock'))
        return card, mock

    def test_unlock_needs_a_full_hold(self):
        """Letting go before 3 s snaps the ring back and sends nothing; a full
        hold posts exactly once."""
        import time as _time
        from selenium.webdriver.common.action_chains import ActionChains
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        card, unlock = self._open_unlock_page()
        btn = card.find_element(By.CSS_SELECTOR, '.cam-unlock')
        wrap = card.find_element(By.CSS_SELECTOR, '.cam-unlock-wrap')
        ActionChains(self.driver).click_and_hold(btn).perform()
        WebDriverWait(self.driver, 2).until(lambda d: wrap.get_attribute('data-unlock') == 'holding')
        _time.sleep(1)
        ActionChains(self.driver).release().perform()
        self.assertIsNone(wrap.get_attribute('data-unlock'))
        _time.sleep(2.5)  # past when the early hold would have fired
        unlock.assert_not_called()

        start = _time.monotonic()
        ActionChains(self.driver).click_and_hold(btn).perform()
        WebDriverWait(self.driver, 8).until(lambda d: wrap.get_attribute('data-unlock') == 'ok')
        self.assertGreaterEqual(_time.monotonic() - start, 2.9)
        ActionChains(self.driver).release().perform()
        self.assertIn('Front Door unlocked', wrap.text)
        unlock.assert_called_once()
        self.assertEqual(unlock.call_args.args[2], 'd1')
        # Still holding past the result, or releasing, never sends another.
        _time.sleep(0.5)
        unlock.assert_called_once()

    def test_unlock_cancels_when_the_pointer_slides_off(self):
        import time as _time
        from selenium.webdriver.common.action_chains import ActionChains
        from selenium.webdriver.common.by import By

        card, unlock = self._open_unlock_page()
        btn = card.find_element(By.CSS_SELECTOR, '.cam-unlock')
        wrap = card.find_element(By.CSS_SELECTOR, '.cam-unlock-wrap')
        ActionChains(self.driver).click_and_hold(btn).pause(0.5).move_by_offset(200, -200).perform()
        self.assertIsNone(wrap.get_attribute('data-unlock'))
        _time.sleep(3)
        ActionChains(self.driver).release().perform()
        unlock.assert_not_called()

    def test_popup_in_iframe_talks_and_hears_kiosk_callbacks(self):
        """The doorbell pop-up (an iframe in the hub) opens with sound on and
        the mic off, and talk state reaches it.

        The kiosk can only call into its top frame, so it posts each callback
        into nested frames; without the page's message listener the button
        stayed stuck "connecting" with no level meter.
        """
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        self._patch_talk_cams()
        self.driver.get(f'{self.live_server_url}/cameras/nope/')
        self.driver.execute_script("""
            document.body.innerHTML = '<iframe allow="autoplay; fullscreen" '
                + 'style="width:1100px;height:620px" src="/cameras/popup/door1/"></iframe>';
        """)
        frame = WebDriverWait(self.driver, 10).until(
            lambda d: d.find_element(By.TAG_NAME, 'iframe'))
        self.driver.switch_to.frame(frame)
        self.addCleanup(self.driver.switch_to.default_content)
        card = WebDriverWait(self.driver, 10).until(
            lambda d: d.find_element(By.CSS_SELECTOR, '.cam-card[data-camera-id="door1"]'))
        self.assertEqual(card.find_element(By.CSS_SELECTOR, '.cam-spk').get_attribute('aria-pressed'),
                         'true', 'the pop-up opens with sound on')
        self.assertTrue(self._shown(card, '.cam-talk'))
        self.assertIsNone(card.get_attribute('data-talk'), 'the mic must start off')
        # Bottom-centre, not over the middle of the video
        box = self.driver.execute_script(
            "const r = document.querySelector('.cam-talk').getBoundingClientRect();"
            "return [r.left + r.width / 2, r.bottom, innerWidth, innerHeight];")
        self.assertAlmostEqual(box[0], box[2] / 2, delta=2)
        self.assertGreater(box[1], box[3] - 60)

        card.find_element(By.CSS_SELECTOR, '.cam-talk').click()
        WebDriverWait(self.driver, 5).until(
            lambda d: d.execute_script("return window.__talkCalls.length > 0"))
        self.assertEqual(self.driver.execute_script("return window.__talkCalls"),
                         [['start', 'tk1', self._page_port()]])

        # What MainActivity.talkJs does from the top frame
        self.driver.switch_to.default_content()
        self.driver.execute_script("""
            for (const [fn, args] of [['state', ['talking', '', 's1']], ['level', [-10]]])
                frames[0].postMessage({bdhTalk: {fn, args}}, '*');
        """)
        self.driver.switch_to.frame(frame)
        WebDriverWait(self.driver, 3).until(lambda d: card.get_attribute('data-talk') == 'talking')
        # The level message is async too; check the target transform, not the
        # mid-transition computed one.
        try:
            WebDriverWait(self.driver, 3).until(lambda d: d.execute_script(
                "return document.querySelector('.talk-bars span').style.transform"))
        except Exception:
            pass
        bar = self.driver.execute_script(
            "return document.querySelector('.talk-bars span').style.transform")
        self.assertNotIn(bar, ('', 'scaleY(0.15)'), 'level meter did not move')
        # Only the kiosk's top frame may drive it
        self.driver.execute_script(
            "window.postMessage({bdhTalk: {fn: 'state', args: ['stopped', '', 's1']}}, '*')")
        time.sleep(0.2)
        self.assertEqual(card.get_attribute('data-talk'), 'talking')

    def test_popup_holds_the_hub_alert_while_talking_and_hangs_up(self):
        """The hub closes the alert when its countdown ends; the pop-up must
        hold it open while the mic is on, release it on mute, and Hang up must
        stop the mic and ask the hub to close it."""
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        self._patch_talk_cams()
        self.driver.get(f'{self.live_server_url}/cameras/nope/')
        self.driver.execute_script("""
            window.__alert = [];
            addEventListener('message', e => { const d = e.data; if (d && d.bdh === 1 && d.type === 'alert') __alert.push(d.cmd); });
            document.body.innerHTML = '<iframe style="width:1100px;height:620px" '
                + 'src="/cameras/popup/door1/"></iframe>';
        """)
        frame = WebDriverWait(self.driver, 10).until(
            lambda d: d.find_element(By.TAG_NAME, 'iframe'))
        self.driver.switch_to.frame(frame)
        self.addCleanup(self.driver.switch_to.default_content)
        card = WebDriverWait(self.driver, 10).until(
            lambda d: d.find_element(By.CSS_SELECTOR, '.cam-card.can-talk'))
        self.assertFalse(self._shown(card, '.cam-hangup'), 'no Hang up before talking')

        def hub_heard(last):
            # postMessage is async: wait until the parent has heard `last`.
            self.driver.switch_to.default_content()
            try:
                WebDriverWait(self.driver, 3).until(
                    lambda d: d.execute_script("return __alert[__alert.length-1]") == last)
            except Exception:
                pass
            got = self.driver.execute_script("return __alert.splice(0)")
            self.driver.switch_to.frame(frame)
            return got

        talk = card.find_element(By.CSS_SELECTOR, '.cam-talk')
        talk.click()
        WebDriverWait(self.driver, 3).until(lambda d: card.get_attribute('data-talk'))
        self.assertTrue(self._shown(card, '.cam-hangup'))
        self.assertEqual(set(hub_heard('hold')), {'hold'})
        talk.click()  # mute
        WebDriverWait(self.driver, 3).until(lambda d: not card.get_attribute('data-talk'))
        self.assertEqual(hub_heard('release')[-1:], ['release'])

        talk.click()
        WebDriverWait(self.driver, 3).until(lambda d: card.get_attribute('data-talk'))
        card.find_element(By.CSS_SELECTOR, '.cam-hangup').click()
        self.assertIsNone(card.get_attribute('data-talk'))
        self.assertEqual(self.driver.execute_script("return window.__talkCalls")[-1][0], 'stop')
        self.assertEqual(hub_heard('hangup')[-1:], ['hangup'])

    def test_camera_sound_holds_the_kiosk_wake_word_mic(self):
        """While a camera plays sound the kiosk's wake-word mic is held quiet,
        and released once it's muted: the doorbell's audio in the pop-up once
        woke the display as "hey juniper"."""
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        self._patch_talk_cams()
        self.driver.get(f'{self.live_server_url}/cameras/popup/door1/')
        WebDriverWait(self.driver, 10).until(lambda d: d.find_element(By.CSS_SELECTOR, '.cam-card'))
        self.assertEqual(self.driver.execute_script("return window.__holds || []"), [],
                         'nothing audible yet, so no hold')
        # A playing, unmuted video (a click gives the user activation sound needs)
        self.driver.execute_script("""
            const b = document.createElement('button');
            b.id = 'snd'; b.textContent = 'snd';
            b.style.cssText = 'position:fixed;top:0;left:0;z-index:99999';
            b.onclick = () => {
                const c = document.createElement('canvas');
                c.getContext('2d').fillRect(0, 0, 1, 1);
                const v = document.createElement('video');
                v.id = 'v'; v.srcObject = c.captureStream(5); v.muted = false;
                document.body.appendChild(v); v.play();
            };
            document.body.appendChild(b);
        """)
        self.driver.find_element(By.ID, 'snd').click()
        WebDriverWait(self.driver, 5).until(
            lambda d: d.execute_script("return (window.__holds || []).length > 0"))
        self.assertEqual(self.driver.execute_script("return __holds.at(-1)"), ['camera sound', 12])
        self.driver.execute_script("document.getElementById('v').muted = true")
        WebDriverWait(self.driver, 5).until(
            lambda d: d.execute_script("return __holds.at(-1)[1] === 0"))
        n = self.driver.execute_script("return __holds.length")
        self.driver.execute_script("bdhListenHoldCheck(); bdhListenHoldCheck()")
        self.assertEqual(self.driver.execute_script("return __holds.length"), n,
                         'a released hold is not re-released on every check')

    def test_popup_without_kiosk_has_sound_but_no_talk(self):
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        self._patch_talk_cams(bridge=False)
        self.driver.get(f'{self.live_server_url}/cameras/popup/door1/')
        card = WebDriverWait(self.driver, 10).until(
            lambda d: d.find_element(By.CSS_SELECTOR, '.cam-card'))
        self.assertTrue(self._shown(card, '.cam-spk'))
        self.assertFalse(self._shown(card, '.cam-talk'))

    def _popup_offers(self, query=''):
        """Open door1's pop-up and return the media each WebRTC offer asked for."""
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        self._patch_talk_cams(bridge=False)
        script = self.driver.execute_cdp_cmd('Page.addScriptToEvaluateOnNewDocument', {'source': """
            window.__offers = [];
            const send = WebSocket.prototype.send;
            WebSocket.prototype.send = function (data) {
                try {
                    const m = JSON.parse(data);
                    if (m.type === 'webrtc/offer')
                        __offers.push((m.value.match(/^m=(\\w+)/gm) || []).map(l => l.slice(2)).sort().join(','));
                } catch (e) {}
                return send.call(this, data);
            };
        """})
        self.addCleanup(self.driver.execute_cdp_cmd,
                        'Page.removeScriptToEvaluateOnNewDocument', script)
        self.driver.get(f'{self.live_server_url}/cameras/popup/door1/{query}')
        card = WebDriverWait(self.driver, 10).until(
            lambda d: d.find_element(By.CSS_SELECTOR, '.cam-card'))
        want = 2 if 'av=split' in query else 1
        WebDriverWait(self.driver, 15).until(
            lambda d: len(d.execute_script("return __offers")) >= want)
        return card, sorted(self.driver.execute_script("return __offers"))

    def test_popup_av_split_plays_sound_on_its_own_connection(self):
        """?av=split (for A/B timing, issue #98) moves the sound to its own
        peer connection. The speaker button mutes the sound player; the
        picture player stays silent."""
        from selenium.webdriver.common.by import By

        card, offers = self._popup_offers('?av=split')
        self.assertEqual(offers, ['audio', 'video'])
        muted = "return [...document.querySelectorAll('video-stream')].map(e => [e.className.split(' ')[0], e.video.muted])"
        self.assertEqual(dict(self.driver.execute_script(muted)), {'cam-main': True, 'cam-audio': False})
        card.find_element(By.CSS_SELECTOR, '.cam-spk').click()
        self.assertEqual(dict(self.driver.execute_script(muted)), {'cam-main': True, 'cam-audio': True})

    def test_popup_sound_and_picture_share_one_connection(self):
        """By default one connection carries both (splitting was slower)."""
        _, offers = self._popup_offers()
        self.assertEqual(offers, ['audio,video'])
        self.assertEqual(self.driver.execute_script(
            "return document.querySelectorAll('video-stream.cam-audio').length"), 0)

    # Logs, from the first parse, whether the poster is in the page, when it
    # goes, when a player first shows video, and any poster that comes back.
    POSTER_WATCH = """
        window.__poster = {events: []};
        // Each event's observer batch: changes made in one task arrive together.
        let batch = 0;
        const log = what => __poster.events.push([what, batch]);
        document.addEventListener('DOMContentLoaded', () => {
            __poster.atLoad = !!document.querySelector('img.poster');
            __poster.labelAtLoad = document.querySelector('.state').textContent;
        });
        new MutationObserver(list => {
            batch += 1;
            for (const m of list) {
                if (m.type === 'attributes' && m.attributeName === 'data-state' && m.target === document.body)
                    log('state:' + document.body.dataset.state + ':' + document.querySelector('.state').textContent);
                if (m.type === 'attributes' && m.attributeName === 'class' && m.target.matches('video-stream') &&
                        m.target.classList.contains('has-frame') &&
                        !(m.oldValue || '').split(' ').includes('has-frame')) {
                    log('frame:' + m.target.className.split(' ')[0]);
                    (__poster.modes = __poster.modes || []).push(m.target.mode || '');
                }
                for (const n of m.removedNodes || []) if (n.matches?.('img.poster')) log('removed');
                for (const n of m.addedNodes || []) {
                    if (document.readyState === 'loading') continue;
                    if (n.matches?.('img.poster')) log('added');
                    if (n.matches?.('video-stream.cam-main')) log('replaced:cam-main');
                }
            }
        }).observe(document, {subtree: true, childList: true, attributes: true,
                              attributeFilter: ['class', 'data-state'], attributeOldValue: true});
    """

    def _popup_poster_open(self, no_rvfc=False, query='', **cam_extra):
        """Open door1's pop-up on a poster (with POSTER_WATCH logging it)."""
        self._patch_talk_cams(bridge=False, **cam_extra)
        tiny = 'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=='
        poster = patch('cameras.views._cached_poster', return_value=tiny)
        poster.start()
        self.addCleanup(poster.stop)
        source = self.POSTER_WATCH
        if no_rvfc:
            source = 'delete HTMLVideoElement.prototype.requestVideoFrameCallback;\n' + source
        script = self.driver.execute_cdp_cmd('Page.addScriptToEvaluateOnNewDocument', {'source': source})
        self.addCleanup(self.driver.execute_cdp_cmd,
                        'Page.removeScriptToEvaluateOnNewDocument', script)
        self.driver.get(f'{self.live_server_url}/cameras/popup/door1/{query}')

    POSTER_FRAMES = "return __poster.events.filter(e => e[0].startsWith('frame:')).length"

    def _popup_poster_handoff(self, no_rvfc=False):
        """Open door1's pop-up on a poster, let it go live, then force a
        reconnect; return the poster log."""
        from selenium.webdriver.support.ui import WebDriverWait

        self._popup_poster_open(no_rvfc)
        frames = self.POSTER_FRAMES
        WebDriverWait(self.driver, 20).until(lambda d: d.execute_script(frames) >= 1)
        first = self.driver.execute_script("return document.querySelector('video-stream.cam-main')")
        self.assertIsNone(self.driver.execute_script("return document.querySelector('img.poster')"))
        # Kill the live stream under the player: the watchdog sees it stall
        # and replaces the player, which shows video again on a new element.
        self.driver.execute_script("document.querySelector('video-stream.cam-main').ondisconnect()")
        WebDriverWait(self.driver, 30).until(lambda d: d.execute_script(frames) >= 2)
        self.assertNotEqual(first, self.driver.execute_script(
            "return document.querySelector('video-stream.cam-main')"), 'player was replaced')
        return self.driver.execute_script("return __poster")

    def _assert_handoff(self, log):
        events = [e[0] for e in log['events'] if not e[0].startswith(('state:', 'replaced:'))]
        self.assertTrue(log['atLoad'], 'poster painted with the page')
        self.assertNotIn('added', events)
        self.assertEqual(events.count('removed'), 1, events)
        self.assertEqual(sorted(events[:2]), ['frame:cam-main', 'removed'], events)
        self.assertEqual(self._batch(log, 'frame:'), self._batch(log, 'removed'),
                         'poster goes in the same task the video shows')
        self.assertIsNone(self.driver.execute_script("return document.querySelector('img.poster')"))
        # #112: CONNECTING until the first frame, LIVE with it, RECONNECTING
        # (never CONNECTING again) while the stream reconnects, then LIVE on
        # the new player's frame.
        states = [e[0] for e in log['events'] if e[0].startswith('state:')]
        self.assertEqual(log['labelAtLoad'], 'CONNECTING')
        self.assertEqual(states[0], 'state:live:LIVE', log['events'])
        self.assertEqual(self._batch(log, 'state:live'), self._batch(log, 'frame:'),
                         'LIVE comes with the first frame, not before')
        self.assertIn('state:reconnecting:RECONNECTING', states)
        self.assertNotIn('state:connecting:CONNECTING', states)
        self.assertEqual(states[-1], 'state:live:LIVE', log['events'])
        # The reconnect: the player that showed video is replaced, the label
        # says RECONNECTING, and LIVE returns with the new player's frame.
        ev = log['events']
        first = self._batch(log, 'frame:')
        swap = next(e[1] for e in ev if e[1] > first and e[0] == 'replaced:cam-main')
        upto = [e[0] for e in ev if e[1] <= swap and e[0].startswith('state:')]
        self.assertEqual(upto[-1], 'state:reconnecting:RECONNECTING', ev)
        after = [e for e in ev if e[1] > swap]
        back = next(e for e in after if e[0].startswith('state:'))
        frame = next(e for e in after if e[0].startswith('frame:'))
        self.assertEqual(back, ['state:live:LIVE', frame[1]], ev)

    @staticmethod
    def _batch(log, prefix):
        """Observer batch of the first event starting with ``prefix``."""
        return next(e[1] for e in log['events'] if e[0].startswith(prefix))

    def test_popup_poster_goes_when_video_shows_and_stays_gone(self):
        """#109: the stand-in is only there until the first frame, and a
        reconnect never brings a stale picture back."""
        self._assert_handoff(self._popup_poster_handoff())

    def test_popup_poster_handoff_without_frame_callbacks(self):
        """Same on a browser without requestVideoFrameCallback."""
        self._assert_handoff(self._popup_poster_handoff(no_rvfc=True))

    def test_popup_label_is_readable_on_the_wall_display(self):
        """#112: 20 px label on wide screens (speaker moved clear of it),
        12 px on phones; the dot is a drawn circle in the state's colour."""
        size = self.driver.get_window_size()
        self.addCleanup(self.driver.set_window_size, size['width'], size['height'])
        self._popup_poster_open(stream_name='p112_absent')  # never goes live
        style = """const s = getComputedStyle(document.querySelector('.state'));
            const d = getComputedStyle(document.querySelector('.state'), '::before');
            const b = document.querySelector('.state').getBoundingClientRect();
            const k = document.querySelector('.cam-spk').getBoundingClientRect();
            return [s.fontSize, d.content, d.backgroundColor, Math.round(k.top - b.bottom),
                    Math.round(k.height), document.querySelector('.state').textContent];"""
        self.driver.set_window_size(1920, 1080)
        font, dot, colour, gap, spk, text = self.driver.execute_script(style)
        self.assertEqual((font, dot, text), ('20px', '""', 'CONNECTING'))
        self.assertEqual(colour, 'rgb(138, 151, 168)')
        self.assertGreaterEqual(gap, 8)
        self.assertEqual(spk, 56)
        self.driver.set_window_size(390, 844)
        self.assertEqual(self.driver.execute_script(style)[0], '12px')

    def _needs_webrtc_h264(self):
        # Chromium builds without proprietary codecs fall back to MSE (CI's
        # Google Chrome has it).
        if not self.driver.execute_script(
                "return RTCRtpReceiver.getCapabilities('video').codecs.some(c => /h264/i.test(c.mimeType))"):
            self.skipTest('This browser has no WebRTC H.264')

    def test_popup_poster_hands_off_to_webrtc(self):
        """The usual path: the main player's first WebRTC frame takes the
        poster away (MSE is only the fallback)."""
        self._needs_webrtc_h264()
        log = self._popup_poster_handoff()
        self._assert_handoff(log)
        self.assertTrue(log['modes'][0].startswith('webrtc'), log['modes'])

    def test_popup_poster_hands_off_to_low_player_first(self):
        """?low=1: when the low quality stand-in shows before the full
        stream, its first frame takes the poster away, and the full stream
        failing and restarting underneath never brings it back."""
        from selenium.webdriver.support.ui import WebDriverWait

        self._needs_webrtc_h264()  # the low player is WebRTC only
        # Only the low stream exists in go2rtc, so the main player keeps
        # failing and being replaced while the low one plays.
        source = urllib.parse.quote('ffmpeg:virtual?video#video=h264', safe='')
        url = f'{GO2RTC_CI_URL}/api/streams?name=p109_main_low&src={source}'
        with urllib.request.urlopen(urllib.request.Request(url, method='PUT', data=b''), timeout=10):
            pass
        self.addCleanup(lambda: urllib.request.urlopen(urllib.request.Request(
            f'{GO2RTC_CI_URL}/api/streams?src=p109_main_low', method='DELETE'), timeout=10).close())
        self._popup_poster_open(query='?low=1&aec=0', stream_name='p109_main', rtsp_url_low='rtsps://low')
        WebDriverWait(self.driver, 20).until(lambda d: d.execute_script(self.POSTER_FRAMES) >= 1)
        # Wait for the failing main player to be replaced (WebRTC gives up,
        # MSE takes over) while the low one plays on.
        WebDriverWait(self.driver, 30).until(lambda d: d.execute_script(
            "return __poster.events.some(e => e[0] === 'replaced:cam-main')"))
        log = self.driver.execute_script("return __poster")
        events = [e[0] for e in log['events'] if not e[0].startswith(('state:', 'replaced:'))]
        self.assertTrue(log['atLoad'], 'poster painted with the page')
        self.assertEqual(sorted(events[:2]), ['frame:cam-low', 'removed'], events)
        self.assertEqual(self._batch(log, 'frame:'), self._batch(log, 'removed'),
                         'poster goes in the same task the video shows')
        self.assertEqual(events.count('removed'), 1, events)
        self.assertNotIn('added', events)
        self.assertNotIn('frame:cam-main', events)
        self.assertIsNone(self.driver.execute_script("return document.querySelector('img.poster')"))
        # #112: LIVE with the low player's first frame, and it stays LIVE
        # while the main player fails and is replaced underneath.
        self.assertEqual(log['labelAtLoad'], 'CONNECTING')
        states = [e[0] for e in log['events'] if e[0].startswith('state:')]
        self.assertEqual(states, ['state:live:LIVE'], log['events'])
        self.assertEqual(self._batch(log, 'state:'), self._batch(log, 'frame:cam-low'))

    # ---- Cameras page posters (#118) -------------------------------------
    # Logs, for door1's tile from the first parse: the poster's src (by
    # data-kind) and fade, poster-off on the card, each player's first frame
    # (with its transport), the card's state, and every request for a still.
    PAGE_WATCH = """
        window.__tile = {events: []};
        let batch = 0;
        const log = (what, extra) => __tile.events.push([what, batch, extra || null]);
        const card = () => document.querySelector('.cam-card[data-camera-id="door1"]');
        document.addEventListener('DOMContentLoaded', () => {
            const img = card() && card().querySelector('.cam-poster');
            __tile.atLoad = img ? (img.getAttribute('src') ? img.dataset.kind : 'empty') : null;
        });
        new MutationObserver(list => {
            batch += 1;
            const c = card();
            if (!c) return;
            for (const m of list) {
                const t = m.target;
                if (!c.contains(t)) continue;
                if (t === c && m.attributeName === 'class') {
                    const was = (m.oldValue || '').split(' ').includes('poster-off');
                    const now = c.classList.contains('poster-off');
                    if (was !== now) log(now ? 'off' : 'on');
                } else if (t === c && m.attributeName === 'data-state') {
                    log('state:' + c.dataset.state);
                } else if (t.matches('img.cam-poster') && m.attributeName === 'src') {
                    log('src:' + (t.dataset.kind || ''), t.getAttribute('src').slice(0, 5));
                } else if (t.matches('img.cam-poster') && m.attributeName === 'class') {
                    if (t.classList.contains('in') && !(m.oldValue || '').includes(' in')) log('fade-in');
                } else if (t.matches('video-stream') && m.attributeName === 'class' &&
                           t.classList.contains('has-frame') &&
                           !(m.oldValue || '').split(' ').includes('has-frame')) {
                    log('frame', t.pc ? 'webrtc' : (t.mode || ''));
                }
                for (const n of m.addedNodes || [])
                    if (n.matches?.('img.cam-poster') && document.readyState !== 'loading') log('img-added');
            }
        }).observe(document, {subtree: true, childList: true, attributes: true,
                              attributeFilter: ['class', 'data-state', 'src'], attributeOldValue: true});
        // Media events don't bubble; catch them on the way down.
        document.addEventListener('emptied', e => {
            if (card() && card().contains(e.target)) log('emptied', e.target.closest('video-stream')?.className || '');
        }, true);
        __tile.stills = () => performance.getEntriesByType('resource')
            .map(e => e.name).filter(n => n.includes('/snapshot/'));
    """

    def _page_open(self, no_rvfc=False, no_mse=False, prime=True, admin=True, before='', query='', **cam_extra):
        """The Cameras page with door1 (on test_cam) and PAGE_WATCH logging it."""
        self._patch_talk_cams(bridge=False, **cam_extra)
        frames_mod.clear()
        self.addCleanup(frames_mod.clear)
        if prime:
            frames_mod._live[('door1', 640)] = [time.monotonic(), _checker_jpeg(), 0, time.time()]
        for p in (patch('cameras.policy.is_admin', return_value=admin),
                  patch('cameras.frames._ensure_warmer'),
                  patch('cameras.views._fetch_live', return_value=_checker_jpeg())):
            p.start()
            self.addCleanup(p.stop)
        source = before + self.PAGE_WATCH
        if no_rvfc:
            source = 'delete HTMLVideoElement.prototype.requestVideoFrameCallback;\n' + source
        if no_mse:  # WebRTC only: the handoff can't come from the MSE fallback
            source = 'delete window.MediaSource; delete window.ManagedMediaSource;\n' + source
        # One page script at a time: a second copy's top-level consts would
        # throw on redeclaration, taking its `before` (a clock shift) with it.
        if getattr(self, '_page_script', None):
            self._drop_page_script(self._page_script)
        script = self.driver.execute_cdp_cmd('Page.addScriptToEvaluateOnNewDocument', {'source': source})
        self._page_script = script
        self.addCleanup(self._drop_page_script, script)
        self.driver.get(f'{self.live_server_url}/cameras/{query}')
        # Last in, first out: leave the page before the patches go, so no
        # late request (the idle prefetch of other tabs' blurs) reaches the
        # live server while the test database is being flushed.
        self.addCleanup(self._quiesce)

    def _drop_page_script(self, script):
        if getattr(self, '_page_script', None) == script:
            self.driver.execute_cdp_cmd('Page.removeScriptToEvaluateOnNewDocument', script)
            self._page_script = None

    def _quiesce(self):
        self.driver.get('about:blank')
        self._reset_browser()  # the site tab cookie (setUp does it too)
        time.sleep(0.5)

    def _tile_events(self, *kinds):
        return [e for e in self.driver.execute_script("return __tile.events")
                if not kinds or e[0].split(':')[0] in kinds]

    def _until(self, js, timeout=30, msg=None):
        from selenium.webdriver.support.ui import WebDriverWait
        WebDriverWait(self.driver, timeout).until(lambda d: d.execute_script(js), msg or js)

    FRAMES = "return __tile.events.filter(e => e[0] === 'frame').length"

    def _reconnect(self):
        """Kill door1's stream under its player; the watchdog restarts it."""
        # Freeze the decoded-frame count (a stall, with no 'emptied'): the
        # watchdog restarts the player, and the restart captures what was on
        # screen. Unfrozen once it has, so the new stream counts again.
        self.driver.execute_script("""
            const v = document.querySelector('.cam-card[data-camera-id="door1"] video-stream').video;
            const q = v.getVideoPlaybackQuality();
            v.getVideoPlaybackQuality = () => q;
            window.__frozen = v;""")
        self._until("return __tile.events.some(e => e[0] === 'state:reconnecting')", 40)
        self.driver.execute_script("delete window.__frozen.getVideoPlaybackQuality")
        self._until("return __tile.events.some(e => e[0] === 'src:capture')", 10)
        self._until(f"{self.FRAMES[:-len('.length')]}.length >= 2", 40)

    def _assert_page_handoff(self, at_load):
        log = self.driver.execute_script("return __tile")
        ev = log['events']
        self.assertEqual(log['atLoad'], at_load)
        first = next(e for e in ev if e[0] == 'frame')
        off = next(e for e in ev if e[0] == 'off')
        self.assertEqual(off[1], first[1], f'poster goes in the same task the video shows: {ev}')
        self.assertNotIn('on', [e[0] for e in ev if e[1] <= first[1]])
        self.assertTrue(self.driver.execute_script(
            "const c = document.querySelector('.cam-card[data-camera-id=\"door1\"]');"
            "const i = c.querySelector('.cam-poster');"
            "return c.classList.contains('poster-off') && (!i || getComputedStyle(i).display === 'none')"))
        return ev

    def _assert_reconnect_capture(self, ev):
        """The reconnect shows a blur of the last frame shown, then goes
        with the new player's frame; never the page-load poster again."""
        frames = [e for e in ev if e[0] == 'frame']
        on = next(e for e in ev if e[0] == 'on' and e[1] > frames[0][1])
        caps = [e for e in ev if e[0] == 'src:capture']
        self.assertTrue(caps, ev)
        self.assertEqual(caps[0][2], 'data:')
        self.assertTrue(all(e[1] > frames[0][1] for e in ev if e[0].startswith('src:') and e[0] != 'src:inline'))
        self.assertNotIn('src:fallback', [e[0] for e in ev])
        back = next(e for e in ev if e[0] == 'off' and e[1] > on[1])
        self.assertEqual(back[1], frames[1][1], ev)
        w = self.driver.execute_script(
            "return document.querySelector('.cam-card[data-camera-id=\"door1\"] .cam-poster').naturalWidth")
        self.assertEqual(w, 32)

    def test_page_poster_hands_off_and_reconnects_on_a_blur(self):
        self._page_open()
        self._until(self.FRAMES + " >= 1", 20)
        ev = self._assert_page_handoff('inline')
        self._reconnect()
        self._assert_reconnect_capture(self._tile_events())
        self.assertEqual(self.driver.execute_script("return __tile.stills()"), [])

    def test_page_poster_handoff_without_frame_callbacks(self):
        self._page_open(no_rvfc=True)
        self._until(self.FRAMES + " >= 1", 20)
        self._assert_page_handoff('inline')
        self._reconnect()
        self._assert_reconnect_capture(self._tile_events())

    def test_page_poster_hands_off_to_webrtc(self):
        self._needs_webrtc_h264()
        self._page_open(no_mse=True)
        self._until(self.FRAMES + " >= 1", 20)
        ev = self._assert_page_handoff('inline')
        self.assertEqual(next(e for e in ev if e[0] == 'frame')[2], 'webrtc', ev)

    def test_guest_reconnect_blur_makes_no_request(self):
        """Guests without events get no poster from the server, but a
        reconnect still shows the blur of what they were watching, made in
        the browser (lead's ruling on #118)."""
        self._page_open(admin=False)
        self._until(self.FRAMES + " >= 1", 20)
        self.assertIsNone(self.driver.execute_script("return __tile.atLoad"))
        self._reconnect()
        ev = self._tile_events()
        self.assertIn('img-added', [e[0] for e in ev])
        self._assert_reconnect_capture(ev)
        self.assertEqual(self.driver.execute_script("return __tile.stills()"), [])

    def test_cold_fallback_fades_in(self):
        """Not cached: the ?live=blur fallback loads after the page and fades in."""
        self._page_open(prime=False, stream_name='p118_absent')  # never goes live
        self._until("return __tile.events.some(e => e[0] === 'fade-in')", 15)
        ev = self._tile_events()
        self.assertEqual(self.driver.execute_script("return __tile.atLoad"), 'empty')
        src = next(e for e in ev if e[0] == 'src:fallback')
        fade = next(e for e in ev if e[0] == 'fade-in')
        self.assertEqual(src[2], 'blob:')
        self.assertGreater(fade[1], src[1], 'committed at opacity 0, then faded')
        self._until("return getComputedStyle(document.querySelector("
                    "'.cam-card[data-camera-id=\"door1\"] .cam-poster')).opacity === '1'", 5)
        self.assertEqual(self.driver.execute_script("return __tile.stills()"),
                         [f'{self.live_server_url}/cameras/snapshot/door1/?live=blur'])
        self.assertEqual(self.driver.execute_script(
            "return document.querySelector('.cam-card[data-camera-id=\"door1\"] .cam-poster').naturalWidth"), 32)

    def test_late_fallback_never_shows_after_live_video(self):
        real = frames_mod.live_derive

        def slow(*a, **kw):
            with _serial_released():
                time.sleep(12)  # well after the first frame (WebRTC gives up at 6 s here)
            return real(*a, **kw)
        p = patch('cameras.frames.live_derive', side_effect=slow)
        p.start()
        self.addCleanup(p.stop)
        self._page_open(prime=False)
        self._until(self.FRAMES + " >= 1", 20)
        self._until("return __tile.stills().length === 1", 25)  # answered
        time.sleep(1)
        ev = self._tile_events()
        self.assertFalse([e for e in ev if e[0].startswith('src:') or e[0] in ('on', 'fade-in')], ev)

    def test_tab_return_is_grey_connecting_on_a_blur(self):
        """Back on a tab: the tile says CONNECTING (grey dot) over a blur of
        the frame it last showed, until its stream is back."""
        from selenium.webdriver.common.by import By
        self._page_open()
        cams = self._patched_sites()
        self._until(self.FRAMES + " >= 1", 30)
        self.driver.find_element(By.CSS_SELECTOR, '.site-tab[data-site="1"]').click()
        self._until("return document.querySelector('.cam-card[data-camera-id=\"door1\"] .cam-poster')"
                    ".dataset.kind === 'capture'", 5)
        state = """const c = document.querySelector('.cam-card[data-camera-id="door1"]');
            return [c.dataset.state, getComputedStyle(c.querySelector('.cam-status'), '::before').backgroundColor,
                    c.classList.contains('poster-off'), c.querySelector('.cam-poster').naturalWidth];"""
        # Click and read in one script: streams restart on the next tick, and
        # on a fast rig (CI's WebRTC) the tile can be live again before a
        # second round trip.
        back = self.driver.execute_script(
            "document.querySelector('.site-tab[data-site=\"0\"]').click();\n" + state)
        self.assertEqual(back, ['connecting', 'rgb(138, 151, 168)', False, 32])
        self._until(self.FRAMES + " >= 2", 20)
        # The badge follows 'playing'/'timeupdate', which can land just after
        # the frame callback. Check that it WENT live after the return, not
        # that it still is: a transport stall right after the first frame
        # ('waiting', seen with builder.mi's WebRTC) rightly says CONNECTING again.
        self._until("const ev = __tile.events;"
                    "const i = ev.map(e => e[0]).lastIndexOf('src:capture');"
                    "return i >= 0 && ev.slice(i).some(e => e[0] === 'state:live');", 5)
        self.assertTrue(self.driver.execute_script(state)[2])
        self.assertEqual(cams, 2)

    def test_a_stopped_player_ignores_queued_media_events(self):
        """PR #122 review 3, item 1: after stopStream (tab left), a queued
        'playing'/'timeupdate' and frame callbacks from the old source never
        mark a frame, hand off the poster or say LIVE."""
        from selenium.webdriver.common.by import By
        self._page_open()
        self._patched_sites()
        self._until(self.FRAMES + " >= 1", 30)
        self.driver.find_element(By.CSS_SELECTOR, '.site-tab[data-site="1"]').click()
        self._until("return document.querySelector('.cam-card[data-camera-id=\"door1\"] .cam-poster')"
                    ".dataset.kind === 'capture'", 5)
        got = self.driver.execute_async_script("""
            const done = arguments[arguments.length - 1];
            const card = document.querySelector('.cam-card[data-camera-id="door1"]');
            const el = card.querySelector('video-stream');
            const v = el.video;
            // The dead source still "presents" frames, and has a size.
            v.requestVideoFrameCallback = cb => setTimeout(() => cb(performance.now(), {}), 0);
            Object.defineProperty(v, 'videoWidth', { get: () => 640, configurable: true });
            const before = [!!el.dataset.active, card.dataset.state];
            v.dispatchEvent(new Event('playing'));
            v.dispatchEvent(new Event('timeupdate'));
            setTimeout(() => done({
                before, hasFrame: el.classList.contains('has-frame'), state: card.dataset.state,
                posterOff: card.classList.contains('poster-off'),
                displayed: window.__camTile(card).displayed.size,
            }), 300);""")
        self.assertEqual(got['before'], [False, 'connecting'])
        self.assertEqual((got['hasFrame'], got['state'], got['posterOff'], got['displayed']),
                         (False, 'connecting', False, 0))

    def _poster_pixels(self):
        """Mean and spread of door1's poster pixels (a black or empty one is ~0, ~0)."""
        return self.driver.execute_script("""
            const img = document.querySelector('.cam-card[data-camera-id="door1"] .cam-poster');
            const c = document.createElement('canvas');
            c.width = img.naturalWidth; c.height = img.naturalHeight;
            const x = c.getContext('2d');
            x.drawImage(img, 0, 0);
            const d = x.getImageData(0, 0, c.width, c.height).data;
            let s = 0, n = 0, lo = 255, hi = 0;
            for (let i = 0; i < d.length; i += 4) {
                const v = (d[i] + d[i + 1] + d[i + 2]) / 3;
                s += v; n++; lo = Math.min(lo, v); hi = Math.max(hi, v);
            }
            return [s / n, hi - lo];""")

    # go2rtc's own reconnect, on either transport: over MSE its socket drops;
    # over WebRTC (socket already closed) exactly what VideoRTC does when the
    # peer connection fails.
    DROP = """const el = document.querySelector('.cam-card[data-camera-id="door1"] video-stream');
        if (el.ws) { el.ws.close(); return 'mse'; }
        el.pc.close(); el.pcState = WebSocket.CLOSED; el.pc = null; el.onconnect();
        return 'webrtc';"""

    def test_socket_drop_reconnects_on_a_blur_of_the_last_frame(self):
        """go2rtc's own reconnect (its socket or peer connection drops, then
        the new source empties the <video>): the poster is a blur of the frame
        on screen, taken before the 'emptied' that clears it, and the tile says
        RECONNECTING (never CONNECTING) until video is back (PR #122, item 6)."""
        self._page_open()
        self._until(self.FRAMES + " >= 1", 20)
        self._until("return document.querySelector('.cam-card[data-camera-id=\"door1\"]').dataset.state === 'live'", 10)
        n = len(self._tile_events())
        transport = self.driver.execute_script(self.DROP)
        self.assertIn(transport, ('mse', 'webrtc'))
        self._until(f"return __tile.events.slice({n}).some(e => e[0] === 'emptied')", 40)
        self._until(f"return __tile.events.slice({n}).some(e => e[0] === 'frame')", 40)
        self._until(f"return __tile.events.slice({n}).some(e => e[0] === 'state:live')", 20)
        ev = self._tile_events()[n:]
        names = [e[0] for e in ev]
        cap = names.index('src:capture')
        self.assertLess(cap, names.index('emptied'), ev)
        self.assertLess(cap, names.index('on'), ev)
        live_again = names.index('state:live')
        self.assertIn('state:reconnecting', names[:live_again], ev)
        self.assertNotIn('state:connecting', names[:live_again], ev)
        self.assertNotIn('src:fallback', names)
        self.assertNotIn('src:inline', names)
        mean, spread = self._poster_pixels()
        self.assertGreater(spread, 10, 'a blur of real video, not a blank frame')

    def test_webrtc_drop_keeps_its_blur_through_a_slow_reopen_and_a_watchdog_stop(self):
        """WebRTC only (PR #122 review 2, item 1): the peer connection fails,
        go2rtc's reopen comes late and its video never arrives, and the
        watchdog stops the player. Through that whole gap the poster is the
        blur taken before the close: never retaken from the ended source,
        never handed off by the old source's frames, tile RECONNECTING."""
        self._page_open(no_mse=True)
        self._until(self.FRAMES + " >= 1", 30)
        self._until("return document.querySelector('.cam-card[data-camera-id=\"door1\"]').dataset.state === 'live'", 10)
        n = len(self._tile_events())
        transport = self.driver.execute_script("""
            const c = document.querySelector('.cam-card[data-camera-id="door1"]');
            const el = c.querySelector('video-stream');
            window.__gap = () => {
                const img = c.querySelector('.cam-poster');
                return [img.dataset.kind, img.getAttribute('src'), c.dataset.state,
                        c.classList.contains('poster-off'), el.classList.contains('has-frame')];
            };
            // The watchdog's stop: read the gap right after restartStream
            // returns (its retry waits 1 s), then let video through again.
            const w = console.warn;
            console.warn = function (m) {
                if (String(m).includes('restart #')) {
                    __tile.events.push(['restart', 0, String(m)]);
                    setTimeout(() => { __tile.atStop = __gap(); delete el.onpcvideo; }, 0);
                }
                return w.apply(this, arguments);
            };
            if (!el.pc) return 'not-webrtc';
            el.onconnect = function () { window.__held = () => { delete el.onconnect; el.onconnect(); }; return false; };
            el.pc.close(); el.pcState = WebSocket.CLOSED; el.pc = null; el.onconnect();
            return 'webrtc';""")
        self.assertEqual(transport, 'webrtc')
        a = self.driver.execute_script("return __gap()")
        self.assertEqual(a[0], 'capture')
        self.assertTrue(a[1].startswith('data:image/jpeg'))
        self.assertEqual(a[2:], ['reconnecting', False, False])
        self.assertGreater(self._poster_pixels()[1], 10, 'a blur of real video, not a blank frame')
        # The delayed reopen: the socket and a new peer connection come up,
        # but its video never reaches the <video>.
        time.sleep(2)
        self.driver.execute_script("""
            document.querySelector('.cam-card[data-camera-id="door1"] video-stream').onpcvideo = () => {};
            __held();""")
        self._until("""return !!document.querySelector('.cam-card[data-camera-id="door1"] video-stream').pc""", 10)
        time.sleep(1)
        self.assertEqual(self.driver.execute_script("return __gap()"), a)
        # The watchdog gives up on it (no frame within START_GRACE) and stops the player.
        self._until("return !!__tile.atStop", 40)
        b = self.driver.execute_script("return __tile.atStop")
        self.assertEqual(b[:2], a[:2], 'the stop kept the blur taken before the close')
        self.assertEqual(b[2:], ['reconnecting', False, False])
        # Video back: the restart's stream hands off as usual.
        self._until(f"return __tile.events.slice({n}).some(e => e[0] === 'frame')", 40)
        self._until("return document.querySelector('.cam-card[data-camera-id=\"door1\"]').dataset.state === 'live'", 10)
        ev = self._tile_events()[n:]
        names = [e[0] for e in ev]
        first = names.index('frame')
        self.assertEqual(names.count('src:capture'), 1, ev)
        self.assertLess(names.index('src:capture'), first, ev)
        self.assertLess(names.index('restart'), first, ev)
        self.assertNotIn('off', names[:first], ev)
        self.assertNotIn('state:connecting', names[:names.index('state:live')], ev)
    def _fs_streams(self):
        """door1 with a high-res stream (p122_hi) over its grid one (p122_hi_low)."""
        for name in ('p122_hi', 'p122_hi_low'):
            source = urllib.parse.quote('ffmpeg:virtual?video#video=h264', safe='')
            with urllib.request.urlopen(urllib.request.Request(
                    f'{GO2RTC_CI_URL}/api/streams?name={name}&src={source}', method='PUT', data=b''), timeout=10):
                pass
            self.addCleanup(lambda n=name: urllib.request.urlopen(urllib.request.Request(
                f'{GO2RTC_CI_URL}/api/streams?src={n}', method='DELETE'), timeout=10).close())

    def test_high_res_loss_is_reconnecting_on_a_blur(self):
        """Fullscreen high-res stalls: the tile shows a blur of the high-res
        frame and RECONNECTING (not CONNECTING) until low-res plays (item 6)."""
        from selenium.webdriver.common.by import By
        self._fs_streams()
        mode = patch('cameras.config.video_mode', return_value='mse')  # plays on rigs without WebRTC too
        mode.start()
        self.addCleanup(mode.stop)
        self._page_open(stream_name='p122_hi', rtsp_url_low='rtsps://low')
        self._until(self.FRAMES + " >= 1", 20)
        card = self.driver.find_element(By.CSS_SELECTOR, '.cam-card[data-camera-id="door1"]')
        card.find_element(By.CSS_SELECTOR, '.cam-touch-overlay').click()
        try:
            self._until("return document.fullscreenElement !== null", 3)
        except Exception:
            self.skipTest("Browser did not enter fullscreen")
        self._until("return document.querySelector('.cam-card[data-camera-id=\"door1\"]')"
                    ".classList.contains('hi-live')", 30)
        # Let high-res settle (MSE may buffer once, 'waiting', right after
        # the reveal) so only the stall's events are judged.
        live = "return document.querySelector('.cam-card[data-camera-id=\"door1\"]').dataset.state === 'live'"
        self._until(live, 10)
        time.sleep(3)
        self._until(live, 10)
        n = len(self._tile_events())
        # Stall high-res (its frame count stops): the watchdog restarts it.
        self.driver.execute_script("""
            const v = document.querySelector('.cam-card[data-camera-id="door1"] video-stream.cam-hi').video;
            const q = v.getVideoPlaybackQuality();
            v.getVideoPlaybackQuality = () => q;""")
        self._until(f"return __tile.events.slice({n}).some(e => e[0] === 'state:reconnecting')", 40)
        self._until(f"return __tile.events.slice({n}).some(e => e[0] === 'state:live')", 40)
        ev = self._tile_events()[n:]
        names = [e[0] for e in ev]
        live_again = names.index('state:live')
        self.assertNotIn('state:connecting', names[:live_again], ev)
        cap = names.index('src:capture')
        self.assertLess(cap, names.index('state:reconnecting') + 1, ev)
        self.assertLess(cap, names.index('on'), ev)
        self.driver.execute_script("document.exitFullscreen()")

    def _patched_sites(self):
        """A second site tab (another camera on test_cam) next to door1's."""
        from . import views
        sites = views.get_protect_cameras()
        other = dict(sites[0]['cameras'][0], camera_id='door2', name='Back Door')
        sites.append({'name': 'Second Site', 'host': '192.168.10.2', 'cameras': [other]})
        self.driver.refresh()
        self._until("return document.readyState === 'complete'", 10)
        return len(sites)

    def test_js_blur_matches_the_server_blur(self):
        """The reconnect blur (made in script, never ctx.filter) keeps no
        more of a sharp scene than the server's blur does."""
        import base64
        self._page_open(prime=False, stream_name='p118_absent',
                        before="Object.defineProperty(CanvasRenderingContext2D.prototype, 'filter', "
                               "{set() { throw new Error('no filter'); }, get() { return 'none'; }});\n")
        self._until("return !!window.__camBlurFrame", 10)
        server = frames_mod.blurred(_checker_jpeg())
        uri = self.driver.execute_async_script("""
            const done = arguments[arguments.length - 1];
            const img = new Image();
            img.onload = () => done(__camBlurFrame(img, img.naturalWidth, img.naturalHeight)
                                    .toDataURL('image/png'));
            img.src = arguments[0];
        """, 'data:image/jpeg;base64,' + base64.b64encode(_checker_jpeg()).decode())
        js = base64.b64decode(uri.split(',', 1)[1])
        coarse = frames_mod.blurred(_checker_jpeg(sq=160))
        uri2 = self.driver.execute_async_script("""
            const done = arguments[arguments.length - 1];
            const img = new Image();
            img.onload = () => done(__camBlurFrame(img, img.naturalWidth, img.naturalHeight)
                                    .toDataURL('image/png'));
            img.src = arguments[0];
        """, 'data:image/jpeg;base64,' + base64.b64encode(_checker_jpeg(sq=160)).decode())
        js2 = base64.b64decode(uri2.split(',', 1)[1])
        print('BLUR DETAIL', _detail(server), _detail(js), _detail(coarse), _detail(js2))
        self.assertLess(_detail(js), POPUP_POSTER_MAX_DETAIL)
        # A coarse scene keeps its shapes in both, to within 15%.
        self.assertAlmostEqual(_detail(js2), _detail(coarse), delta=0.15 * _detail(coarse))

    # The A/B reporter (#118, b20 only). Time is shifted forward in the page
    # (performance.now) to put the first frame late without waiting for it.
    def _trial_page(self, shift_ms):
        shift = ("const __pn = performance.now.bind(performance);"
                 f"performance.now = () => __pn() + {shift_ms};\n")
        return self._trial_page_before(shift)

    def _trial_page_before(self, before):
        import shutil
        import tempfile
        from . import trial
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        env = patch.dict(os.environ, {'BDH_DATA_DIR': tmp})
        env.start()
        self.addCleanup(env.stop)
        token = trial.mint_load('blur', 600)
        shift = ("const __f = window.fetch; window.fetch = (u, o) => { const r = __f(u, o);"
                 " if (String(u).includes('trial/report')) r.then(x => { window.__trialPost = x.status; },"
                 " e => { window.__trialPost = String(e); }); return r; };\n" + before)
        self._page_open(before=shift, query=f'?trial={token}')
        return trial

    def _trial_report(self, trial, timeout=40):
        self._until("return !!window.__camTrialSent", timeout)
        for _ in range(150):
            if trial.reports_path().exists():
                return json.loads(trial.reports_path().read_text().splitlines()[0])
            time.sleep(0.1)
        self.fail('no report: %r' % self.driver.execute_script("return window.__trialPost"))

    def test_trial_report_gives_a_late_tile_its_full_window(self):
        # Shifted so the first frame lands at ~17 s, whatever this rig takes
        # to go live (measured first): still before the 20 s cutoff, so the
        # tile must get its full 10 s window.
        # The first load also starts go2rtc's producer, so it's slow; time a
        # second, warm one, like the trial load that follows.
        took = 0
        for _ in range(2):
            t0 = time.monotonic()
            self._page_open()
            self._until(self.FRAMES + " >= 1", 30)
            took = int((time.monotonic() - t0) * 1000)
        trial = self._trial_page(max(0, 17000 - took))
        rep = self._trial_report(trial)
        self.assertEqual(rep['reason'], 'complete')
        tile = rep['tiles'][0]
        self.assertGreaterEqual(tile['first_ms'], 14000)
        self.assertLess(tile['first_ms'], 20000)
        self.assertGreaterEqual(rep['sent_ms'], tile['first_ms'] + 10000)
        self.assertLess(rep['sent_ms'], 31000)
        self.assertTrue(tile['complete'])
        self.assertEqual(tile['window_ms'], 10000)
        self.assertGreater(tile['total'], 0)
        self.assertEqual((rep['arm'], tile['poster'], tile['poster_w']), ('blur', 'inline', 32))
        self.assertTrue(rep['framed'] is False)
        # What the harness pins the run on (PR #122 review 2, item 5).
        self.assertIs(rep['filtered'], False)
        self.assertEqual(rep['load']['cams'], [tile['cam']])
        self.assertEqual(rep['load']['role'], 'admin')
        self.assertTrue(rep['load']['site'])

    def _trial_unobserved(self, before):
        trial = self._trial_page_before(before)
        rep = self._trial_report(trial)
        return rep['tiles'][0]

    def test_trial_window_while_hidden_is_incomplete(self):
        """A window the page couldn't observe (hidden part way) is
        incomplete, whatever its counts (PR #122 review, item 1)."""
        hide = ("Object.defineProperty(document, 'hidden', {get: () => !!window.__hide});\n"
                "window.__camHideLater = () => { window.__hide = true;"
                " document.dispatchEvent(new Event('visibilitychange')); };\n")
        trial = self._trial_page_before(hide)
        self._until(self.FRAMES + " >= 1", 20)
        self.driver.execute_script("__camHideLater()")
        tile = self._trial_report(trial)['tiles'][0]
        self.assertEqual(tile['unobserved'], 'hidden')
        self.assertFalse(tile['complete'])

    def test_trial_window_without_counters_is_incomplete(self):
        tile = self._trial_unobserved("delete HTMLVideoElement.prototype.getVideoPlaybackQuality;\n")
        self.assertEqual(tile['unobserved'], 'no_counters')
        self.assertFalse(tile['complete'])

    def test_trial_window_with_a_replaced_player_is_incomplete(self):
        trial = self._trial_page_before('')
        self._until(self.FRAMES + " >= 1", 20)
        # What the page sees when a player's source is swapped mid-window.
        self.driver.execute_script(
            "document.querySelector('.cam-card[data-camera-id=\"door1\"] video-stream').video"
            ".dispatchEvent(new Event('emptied'))")
        tile = self._trial_report(trial)['tiles'][0]
        self.assertEqual(tile['unobserved'], 'replaced')
        self.assertFalse(tile['complete'])

    def test_trial_report_cut_short_is_incomplete(self):
        trial = self._trial_page(0)
        self._until(self.FRAMES + " >= 1", 20)
        time.sleep(4)
        self.driver.get('about:blank')
        for _ in range(50):
            if trial.reports_path().exists():
                break
            time.sleep(0.1)
        rep = json.loads(trial.reports_path().read_text().splitlines()[0])
        self.assertEqual(rep['reason'], 'pagehide')
        self.assertFalse(rep['tiles'][0]['complete'])
        self.assertLess(rep['tiles'][0]['window_ms'], 10000)

    # The reporter itself, on detached tiles with scripted counters and its
    # own clock (PR #122 review 2, item 3).
    REPORTER = """
        const mk = (cam) => {
            const card = document.createElement('div');
            card.className = 'cam-card';
            card.dataset.cameraId = cam;
            card.innerHTML = '<video-stream data-active="true"><video></video></video-stream>';
            const v = card.querySelector('video');
            v.q = {totalVideoFrames: 0, droppedVideoFrames: 0};
            v.getVideoPlaybackQuality = () => Object.assign({}, v.q);
            return card;
        };
        window.__T = 0;
        window.__sent = [];
        window.__cards = {a: mk('a'), b: mk('b')};
        window.__rep = __camTrialReporter([__cards.a, __cards.b], () => __T, b => __sent.push(b));
        window.__q = (cam, t, d) => { const v = __cards[cam].querySelector('video'); v.q = {totalVideoFrames: t, droppedVideoFrames: d}; };
        window.__at = (ms) => { __T = ms; return __rep.tick(); };
    """

    def _reporter(self, steps):
        self._page_open()
        self._until("return !!window.__camTrialReporter", 10)
        return self.driver.execute_script(self.REPORTER + steps)

    def test_reporter_freezes_each_tiles_first_frame_cutoff(self):
        """Tile a shows at 12 s, so its window keeps the report open to 22 s;
        tile b's first frame at 21 s comes after its own 20 s cutoff, so b
        stays no_frame instead of starting a window of its own."""
        out = self._reporter("""
            __at(12000); __rep.shown(__cards.a);
            __q('a', 100, 0); __at(18000);
            const before = __at(20500);          // a's window is still open
            __T = 21000; __rep.shown(__cards.b);  // b's first frame, too late
            __q('a', 300, 2);
            const done = __at(22000);
            __rep.send('complete');
            return [before, done, __sent[0]];""")
        before, done, body = out
        a, b = body['tiles']
        self.assertFalse(before)
        self.assertTrue(done)
        self.assertIsNone(b['first_ms'])
        self.assertEqual(b['unobserved'], 'no_frame')
        self.assertFalse(b['complete'])
        self.assertEqual((a['first_ms'], a['window_ms'], a['total'], a['dropped']), (12000, 10000, 300, 2))
        self.assertTrue(a['complete'])
        self.assertIsNone(body['all_live_ms'])

    def test_reporter_reads_counters_before_a_source_change_and_flags_resets(self):
        out = self._reporter("""
            __at(1000); __rep.shown(__cards.a); __rep.shown(__cards.b);
            // a: the source changes (its hook reads first), then counters reset.
            __q('a', 90, 3); __rep.source(__cards.a); __q('a', 10, 0);
            // b: counters reset with no warning; what came after the last read is lost.
            __q('b', 60, 1); __at(4000); __q('b', 5, 0);
            __q('a', 40, 1); __q('b', 30, 0); __at(11500);
            __rep.send('complete');
            return __sent[0].tiles;""")
        a, b = out
        self.assertEqual((a['total'], a['dropped']), (90 + 40, 3 + 1))
        self.assertEqual(a['unobserved'], 'replaced')
        self.assertEqual(b['unobserved'], 'replaced')
        self.assertFalse(a['complete'] or b['complete'])
        self.assertEqual((b['total'], b['dropped']), (60 + 30, 1))

    def test_reporter_reads_counters_one_last_time_on_pagehide(self):
        out = self._reporter("""
            __at(1000); __rep.shown(__cards.a);
            __q('a', 100, 0); __at(3000);
            __q('a', 180, 7); __T = 4000;
            __rep.send('pagehide');
            return __sent[0].tiles[0];""")
        self.assertEqual((out['total'], out['dropped'], out['window_ms']), (180, 7, 3000))
        self.assertEqual(out['unobserved'], 'short')
        self.assertFalse(out['complete'])

    def test_reporter_counts_black_until_the_poster_is_visible(self):
        """gap_ms: the poster counts once it is actually visible (loaded and
        not faded out), not when its image is ready; else the first frame."""
        out = self._reporter("""
            const img = document.createElement('img');
            img.className = 'cam-poster';
            img.style.opacity = '0';
            img.style.transition = 'none';
            img.src = 'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7';
            __cards.a.appendChild(img);
            document.body.appendChild(__cards.a);
            __cards.a.style.display = 'block';
            return new Promise(done => img.decode().then(() => {
                const r = __camTrialReporter([__cards.a, __cards.b], () => __T, b => __sent.push(b));
                r.paint(300);                    // loaded but transparent
                img.style.opacity = '1';
                r.paint(700);                    // now it shows
                __T = 900; r.shown(__cards.a);
                __T = 1500; r.shown(__cards.b);  // b: no poster, black until its frame
                __cards.a.remove();
                done(r.send('deadline').tiles);
            }));""")
        a, b = out
        self.assertEqual((a['poster_ms'], a['gap_ms']), (700, 700))
        self.assertEqual((b['poster_ms'], b['gap_ms']), (None, 1500))
        self.assertEqual((a['poster'], a['poster_w'], b['poster'], b['poster_w']), ('inline', 1, 'none', 0))
        self.assertFalse(a['gap_censored'] or b['gap_censored'])

    def test_reporter_records_the_poster_without_video_and_censors_a_blank_tile(self):
        """PR #122 review 3, item 2: the poster's width is recorded when it
        becomes visible even if no frame ever follows, and a tile that shows
        nothing reports its gap censored at the report time, not null."""
        out = self._reporter("""
            const img = document.createElement('img');
            img.className = 'cam-poster';
            img.style.transition = 'none';
            img.dataset.kind = 'fallback';
            img.src = 'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7';
            __cards.a.appendChild(img);
            document.body.appendChild(__cards.a);
            __cards.a.style.display = 'block';
            return new Promise(done => img.decode().then(() => {
                const r = __camTrialReporter([__cards.a, __cards.b], () => __T, b => __sent.push(b));
                r.paint(400);
                img.removeAttribute('src');      // later gone: what it was when visible counts
                __T = 31000;
                __cards.a.remove();
                done(r.send('deadline').tiles);
            }));""")
        a, b = out
        self.assertEqual((a['first_ms'], a['poster'], a['poster_w'], a['poster_ms']), (None, 'fallback', 1, 400))
        self.assertEqual((a['gap_ms'], a['gap_censored']), (400, False))
        self.assertEqual((b['poster'], b['poster_w'], b['gap_ms'], b['gap_censored']), ('none', 0, 31000, True))

    def test_mic_camera_sound_choice_is_remembered(self):
        """Mic-only cameras open with sound on; muting sticks for that camera."""
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        self.driver.get(f'{self.live_server_url}/cameras/')
        self.driver.execute_script("localStorage.clear()")
        card = self._open_talk_page(mic_only=True)
        spk = card.find_element(By.CSS_SELECTOR, '.cam-spk')
        self.assertEqual(spk.get_attribute('aria-pressed'), 'true')
        spk.click()
        self.assertEqual(spk.get_attribute('aria-pressed'), 'false')

        self.driver.execute_script("document.exitFullscreen()")
        WebDriverWait(self.driver, 3).until(
            lambda d: d.execute_script("return document.fullscreenElement === null"))
        card.find_element(By.CSS_SELECTOR, '.cam-touch-overlay').click()
        WebDriverWait(self.driver, 3).until(
            lambda d: d.execute_script("return document.fullscreenElement === arguments[0]", card))
        self.assertEqual(spk.get_attribute('aria-pressed'), 'false')

    def test_slow_fullscreen_transition_never_shows_grid(self):
        """Tapping a tile covers the page with it before fullscreen lands.

        Android WebView enters fullscreen in steps (resize, then restyle),
        so the grid and its tiles being stopped used to flash on screen.
        """
        from selenium.webdriver.common.by import By

        self.driver.get(f'{self.live_server_url}/cameras/')
        self._wait_for_grid_video()
        # Hold requestFullscreen pending so the transition state is observable
        self.driver.execute_script("""
            Element.prototype.requestFullscreen = function () {
                return new Promise((res, rej) => { window.__fsReject = rej; });
            };
        """)
        card = self.driver.find_element(
            By.CSS_SELECTOR, 'video-stream[data-stream-name="test_cam"]'
        ).find_element(By.XPATH, '..')
        card.find_element(By.CSS_SELECTOR, '.cam-touch-overlay').click()

        covered = self.driver.execute_script("""
            const card = arguments[0];
            const r = card.getBoundingClientRect();
            const pts = [[5, 5], [innerWidth - 5, 5], [5, innerHeight - 5],
                         [innerWidth - 5, innerHeight - 5], [innerWidth / 2, innerHeight / 2]];
            return r.width >= innerWidth - 1 && r.height >= innerHeight - 1 &&
                pts.every(([x, y]) => card.contains(document.elementFromPoint(x, y)));
        """, card)
        self.assertTrue(covered, 'tapped tile must cover the page while fullscreen is pending')

        self.driver.execute_script("window.__fsReject(new Error('denied'))")
        self.driver.execute_script("return new Promise(r => setTimeout(r, 50))")
        self.assertFalse(
            self.driver.execute_script(
                "return !!document.querySelector('.cam-card.fs-pending')"),
            'cover must clear if fullscreen is refused',
        )

    def test_fullscreen_close_after_next_exits_completely(self):
        """Close after stepping to the next camera leaves fullscreen entirely.

        Each prev/next press calls requestFullscreen on another card, which
        stacks fullscreen elements; a single exitFullscreen only pops back to
        the previous camera.
        """
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        # go2rtc names the exec RTSP path after a hash of the ffmpeg command,
        # so reusing test_cam's exact source makes both producers publish to
        # the same path at once. The loser breaks test_cam's producer until
        # go2rtc's 30s exec timeout, failing the next selenium test. A
        # different size gives test_cam2 its own command and path.
        source = urllib.parse.quote(
            'ffmpeg:virtual?video&size=720#video=h264', safe='',
        )
        req = urllib.request.Request(
            f'{GO2RTC_CI_URL}/api/streams?name=test_cam2&src={source}',
            method='PUT', data=b'',
        )
        with urllib.request.urlopen(req, timeout=10):
            pass
        self.addCleanup(lambda: urllib.request.urlopen(urllib.request.Request(
            f'{GO2RTC_CI_URL}/api/streams?src=test_cam2', method='DELETE',
        ), timeout=10))
        # Cleanups run LIFO: leave the page first so its test_cam2 consumers
        # close cleanly instead of being torn out from under the next test.
        self.addCleanup(self.driver.get, 'about:blank')

        self.driver.get(f'{self.live_server_url}/cameras/')
        WebDriverWait(self.driver, 15).until(
            lambda d: d.execute_script(
                "return customElements.get('video-stream') !== undefined"
            )
        )
        self.assertGreaterEqual(
            len(self.driver.find_elements(By.CSS_SELECTOR, '.cam-card')), 2,
        )

        first = self.driver.find_elements(By.CSS_SELECTOR, '.cam-card')[0]
        first.find_element(By.CSS_SELECTOR, '.cam-touch-overlay').click()
        try:
            WebDriverWait(self.driver, 3).until(
                lambda d: d.execute_script(
                    "return document.fullscreenElement !== null"
                )
            )
        except Exception:
            self.skipTest("Browser did not enter fullscreen")

        first.find_element(By.CSS_SELECTOR, '.cam-fs-next').click()
        WebDriverWait(self.driver, 3).until(
            lambda d: d.execute_script(
                "const fs = document.fullscreenElement;"
                "return fs !== null && fs !== document.querySelector('.cam-card');"
            )
        )

        self.driver.execute_script(
            "document.fullscreenElement.querySelector('.cam-fs-close').click()"
        )
        WebDriverWait(self.driver, 3).until(
            lambda d: d.execute_script(
                "return document.fullscreenElement === null"
            )
        )

    def test_fullscreen_exit_streams_recover(self):
        """After exiting fullscreen, grid streams recover within 10 seconds.

        Verifies that stopStreams + initStreams via safeDisconnect properly
        tears down the fullscreen connection and re-establishes low-quality
        grid streams without getting stuck in a reconnect loop.
        """
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait
        import time

        self.driver.get(f'{self.live_server_url}/cameras/')

        # Wait for initial streams
        WebDriverWait(self.driver, 15).until(
            lambda d: d.execute_script(
                "return customElements.get('video-stream') !== undefined"
            )
        )
        self._wait_for_grid_video()

        # Enter fullscreen on the test_cam card
        test_cam = self.driver.find_element(
            By.CSS_SELECTOR, 'video-stream[data-stream-name="test_cam"]'
        )
        card = test_cam.find_element(By.XPATH, '..')
        overlay = card.find_element(By.CSS_SELECTOR, '.cam-touch-overlay')
        overlay.click()

        try:
            WebDriverWait(self.driver, 3).until(
                lambda d: d.execute_script(
                    "return document.fullscreenElement !== null"
                )
            )
        except Exception:
            self.skipTest("Browser did not enter fullscreen")

        # Wait for fullscreen stream's WebSocket to open
        WebDriverWait(self.driver, 5).until(
            lambda d: d.execute_script("""
                const fs = document.fullscreenElement;
                if (!fs) return false;
                const el = fs.querySelector('video-stream');
                if (!el) return false;
                // video-rtc closes and nulls ws once WebRTC wins, so
                // either transport being up counts as connected.
                return el.pcState === WebSocket.OPEN ||
                    (!!el.ws && el.ws.readyState === WebSocket.OPEN);
            """)
        )

        # Exit fullscreen
        self.driver.execute_script("document.exitFullscreen()")

        # Wait for fullscreen to exit
        WebDriverWait(self.driver, 3).until(
            lambda d: d.execute_script(
                "return document.fullscreenElement === null"
            )
        )
        WebDriverWait(self.driver, 2).until(
            lambda d: d.execute_script(
                "return !document.querySelector('.cam-card.fs-pending')"
            ),
            'fullscreen cover left on a tile after exit',
        )

        # Grid streams should recover — at least one video element should
        # reach readyState >= 2 within 10 seconds
        start = time.time()
        has_data = WebDriverWait(self.driver, 10).until(
            lambda d: d.execute_script("""
                const els = document.querySelectorAll('video-stream');
                for (const el of els) {
                    const v = el.querySelector('video') || el.video;
                    if (v && v.readyState >= 2) return true;
                }
                return false;
            """)
        )
        elapsed = time.time() - start
        self.assertTrue(
            has_data,
            f"Grid streams did not recover within 10s after fullscreen exit "
            f"(took {elapsed:.1f}s)"
        )

    def test_no_websocket_errors_during_fullscreen_cycle(self):
        """No WebSocket connection failures occur during fullscreen enter/exit.

        Monitors the browser console for WebSocket errors that would indicate
        the race condition where onclose() kills the new WebSocket or the
        video error handler closes it prematurely.
        """
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait
        import time

        # Enable browser logging
        self.driver.get(f'{self.live_server_url}/cameras/')

        # Wait for initial stream
        WebDriverWait(self.driver, 15).until(
            lambda d: d.execute_script(
                "return customElements.get('video-stream') !== undefined"
            )
        )
        self._wait_for_grid_video()

        # Inject WebSocket error tracker before fullscreen
        self.driver.execute_script("""
            window.__wsErrors = [];
            const OrigWebSocket = window.WebSocket;
            window.WebSocket = function(url, protocols) {
                const ws = protocols
                    ? new OrigWebSocket(url, protocols)
                    : new OrigWebSocket(url);
                ws.addEventListener('error', () => {
                    window.__wsErrors.push({
                        url: url,
                        time: Date.now(),
                        readyState: ws.readyState
                    });
                });
                return ws;
            };
            window.WebSocket.prototype = OrigWebSocket.prototype;
            window.WebSocket.CONNECTING = OrigWebSocket.CONNECTING;
            window.WebSocket.OPEN = OrigWebSocket.OPEN;
            window.WebSocket.CLOSING = OrigWebSocket.CLOSING;
            window.WebSocket.CLOSED = OrigWebSocket.CLOSED;
        """)

        # Enter fullscreen on the test_cam card
        test_cam = self.driver.find_element(
            By.CSS_SELECTOR, 'video-stream[data-stream-name="test_cam"]'
        )
        card = test_cam.find_element(By.XPATH, '..')
        overlay = card.find_element(By.CSS_SELECTOR, '.cam-touch-overlay')
        overlay.click()

        try:
            WebDriverWait(self.driver, 3).until(
                lambda d: d.execute_script(
                    "return document.fullscreenElement !== null"
                )
            )
        except Exception:
            self.skipTest("Browser did not enter fullscreen")

        # Wait for fullscreen stream's WebSocket to open
        WebDriverWait(self.driver, 5).until(
            lambda d: d.execute_script("""
                const fs = document.fullscreenElement;
                if (!fs) return false;
                const el = fs.querySelector('video-stream');
                if (!el) return false;
                // video-rtc closes and nulls ws once WebRTC wins, so
                // either transport being up counts as connected.
                return el.pcState === WebSocket.OPEN ||
                    (!!el.ws && el.ws.readyState === WebSocket.OPEN);
            """)
        )

        # Exit fullscreen
        self.driver.execute_script("document.exitFullscreen()")
        WebDriverWait(self.driver, 3).until(
            lambda d: d.execute_script(
                "return document.fullscreenElement === null"
            )
        )

        # Wait for grid to recover
        WebDriverWait(self.driver, 10).until(
            lambda d: d.execute_script("""
                const els = document.querySelectorAll('video-stream');
                for (const el of els) {
                    const v = el.querySelector('video') || el.video;
                    if (v && v.readyState >= 2) return true;
                }
                return false;
            """)
        )

        # Give a brief moment for any deferred errors to fire
        time.sleep(1)

        # Check for WebSocket errors
        ws_errors = self.driver.execute_script("return window.__wsErrors || []")
        self.assertEqual(
            len(ws_errors), 0,
            f"WebSocket errors occurred during fullscreen cycle: {ws_errors}"
        )


class HomepageStatusTests(TestCase):
    @patch("cameras.homepage.get_protect_cameras")
    def test_counts_all_sites_only_for_admin(self, mock_get):
        from .homepage import status
        mock_get.return_value = [
            {"name": "Sun Peaks", "cameras": [{}] * 9},
            {"name": "Mercer Island", "cameras": [{}] * 7},
        ]
        self.assertEqual(status().text, "9 cameras")
        self.assertEqual(status(mode="guest").text, "9 cameras")
        self.assertEqual(status(mode="admin").text, "16 cameras")

    @patch("cameras.homepage.get_protect_cameras")
    def test_no_sites(self, mock_get):
        from .homepage import status
        mock_get.return_value = []
        self.assertIsNone(status())


# --- Protect events (private API) ---

import asyncio  # noqa: E402
import os  # noqa: E402
import tempfile  # noqa: E402
import time  # noqa: E402
from datetime import datetime, timedelta, timezone as dt_tz  # noqa: E402
from django.utils import timezone as dj_tz  # noqa: E402
from . import events as ev_mod  # noqa: E402
from . import frames as frames_mod  # noqa: E402
from . import views as views_mod  # noqa: E402
from .models import ProtectEvent  # noqa: E402


def _body(resp):
    async def drain():
        return b"".join([chunk async for chunk in resp.streaming_content])
    return asyncio.run(drain())


def _ev(event_id, kinds, minutes_ago=5, camera_id="cam1", thumb=None):
    start = dj_tz.now() - timedelta(minutes=minutes_ago)
    return ProtectEvent.objects.create(
        event_id=event_id, site="Test Site", host="192.168.10.1", camera_id=camera_id,
        camera_name="Front Door", kinds=kinds, start=start, end=start + timedelta(seconds=20),
        score=80, thumbnail=thumb,
    )


class EventKindTests(TestCase):
    def test_kinds_for(self):
        self.assertEqual(ev_mod.kinds_for("ring", []), ["doorbell"])
        self.assertEqual(ev_mod.kinds_for("smartDetectZone", ["person", "face", "vehicle"]), ["person", "vehicle"])
        self.assertEqual(ev_mod.kinds_for("smartDetectLine", ["licensePlate", "pet"]), ["vehicle", "animal"])
        self.assertEqual(ev_mod.kinds_for("motion", []), ["motion"])
        # Motion carrying smart types duplicates its smartDetect event.
        self.assertEqual(ev_mod.kinds_for("motion", ["person"]), [])
        self.assertEqual(ev_mod.kinds_for("smartDetectZone", ["speak"]), [])
        self.assertEqual(ev_mod.kinds_for("sensorOpened", []), [])

    def test_normalize_raw(self):
        row = ev_mod.normalize_raw({
            "id": "e1", "type": "smartDetectZone", "smartDetectTypes": ["person"],
            "camera": "cam1", "start": 1_700_000_000_000, "end": None, "score": 91,
        })
        self.assertEqual(row["kinds"], ["person"])
        self.assertEqual(row["start"], datetime.fromtimestamp(1_700_000_000, tz=dt_tz.utc))
        self.assertIsNone(row["end"])
        self.assertIsNone(ev_mod.normalize_raw({"id": "e2", "type": "motion", "smartDetectTypes": ["person"],
                                                "camera": "cam1", "start": 1}))
        self.assertIsNone(ev_mod.normalize_raw({"id": "e3", "type": "ring", "camera": None, "start": 1}))


class EventStorageTests(TestCase):
    def setUp(self):
        # _db() closes connections, which would break TestCase's transaction.
        p = patch.object(ev_mod, "close_old_connections")
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self._settle)

    @staticmethod
    def _settle():
        """Let pending change announcements fire so they can't leak into the next test."""
        import threading
        for t in threading.enumerate():
            if isinstance(t, threading.Timer):
                t.join()
        from bdh_sdk import events as bus
        bus.flush()

    def test_save_upserts_and_reports_missing_thumbs(self):
        start = dj_tz.now()
        row = {"event_id": "e1", "camera_id": "cam1", "kinds": ["person"], "start": start, "end": None, "score": 50}
        self.assertEqual(ev_mod._save("S", "h", {"cam1": "Front"}, [row]), [])  # ongoing: no thumb yet
        row["end"] = start + timedelta(seconds=10)
        self.assertEqual(ev_mod._save("S", "h", {"cam1": "Front"}, [row]), [("e1", ["person"])])
        self.assertEqual(ProtectEvent.objects.count(), 1)
        self.assertEqual(ProtectEvent.objects.get().camera_name, "Front")
        ev_mod._save_thumb("e1", b"jpg")
        self.assertEqual(ev_mod._save("S", "h", {}, [row]), [])

    def test_changes_are_pushed_once_per_burst(self):
        from bdh_sdk import events as bus
        self._settle()
        heard = []
        sub = bus.subscribe("cameras/#", heard.append)
        self.addCleanup(sub.cancel)
        row = {"event_id": "e1", "camera_id": "cam1", "kinds": ["person"], "start": dj_tz.now(), "end": None, "score": 50}
        with patch.object(ev_mod, "CHANGED_DELAY", 0.05):
            ev_mod._save("S", "h", {"cam1": "Front"}, [row])
            ev_mod._save("S", "h", {"cam1": "Front"}, [row])
            ev_mod._save_thumb("e1", b"jpg")
            ev_mod._save_thumb("missing", b"jpg")  # no row: nothing changed
            ev_mod._save("S", "h", {}, [])  # nothing to save
            self._settle()
            self.assertEqual([e.topic for e in heard], ["cameras/events/changed"])
            ev_mod._save_thumb("e1", b"jpg2")
            self._settle()
        self.assertEqual(len(heard), 2)

    def test_only_admins_hear_pushes(self):
        from bdh_sdk import push
        with patch("cameras.policy.is_admin", return_value=False):
            self.assertEqual(push.patterns_for(MagicMock(), "cameras"), [])
        with patch("cameras.policy.is_admin", return_value=True):
            self.assertEqual(push.patterns_for(MagicMock(), "cameras"), ["cameras/#"])

    def test_prune_drops_older_than_24h(self):
        _ev("old", ["person"], minutes_ago=25 * 60)
        _ev("new", ["person"], minutes_ago=60)
        self.assertEqual(ev_mod.prune(), 1)
        self.assertEqual(list(ProtectEvent.objects.values_list("event_id", flat=True)), ["new"])


class EventWorkerStartTests(TestCase):
    def test_should_start(self):
        with patch.dict("os.environ", {}, clear=False) as env:
            env.pop("BDH_CAMERAS_EVENTS", None)
            env.pop("RUN_MAIN", None)
            self.assertTrue(ev_mod.should_start(["/app/.venv/bin/daphne", "x.asgi:application"]))
            self.assertFalse(ev_mod.should_start(["manage.py", "test"]))
            self.assertFalse(ev_mod.should_start(["manage.py", "migrate"]))
            self.assertFalse(ev_mod.should_start(["manage.py", "runserver"]))
            self.assertTrue(ev_mod.should_start(["manage.py", "runserver", "--noreload"]))
            env["RUN_MAIN"] = "true"
            self.assertTrue(ev_mod.should_start(["manage.py", "runserver"]))
            env["BDH_CAMERAS_EVENTS"] = "off"
            self.assertFalse(ev_mod.should_start(["daphne"]))

    @override_settings(**protect_settings([
        {"host": "h1", "api_key": "k", "name": "A", "username": "u", "password": "p"},
        {"host": "h2", "api_key": "k", "name": "B"},
    ]))
    def test_start_only_sites_with_accounts(self):
        with patch.object(ev_mod, "_workers", {}), patch.object(ev_mod, "_started", False), \
                patch.object(ev_mod.SiteWorker, "start") as mock_start:
            ev_mod.start()
            ev_mod.start()
            self.assertEqual(list(ev_mod._workers), ["h1"])
            mock_start.assert_called_once()


class RingAlertTests(TestCase):
    def setUp(self):
        self.worker = ev_mod.SiteWorker({"name": "S", "host": "h", "username": "u", "password": "p"})
        self.worker.names = {"cam1": "Doorbell"}

        async def fake_in_db(fn, *args):
            return [] if fn is ev_mod._save else fn(*args)
        self.worker._in_db = fake_in_db

    def _handle(self, kinds, seconds_ago=2, wanted=("doorbell",), event_id="r1", admins_only=False):
        import asyncio
        row = {"event_id": event_id, "camera_id": "cam1", "kinds": kinds,
               "start": datetime.now(dt_tz.utc) - timedelta(seconds=seconds_ago), "end": None, "score": 0}
        pushed = []

        async def fake_push(*args, **kw):
            pushed.append(args)
        with patch.object(ev_mod, "_push_popup", fake_push), \
                patch("cameras.popups.camera_kinds", return_value=list(wanted)), \
                patch("cameras.popups.camera_sound", side_effect=lambda cam, kind: f"{kind}-chime"), \
                patch("cameras.popups.camera_admins_only", return_value=admins_only), \
                patch("cameras.config.popup_seconds", return_value=45):
            asyncio.run(self.worker._handle(row))
        return pushed

    def test_fresh_ring_pushes_alert(self):
        self.assertEqual(self._handle(["doorbell"]), [("cam1", "Doorbell", 45, "doorbell", "doorbell-chime", False)])

    def test_old_or_unwanted_does_not_push(self):
        self.assertEqual(self._handle(["doorbell"], seconds_ago=120), [])
        self.assertEqual(self._handle(["person"], event_id="r2"), [])
        self.assertEqual(self._handle(["doorbell"], wanted=(), event_id="r3"), [])

    def test_each_kind_pops_up_once_per_event(self):
        wanted = ("person", "package")
        self.assertEqual(self._handle([], wanted=wanted), [])
        self.assertEqual(self._handle(["person"], wanted=wanted), [("cam1", "Doorbell", 45, "person", "person-chime", False)])
        self.assertEqual(self._handle(["person"], wanted=wanted), [])
        self.assertEqual(self._handle(["person", "package"], wanted=wanted),
                         [("cam1", "Doorbell", 45, "package", "package-chime", False)])

    def test_push_builds_alert(self):
        import asyncio
        import sys
        import types
        fake = types.ModuleType("bdh_sdk.alerts")
        fake.Alert = lambda **kw: kw
        fake.push = MagicMock()
        with patch.dict(sys.modules, {"bdh_sdk.alerts": fake}), \
                patch("bdh_sdk.alerts", fake, create=True):
            asyncio.run(ev_mod._push_popup("cam1", "Front", 45))
            asyncio.run(ev_mod._push_popup("cam1", "Front", 45, "vehicle", "none", True))
        self.assertEqual([c.args[0] for c in fake.push.call_args_list], [{
            "app": "cameras", "key": "doorbell:cam1", "title": "Someone's at the door (Front)",
            "embed_url": "/cameras/popup/cam1/", "ttl": 45, "sound": None, "admins_only": False,
        }, {
            "app": "cameras", "key": "doorbell:cam1", "title": "Vehicle at Front",
            "embed_url": "/cameras/popup/cam1/", "ttl": 45, "sound": "none", "admins_only": True,
        }])

    def test_signed_in_only_camera_pops_up_for_admins_only(self):
        self.assertEqual(self._handle(["doorbell"], admins_only=True),
                         [("cam1", "Doorbell", 45, "doorbell", "doorbell-chime", True)])

    def _ring(self, save, pushed=None):
        """Handle a fresh ring with ``save`` standing in for the event's DB write."""
        import asyncio
        row = {"event_id": "r1", "camera_id": "cam1", "kinds": ["doorbell"],
               "start": datetime.now(dt_tz.utc) - timedelta(seconds=2), "end": None, "score": 0}
        pushed = [] if pushed is None else pushed

        async def in_db(fn, *args):
            return await save() if fn is ev_mod._save else fn(*args)
        self.worker._in_db = in_db

        async def fake_push(*args, **kw):
            pushed.append(args)
        with patch.object(ev_mod, "_push_popup", fake_push), \
                patch("cameras.popups.camera_kinds", return_value=["doorbell"]), \
                patch("cameras.popups.camera_sound", return_value=None), \
                patch("cameras.popups.camera_admins_only", return_value=False), \
                patch("cameras.config.popup_seconds", return_value=45):
            asyncio.run(asyncio.wait_for(self.worker._handle(row), 2))
        return pushed

    def test_ring_pops_up_without_waiting_for_the_event_save(self):
        import asyncio
        pushed = []

        async def save():
            # Finishes only once the pop-up is out; a push queued behind the save deadlocks.
            while not pushed:
                await asyncio.sleep(0.01)
            return []
        self._ring(save, pushed)
        self.assertEqual(pushed[0][:2], ("cam1", "Doorbell"))

    def test_ring_pops_up_when_the_event_save_fails(self):
        async def save():
            raise RuntimeError("db down")
        with self.assertLogs("cameras.events", "ERROR"):
            self.assertEqual(len(self._ring(save)), 1)

    def test_quick_updates_to_one_event_pop_up_once(self):
        import asyncio
        row = {"event_id": "r9", "camera_id": "cam1", "kinds": ["doorbell"],
               "start": datetime.now(dt_tz.utc) - timedelta(seconds=1), "end": None, "score": 0}
        pushed = []

        async def in_db(fn, *args):
            await asyncio.sleep(0.01)  # both updates are in flight before either reads settings
            return [] if fn is ev_mod._save else fn(*args)
        self.worker._in_db = in_db

        async def fake_push(*args, **kw):
            pushed.append(args)

        async def both():
            await asyncio.gather(self.worker._handle(dict(row)), self.worker._handle(dict(row)))
        with patch.object(ev_mod, "_push_popup", fake_push), \
                patch("cameras.popups.camera_kinds", return_value=["doorbell"]), \
                patch("cameras.popups.camera_sound", return_value=None), \
                patch("cameras.popups.camera_admins_only", return_value=False), \
                patch("cameras.config.popup_seconds", return_value=45):
            asyncio.run(both())
        self.assertEqual(len(pushed), 1)


class EventViewTests(TestCase):
    def setUp(self):
        self.is_admin = False
        p = patch("cameras.policy.is_admin", side_effect=lambda request: self.is_admin)
        p.start()
        self.addCleanup(p.stop)
        frames_mod.clear()
        self.addCleanup(frames_mod.clear)
        _ev("p1", ["person"], minutes_ago=10, thumb=b"jpg")
        _ev("m1", ["motion"], minutes_ago=5)
        _ev("d1", ["doorbell"], minutes_ago=1)

    def _admin(self):
        self.is_admin = True
        return Client()

    def test_history_endpoints_are_admin_only(self):
        for url in ("/cameras/events/", "/cameras/events/p1/thumb/",
                    "/cameras/snapshot/cam1/?ts=1700000000", "/cameras/clip/cam1/?start=1700000000"):
            self.assertEqual(Client().get(url).status_code, 403, url)

    def test_events_filtered_to_enabled_kinds(self):
        data = self._admin().get("/cameras/events/").json()
        self.assertEqual([e["id"] for e in data["events"]], ["d1", "p1"])  # motion is off by default
        self.assertNotIn("motion", data["kinds"])
        with patch("cameras.views.config.enabled_event_kinds", return_value=["motion"]):
            data = self._admin().get("/cameras/events/").json()
        self.assertEqual([e["id"] for e in data["events"]], ["m1"])

    def test_thumb_from_db(self):
        resp = self._admin().get("/cameras/events/p1/thumb/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, b"jpg")

    def test_thumb_fetched_through_worker(self):
        with patch("cameras.views.events.thumbnail", return_value=b"new") as fetch:
            resp = self._admin().get("/cameras/events/d1/thumb/")
        self.assertEqual(resp.content, b"new")
        fetch.assert_called_once_with("d1", "192.168.10.1", "cam1")

    def test_no_worker_is_503(self):
        with patch.object(ev_mod, "_workers", {}):
            c = self._admin()
            self.assertEqual(c.get("/cameras/snapshot/cam1/?ts=1700000000").status_code, 503)
            self.assertEqual(c.get("/cameras/clip/cam1/?start=1700000000").status_code, 503)
            self.assertEqual(c.get("/cameras/events/d1/thumb/").status_code, 503)

    def test_snapshot_parses_ts(self):
        client = MagicMock()
        with patch("cameras.views.events.run", side_effect=lambda cam, fn, **kw: fn(client)):
            client.get_camera_snapshot.return_value = b"img"
            resp = self._admin().get("/cameras/snapshot/cam1/?ts=1700000000000&w=5000")
        self.assertEqual(resp.content, b"img")
        client.get_camera_snapshot.assert_called_once_with(
            "cam1", width=1920, dt=datetime.fromtimestamp(1_700_000_000, tz=dt_tz.utc))

    def test_historical_snapshot_is_resized_and_cached(self):
        import io
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (2688, 1512), (40, 90, 160)).save(buf, "JPEG")
        client = MagicMock()
        client.get_camera_snapshot.return_value = buf.getvalue()
        with patch("cameras.views.events.run", side_effect=lambda cam, fn, **kw: fn(client)):
            c = self._admin()
            first = c.get("/cameras/snapshot/cam1/?ts=1700000003&w=160")
            again = c.get("/cameras/snapshot/cam1/?ts=1700000001&w=160")  # same 5 s bucket
        self.assertEqual(Image.open(io.BytesIO(first.content)).size, (160, 90))
        self.assertEqual(again.content, first.content)
        client.get_camera_snapshot.assert_called_once_with(
            "cam1", width=160, dt=datetime.fromtimestamp(1_700_000_000, tz=dt_tz.utc))

    def test_scrub_card_frame_warms_full_view_cache(self):
        import io
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (2688, 1512), (40, 90, 160)).save(buf, "JPEG")
        client = MagicMock()
        client.get_camera_snapshot.return_value = buf.getvalue()
        with patch("cameras.views.events.run", side_effect=lambda cam, fn, **kw: fn(client)):
            c = self._admin()
            card = c.get("/cameras/snapshot/cam1/?ts=1700000002&w=320")
            full = c.get("/cameras/snapshot/cam1/?ts=1700000004&w=1280")
            c.get("/cameras/snapshot/cam1/?ts=1700000100&w=160")  # filmstrip widths don't warm
        self.assertEqual(Image.open(io.BytesIO(card.content)).size, (320, 180))
        self.assertEqual(Image.open(io.BytesIO(full.content)).size, (1280, 720))
        self.assertEqual(client.get_camera_snapshot.call_count, 2)  # the 1280 came from cache
        self.assertEqual(client.get_camera_snapshot.call_args_list[0].kwargs["width"], 1280)
        self.assertIsNone(frames_mod.get(("cam1", 1_700_000_100, 320)))

    def test_warm_widths_share_one_decode(self):
        import io
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (2688, 1512), (40, 90, 160)).save(buf, "JPEG")
        real_open = Image.open
        with patch("PIL.Image.open", side_effect=real_open) as opened:
            out = frames_mod.resize_many(buf.getvalue(), (320, 1280))
        self.assertEqual(opened.call_count, 1)
        self.assertEqual(Image.open(io.BytesIO(out[1280])).size, (1280, 720))
        self.assertEqual(Image.open(io.BytesIO(out[320])).size, (320, 180))

    def test_concurrent_resizes_are_bounded(self):
        import io
        import threading
        import time as time_mod
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (640, 360)).save(buf, "JPEG")
        real_open = Image.open
        lock = threading.Lock()
        state = {"now": 0, "peak": 0}

        def slow_open(*a, **kw):
            with lock:
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
            time_mod.sleep(0.05)
            with lock:
                state["now"] -= 1
            return real_open(*a, **kw)

        with patch("PIL.Image.open", side_effect=slow_open):
            threads = [threading.Thread(target=frames_mod.resize, args=(buf.getvalue(), 160))
                       for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(state["peak"], frames_mod.DECODE_SLOTS)

    def test_heap_is_trimmed_once_a_burst_of_decodes_ends(self):
        import io
        import threading
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (640, 360)).save(buf, "JPEG")
        real_open = Image.open
        release = threading.Event()
        started = threading.Semaphore(0)

        def held_open(*a, **kw):
            started.release()
            release.wait(5)
            return real_open(*a, **kw)

        libc = MagicMock()
        with patch.object(frames_mod, "_libc", libc), \
                patch("PIL.Image.open", side_effect=held_open):
            threads = [threading.Thread(target=frames_mod.resize, args=(buf.getvalue(), 160))
                       for _ in range(frames_mod.DECODE_SLOTS)]
            for t in threads:
                t.start()
            for _ in threads:
                started.acquire(timeout=5)
            libc.malloc_trim.assert_not_called()  # nothing freed mid-burst
            release.set()
            for t in threads:
                t.join()
        # Whichever decode finishes last trims; a concurrent one may also see 0.
        self.assertGreaterEqual(libc.malloc_trim.call_count, 1)
        self.assertLessEqual(libc.malloc_trim.call_count, len(threads))
        self.assertEqual(frames_mod._decoding, 0)

    def test_failed_decode_still_trims(self):
        libc = MagicMock()
        with patch.object(frames_mod, "_libc", libc):
            frames_mod.resize_many(b"not a jpeg", (320,))
        libc.malloc_trim.assert_called_once_with(0)
        self.assertEqual(frames_mod._decoding, 0)

    def test_undecodable_frame_is_served_as_is(self):
        self.assertEqual(frames_mod.resize_many(b"not a jpeg", (320, 1280)),
                         {320: b"not a jpeg", 1280: b"not a jpeg"})

    def test_live_snapshot_is_cached_and_refreshed_in_background(self):
        client = MagicMock()
        client.get_camera_snapshot.side_effect = [b"one", b"two", b"three"]
        refreshed = []
        # _refresh_async runs under _live_lock; record the call and run the
        # refresh after the request, as the background thread would.
        with patch("cameras.views.events.run", side_effect=lambda cam, fn, **kw: fn(client)), \
                patch("cameras.frames._ensure_warmer"), \
                patch("cameras.frames._refresh_async",
                      side_effect=lambda key, fetch: refreshed.append((key, fetch))):
            c = self._admin()
            first = c.get("/cameras/snapshot/cam1/?w=160")
            cached = c.get("/cameras/snapshot/cam1/?w=160")
            self.assertEqual(refreshed, [])
            frames_mod._live[("cam1", 160)][0] -= frames_mod.LIVE_FRESH + 1
            stale = c.get("/cameras/snapshot/cam1/?w=160")  # served at once, refreshed behind
            for key, fetch in refreshed:
                frames_mod._refresh(key, fetch)
            fresh = c.get("/cameras/snapshot/cam1/?w=160")
            frames_mod._live[("cam1", 160)][0] -= frames_mod.LIVE_MAX_AGE + 1
            too_old = c.get("/cameras/snapshot/cam1/?w=160")
        self.assertEqual([r.content for r in (first, cached, stale, fresh, too_old)],
                         [b"one", b"one", b"one", b"two", b"three"])
        self.assertEqual([key for key, _fetch in refreshed], [("cam1", 160)])
        self.assertEqual(first["Cache-Control"], "no-store")
        client.get_camera_snapshot.assert_called_with("cam1", width=160, dt=None)

    def test_live_snapshot_failure_is_not_cached(self):
        client = MagicMock()
        client.get_camera_snapshot.side_effect = [b"", b"img"]
        with patch("cameras.views.events.run", side_effect=lambda cam, fn, **kw: fn(client)), \
                patch("cameras.frames._ensure_warmer"):
            c = self._admin()
            self.assertEqual(c.get("/cameras/snapshot/cam1/?w=160").status_code, 404)
            # Backed off for a while after a failure: refused, not refetched.
            self.assertEqual(c.get("/cameras/snapshot/cam1/?w=160").status_code, 503)
            frames_mod._backoff.clear()
            self.assertEqual(c.get("/cameras/snapshot/cam1/?w=160").content, b"img")

    def test_clip_window_is_capped(self):
        client = MagicMock()
        client.get_camera_video.side_effect = lambda cam, s, e, output_file: output_file.write_bytes(b"mp4")
        start = 1_700_000_000
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"BDH_DATA_DIR": tmp}), \
                patch("cameras.views.events.run", side_effect=lambda cam, fn, **kw: fn(client)):
            resp = self._admin().get(f"/cameras/clip/cam1/?start={start}&end={start + 3600}")
            self.assertEqual(resp["Content-Type"], "video/mp4")
            self.assertEqual(_body(resp), b"mp4")
            _, s, e = client.get_camera_video.call_args.args
            self.assertEqual((e - s).total_seconds(), 120)
            self.assertEqual(self._admin().get("/cameras/clip/cam1/").status_code, 400)
            future = int(dj_tz.now().timestamp()) + 600
            self.assertEqual(self._admin().get(f"/cameras/clip/cam1/?start={future}").status_code, 400)

    def test_empty_clip_is_404(self):
        client = MagicMock()
        client.get_camera_video.side_effect = lambda cam, s, e, output_file: None
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"BDH_DATA_DIR": tmp}), \
                patch("cameras.views.events.run", side_effect=lambda cam, fn, **kw: fn(client)):
            self.assertEqual(self._admin().get("/cameras/clip/cam1/?start=1700000000").status_code, 404)
            self.assertEqual(os.listdir(os.path.join(tmp, "clips")), [])


from . import clips as clips_mod  # noqa: E402


class ClipCacheTests(unittest.TestCase):
    """Clips go to disk, not memory: an in-memory export OOM-killed the app."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = patch.dict("os.environ", {"BDH_DATA_DIR": tmp.name})
        p.start()
        self.addCleanup(p.stop)
        self.start = datetime(2026, 11, 16, 12, 0, tzinfo=dt_tz.utc)
        self.end = self.start + timedelta(seconds=30)

    def _get(self, export, camera="cam1"):
        return clips_mod.get(camera, self.start, self.end, export, timeout=5)

    def test_export_is_cached(self):
        calls = []

        def export(path):
            calls.append(path)
            path.write_bytes(b"x" * 10)

        first = self._get(export)
        self.assertEqual(self._get(export), first)
        self.assertEqual(len(calls), 1)
        self.assertEqual(first.read_bytes(), b"x" * 10)
        self.assertEqual([p.name for p in clips_mod.clip_dir().iterdir()], [first.name])

    def test_failed_export_leaves_no_file(self):
        def export(path):
            path.write_bytes(b"partial")
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            self._get(export)
        self.assertEqual(list(clips_mod.clip_dir().iterdir()), [])
        self.assertEqual(clips_mod._exports._value, clips_mod.MAX_EXPORTS)

    def test_camera_id_cannot_escape_the_folder(self):
        path = self._get(lambda p: p.write_bytes(b"x"), camera="../../etc/passwd")
        self.assertEqual(path.parent, clips_mod.clip_dir())

    def test_concurrent_exports_are_capped(self):
        import threading
        running, peak, lock = [0], [0], threading.Lock()
        release = threading.Event()

        def export(path):
            with lock:
                running[0] += 1
                peak[0] = max(peak[0], running[0])
            release.wait(5)
            with lock:
                running[0] -= 1
            path.write_bytes(b"x")

        threads = [threading.Thread(target=clips_mod.get, args=(
            f"cam{i}", self.start, self.end, export, 5)) for i in range(clips_mod.MAX_EXPORTS + 2)]
        for t in threads:
            t.start()
        time.sleep(0.3)
        self.assertEqual(peak[0], clips_mod.MAX_EXPORTS)
        release.set()
        for t in threads:
            t.join(5)
        self.assertEqual(len(list(clips_mod.clip_dir().glob("*.mp4"))), clips_mod.MAX_EXPORTS + 2)

    def test_prune_drops_old_then_oldest_over_budget(self):
        folder = clips_mod.clip_dir()
        folder.mkdir(parents=True)
        now = time.time()
        for name, age in (("old.mp4", clips_mod.CACHE_SECONDS + 5), ("a.mp4", 30), ("b.mp4", 20), ("c.mp4", 10)):
            (folder / name).write_bytes(b"x" * 100)
            os.utime(folder / name, (now - age, now - age))
        with patch.object(clips_mod, "CACHE_BYTES", 200):
            clips_mod.prune(keep=folder / "a.mp4", now=now)
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["a.mp4", "c.mp4"])

    def _serve(self, range_header=None):
        from django.test import RequestFactory
        path = self._get(lambda p: p.write_bytes(bytes(range(100))))
        headers = {"HTTP_RANGE": range_header} if range_header else {}
        return clips_mod.response(RequestFactory().get("/", **headers), path, "no-store")

    def test_full_response(self):
        resp = self._serve()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Length"], "100")
        self.assertEqual(resp["Accept-Ranges"], "bytes")
        self.assertEqual(_body(resp), bytes(range(100)))

    def test_range_responses(self):
        for header, status, body, content_range in (
                ("bytes=10-19", 206, bytes(range(10, 20)), "bytes 10-19/100"),
                ("bytes=90-", 206, bytes(range(90, 100)), "bytes 90-99/100"),
                ("bytes=-5", 206, bytes(range(95, 100)), "bytes 95-99/100"),
                ("bytes=95-500", 206, bytes(range(95, 100)), "bytes 95-99/100")):
            resp = self._serve(header)
            self.assertEqual(resp.status_code, status, header)
            self.assertEqual(resp["Content-Range"], content_range, header)
            self.assertEqual(_body(resp), body, header)
        resp = self._serve("bytes=100-")
        self.assertEqual(resp.status_code, 416)
        self.assertEqual(resp["Content-Range"], "bytes */100")


@override_settings(
    GO2RTC_URL='http://localhost:1984',
    **protect_settings([{'host': '192.168.10.1', 'api_key': 'k', 'name': 'Test Site'}]),
)
class EventTemplateTests(TestCase):
    CAMS = [{'name': 'Test Site', 'host': '192.168.10.1', 'cameras': [
        {'name': 'Front Door', 'stream_name': 'front_door', 'rtsp_url': 'rtsps://x',
         'rtsp_url_low': 'rtsps://x_low', 'camera_id': 'cam1', 'is_ptz': False, 'ptz_presets': 0},
    ]}]

    def setUp(self):
        clear_cache()

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_guest_sees_live_only(self, mock_cameras, _):
        mock_cameras.return_value = self.CAMS
        html = Client().get("/cameras/").content.decode()
        self.assertIn('data-camera-id="cam1"', html)
        self.assertNotIn('ev-rail', html)
        self.assertNotIn('bdh/push.js', html)
        self.assertNotIn('cam-scrub', html)
        self.assertNotIn('<img class="cam-poster"', html)

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_every_video_has_a_poster(self, mock_cameras, _):
        # Android WebView (the kiosk) paints a big grey play triangle on a poster-less
        # <video> until its first frame, e.g. while a scrubbed replay loads.
        import re
        mock_cameras.return_value = self.CAMS
        with patch("cameras.policy.is_admin", return_value=True):
            html = Client().get("/cameras/").content.decode()
        videos = re.findall(r'<video\s[^>]*>', html)
        self.assertTrue(videos)
        for tag in videos:
            self.assertRegex(tag, r'\sposter="[^"]+"', tag)

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_admin_sees_rail_and_scrubber(self, mock_cameras, _):
        mock_cameras.return_value = self.CAMS
        with patch("cameras.policy.is_admin", return_value=True):
            html = Client().get("/cameras/").content.decode()
        # First (visible) site's stills: never the sharp still by URL (#118);
        # an uncached one is the blur fallback, loaded after the page.
        self.assertIn('<img class="cam-poster cold" alt="" data-kind="fallback" '
                      'data-src="/cameras/snapshot/cam1/?live=blur">', html)
        self.assertNotIn('?w=640', html)
        # Multi-line {# #} isn't a Django comment: it renders as text that pushes the video down
        self.assertNotIn('{#', html)
        self.assertIn('class="ev-rail"', html)
        self.assertIn('/static/bdh/push.js', html)
        self.assertNotIn('setInterval(loadEvents', html)
        self.assertIn('class="cam-scrub"', html)
        self.assertIn('data-kind="person"', html)
        self.assertNotIn('data-kind="motion"', html)

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_cached_poster_is_inlined(self, mock_cameras, _):
        import time
        from cameras import frames
        mock_cameras.return_value = self.CAMS
        source = _checker_jpeg()
        cached = {("cam1", 640): [time.monotonic(), source, 0, time.time()]}
        with patch("cameras.policy.is_admin", return_value=True), \
                patch.dict(frames._live, cached, clear=True), \
                patch.dict(frames._derived, {}, clear=True):
            html = Client().get("/cameras/").content.decode()
            stale = {("cam1", 640): [time.monotonic() - frames.LIVE_MAX_AGE - 1, source, 0, time.time()]}
            with patch.dict(frames._live, stale, clear=True):
                old = Client().get("/cameras/").content.decode()
        self.assertIn('<img class="cam-poster" alt="" data-kind="inline" src="data:image/jpeg;base64,', html)
        assertCameraPagePostersBlurred(self, html, source)
        self.assertIn('data-src="/cameras/snapshot/cam1/?live=blur"', old)
        assertCameraPagePostersBlurred(self, old, source)

    @patch("cameras.views._cached_poster", return_value=None)
    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_camera_pages_hold_the_kiosk_mic_during_sound(self, mock_cameras, _reg, _poster):
        mock_cameras.return_value = self.CAMS
        for url in ("/cameras/", "/cameras/popup/cam1/"):
            with patch("cameras.policy.is_admin", return_value=True):
                self.assertContains(Client().get(url), "bridge.listenHold(", msg_prefix=url)

    @patch("cameras.views._cached_poster", return_value=None)
    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_popup_is_public_and_live_only(self, mock_cameras, mock_register, _poster):
        mock_cameras.return_value = self.CAMS
        resp = Client().get("/cameras/popup/cam1/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["X-Frame-Options"], "SAMEORIGIN")
        self.assertContains(resp, 'data-stream-name="front_door"')
        # WebRTC first (no MSE race -> no black flash), MSE only on failure.
        self.assertContains(resp, 'data-mode="webrtc/tcp"')
        self.assertContains(resp, 'data-fallback-mode="mse"')
        self.assertNotContains(resp, "cam-scrub")
        self.assertNotContains(resp, 'class="poster"')
        mock_register.assert_called_once()
        self.assertEqual(Client().get("/cameras/popup/nope/").status_code, 404)

    @patch("cameras.views._cached_poster", return_value=None)
    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_popup_low_quality_stand_in_only_on_request(self, mock_cameras, _register, _poster):
        # The stand-in slowed every pop-up and rarely showed first (#98).
        mock_cameras.return_value = self.CAMS
        html = Client().get("/cameras/popup/cam1/").content.decode()
        self.assertNotIn('<video-stream class="cam-low"', html)
        self.assertIn('<video-stream class="cam-main" data-stream-name="front_door"', html)
        html = Client().get("/cameras/popup/cam1/?low=1").content.decode()
        self.assertIn('<video-stream class="cam-low" data-stream-name="front_door_low"', html)
        self.assertLess(html.index('class="cam-low"'), html.index('class="cam-main"'))
        no_low = [{**self.CAMS[0], 'cameras': [{**self.CAMS[0]['cameras'][0], 'rtsp_url_low': ''}]}]
        mock_cameras.return_value = no_low
        html = Client().get("/cameras/popup/cam1/?low=1").content.decode()
        self.assertNotIn('<video-stream class="cam-low"', html)

    @patch("cameras.views.listen_stream_name", return_value="front_door_aec")
    @patch("cameras.views._cached_poster", return_value=None)
    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_popup_aec_0_plays_the_cameras_own_stream(self, mock_cameras, _register, _poster, _listen):
        mock_cameras.return_value = self.CAMS
        html = Client().get("/cameras/popup/cam1/").content.decode()
        self.assertIn('class="cam-main" data-stream-name="front_door_aec"', html)
        html = Client().get("/cameras/popup/cam1/?aec=0").content.decode()
        self.assertIn('class="cam-main" data-stream-name="front_door"', html)

    @patch("cameras.views._cached_poster", return_value=None)
    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_popup_offers_sound_and_talk_by_camera(self, mock_cameras, _register, _poster):
        cam = {'name': 'Door', 'stream_name': 'door', 'rtsp_url': 'rtsps://x', 'camera_id': 'd1',
               'has_mic': True, 'has_speaker': True,
               'talkback': {'url': 'rtp://1.2.3.4:7004', 'codec': 'opus', 'rate': 24000}}
        mock_cameras.return_value = [{'name': 'S', 'cameras': [cam]}]
        html = Client().get("/cameras/popup/d1/").content.decode()
        self.assertIn('data-has-mic="1" data-talk-stream="door_talk"', html)
        self.assertIn('class="cam-spk"', html)
        self.assertIn('class="cam-talk"', html)
        mock_cameras.return_value = [{'name': 'S', 'cameras': [dict(cam, talkback=None)]}]
        html = Client().get("/cameras/popup/d1/").content.decode()
        self.assertNotIn('data-talk-stream', html)
        self.assertNotIn('class="cam-talk"', html)
        self.assertIn('class="cam-spk"', html)
        mock_cameras.return_value = [{'name': 'S', 'cameras': [dict(cam, has_mic=False, talkback=None)]}]
        html = Client().get("/cameras/popup/d1/").content.decode()
        self.assertNotIn('class="cam-spk"', html)

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_popup_poster_is_cached_still_or_warms_cache(self, mock_cameras, _):
        import time
        from cameras import frames
        mock_cameras.return_value = self.CAMS
        cached = {("cam1", 640): [time.monotonic(), _checker_jpeg(), 0]}
        with patch.dict(frames._live, cached, clear=True), patch.dict(frames._derived, {}, clear=True):
            html = Client().get("/cameras/popup/cam1/").content.decode()
        self.assertIn('<img class="poster" alt="" src="data:image/jpeg;base64,', html)
        self.assertIn('data-poster="blur"', html)
        # Cold cache: no poster (never a blocking Protect fetch or the
        # admin-only snapshot URL), but the still is fetched for next time.
        with patch.dict(frames._live, {}, clear=True), \
                patch("cameras.views._fetch_live", return_value=b"new") as fetch, \
                patch("cameras.frames._ensure_warmer"):
            html = Client().get("/cameras/popup/cam1/").content.decode()
            for _ in range(50):
                if ("cam1", 640) in frames._live:
                    break
                time.sleep(0.02)
            warmed = frames._live.get(("cam1", 640))
        self.assertNotIn('class="poster"', html)
        self.assertIn('data-poster="cold"', html)
        self.assertNotIn("/snapshot/", html)
        fetch.assert_called_once_with(("cam1", 640))
        self.assertEqual(warmed[1], b"new")


def _checker_jpeg(w=640, h=480, sq=40):
    """A high-detail still: a sharp copy of it is all hard edges."""
    import io
    from PIL import Image, ImageDraw
    img = Image.new('RGB', (w, h), 'white')
    draw = ImageDraw.Draw(img)
    for y in range(0, h, sq):
        for x in range(0, w, sq):
            if (x // sq + y // sq) % 2:
                draw.rectangle([x, y, x + sq - 1, y + sq - 1], fill='black')
    out = io.BytesIO()
    img.save(out, 'JPEG', quality=90)
    return out.getvalue()


def _detail(jpeg, size=(640, 480)):
    """How much of the checkerboard survives, shown at ``size`` the way a
    browser stretches it: the grey level's spread (127 sharp, ~0 a flat blur)."""
    import io
    from PIL import Image, ImageStat
    img = Image.open(io.BytesIO(jpeg)).convert('L').resize(size, Image.BILINEAR)
    return ImageStat.Stat(img).stddev[0]


# A pop-up poster must be at most this wide and keep at most this much of
# _checker_jpeg's detail; a still that passes is no stale picture (issue #109).
POPUP_POSTER_MAX_W = 64
POPUP_POSTER_MAX_DETAIL = 16


class PopupPosterAssertions:
    def assertNoSharpStill(self, html, source=None):
        """Every image in a rendered pop-up is a tiny, heavily blurred stand-in."""
        import base64
        import io
        import re
        from PIL import Image
        self.assertNotIn('/snapshot/', html)
        if source is not None:
            self.assertNotIn(base64.b64encode(source).decode()[:200], html)
        # No image by URL: only inline data, all of which is checked below.
        for attr in re.findall(r'(?<![\w-])(?:src|poster|srcset)\s*=\s*"([^"]*)"', html):
            self.assertTrue(attr.startswith('data:image/'), attr[:80])
        self.assertNotRegex(html, r'url\(\s*["\']?(?!data:)[^)"\']*\.(?:jpe?g|png|webp|gif)')
        images = re.findall(r'data:image/[a-z]+;base64,([A-Za-z0-9+/=]+)', html)
        for b64 in images:
            data = base64.b64decode(b64)
            img = Image.open(io.BytesIO(data))
            self.assertLessEqual(img.width, POPUP_POSTER_MAX_W, img.size)
            if img.size != (1, 1):
                self.assertLess(_detail(data), POPUP_POSTER_MAX_DETAIL)
        return images


def assertCameraPagePostersBlurred(tc, html, source=None):
    """Every poster on a rendered Cameras page is the tiny blur, inline or
    as the ``?live=blur`` fallback; never the sharp still (#118)."""
    import base64
    import io
    import re
    from PIL import Image
    if source is not None:
        tc.assertNotIn(base64.b64encode(source).decode()[:200], html)
    imgs = re.findall(r'<img class="cam-poster[^"]*"[^>]*>', html)
    for img_tag in imgs:
        src = re.search(r'\ssrc="([^"]*)"', img_tag)
        if src:
            tc.assertTrue(src.group(1).startswith('data:image/jpeg;base64,'), img_tag[:120])
            data = base64.b64decode(src.group(1).split(',', 1)[1])
            tc.assertLessEqual(Image.open(io.BytesIO(data)).width, POPUP_POSTER_MAX_W)
            tc.assertLess(_detail(data), POPUP_POSTER_MAX_DETAIL)
        lazy = re.search(r'data-src="([^"]*)"', img_tag)
        if lazy:
            tc.assertRegex(lazy.group(1), r'^/cameras/snapshot/[^/?]+/\?live=blur$')
    return imgs


@override_settings(
    GO2RTC_URL='http://localhost:1984',
    **protect_settings([{'host': '192.168.10.1', 'api_key': 'k', 'name': 'Test Site'}]),
)
class PopupPosterTests(PopupPosterAssertions, TestCase):
    """The doorbell pop-up opens on a blurred stand-in, never a sharp stale still (#109)."""
    CAMS = EventTemplateTests.CAMS

    def setUp(self):
        import time
        from cameras import frames
        clear_cache()
        self.source = _checker_jpeg()
        for p in (patch("cameras.views._register_streams_with_go2rtc"),
                  patch("cameras.views.get_protect_cameras", return_value=self.CAMS),
                  patch("cameras.frames._ensure_warmer"),
                  patch.dict(frames._live, {("cam1", 640): [time.monotonic(), self.source, 0]}, clear=True),
                  patch.dict(frames._derived, {}, clear=True)):
            p.start()
            self.addCleanup(p.stop)
        fetch = patch("cameras.views._fetch_live", return_value=None)
        self.fetch = fetch.start()
        self.addCleanup(fetch.stop)

    def popup(self, query=''):
        resp = Client().get(f"/cameras/popup/cam1/{query}")
        self.assertEqual(resp.status_code, 200)
        return resp.content.decode()

    def test_sharp_fixture_fails_the_check(self):
        # The check itself catches a sharp still, at full size or shrunk.
        from cameras import frames
        self.assertGreater(_detail(self.source), 100)
        self.assertGreater(_detail(frames.resize(self.source, POPUP_POSTER_MAX_W)), POPUP_POSTER_MAX_DETAIL)

    def test_default_is_a_blurred_stand_in(self):
        import base64
        import io
        from PIL import Image
        html = self.popup()
        images = self.assertNoSharpStill(html, self.source)
        self.assertIn('data-poster="blur"', html)
        poster = [b for b in images if Image.open(io.BytesIO(base64.b64decode(b))).size != (1, 1)]
        self.assertEqual(len(poster), 1)
        self.assertIn(f'<img class="poster" alt="" src="data:image/jpeg;base64,{poster[0]}">', html)
        # #112: not LIVE until a player shows video (see the Selenium tests).
        self.assertIn('<div class="state">CONNECTING</div>', html)
        self.assertIn('data-state="connecting"', html)
        self.assertLess(len(base64.b64decode(poster[0])), 4096)
        self.fetch.assert_not_called()

    def test_unknown_poster_mode_is_blurred(self):
        html = self.popup('?poster=nope')
        self.assertNoSharpStill(html, self.source)
        self.assertIn('data-poster="blur"', html)

    def test_none_is_black_and_does_no_poster_work(self):
        with patch("cameras.views._cached_poster") as cached, \
                patch("cameras.frames.blurred") as blur:
            html = self.popup('?poster=none')
        cached.assert_not_called()
        blur.assert_not_called()
        self.assertNotIn('class="poster"', html)
        self.assertIn('data-poster="none"', html)
        self.assertNoSharpStill(html)

    def test_sharp_still_cannot_be_asked_for(self):
        # ?poster=sharp was the A/B's old behaviour (#109); it's gone.
        html = self.popup('?poster=sharp')
        self.assertNoSharpStill(html, self.source)
        self.assertIn('data-poster="blur"', html)

    def test_bad_still_is_black_never_the_source(self):
        from cameras import frames
        for bad in (b"jpg", b"\xff\xd8\xff\xe0garbage", b"x" * (frames.BLUR_MAX_BYTES + 1)):
            frames._live[("cam1", 640)][1] = bad
            frames._derived.clear()
            html = self.popup()
            self.assertNotIn('class="poster"', html)
            self.assertNoSharpStill(html, bad)
        self.fetch.assert_not_called()  # still cached: no refetch per pop-up

    def test_expired_still_is_black_and_warms_once(self):
        import time
        from cameras import frames
        frames.live_derived(("cam1", 640), 'blur', frames.blurred)
        frames._live[("cam1", 640)][0] -= frames.LIVE_MAX_AGE + 1
        html = self.popup()
        self.assertNotIn('class="poster"', html)
        self.assertIn('data-poster="cold"', html)
        for _ in range(50):
            if self.fetch.called:
                break
            time.sleep(0.02)
        self.fetch.assert_called_once_with(("cam1", 640))

    def test_camera_page_posters_are_blurred_too(self):
        # #118: the Cameras page shows the same blur, never the sharp still.
        self.popup()
        with patch("cameras.policy.is_admin", return_value=True):
            html = Client().get("/cameras/").content.decode()
        self.assertIn('data-kind="inline" src="data:image/jpeg;base64,', html)
        assertCameraPagePostersBlurred(self, html, self.source)


class LiveDerivedTests(SimpleTestCase):
    """frames.live_derived: a result belongs to the exact still it came from."""
    KEY = ("cam1", 640)

    def setUp(self):
        import time
        frames_mod.clear()
        self.addCleanup(frames_mod.clear)
        warmer = patch("cameras.frames._ensure_warmer")
        warmer.start()
        self.addCleanup(warmer.stop)
        frames_mod._live[self.KEY] = [time.monotonic(), b"one", 0]
        self.made = []

    def make(self, data):
        self.made.append(data)
        return b"blur:" + data

    def derive(self):
        return frames_mod.live_derived(self.KEY, 'blur', self.make)

    def test_cached_per_still(self):
        self.assertEqual((self.derive(), self.derive()), (b"blur:one", b"blur:one"))
        self.assertEqual(self.made, [b"one"])

    def test_refresh_replaces_it(self):
        self.derive()
        frames_mod._refresh(self.KEY, lambda key: b"two")
        self.assertNotIn((self.KEY, 'blur'), frames_mod._derived)
        self.assertEqual(self.derive(), b"blur:two")

    def test_equal_bytes_from_a_new_fetch_are_a_new_still(self):
        self.derive()
        frames_mod._live[self.KEY][1] = bytes(bytearray(b"one"))  # same value, new object
        self.derive()
        self.assertEqual(len(self.made), 2)

    def test_expiry_eviction_and_clear(self):
        self.derive()
        frames_mod._live[self.KEY][0] -= frames_mod.LIVE_MAX_AGE + 1
        self.assertIsNone(self.derive())
        frames_mod._live[self.KEY][0] += frames_mod.LIVE_MAX_AGE + 1
        frames_mod.clear()
        self.assertEqual(frames_mod._derived, {})
        self.assertIsNone(self.derive())

    def test_warm_loop_eviction_drops_it(self):
        import time
        self.derive()
        frames_mod._live[self.KEY][2] = time.monotonic() - frames_mod.LIVE_WARM_FOR - 1
        clock = MagicMock(monotonic=time.monotonic, sleep=MagicMock(side_effect=[None, StopIteration]))
        with patch("cameras.frames.time", clock):
            with self.assertRaises(StopIteration):
                frames_mod._warm_loop(lambda key: b"x")
        self.assertNotIn(self.KEY, frames_mod._live)
        self.assertEqual(frames_mod._derived, {})

    def test_late_conversion_never_overwrites_a_newer_still(self):
        def slow(data):
            # The still is refreshed while this one converts.
            frames_mod._refresh(self.KEY, lambda key: b"two")
            return b"blur:" + data
        # Neither published nor served: it's a blur of a still that's gone.
        self.assertEqual(frames_mod.live_derive(self.KEY, 'blur', slow), (None, 'busy'))
        self.assertNotIn((self.KEY, 'blur'), frames_mod._derived)
        self.assertEqual(self.derive(), b"blur:two")

    def test_a_conversion_overtaken_by_a_clear_or_eviction_is_not_served(self):
        def cleared(data):
            frames_mod.live_clear()
            return b"blur:" + data
        self.assertEqual(frames_mod.live_derive(self.KEY, 'blur', cleared), (None, 'busy'))
        import time
        frames_mod._live[self.KEY] = [time.monotonic(), b"one", 0]

        def evicted(data):
            with frames_mod._live_lock:
                del frames_mod._live[self.KEY]
            return b"blur:" + data
        self.assertEqual(frames_mod.live_derive(self.KEY, 'blur', evicted), (None, 'busy'))
        self.assertEqual(frames_mod._derived, {})

    def test_a_still_that_expires_while_converting_is_not_served(self):
        """Freshness is checked again at publication (PR #122 review 2, item 2):
        the entry is the same still, but it aged past LIVE_MAX_AGE meanwhile."""
        import time
        frames_mod._live[self.KEY] = [time.monotonic(), b"one", 0, time.time()]

        def ages(data):
            with frames_mod._live_lock:
                frames_mod._live[self.KEY][0] -= frames_mod.LIVE_MAX_AGE + 1
            return b"blur:" + data
        self.assertEqual(frames_mod.live_derive(self.KEY, 'blur', ages), (None, 'missing'))
        self.assertEqual(frames_mod._derived, {})
        self.assertEqual(frames_mod._negative, {})
        self.assertEqual(frames_mod.live_derive(self.KEY, 'blur', self.make), (None, 'missing'))

    def test_window_is_checked_against_the_entry_served(self):
        import time
        now = time.time()
        frames_mod._live[self.KEY] = [time.monotonic(), b"old", 0, now - 3600]
        self.assertEqual(frames_mod.live_derive(self.KEY, 'blur', self.make, since=now - 60),
                         (None, 'window'))
        frames_mod._live[self.KEY] = [time.monotonic(), b"nowall", 0]  # fetch time unknown
        self.assertEqual(frames_mod.live_derive(self.KEY, 'blur', self.make, since=now - 60),
                         (None, 'window'))
        self.assertEqual(self.made, [])
        frames_mod._live[self.KEY] = [time.monotonic(), b"new", 0, now]
        self.assertEqual(frames_mod.live_derive(self.KEY, 'blur', self.make, since=now - 60),
                         (b"blur:new", 'ok'))

        # A refresh to an out-of-window entry while converting: not served.
        def swap(data):
            frames_mod._live[self.KEY] = [time.monotonic(), b"older", 0, now - 3600]
            return b"blur:" + data
        frames_mod.live_reset_derived()
        self.assertEqual(frames_mod.live_derive(self.KEY, 'blur', swap, since=now - 60),
                         (None, 'busy'))
        self.assertEqual(frames_mod.live_derive(self.KEY, 'blur', self.make, since=now - 60),
                         (None, 'window'))

    def test_failure_and_busy_are_none(self):
        import time

        def boom(data):
            raise OSError("bad jpeg")
        self.assertEqual(frames_mod.live_derive(self.KEY, 'blur', boom), (None, 'failed'))
        # A still that failed isn't converted again (it would fail the same way).
        self.assertEqual(frames_mod.live_derive(self.KEY, 'blur', self.make), (None, 'failed'))
        frames_mod._live[self.KEY] = [time.monotonic(), b"two", 0]
        self.assertIsNone(frames_mod.live_derived(self.KEY, 'blur', lambda d: b""))
        frames_mod._live[self.KEY] = [time.monotonic(), bytes(bytearray(b"one")), 0]
        # Both decode slots taken (history scrubs): busy, no wait, no conversion.
        for _ in range(frames_mod.DECODE_SLOTS):
            frames_mod._decode_slots.acquire()
        try:
            self.assertEqual(frames_mod.live_derive(self.KEY, 'blur', self.make), (None, 'busy'))
        finally:
            for _ in range(frames_mod.DECODE_SLOTS):
                frames_mod._decode_slots.release()
        self.assertEqual(self.made, [])
        self.assertEqual(self.derive(), b"blur:one")

    def test_oversized_output_is_a_failure(self):
        self.assertIsNone(frames_mod.live_derived(
            self.KEY, 'blur', lambda d: b"x" * (frames_mod.DERIVED_MAX_BYTES + 1)))
        self.assertNotIn((self.KEY, 'blur'), frames_mod._derived)

    def test_blurred_is_tiny_and_blurred(self):
        import io
        from PIL import Image
        out = frames_mod.blurred(_checker_jpeg())
        img = Image.open(io.BytesIO(out))
        self.assertEqual((img.format, img.width), ("JPEG", frames_mod.BLUR_W))
        self.assertLess(_detail(out), POPUP_POSTER_MAX_DETAIL)
        for bad in (b"", b"not a jpeg"):
            with self.assertRaises(Exception):
                frames_mod.blurred(bad)
        huge = io.BytesIO()
        Image.new('L', (1920, 1080)).save(huge, 'PNG')  # not JPEG
        with self.assertRaises(ValueError):
            frames_mod.blurred(huge.getvalue())

    def test_a_finished_conversion_is_published_before_the_slot_opens(self):
        # Whoever gets the slot next must find the result, not convert again.
        import threading

        real = frames_mod._decode_slots
        derive = self.derive
        seen = []

        class Hooked:
            fired = False

            def acquire(self, blocking=True, timeout=None):
                return real.acquire(blocking) if timeout is None else real.acquire(timeout=timeout)

            def release(self):
                real.release()
                if not Hooked.fired:
                    Hooked.fired = True
                    other = threading.Thread(target=lambda: seen.append(derive()))
                    other.start()
                    other.join()

        with patch("cameras.frames._decode_slots", Hooked()):
            self.assertEqual(self.derive(), b"blur:one")
        self.assertTrue(Hooked.fired)
        self.assertEqual(seen, [b"blur:one"])
        self.assertEqual(self.made, [b"one"])

    def test_parallel_requests_convert_once(self):
        import threading
        gate, started = threading.Event(), threading.Event()

        def slow(data):
            started.set()
            gate.wait(5)
            return self.make(data)

        results = []
        first = threading.Thread(
            target=lambda: results.append(frames_mod.live_derived(self.KEY, 'blur', slow)))
        first.start()
        self.assertTrue(started.wait(5))
        others = [threading.Thread(
            target=lambda: results.append(frames_mod.live_derived(self.KEY, 'blur', slow)))
            for _ in range(8)]
        for t in others:
            t.start()
        for t in others:
            t.join(5)
        gate.set()
        first.join(5)
        # The busy ones were black (None) rather than waiting or converting.
        self.assertEqual(sorted(results, key=bool), [None] * 8 + [b"blur:one"])
        self.assertEqual(self.made, [b"one"])
        self.assertEqual(self.derive(), b"blur:one")
        self.assertEqual(self.made, [b"one"])


class LiveWarmTests(SimpleTestCase):
    """Cold or expired pop-ups ask Protect for the still once, however many open."""

    def setUp(self):
        frames_mod.clear()
        self.addCleanup(frames_mod.clear)
        warmer = patch("cameras.frames._ensure_warmer")
        warmer.start()
        self.addCleanup(warmer.stop)

    def _wait_idle(self, key):
        import time
        for _ in range(250):
            with frames_mod._live_lock:
                if key not in frames_mod._live_busy:
                    return
            time.sleep(0.02)
        self.fail('fetch never finished')

    def test_parallel_cold_popups_fetch_once(self):
        import threading
        from cameras import views
        gate = threading.Event()
        calls = []

        def fetch(key):
            calls.append(key)
            gate.wait(5)
            return _checker_jpeg()

        with patch("cameras.views._fetch_live", side_effect=fetch):
            out = []
            threads = [threading.Thread(target=lambda: out.append(views._cached_poster("cam1")))
                       for _ in range(12)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(5)
            self.assertEqual(out, [None] * 12)  # cold: black at once, nobody waits
            gate.set()
            self._wait_idle(("cam1", views.POSTER_W))
        self.assertEqual(calls, [("cam1", views.POSTER_W)])
        # Warm now: the next pop-up gets the blur and fetches nothing.
        with patch("cameras.views._fetch_live") as again:
            self.assertTrue(views._cached_poster("cam1").startswith('data:image/jpeg;base64,'))
        again.assert_not_called()

    def test_expired_still_fetches_once(self):
        import threading
        import time
        from cameras import views
        key = ("cam1", views.POSTER_W)
        frames_mod._live[key] = [time.monotonic() - frames_mod.LIVE_MAX_AGE - 1, _checker_jpeg(), 0]
        gate = threading.Event()
        calls = []

        def fetch(k):
            calls.append(k)
            gate.wait(5)
            return None  # Protect failed: stays black, and the next pop-up may try again

        with patch("cameras.views._fetch_live", side_effect=fetch):
            for _ in range(6):
                self.assertIsNone(views._cached_poster("cam1"))
            gate.set()
            self._wait_idle(key)
            self.assertEqual(calls, [key])
            # Protect failed: backed off, the next pop-ups don't ask again...
            self.assertIsNone(views._cached_poster("cam1"))
            self.assertEqual(calls, [key])
            # ...until the backoff is over.
            frames_mod._backoff[key] = 0
            self.assertIsNone(views._cached_poster("cam1"))
            self._wait_idle(key)
        self.assertEqual(calls, [key, key])

    def test_a_failing_fetch_is_contained(self):
        from cameras import views
        with patch("cameras.views._fetch_live", side_effect=OSError("nvr down")):
            self.assertIsNone(views._cached_poster("cam1"))
            self._wait_idle(("cam1", views.POSTER_W))
        self.assertNotIn(("cam1", views.POSTER_W), frames_mod._live)

    def test_a_late_caller_does_not_fetch_again(self):
        # A pop-up that missed the cache, then stalled while another fetch
        # finished, finds the fresh still under the lock and starts nothing.
        import time
        key = ("cam1", 640)
        frames_mod._live[key] = [time.monotonic(), _checker_jpeg(), 0]
        fetch = MagicMock()
        frames_mod.live_warm(key, fetch)
        self.assertNotIn(key, frames_mod._live_busy)
        fetch.assert_not_called()


def _jpeg(w, h):
    import io
    from PIL import Image
    out = io.BytesIO()
    Image.new('L', (w, h), 128).save(out, 'JPEG', quality=50)
    return out.getvalue()


class BlurShapeTests(SimpleTestCase):
    """A still no camera would send is black, rejected before it's decoded (#109).
    A valid 1x60000 JPEG once asked for a 32x1,920,000 resize."""

    def test_extreme_shapes_are_black(self):
        import time
        from cameras import views
        key = ("cam1", views.POSTER_W)
        self.addCleanup(frames_mod.clear)
        stills = [_jpeg(w, h) for w, h in ((1, 60000), (60000, 1), (8193, 2100), (4001, 1000))]
        with patch("cameras.frames._ensure_warmer"), patch("cameras.views._fetch_live") as fetch, \
                patch("PIL.Image.Image.convert") as decode:
            for still in stills:
                frames_mod.clear()
                frames_mod._live[key] = [time.monotonic(), still, 0]
                self.assertIsNone(views._cached_poster("cam1"))
        decode.assert_not_called()
        fetch.assert_not_called()
        for w, h in ((1920, 1080), (1080, 1920), (4000, 1000)):
            self.assertTrue(frames_mod.blurred(_jpeg(w, h)), (w, h))

    def test_only_camera_sized_jpegs_are_decoded(self):
        """Protect stills are JPEG; anything else, or a JPEG over 16 MP, is
        black before it's decoded (other formats decode at full size)."""
        import io
        from PIL import Image
        png = io.BytesIO()
        Image.new('L', (1920, 1080), 128).save(png, 'PNG')
        big = _jpeg(8000, 2100)  # camera shaped, but 16.8 MP
        self.assertLessEqual(len(big), frames_mod.BLUR_MAX_BYTES)
        with patch("PIL.Image.Image.convert") as decode:
            for still in (png.getvalue(), big):
                with self.assertRaises(ValueError):
                    frames_mod.blurred(still)
        decode.assert_not_called()
        self.assertTrue(frames_mod.blurred(_jpeg(3840, 2160)))

from . import popups as popups_mod  # noqa: E402


class EventPopupConfigTests(TestCase):
    def test_matches_uses_domain_defaults(self):
        m = popups_mod.matches
        door = {"entity_id": "binary_sensor.door"}
        self.assertTrue(m(door, {"old": "off", "new": "on"}))
        self.assertFalse(m(door, {"old": "on", "new": "off"}))
        self.assertFalse(m(door, {"old": "unavailable", "new": "on"}))
        self.assertTrue(m({"entity_id": "binary_sensor.door", "to": "off"}, {"old": "on", "new": "off"}))
        lock = {"entity_id": "lock.front"}
        self.assertTrue(m(lock, {"old": "locked", "new": "unlocked"}))
        self.assertFalse(m(lock, {"old": "unlocked", "new": "locked"}))
        ring = {"entity_id": "event.doorbell"}
        self.assertTrue(m(ring, {"old": "2026-01-01T00:00:00", "new": "2026-01-01T00:01:00"}))
        self.assertTrue(m(ring, {"old": "unknown", "new": "2026-01-01T00:01:00"}))
        self.assertFalse(m(ring, {"old": "2026-01-01T00:01:00", "new": "unavailable"}))
        other = {"entity_id": "input_select.mode"}
        self.assertTrue(m(other, {"old": "a", "new": "b"}))
        self.assertFalse(m(other, {"old": "b", "new": "b"}))
        self.assertFalse(m(other, {"hook": 1}))

    def test_clean_drops_bad_parts(self):
        cfg = popups_mod.clean({"enabled": False, "cameras": {
            "cam1": {"kinds": ["person", "nope", "doorbell"], "triggers": [
                {"entity_id": "lock.front", "to": " unlocked "},
                {"entity_id": "lock.front", "to": "unlocked"},
                {"entity_id": "Bad Id"}, "x", {"entity_id": "event.ring", "to": ""}]},
            "cam2": {"kinds": [], "triggers": []},
            "cam3": "nope",
        }})
        self.assertEqual(cfg, {"enabled": False, "cameras": {"cam1": {
            "kinds": ["doorbell", "person"],
            "triggers": [{"entity_id": "lock.front", "to": "unlocked"}, {"entity_id": "event.ring"}]}}})
        self.assertEqual(popups_mod.clean("junk"), {"enabled": True, "cameras": {}})

    def test_clean_instances(self):
        cfg = popups_mod.clean({"cameras": {"cam1": {"kinds": [], "triggers": [
            {"entity_id": "lock.gate", "instance": "ha"},
            {"entity_id": "lock.gate"},
            {"entity_id": "lock.gate", "instance": "cabin"},
            {"entity_id": "lock.gate", "instance": "cabin"},
            {"entity_id": "lock.shed", "instance": "Bad-Id"},
            {"entity_id": "lock.shed", "instance": ""}]}}})
        self.assertEqual(cfg["cameras"]["cam1"]["triggers"], [
            {"entity_id": "lock.gate"}, {"entity_id": "lock.gate", "instance": "cabin"},
            {"entity_id": "lock.shed"}])

    def test_clean_keeps_only_non_default_sounds(self):
        cfg = popups_mod.clean({"cameras": {"cam1": {
            "kinds": ["doorbell", "person", "vehicle"],
            "sounds": {"doorbell": "ding-dong", "person": "none", "vehicle": "bogus", "animal": "kalimba"},
            "triggers": [{"entity_id": "lock.front", "sound": "westminster"},
                         {"entity_id": "event.ring", "sound": "knock-knock"},
                         {"entity_id": "binary_sensor.gate", "sound": "/x.mp3"}]}}})
        self.assertEqual(cfg["cameras"]["cam1"], {
            "kinds": ["doorbell", "person", "vehicle"], "sounds": {"person": "none"},
            "triggers": [{"entity_id": "lock.front", "sound": "westminster"},
                         {"entity_id": "event.ring"}, {"entity_id": "binary_sensor.gate"}]})

    def test_title_for(self):
        self.assertEqual(popups_mod.title_for({"entity_id": "lock.front", "new": "unlocked",
                                               "attributes": {"friendly_name": "Front lock"}}, "Cam"),
                         "Front lock unlocked")
        self.assertEqual(popups_mod.title_for({"entity_id": "event.ring", "new": "x"}, "Cam"), "Cam")


class PopupStoredConfigTests(TestCase):
    CAMS = [{"name": "Home", "cameras": [
        {"camera_id": "cam1", "name": "Front Door", "is_doorbell": True},
        {"camera_id": "cam2", "name": "Drive", "is_doorbell": False}]}]

    def setUp(self):
        from bdh_sdk import alerts, events
        from bdh_sdk.storage import app_state
        self.state = app_state("cameras")
        self.addCleanup(self.state.delete, popups_mod.STATE_KEY)
        self.events = events
        events.reset()
        self.pushed = []
        old = alerts._sender
        alerts.set_sender(self.pushed.append)
        self.addCleanup(alerts.set_sender, old)
        self.addCleanup(events.reset)
        self.addCleanup(popups_mod.stop)
        for target, kw in (
            ("cameras.config.popup_seconds", {"return_value": 45}),
            ("cameras.protect_api.get_protect_cameras", {"return_value": self.CAMS}),
            # Its database read runs in a worker thread, which can't see the test's transaction.
            ("cameras.popups.camera_admins_only", {"return_value": False}),
        ):
            p = patch(target, **kw)
            p.start()
            self.addCleanup(p.stop)

    def _drain(self):
        """Wait for every handler (and its worker-thread push). A timeout says
        what was blocking, rather than surfacing as a missing pop-up."""
        if not self.events.flush(5):
            import sys
            import traceback
            stacks = "\n".join(f"--- {t.name}\n" + "".join(traceback.format_stack(sys._current_frames()[t.ident]))
                               for t in threading.enumerate() if t.ident in sys._current_frames())
            self.fail(f"events didn't drain in 5 s; pushed={self.pushed}\n{stacks}")

    def test_doorbells_ring_until_saved(self):
        self.assertEqual(popups_mod.camera_kinds("cam1"), ["doorbell"])
        self.assertEqual(popups_mod.current(), {"enabled": True, "cameras": {"cam1": {
            "kinds": ["doorbell"], "triggers": []}}})
        popups_mod.start()
        self.events.publish("ha/state/binary_sensor.front_door", {"old": "off", "new": "on"})
        self._drain()
        self.assertEqual(self.pushed, [])

    def test_saved_triggers_pop_up_their_camera(self):
        popups_mod.start()
        popups_mod.save({"cameras": {
            "cam2": {"kinds": ["vehicle"], "sounds": {"vehicle": "kalimba"},
                     "triggers": [{"entity_id": "lock.gate"}, {"entity_id": "lock.shed", "sound": "none"}]}}})
        self.assertEqual(popups_mod.camera_kinds("cam2"), ["vehicle"])
        self.assertEqual(popups_mod.camera_kinds("cam1"), [])
        self.assertEqual(popups_mod.camera_sound("cam2", "vehicle"), "kalimba")
        self.assertEqual(popups_mod.camera_sound("cam1", "person"), "notify")
        self.events.publish("ha/state/lock.gate", {"entity_id": "lock.gate", "old": "locked", "new": "unlocked",
                                                   "attributes": {"friendly_name": "Gate"}})
        self.events.publish("ha/state/lock.gate", {"entity_id": "lock.gate", "old": "unlocked", "new": "locked"})
        self.events.publish("ha/state/lock.shed", {"entity_id": "lock.shed", "old": "locked", "new": "unlocked",
                                                   "attributes": {"friendly_name": "Shed"}})
        self._drain()
        self.assertEqual([(a.as_dict()["key"], a.as_dict()["title"], a.as_dict()["sound"]) for a in self.pushed],
                         [("doorbell:cam2", "Gate unlocked", "knock-knock"),
                          ("doorbell:cam2", "Shed unlocked", "none")])

    def test_trigger_on_other_instance(self):
        popups_mod.start()
        popups_mod.save({"cameras": {"cam2": {"kinds": [], "triggers": [
            {"entity_id": "lock.gate", "instance": "cabin"}]}}})
        self.events.publish("ha/state/lock.gate", {"entity_id": "lock.gate", "old": "locked", "new": "unlocked"})
        self.events.publish("cabin/state/lock.gate", {"entity_id": "lock.gate", "old": "locked",
                                                      "new": "unlocked", "attributes": {"friendly_name": "Gate"}})
        self._drain()
        self.assertEqual([a.as_dict()["title"] for a in self.pushed], ["Gate unlocked"])

    def test_master_switch_off(self):
        popups_mod.start()
        popups_mod.save({"enabled": False, "cameras": {
            "cam2": {"kinds": ["vehicle"], "triggers": [{"entity_id": "lock.gate"}]}}})
        self.assertEqual(popups_mod.camera_kinds("cam2"), [])
        self.events.publish("ha/state/lock.gate", {"old": "locked", "new": "unlocked"})
        self._drain()
        self.assertEqual(self.pushed, [])


class PopupStartRetryTests(unittest.TestCase):
    """Settings are read from the hub, which may still be starting: pop-ups
    must keep trying rather than give up until the next settings save."""

    TARGET = ("ha/state/binary_sensor.front_door", {"trigger": {"entity_id": "binary_sensor.front_door"},
                                                    "camera_id": "cam1"})

    def setUp(self):
        from bdh_sdk import events
        events.reset()
        self.addCleanup(events.reset)
        self.addCleanup(popups_mod.stop)
        p = patch.object(popups_mod, "RETRY_FIRST", 0.01)
        p.start()
        self.addCleanup(p.stop)

    def wait_for(self, check, timeout=3.0):
        import time
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if check():
                return True
            time.sleep(0.01)
        return False

    def test_retries_until_settings_readable(self):
        from bdh_sdk import events
        reads = [RuntimeError("hub starting"), RuntimeError("hub starting"), [self.TARGET]]
        with patch.object(popups_mod, "_targets", side_effect=reads) as targets, \
                self.assertLogs("cameras.popups", "WARNING"):
            popups_mod.start()
            self.assertTrue(self.wait_for(lambda: popups_mod._subscriptions))
        self.assertEqual(targets.call_count, 3)
        self.assertIn("ha/state/binary_sensor.front_door", events.patterns())

    def test_stop_cancels_retry(self):
        with patch.object(popups_mod, "_targets", side_effect=RuntimeError("down")) as targets, \
                self.assertLogs("cameras.popups", "ERROR"):
            popups_mod.start()
            popups_mod.stop()
            import time
            time.sleep(0.1)
        self.assertEqual(targets.call_count, 1)

    def test_reload_supersedes_retry(self):
        reads = [RuntimeError("hub starting"), [self.TARGET], [self.TARGET]]
        with patch.object(popups_mod, "_targets", side_effect=reads) as targets, \
                self.assertLogs("cameras.popups", "ERROR"):
            popups_mod.start()
            popups_mod.reload()  # e.g. a settings save before the retry fires
            import time
            time.sleep(0.1)
        self.assertEqual(targets.call_count, 2)
        self.assertEqual(len(popups_mod._subscriptions), 1)


class PopupSettingsViewTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        from bdh_sdk.storage import app_state
        cache.clear()
        self.addCleanup(cache.clear)
        self.addCleanup(app_state("cameras").delete, popups_mod.STATE_KEY)
        self.addCleanup(popups_mod.stop)
        self.is_admin = False
        for target, kw in (
            ("cameras.policy.is_admin", {"side_effect": lambda request: self.is_admin}),
            ("cameras.views.get_protect_cameras", {"return_value": PopupStoredConfigTests.CAMS}),
            ("cameras.protect_api.get_protect_cameras", {"return_value": PopupStoredConfigTests.CAMS}),
        ):
            p = patch(target, **kw)
            p.start()
            self.addCleanup(p.stop)

    def test_admins_only(self):
        self.assertEqual(self.client.get("/cameras/settings/popups/").status_code, 404)
        self.assertEqual(self.client.get("/cameras/settings/popups/entities/").status_code, 404)
        self.assertEqual(self.client.post("/cameras/settings/popups/", "{}",
                                          content_type="application/json").status_code, 404)

    def test_page_and_save(self):
        self.is_admin = True
        resp = self.client.get("/cameras/settings/popups/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'id="cp-data"')
        self.assertContains(resp, "Front Door")
        resp = self.client.post("/cameras/settings/popups/", json.dumps({"cameras": {
            "cam1": {"kinds": ["person"], "triggers": [{"entity_id": "event.ring"}]}}}),
            content_type="application/json")
        self.assertEqual(resp.status_code, 200)
        saved = {"enabled": True, "cameras": {"cam1": {"kinds": ["person"], "triggers": [{"entity_id": "event.ring"}]}}}
        self.assertEqual(resp.json(), saved)
        self.assertEqual(popups_mod.stored(), saved)
        self.assertEqual(self.client.post("/cameras/settings/popups/", "{nope",
                                          content_type="application/json").status_code, 400)

    def test_entities(self):
        self.is_admin = True
        states = [
            {"entity_id": "binary_sensor.front_door", "state": "off",
             "attributes": {"friendly_name": "Front Door", "device_class": "door"}},
            {"entity_id": "binary_sensor.front_door_motion", "state": "off",
             "attributes": {"friendly_name": "Front Door Motion", "device_class": "motion"}},
            {"entity_id": "sensor.front_door_battery", "state": "90",
             "attributes": {"friendly_name": "Front Door Battery"}},
            {"entity_id": "sensor.temp", "state": "20", "attributes": {}},
        ]
        registry = {
            "entities": [
                {"entity_id": "binary_sensor.front_door", "device_id": "d1", "area_id": None},
                {"entity_id": "binary_sensor.front_door_motion", "device_id": "d1", "area_id": "porch"},
                {"entity_id": "sensor.front_door_battery", "device_id": "d1", "entity_category": "diagnostic"},
                {"entity_id": "sensor.temp", "device_id": "gone", "area_id": "kitchen", "hidden_by": "user"}],
            "areas": [{"area_id": "hall", "name": "Hall"}, {"area_id": "kitchen", "name": "Kitchen"},
                      {"area_id": "porch", "name": "Porch"}],
            "devices": [
                {"id": "d1", "area_id": "hall", "name": "Front door", "name_by_user": None, "manufacturer": "Ring"},
                {"id": "unused", "name": "Unused"}, {"id": "gone", "name": "Gone", "disabled_by": "user"}],
        }
        with patch("bdh_sdk.ha.get_all_states", return_value=states), \
                patch("bdh_sdk.ha.get_registry", return_value=registry):
            data = self.client.get("/cameras/settings/popups/entities/").json()
        door = {"domain": "binary_sensor", "device": "d1", "category": "", "useful": True, "suggest": True,
                "instance": "ha"}
        self.assertEqual(data["entities"], [
            {"id": "binary_sensor.front_door", "name": "Front Door", "short": "Front Door", "area": "Hall",
             "state": "off", "device_class": "door", **door},
            {"id": "sensor.front_door_battery", "name": "Front Door Battery", "short": "Battery", "area": "Hall",
             "state": "90", "domain": "sensor", "device_class": "", "device": "d1", "category": "diagnostic",
             "useful": False, "suggest": False, "instance": "ha"},
            {"id": "binary_sensor.front_door_motion", "name": "Front Door Motion", "short": "Motion",
             "area": "Porch", "state": "off", "device_class": "motion", **door},
            {"id": "sensor.temp", "name": "sensor.temp", "short": "sensor.temp", "area": "Kitchen", "state": "20",
             "domain": "sensor", "device_class": "", "device": "", "category": "hidden", "useful": False,
             "suggest": False, "instance": "ha"},
        ])
        self.assertEqual(data["devices"], [{"id": "d1", "name": "Front door", "maker": "Ring", "area": "Hall",
                                            "instance": "ha"}])
        self.assertEqual(data["instances"], [{"id": "ha", "name": "Home Assistant", "site": "", "default": True}])

    def test_entities_several_instances(self):
        from bdh_sdk import ha
        self.is_admin = True
        insts = [{"id": "ha", "name": "Home", "site": "Mercer Island", "default": True},
                 {"id": "cabin", "name": "Cabin", "site": "Sun Peaks", "default": False},
                 {"id": "barn", "name": "Barn", "site": "", "default": False}]

        def states(instance=None):
            if instance == "barn":
                raise ha.HAError("down")
            return [{"entity_id": "lock.gate", "state": "locked",
                     "attributes": {"friendly_name": (instance or "home") + " gate"}}]

        def registry(instance=None):
            # An older hub: no "areas".
            return {"entities": [{"entity_id": "lock.gate", "device_id": "g"}],
                    "devices": [{"id": "g", "name": "Gate " + (instance or "home")}]}

        with patch("bdh_sdk.ha.instances", return_value=insts), \
                patch("bdh_sdk.ha.get_all_states", side_effect=states) as gs, \
                patch("bdh_sdk.ha.get_registry", side_effect=registry), \
                self.assertLogs("cameras.views", "WARNING"):
            data = self.client.get("/cameras/settings/popups/entities/").json()
        # The default instance is asked without ``instance`` (older hubs).
        self.assertEqual(gs.call_args_list[0], call())
        self.assertEqual([i["id"] for i in data["instances"]], ["ha", "cabin"])
        self.assertEqual([(e["instance"], e["id"], e["name"]) for e in data["entities"]],
                         [("ha", "lock.gate", "home gate"), ("cabin", "lock.gate", "cabin gate")])
        self.assertEqual([(d["instance"], d["name"]) for d in data["devices"]],
                         [("ha", "Gate home"), ("cabin", "Gate cabin")])

    def test_entities_ha_down(self):
        from bdh_sdk import ha
        self.is_admin = True
        with patch("bdh_sdk.ha.get_all_states", side_effect=ha.HAError("down")), \
                self.assertLogs("cameras.views", "WARNING"):
            self.assertEqual(self.client.get("/cameras/settings/popups/entities/").status_code, 503)


def _det_cam(camera_id, enabled, supported=None, doorbell=False):
    return {"camera_id": camera_id, "name": camera_id.title(), "is_doorbell": doorbell,
            "detections": {"enabled": enabled, "supported": supported or enabled}}


class DetectionTests(TestCase):
    def setUp(self):
        from bdh_sdk.storage import app_state
        self.state = app_state("cameras")
        for key in (_config_mod.SETTINGS_KEY, _config_mod.DETECTIONS_KEY, popups_mod.STATE_KEY):
            self.addCleanup(self.state.delete, key)

    def test_protect_kinds_objects_and_audio(self):
        self.assertEqual(_config_mod.protect_kinds(["alrmSpeak", "face", "smoke_cmonx", "nope", "car"]),
                         ["person", "vehicle", "smoke", "co", "speaking"])
        self.assertEqual(ev_mod.kinds_for("smartAudioDetect", ["alrmBabyCry"]), ["baby"])

    def test_camera_detections(self):
        from .protect_api import _detections
        cam = {"featureFlags": {"smartDetectTypes": ["person", "vehicle"], "smartDetectAudioTypes": ["alrmSmoke"]},
               "smartDetectSettings": {"objectTypes": ["person"], "audioTypes": []}}
        self.assertEqual(_detections(cam, True), {"supported": ["doorbell", "person", "vehicle", "motion", "smoke"],
                                                  "enabled": ["doorbell", "person", "motion"]})
        self.assertEqual(_detections({}, False), {"supported": ["motion"], "enabled": ["motion"]})

    def test_remember_detections(self):
        _config_mod.remember_detections("1", [_det_cam("a", ["person"]), {"camera_id": "b"}])
        self.assertEqual(_config_mod.known_detections(), {"1": [
            {"id": "a", "name": "A", "doorbell": False, "enabled": ["person"], "supported": ["person"]}]})

    def test_settings_fall_back_to_old_flat_settings(self):
        with patch("cameras.config.app_setting", side_effect=lambda app, key, default, **kw: {
                "show_animal": True, "show_person": False, "keep_open": False,
                "video_transport": "udp", "popup_seconds": 5}.get(key, default)):
            self.assertEqual(_config_mod.enabled_event_kinds(), ["doorbell", "vehicle", "package", "animal"])
            self.assertFalse(_config_mod.keep_open())
            self.assertEqual(_config_mod.video_transport(), "udp")
            self.assertEqual(_config_mod.popup_seconds(), 10)
            _config_mod.save_settings(events=["co", "person"], keep_open=True, video_transport="tcp")
            self.state.set(popups_mod.STATE_KEY, {"seconds": 90})
            self.assertEqual(_config_mod.enabled_event_kinds(), ["person", "co"])
            self.assertTrue(_config_mod.keep_open())
            self.assertEqual(_config_mod.video_mode(), "webrtc/tcp")
            self.assertEqual(_config_mod.popup_seconds(), 90)

    def test_popup_seconds_clamped(self):
        self.assertEqual(popups_mod.clean({"seconds": 5000})["seconds"], 600)
        self.assertEqual(popups_mod.clean({"seconds": "20"})["seconds"], 20)
        self.assertNotIn("seconds", popups_mod.clean({"seconds": "x"}))

    def test_unreachable_nvr_uses_last_known_detections(self):
        from .views import _detection_sites
        _config_mod.remember_detections("1", [_det_cam("a", ["person", "motion"])])
        sites = [{"id": "1", "name": "Home", "ok": False, "cameras": []},
                 {"id": "2", "name": "Cabin", "ok": True, "cameras": [_det_cam("b", ["vehicle"])]},
                 {"id": "3", "name": "Barn", "ok": True, "cameras": [{"camera_id": "c", "is_doorbell": True}]}]
        with patch("cameras.views.get_protect_cameras", return_value=sites):
            out = _detection_sites()
        self.assertEqual([(s["id"], s["stale"], [(c["id"], c["enabled"]) for c in s["cameras"]]) for s in out],
                         [("1", True, [("a", ["person", "motion"])]),
                          ("2", False, [("b", ["vehicle"])]),
                          ("3", True, [("c", ["doorbell", "motion"])])])


class MainSettingsViewTests(TestCase):
    URL = "/cameras/settings/"
    SITES = [{"id": "1", "name": "Home", "ok": True, "cameras": [
        _det_cam("front", ["doorbell", "person", "motion"], doorbell=True), _det_cam("drive", ["vehicle", "motion"])]}]

    def setUp(self):
        from bdh_sdk.storage import app_state
        self.state = app_state("cameras")
        for key in (_config_mod.SETTINGS_KEY, _config_mod.DETECTIONS_KEY, popups_mod.STATE_KEY):
            self.addCleanup(self.state.delete, key)
        self.is_admin = True
        self.nvrs = [{"id": "1", "name": "Home", "host": "10.0.0.1", "username": "",
                      "has_api_key": True, "has_password": False}]
        for target, kw in (
            ("cameras.policy.is_admin", {"side_effect": lambda request: self.is_admin}),
            ("cameras.views._nvr_rows", {"side_effect": lambda: [dict(n) for n in self.nvrs]}),
            ("cameras.views.get_protect_cameras", {"return_value": self.SITES}),
            ("cameras.protect_api.get_protect_cameras", {"return_value": self.SITES}),
        ):
            p = patch(target, **kw)
            p.start()
            self.addCleanup(p.stop)

    def page(self):
        resp = self.client.get(self.URL)
        self.assertEqual(resp.status_code, 200)
        return resp.context["page"]

    def post(self, body):
        return self.client.post(self.URL, json.dumps(body), content_type="application/json")

    def test_admins_only(self):
        self.is_admin = False
        self.assertEqual(self.client.get(self.URL).status_code, 404)
        self.assertEqual(self.post({"keep_open": False}).status_code, 404)

    def test_kinds_come_from_the_nvr(self):
        page = self.page()
        self.assertEqual([(k["id"], k["cameras"]) for k in page["kinds"]],
                         [("doorbell", 1), ("person", 1), ("vehicle", 1), ("motion", 2)])
        self.assertEqual((page["nvrs"][0]["cameras"], page["nvrs"][0]["ok"]), (2, True))
        self.assertEqual(page["popups"], {"enabled": True, "cameras": 1, "seconds": 60})

    def test_no_nvr(self):
        self.nvrs = []
        page = self.page()
        self.assertEqual((page["nvrs"], page["kinds"]), ([], []))
        self.assertContains(self.client.get(self.URL), "Needs an NVR")

    def test_save_keeps_picks_not_on_the_page(self):
        _config_mod.save_settings(events=["person", "smoke"])
        resp = self.post({"events": ["vehicle"], "shown": ["doorbell", "person", "vehicle", "motion"]})
        self.assertEqual(resp.json()["events"], ["vehicle", "smoke"])
        self.assertEqual(self.post({"keep_open": False, "video_transport": "udp"}).status_code, 200)
        self.assertEqual((_config_mod.keep_open(), _config_mod.video_transport(),
                          _config_mod.enabled_event_kinds()), (False, "udp", ["vehicle", "smoke"]))

    def test_save_rejects_junk(self):
        self.assertEqual(self.client.post(self.URL, "{nope", content_type="application/json").status_code, 400)
        self.assertEqual(self.post({"video_transport": "carrier-pigeon", "keep_open": "yes"}).status_code, 400)
        self.assertEqual(_config_mod.settings(), {})

    def test_echo_cancellation_comes_from_the_companion(self):
        """The aec URL is the supervisor's companion, not a setting."""
        self.assertEqual(self.post({"aec_url": "http://evil:1"}).status_code, 400)
        self.assertNotIn("aec_url", self.page())
        with patch.dict(os.environ, {"BDH_AEC_URL": "http://127.0.0.1:12200/"}):
            self.assertEqual(_config_mod.aec_url(), "http://127.0.0.1:12200")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BDH_AEC_URL", None)
            self.assertEqual(_config_mod.aec_url(), "")


# --- In the app container: everything goes through the hub broker ---


class RuntimeStartTests(unittest.TestCase):
    def test_container_starts_workers(self):
        with patch.dict("os.environ", {}, clear=False) as env:
            env.pop("BDH_CAMERAS_EVENTS", None)
            self.assertTrue(ev_mod.should_start(
                ["/usr/local/lib/python3.13/site-packages/bdh_sdk/runtime/__main__.py"]))
            self.assertFalse(ev_mod.should_start(
                ["/usr/local/lib/python3.13/site-packages/bdh_sdk/runtime/manage.py", "import_app_data"]))
            self.assertFalse(ev_mod.should_start(["/x/other/__main__.py", "migrate"]))

    def test_tables_ready(self):
        self.assertTrue(ev_mod.tables_ready())


class BrokerTests(TestCase):
    """The app with ``bdh_sdk.rpc`` pointed at a fake hub broker."""

    def setUp(self):
        from bdh_sdk import alerts, settings, storage
        from bdh_sdk.testing import FakeBroker

        saved = (settings._store, storage._backend, alerts._sender, alerts._dismisser)

        def restore():
            settings.set_store(saved[0])
            storage.set_state_backend(saved[1])
            alerts.set_sender(saved[2], saved[3])
        self.broker = FakeBroker(grants=("settings.*", "state.*", "alerts.*", "events.*", "secrets.*",
                                         "ha.get_all_states"), install=True, app_id="cameras")
        self.broker.start()
        self.addCleanup(restore)
        self.addCleanup(self.broker.stop)
        django_cache.clear()
        self.addCleanup(django_cache.clear)
        self.addCleanup(popups_mod.stop)

    def test_nvrs_from_state(self):
        from . import config
        self.broker.state[("cameras", "nvrs")] = [
            {"id": "2", "host": "10.0.0.2", "name": "Shop", "username": "viewer"},
            {"id": "3", "host": "10.0.0.3", "name": "Barn", "username": ""},  # no key: listed, but not a site
            {"id": "4", "host": ""}]
        self.broker.secrets.update({("cameras", "protect_api_key_2"): "k",
                                    ("cameras", "protect_password_2"): "pw"})
        config.forget_sites()
        self.addCleanup(config.forget_sites)
        with patch.object(config, "protect_sites", _real_protect_sites):
            self.assertEqual(config.protect_sites(), [
                {"id": "2", "host": "10.0.0.2", "api_key": "k", "name": "Shop",
                 "username": "viewer", "password": "pw",
                 "access_host": "", "access_token": "", "access_pin": "", "door_map": {}}])
            self.assertEqual([n["id"] for n in config.nvrs()], ["2", "3"])
            # Cached: no more secret reads within the minute.
            reads = len(self.broker.ops("secrets.get"))
            config.protect_sites()
            self.assertEqual(len(self.broker.ops("secrets.get")), reads)

    def _nvr_admin(self):
        from . import config
        config.forget_sites()
        self.addCleanup(config.forget_sites)
        for p in (patch.object(config, "protect_sites", _real_protect_sites),
                  patch("cameras.policy.is_admin", return_value=True),
                  patch("cameras.events.restart")):
            p.start()
            self.addCleanup(p.stop)
        self.broker.state[("cameras", "nvrs")] = []

    def _post(self, what, body):
        return self.client.post(f"/cameras/settings/nvrs/{what}/", json.dumps(body),
                                content_type="application/json")

    def test_nvr_pages_admin_only(self):
        self.assertEqual(self.client.get("/cameras/settings/nvrs/").status_code, 404)
        for what in ("save", "remove", "test", "access-test"):
            self.assertEqual(self._post(what, {}).status_code, 404)

    def test_nvr_add_edit_remove(self):
        self._nvr_admin()
        resp = self._post("save", {"name": "Home", "host": "https://10.0.0.1/protect", "api_key": "sekrit-key-1"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["nvrs"], [{"id": "1", "name": "Home", "host": "10.0.0.1", "username": "",
                                                "has_api_key": True, "has_password": False,
                                                "access_host": "", "has_access_token": False, "door_map": {}}])
        self.assertEqual(self.broker.secrets[("cameras", "protect_api_key_1")], "sekrit-key-1")

        # A blank key keeps the saved one; an account needs a password.
        resp = self._post("save", {"id": "1", "name": "Home", "host": "10.0.0.1", "username": "view"})
        self.assertEqual((resp.status_code, resp.json()["field"]), (400, "password"))
        resp = self._post("save", {"id": "1", "name": "House", "host": "10.0.0.1",
                                   "username": "view", "password": "pw"})
        self.assertEqual(resp.json()["nvrs"][0]["has_password"], True)
        self.assertEqual(self.broker.secrets[("cameras", "protect_api_key_1")], "sekrit-key-1")
        self.assertEqual(self.broker.secrets[("cameras", "protect_password_1")], "pw")
        # Dropping the account forgets its password.
        self._post("save", {"id": "1", "name": "House", "host": "10.0.0.1"})
        self.assertNotIn(("cameras", "protect_password_1"), self.broker.secrets)

        page = self.client.get("/cameras/settings/nvrs/")
        self.assertContains(page, "House")
        self.assertNotContains(page, "sekrit-key-1")

        resp = self._post("remove", {"id": "1"})
        self.assertEqual(resp.json()["nvrs"], [])
        self.assertNotIn(("cameras", "protect_api_key_1"), self.broker.secrets)
        self.assertEqual(self._post("remove", {"id": "1"}).status_code, 404)

    def test_nvr_save_rejects(self):
        self._nvr_admin()
        self._post("save", {"name": "Home", "host": "10.0.0.1", "api_key": "k"})
        for body, field in (
            ({"host": "10.0.0.2", "api_key": "k"}, "name"),
            ({"name": "Shop", "host": "not a host!", "api_key": "k"}, "host"),
            ({"name": "Shop", "host": "10.0.0.2"}, "api_key"),
            ({"name": "Shop", "host": "10.0.0.1", "api_key": "k"}, "host"),
            ({"name": "home", "host": "10.0.0.2", "api_key": "k"}, "name"),
        ):
            resp = self._post("save", body)
            self.assertEqual((resp.status_code, resp.json().get("field")), (400, field), body)
        self.assertEqual(self._post("save", {"id": "9", "name": "X", "host": "10.0.0.9"}).status_code, 404)

    def test_nvr_test(self):
        self._nvr_admin()
        self._post("save", {"name": "Home", "host": "10.0.0.1", "api_key": "saved"})

        def answer(status, data):
            resp = MagicMock(status_code=status, ok=status < 400)
            resp.json.return_value = data
            return resp

        with patch("cameras.protect_api._request", return_value=answer(200, [{}, {}])) as req:
            self.assertEqual(self._post("test", {"id": "1", "host": "10.0.0.1"}).json(),
                             {"ok": True, "cameras": 2})
            self.assertEqual(req.call_args.kwargs["headers"], {"X-API-KEY": "saved"})
        with patch("cameras.protect_api._request", return_value=answer(401, {})):
            self.assertEqual(self._post("test", {"host": "10.0.0.1", "api_key": "bad"}).json()["field"], "api_key")
        with patch("cameras.protect_api._request", return_value=answer(200, {"not": "cameras"})):
            self.assertFalse(self._post("test", {"host": "10.0.0.1", "api_key": "k"}).json()["ok"])
        with patch("cameras.protect_api._request", return_value=answer(200, [])), \
                patch("cameras.views._test_login", return_value=False):
            body = self._post("test", {"host": "10.0.0.1", "api_key": "k", "username": "u", "password": "p"}).json()
            self.assertEqual((body["ok"], body["field"]), (False, "password"))

    PIN = "ab" * 32

    def test_nvr_door_unlock_settings(self):
        """Door unlock is optional; a token needs the Access console's host,
        a blank token keeps the saved one, and turning it off forgets it all."""
        from . import config
        self._nvr_admin()
        self._post("save", {"name": "Home", "host": "10.0.0.5", "api_key": "k"})
        self.assertNotIn(("cameras", "access_token_1"), self.broker.secrets)
        self.assertEqual(config.protect_sites()[0]["door_map"], {})

        resp = self._post("save", {"id": "1", "name": "Home", "host": "10.0.0.5", "access_token": "tok"})
        self.assertEqual((resp.status_code, resp.json()["field"]), (400, "access_host"))
        resp = self._post("save", {"id": "1", "name": "Home", "host": "10.0.0.5", "access_host": "10.0.0.1"})
        self.assertEqual((resp.status_code, resp.json()["field"]), (400, "access_token"))

        door_map = {"cam1": {"id": "d1", "name": "Front Door"}, "bad": "junk"}
        with patch("cameras.views.access_api.fetch_pin", return_value=self.PIN) as fetch:
            resp = self._post("save", {"id": "1", "name": "Home", "host": "10.0.0.5", "access_host": "10.0.0.1",
                                       "access_token": "tok", "door_map": door_map})
        self.assertEqual(resp.status_code, 200, resp.content)
        fetch.assert_called_once_with("10.0.0.1")
        row = resp.json()["nvrs"][0]
        self.assertEqual((row["access_host"], row["has_access_token"], row["door_map"]),
                         ("10.0.0.1", True, {"cam1": {"id": "d1", "name": "Front Door"}}))
        self.assertNotIn('"tok"', resp.content.decode())
        self.assertEqual(self.broker.secrets[("cameras", "access_token_1")], "tok")
        site = config.protect_sites()[0]
        self.assertEqual((site["access_host"], site["access_token"], site["access_pin"], site["door_map"]),
                         ("10.0.0.1", "tok", self.PIN, {"cam1": {"id": "d1", "name": "Front Door"}}))

        # A blank token keeps the saved one and the pinned certificate; no door_map keeps the map.
        with patch("cameras.views.access_api.fetch_pin") as fetch:
            resp = self._post("save", {"id": "1", "name": "House", "host": "10.0.0.5", "access_host": "10.0.0.1"})
        self.assertEqual(resp.status_code, 200)
        fetch.assert_not_called()
        self.assertEqual(self.broker.secrets[("cameras", "access_token_1")], "tok")
        self.assertEqual(config.nvrs()[0]["door_map"], {"cam1": {"id": "d1", "name": "Front Door"}})
        # Clearing the host while a token is saved is a mistake, not a removal.
        resp = self._post("save", {"id": "1", "name": "House", "host": "10.0.0.5", "access_host": ""})
        self.assertEqual((resp.status_code, resp.json()["field"]), (400, "access_host"))

        resp = self._post("save", {"id": "1", "name": "House", "host": "10.0.0.5", "access_remove": True})
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn(("cameras", "access_token_1"), self.broker.secrets)
        self.assertEqual({k for k in config.nvrs()[0] if k.startswith("access") or k == "door_map"}, set())
        self.assertEqual(config.protect_sites()[0]["access_host"], "")

    def test_nvr_save_access_unreachable(self):
        from . import access_api
        self._nvr_admin()
        with patch("cameras.views.access_api.fetch_pin", side_effect=access_api.AccessError("unreachable")):
            resp = self._post("save", {"name": "Home", "host": "10.0.0.5", "api_key": "k",
                                       "access_host": "10.0.0.1", "access_token": "tok"})
        self.assertEqual((resp.status_code, resp.json()["field"]), (400, "access_host"))
        self.assertNotIn(("cameras", "access_token_1"), self.broker.secrets)

    def test_nvr_remove_forgets_access_token(self):
        self._nvr_admin()
        with patch("cameras.views.access_api.fetch_pin", return_value=self.PIN):
            self._post("save", {"name": "Home", "host": "10.0.0.5", "api_key": "k",
                                "access_host": "10.0.0.1", "access_token": "tok"})
        self.assertIn(("cameras", "access_token_1"), self.broker.secrets)
        self._post("remove", {"id": "1"})
        self.assertNotIn(("cameras", "access_token_1"), self.broker.secrets)

    def test_nvr_access_test(self):
        from . import access_api, config
        self._nvr_admin()
        doors = [{"id": "d1", "name": "Front Door"}]
        with patch("cameras.views.access_api.fetch_pin", return_value=self.PIN), \
                patch("cameras.views.access_api.list_doors", return_value=doors) as listed:
            body = self._post("access-test", {"access_host": "https://10.0.0.1:12445/", "access_token": "tok"}).json()
        self.assertEqual((body["ok"], body["doors"]), (True, doors))
        listed.assert_called_once_with("10.0.0.1:12445", "tok", self.PIN)

        # The tested certificate is the one saved, without fetching it again.
        with patch("cameras.views.access_api.fetch_pin", return_value=self.PIN), \
                patch("cameras.views.access_api.list_doors", return_value=doors):
            self._post("access-test", {"access_host": "10.0.0.1", "access_token": "tok"})
        with patch("cameras.views.access_api.fetch_pin", side_effect=AssertionError("refetched")):
            resp = self._post("save", {"name": "Home", "host": "10.0.0.5", "api_key": "k",
                                       "access_host": "10.0.0.1", "access_token": "tok"})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(config.nvrs()[0]["access_pin"], self.PIN)

        # A saved NVR tests with its saved token.
        with patch("cameras.views.access_api.fetch_pin", return_value=self.PIN), \
                patch("cameras.views.access_api.list_doors", return_value=doors) as listed:
            self._post("access-test", {"id": "1", "access_host": "10.0.0.1"})
        self.assertEqual(listed.call_args.args[1], "tok")

        for err, field in (("unauthorized", "access_token"), ("unreachable", "access_host"),
                           ("bad_response", "access_host")):
            with patch("cameras.views.access_api.fetch_pin", return_value=self.PIN), \
                    patch("cameras.views.access_api.list_doors", side_effect=access_api.AccessError(err)):
                body = self._post("access-test", {"access_host": "10.0.0.1", "access_token": "bad"}).json()
            self.assertEqual((body["ok"], body["field"]), (False, field), err)
        self.assertEqual(self._post("access-test", {"access_host": "", "access_token": "t"}).json()["field"],
                         "access_host")
        self.assertEqual(self._post("access-test", {"access_host": "10.0.0.9"}).json()["field"], "access_token")

    def test_go2rtc_companion_wins(self):
        from . import config
        with patch.dict("os.environ", {"BDH_GO2RTC_URL": "http://127.0.0.1:11903"}):
            self.assertEqual(config.go2rtc_url(), "http://127.0.0.1:11903")

    def test_entity_picker_groups_devices_with_manifest_grants(self):
        """With only the manifest's permissions (as on a real hub), both instances' entities
        come back grouped under their devices and areas."""
        from bdh_sdk.testing import FakeBroker
        from .plugin import spec

        self.broker.stop()
        broker = FakeBroker.for_plugin(spec, install=True)
        broker.start()
        self.addCleanup(broker.stop)
        broker.instances = [{"id": "ha", "name": "Home", "site": "Mercer Island", "default": True},
                            {"id": "ha_bdl", "name": "Lodge", "site": "Sun Peaks", "default": False}]
        for inst, label in (("ha", "Front"), ("ha_bdl", "Lodge")):
            broker.ha_states[inst] = [
                {"entity_id": "binary_sensor.door", "state": "off",
                 "attributes": {"friendly_name": f"{label} Door", "device_class": "door"}}]
            broker.registries[inst] = {
                "entities": [{"entity_id": "binary_sensor.door", "device_id": "d"}],
                "devices": [{"id": "d", "name": f"{label}", "manufacturer": "Ring", "area_id": "porch"}],
                "areas": [{"area_id": "porch", "name": f"{label} Porch"}],
            }
        with patch("cameras.policy.is_admin", return_value=True):
            data = self.client.get("/cameras/settings/popups/entities/").json()
        self.assertEqual([(d["instance"], d["name"], d["area"]) for d in data["devices"]],
                         [("ha", "Front", "Front Porch"), ("ha_bdl", "Lodge", "Lodge Porch")])
        self.assertEqual([(e["instance"], e["device"], e["short"], e["area"]) for e in data["entities"]],
                         [("ha", "d", "Door", "Front Porch"), ("ha_bdl", "d", "Door", "Lodge Porch")])
        # Never the admin-only raw websocket op.
        self.assertEqual(broker.ops("ha.ws_commands"), [])

    def test_trigger_subscribes_and_pushes_alert(self):
        from bdh_sdk import events, rpc
        self.broker.state[("cameras", popups_mod.STATE_KEY)] = {
            "enabled": True,
            "cameras": {"cam1": {"kinds": [], "triggers": [{"entity_id": "binary_sensor.front_door"}]}}}
        cams = [{"cameras": [{"camera_id": "cam1", "name": "Front Door"}]}]
        with patch("cameras.protect_api.get_protect_cameras", return_value=cams):
            popups_mod.start()
            self.assertTrue(rpc.flush(5))
            self.assertEqual(self.broker.ops("events.subscribe")[-1],
                             {"patterns": ["ha/state/binary_sensor.front_door"]})
            events.deliver("ha/state/binary_sensor.front_door",
                           {"entity_id": "binary_sensor.front_door", "old": "off", "new": "on",
                            "attributes": {"friendly_name": "Front Door", "device_class": "door"}})
            events.flush(5)
            self.assertTrue(rpc.flush(5))
        pushed = self.broker.ops("alerts.push")
        self.assertEqual([(a["app"], a["key"], a["embed_url"]) for a in pushed],
                         [("cameras", "doorbell:cam1", "/cameras/popup/cam1/")])


class HubFrameLayoutTests(SimpleTestCase):
    """The app renders inside the hub's iframe, already below the hub navbar, so its
    CSS must not reserve space for that navbar (top:62px / 100vh-62px / phone 118px)
    nor scope rules under the hub's `.navbar`, which doesn't exist in the iframe."""

    def test_no_hub_navbar_offsets(self):
        import pathlib
        import re
        root = pathlib.Path(__file__).resolve().parent
        self.assertTrue((root / "templates").is_dir())
        pattern = re.compile(r"top\s*:\s*(6[0-9]|118)px|100vh\s*-\s*(6[0-9]|118)px|\.navbar(?![-\w])")
        hits = []
        for path in list(root.glob("templates/**/*.html")) + list(root.glob("static/**/*.css")):
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if pattern.search(line):
                    hits.append(f"{path.relative_to(root)}:{n}: {line.strip()}")
        self.assertEqual(hits, [])


# --- Guests: what anyone not signed in as an admin may see and do ---

from . import policy as policy_mod  # noqa: E402

GUEST_SITES = [
    {"id": "1", "name": "Home", "ok": True, "cameras": [
        {"camera_id": "pub", "name": "Porch", "stream_name": "porch", "rtsp_url": "rtsps://x",
         "is_ptz": True, "ptz_presets": 2, "has_mic": True, "has_speaker": True,
         "talkback": {"url": "rtp://1.2.3.4:7004", "codec": "opus", "rate": 24000}},
        {"camera_id": "shed", "name": "Shed", "stream_name": "shed", "rtsp_url": "rtsps://x"}]},
    {"id": "2", "name": "Cabin", "ok": True, "cameras": [
        {"camera_id": "priv", "name": "Cabin Door", "stream_name": "cabin_door", "rtsp_url": "rtsps://x",
         "is_ptz": True, "ptz_presets": 2, "has_speaker": True,
         "talkback": {"url": "rtp://1.2.3.5:7004", "codec": "opus", "rate": 24000}}]},
]


class GuestTestCase(TestCase):
    """Two NVRs; until the Guests page is saved, guests see only the first."""

    def setUp(self):
        from bdh_sdk.storage import app_state
        self.state = app_state("cameras")
        for key in (policy_mod.STATE_KEY, popups_mod.STATE_KEY):
            self.addCleanup(self.state.delete, key)
        self.is_admin = False
        for target, kw in (
            ("cameras.policy.is_admin", {"side_effect": lambda request: self.is_admin}),
            ("cameras.views.get_protect_cameras", {"return_value": GUEST_SITES}),
            ("cameras.protect_api.get_protect_cameras", {"return_value": GUEST_SITES}),
            ("cameras.config.protect_sites", {"return_value": [{"host": "10.0.0.1", "api_key": "k"}]}),
            ("cameras.views._register_streams_with_go2rtc", {}),
            ("cameras.views._cached_poster", {"return_value": None}),
        ):
            p = patch(target, **kw)
            p.start()
            self.addCleanup(p.stop)

    def guests(self, **cfg):
        cfg.setdefault("nvrs", {"1": {"default": "visible"}})
        return policy_mod.save(cfg)


class GuestPolicyTests(GuestTestCase):
    def visible(self):
        return policy_mod.visible_camera_ids()

    def test_first_nvr_until_saved(self):
        self.assertIsNone(policy_mod.stored())
        self.assertEqual(self.visible(), {"pub", "shed"})
        self.assertEqual((policy_mod.current()["talk"], policy_mod.current()["events"]), (True, "off"))
        # Whatever NVR is listed first, even one with no id.
        sites = [{"name": "Old", "cameras": [{"camera_id": "a"}]}, GUEST_SITES[0]]
        self.assertEqual(policy_mod.visible_camera_ids(sites=sites), {"a"})

    def test_nvrs_not_on_the_page_are_hidden(self):
        self.guests(nvrs={"2": {"default": "visible"}})
        self.assertEqual(self.visible(), {"priv"})
        self.guests(nvrs={})
        self.assertEqual(self.visible(), set())

    def test_camera_overrides(self):
        self.guests(nvrs={"1": {"default": "visible", "cameras": {"shed": "hidden"}},
                          "2": {"default": "hidden", "cameras": {"priv": "visible"}}})
        self.assertEqual(self.visible(), {"pub", "priv"})

    def test_clean(self):
        clean = policy_mod.clean
        self.assertEqual(clean({"events": "since"})["events"], "off")
        self.assertEqual(clean({"events": "since", "events_since": "nope"})["events"], "off")
        self.assertEqual(clean({"events": "forever", "talk": "no", "ptz": False}),
                         {"nvrs": {}, "talk": True, "ptz": False, "events": "off", "events_since": ""})
        # Overrides equal to the NVR's default aren't kept; junk is dropped.
        self.assertEqual(clean({"nvrs": {"1": {"default": "visible", "cameras": {
            "a": "visible", "b": "hidden", "c": "maybe"}}, "": {}, "3": "x"}})["nvrs"],
            {"1": {"default": "visible", "cameras": {"b": "hidden"}}})
        # A naive time is the hub's local time.
        since = clean({"events": "since", "events_since": "2026-05-24T18:00"})["events_since"]
        self.assertEqual(datetime.fromisoformat(since),
                         dj_tz.make_aware(datetime(2026, 5, 24, 18, 0), dj_tz.get_current_timezone()))

    def test_admins_can_do_everything(self):
        self.guests(nvrs={}, talk=False, ptz=False)
        self.is_admin = True
        request = MagicMock()
        self.assertTrue(policy_mod.can_view(request, "priv"))
        self.assertTrue(policy_mod.can_talk(request) and policy_mod.can_ptz(request))
        self.assertTrue(policy_mod.can_see_events(request))
        self.assertIsNone(policy_mod.event_window(request))

    def test_homepage_counts_what_guests_see(self):
        from bdh_sdk import ADMIN
        from .homepage import status
        with patch("cameras.homepage.get_protect_cameras", return_value=GUEST_SITES):
            self.assertEqual(status().text, "2 cameras")
            self.assertEqual(status(mode=ADMIN).text, "3 cameras")
            self.guests(nvrs={"2": {"default": "visible"}})
            self.assertEqual(status().text, "1 camera")

    def test_push_topics(self):
        from .views import push_topics
        request = MagicMock()
        self.assertEqual(push_topics(request), [])
        self.guests(events="24h")
        self.assertEqual(push_topics(request), [ev_mod.CHANGED_TOPIC])
        self.is_admin = True
        self.assertEqual(push_topics(request), ["cameras/#"])


class GuestEndpointTests(GuestTestCase):
    """Every route serving camera data checks the guest rules.

    A new route has to be listed in ROUTES (with how a guest asks it for a
    camera) or EXEMPT, so one can't be added without thinking about guests.
    """
    EXEMPT = {
        "camera_rtc_diag", "camera_rtc_events", "camera_popup_timing",  # browser diagnostics posted to the log
        "camera_go2rtc_script",  # go2rtc's player code
        # #118 A/B (b20 only): credential-gated, no camera data (TrialTests).
        "camera_trial_control", "camera_trial_report",
    }
    SETTINGS = {"cameras_settings", "cameras_popups", "cameras_guests", "cameras_popup_entities",
                "cameras_nvrs", "cameras_nvr_save", "cameras_nvr_remove", "cameras_nvr_test",
                "cameras_nvr_access_test"}
    # Admins only, for every camera (tested in DoorUnlockViewTests).
    ADMIN_ONLY = {"door_unlock"}

    def setUp(self):
        super().setUp()
        self.guests(events="24h")
        for camera_id in ("pub", "priv"):
            _ev(f"ev_{camera_id}", ["person"], minutes_ago=5, camera_id=camera_id, thumb=b"jpg")
        for target, kw in (
            ("cameras.views.ptz_goto_preset", {"return_value": True}),
            ("cameras.views.refresh_talkback", {"side_effect": self._camera}),
            ("cameras.views._sync_streams", {}),
            ("cameras.frames.live_get", {"return_value": b"img"}),
            ("cameras.views.clips.get", {"return_value": None}),
            ("cameras.routing.wsrelay.relay", {"new_callable": AsyncMock, "return_value": True}),
            ("cameras.routing.config.go2rtc_url", {"return_value": "http://127.0.0.1:11900"}),
            ("cameras.routing.config.aec_url", {"return_value": ""}),
        ):
            p = patch(target, **kw)
            setattr(self, target.rsplit(".", 1)[1], p.start())
            self.addCleanup(p.stop)

    @staticmethod
    def _camera(camera_id):
        return next(c for s in GUEST_SITES for c in s["cameras"] if c["camera_id"] == camera_id)

    def _feed(self, camera_id):
        html = self.client.get("/cameras/").content.decode()
        return 200 if f'data-camera-id="{camera_id}"' in html else 404

    def _events(self, camera_id):
        resp = self.client.get("/cameras/events/")
        if resp.status_code != 200:
            return resp.status_code
        return 200 if camera_id in [e["camera_id"] for e in resp.json()["events"]] else 404

    def _websocket(self, route, src):
        """Open one of cameras.routing's websockets: 200 if relayed, else its close code."""
        from asgiref.sync import async_to_sync
        from django.contrib.auth.models import AnonymousUser
        sent, inbox = [], [{"type": "websocket.connect"}]

        async def receive():
            return inbox.pop(0) if inbox else {"type": "websocket.disconnect", "code": 1000}

        async def send(message):
            sent.append(message)

        calls = self.relay.call_count
        scope = {"type": "websocket", "path": "/", "user": AnonymousUser(),
                 "query_string": urllib.parse.urlencode({"src": src}).encode()}
        async_to_sync(route)(scope, receive, send)
        if self.relay.call_count > calls:
            return 200
        return 403 if sent == [{"type": "websocket.close", "code": 4403}] else sent

    STREAMS = {"pub": "porch", "priv": "cabin_door"}

    def _watch(self, camera_id):
        from .routing import watch
        return self._websocket(watch, self.STREAMS[camera_id])

    def _talk(self, camera_id):
        from .routing import talk
        resp = self.client.post(f"/cameras/api/talk/prepare/?camera={camera_id}")
        if resp.status_code != 200:
            return resp.status_code
        return self._websocket(talk, resp.json()["stream"])

    def _ptz(self, camera_id):
        return self.client.post("/cameras/ptz/goto/", json.dumps({"camera_id": camera_id, "slot": 0}),
                                content_type="application/json").status_code

    ROUTES = {
        "cameras": _feed,
        "camera_events": _events,
        "camera_event_thumb": lambda self, cid: self.client.get(f"/cameras/events/ev_{cid}/thumb/").status_code,
        "camera_snapshot": lambda self, cid: self.client.get(f"/cameras/snapshot/{cid}/").status_code,
        # The clip cache is mocked empty: 404 means the request got past the checks.
        "camera_clip": lambda self, cid: (lambda s: 200 if s == 404 else s)(self.client.get(
            f"/cameras/clip/{cid}/?start={int(time.time()) - 60}").status_code),
        "camera_popup": lambda self, cid: self.client.get(f"/cameras/popup/{cid}/").status_code,
        "camera_talk_prepare": lambda self, cid: self.client.post(
            f"/cameras/api/talk/prepare/?camera={cid}").status_code,
        "ptz_goto": _ptz,
        "camera_watch_ws": _watch,
        "camera_talk_ws": _talk,
    }

    def test_every_route_is_classified(self):
        from .routing import websocket_urlpatterns
        from .urls import urlpatterns
        names = {p.name for p in urlpatterns + websocket_urlpatterns}
        self.assertEqual(names - set(self.ROUTES) - self.EXEMPT - self.SETTINGS - self.ADMIN_ONLY, set())

    def test_watch_relays_only_the_viewers_streams(self):
        """go2rtc gets just ``src``, on loopback; other streams of hidden cameras and
        talk streams are refused."""
        from .routing import watch
        self.assertEqual(self._websocket(watch, "porch_low"), 200)
        self.relay.assert_called_with(ANY, ANY, "ws://127.0.0.1:11900/api/ws?src=porch_low")
        for src in ("cabin_door_low", "porch_talk", "unknown", "", "porch&src=cabin_door"):
            with self.subTest(src=src):
                self.assertEqual(self._websocket(watch, src), 403)
        self.is_admin = True
        self.assertEqual(self._websocket(watch, "cabin_door_low"), 200)

    def test_talk_tokens_are_single_use(self):
        from . import routing
        token = self.client.post("/cameras/api/talk/prepare/?camera=pub").json()["stream"]
        self.assertNotIn("porch", token)
        self.assertEqual(self._websocket(routing.talk, token), 200)
        self.relay.assert_called_with(ANY, ANY, "ws://127.0.0.1:11900/api/talk?src=porch_talk")
        self.assertEqual(self._websocket(routing.talk, token), 403)
        self.assertEqual(self._websocket(routing.talk, "porch_talk"), 403)
        token = routing.issue_talk("porch_talk")
        routing._talks[token] = ("porch_talk", time.monotonic() - routing.TALK_TTL - 1)
        self.assertEqual(self._websocket(routing.talk, token), 403)

    def test_talk_goes_through_echo_canceller(self):
        from .routing import talk
        self.aec_url.return_value = "http://127.0.0.1:12200"
        token = self.client.post("/cameras/api/talk/prepare/?camera=pub").json()["stream"]
        self.assertEqual(self._websocket(talk, token), 200)
        self.relay.assert_called_with(ANY, ANY, "ws://127.0.0.1:12200/api/talk?src=porch_talk")

    def test_pages_use_the_relay(self):
        """Browsers never get go2rtc's address."""
        self.is_admin = True
        for url in ("/cameras/", "/cameras/popup/pub/"):
            with self.subTest(url=url):
                html = self.client.get(url).content.decode()
                self.assertIn("/cameras/api/ws", html)
                self.assertIn("/cameras/go2rtc/video-stream.js", html)
                self.assertNotIn("11900", html)

    def test_guests_only_reach_cameras_they_see(self):
        for name, ask in self.ROUTES.items():
            with self.subTest(route=name):
                self.assertEqual(ask(self, "pub"), 200, "visible camera")
                self.assertIn(ask(self, "priv"), (403, 404), "hidden camera")
        self.ptz_goto_preset.assert_called_once_with("pub", 0)
        # Once from camera_talk_prepare, once from camera_talk_ws's own prepare.
        self.assertEqual({c.args[0] for c in self.refresh_talkback.call_args_list}, {"pub"})

    def test_admins_reach_every_camera(self):
        self.is_admin = True
        for name, ask in self.ROUTES.items():
            with self.subTest(route=name):
                self.assertEqual(ask(self, "priv"), 200)

    def test_settings_are_admins_only(self):
        from django.urls import reverse
        for name in self.SETTINGS:
            with self.subTest(route=name):
                url = reverse(name)
                self.assertEqual(self.client.get(url).status_code, 404)
                self.assertEqual(self.client.post(url, "{}", content_type="application/json").status_code, 404)

    def test_events_off_hides_history(self):
        self.guests(events="off")
        for name in ("camera_events", "camera_event_thumb", "camera_snapshot", "camera_clip"):
            with self.subTest(route=name):
                self.assertEqual(self.ROUTES[name](self, "pub"), 403)
        html = self.client.get("/cameras/").content.decode()
        self.assertNotIn('class="ev-rail"', html)
        self.assertNotIn('<div class="cam-scrub">', html)

    def test_talk_and_ptz_switches(self):
        self.guests(talk=False, ptz=False)
        self.assertEqual(self.ROUTES["camera_talk_prepare"](self, "pub"), 404)
        self.assertEqual(self._talk("pub"), 404)
        self.assertEqual(self._ptz("pub"), 403)
        self.refresh_talkback.assert_not_called()
        self.ptz_goto_preset.assert_not_called()
        resp = self.client.get("/cameras/")
        stream = resp.context["sites"][0]["streams"][0]
        self.assertEqual((stream["talk_stream"], stream["is_ptz"], stream["ptz_presets"]), ("", False, 0))
        popup = self.client.get("/cameras/popup/pub/").content.decode()
        self.assertNotIn("data-talk-stream", popup)
        self.assertNotIn('class="cam-talk"', popup)
        self.assertIn('class="cam-spk"', popup)
        self.guests()
        self.assertIn('data-talk-stream="porch_talk"', self.client.get("/cameras/popup/pub/").content.decode())
        self.assertEqual(self.client.get("/cameras/").context["sites"][0]["streams"][0]["is_ptz"], True)


class GuestEventWindowTests(GuestTestCase):
    def setUp(self):
        super().setUp()
        _ev("new", ["person"], minutes_ago=10, camera_id="pub", thumb=b"jpg")
        _ev("old", ["person"], minutes_ago=120, camera_id="pub", thumb=b"jpg")
        self.client_mock = MagicMock()
        self.client_mock.get_camera_snapshot.return_value = None
        for target, kw in (
            ("cameras.views.events.run", {"side_effect": lambda cam, fn, **kw: fn(self.client_mock)}),
            ("cameras.views.clips.get", {"return_value": None}),
        ):
            p = patch(target, **kw)
            p.start()
            self.addCleanup(p.stop)

    def ids(self):
        return [e["id"] for e in self.client.get("/cameras/events/").json()["events"]]

    def since(self, minutes_ago):
        local = dj_tz.localtime(dj_tz.now() - timedelta(minutes=minutes_ago)).replace(tzinfo=None)
        return self.guests(events="since", events_since=local.isoformat())

    def test_last_24_hours(self):
        self.guests(events="24h")
        self.assertEqual(self.ids(), ["new", "old"])
        day_ago = int(time.time()) - 25 * 3600
        self.assertEqual(self.client.get(f"/cameras/snapshot/pub/?ts={day_ago}").status_code, 403)
        self.assertEqual(self.client.get(f"/cameras/clip/pub/?start={day_ago}").status_code, 403)
        self.assertEqual(self.client.get(f"/cameras/snapshot/pub/?ts={day_ago + 7200}").status_code, 404)
        resp = self.client.get("/cameras/")
        self.assertAlmostEqual(resp.context["events_from"] / 1000, time.time() - 24 * 3600, delta=60)

    def test_since(self):
        self.since(60)
        self.assertEqual(self.ids(), ["new"])
        self.assertEqual(self.client.get("/cameras/events/new/thumb/").status_code, 200)
        self.assertEqual(self.client.get("/cameras/events/old/thumb/").status_code, 404)
        before = int(time.time()) - 90 * 60
        after = int(time.time()) - 30 * 60
        self.assertEqual(self.client.get(f"/cameras/clip/pub/?start={before}").status_code, 403)
        self.assertEqual(self.client.get(f"/cameras/clip/pub/?start={after}").status_code, 404)
        self.assertEqual(self.client.get(f"/cameras/snapshot/pub/?ts={before}").status_code, 403)
        self.assertEqual(self.client.get(f"/cameras/snapshot/pub/?ts={after}").status_code, 404)
        self.assertAlmostEqual(self.client.get("/cameras/").context["events_from"] / 1000,
                               time.time() - 3600, delta=60)

    def test_admins_see_everything_recorded(self):
        self.since(60)
        self.is_admin = True
        self.assertEqual(self.ids(), ["new", "old"])
        self.assertEqual(self.client.get("/cameras/events/old/thumb/").status_code, 200)
        old = int(time.time()) - 3 * 24 * 3600
        self.assertEqual(self.client.get(f"/cameras/clip/pub/?start={old}").status_code, 404)
        self.assertEqual(self.client.get(f"/cameras/clip/priv/?start={old}").status_code, 404)
        self.assertEqual(self.client.get("/cameras/").context["events_from"], 0)


class GuestPopupTests(GuestTestCase):
    def setUp(self):
        super().setUp()
        p = patch("bdh_sdk.alerts.push")
        self.push = p.start()
        self.addCleanup(p.stop)

    def test_audience(self):
        admins_only = popups_mod.camera_admins_only
        self.assertEqual((admins_only("pub"), admins_only("priv")), (False, True))
        popups_mod.save({"cameras": {
            "pub": {"kinds": ["person"], "audience": "admins"},
            "shed": {"kinds": ["person"], "audience": "everyone"},
            "priv": {"kinds": ["person"], "audience": "everyone"}}})
        self.assertEqual(popups_mod.stored()["cameras"]["pub"]["audience"], "admins")
        self.assertNotIn("audience", popups_mod.stored()["cameras"]["shed"])
        # Cameras guests can't see never pop up for them, whatever was picked.
        self.assertEqual([admins_only(c) for c in ("pub", "shed", "priv")], [True, False, True])

    def test_push_sets_admins_only(self):
        event = MagicMock(topic="ha/state/lock.gate", data={"entity_id": "lock.gate", "new": "unlocked",
                                                            "attributes": {"friendly_name": "Gate"}})
        popups_mod._push(event, {"entity_id": "lock.gate"}, "pub")
        popups_mod._push(event, {"entity_id": "lock.gate"}, "priv")
        self.assertEqual([(c.args[0].key, c.args[0].admins_only) for c in self.push.call_args_list],
                         [("doorbell:pub", False), ("doorbell:priv", True)])

    def test_settings_lock_hidden_cameras(self):
        self.is_admin = True
        page = self.client.get("/cameras/settings/popups/").context["page"]
        hidden = {c["id"]: c["guest_hidden"] for s in page["sites"] for c in s["cameras"]}
        self.assertEqual(hidden, {"pub": False, "shed": False, "priv": True})


from .views import _cached_poster as REAL_CACHED_POSTER  # noqa: E402


class GuestPopupPosterTests(PopupPosterAssertions, GuestTestCase):
    """Guests get the blurred stand-in inline (they can't use the snapshot
    view), and never anything for a camera hidden from them."""

    def setUp(self):
        super().setUp()
        now = time.monotonic()
        self.source = _checker_jpeg()
        for p in (patch("cameras.views._cached_poster", new=REAL_CACHED_POSTER),
                  patch.dict(frames_mod._live, {("pub", 640): [now, self.source, 0],
                                                ("priv", 640): [now, self.source, 0]}, clear=True),
                  patch.dict(frames_mod._derived, {}, clear=True),
                  patch("cameras.frames._ensure_warmer")):
            p.start()
            self.addCleanup(p.stop)
        fetch = patch("cameras.views._fetch_live")
        self.fetch = fetch.start()
        self.addCleanup(fetch.stop)

    def test_guest_without_events_gets_an_inline_blur(self):
        self.guests()
        self.assertEqual(policy_mod.current()["events"], "off")
        resp = self.client.get("/cameras/popup/pub/")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertIn('<img class="poster" alt="" src="data:image/jpeg;base64,', html)
        self.assertTrue(self.assertNoSharpStill(html, self.source))
        self.fetch.assert_not_called()

    def test_hidden_camera_is_denied_in_every_mode(self):
        self.guests()
        with patch("cameras.frames.live_derived") as derive, patch("cameras.frames.live_peek") as peek:
            for query in ('', '?poster=blur', '?poster=none', '?poster=sharp', '?poster=x'):
                self.assertEqual(self.client.get(f"/cameras/popup/priv/{query}").status_code, 404, query)
        derive.assert_not_called()
        peek.assert_not_called()
        self.fetch.assert_not_called()


class GuestSettingsViewTests(GuestTestCase):
    URL = "/cameras/settings/guests/"

    def setUp(self):
        super().setUp()
        self.is_admin = True
        p = patch("cameras.views._nvr_rows", return_value=[
            {"id": "1", "name": "Home", "host": "10.0.0.1", "username": "", "has_api_key": True,
             "has_password": False}])
        p.start()
        self.addCleanup(p.stop)

    def post(self, body):
        return self.client.post(self.URL, json.dumps(body), content_type="application/json")

    def test_page_shows_the_rules_in_effect(self):
        page = self.client.get(self.URL).context["page"]
        self.assertEqual([(s["id"], s["default"], [(c["id"], c["visible"]) for c in s["cameras"]])
                          for s in page["sites"]],
                         [("1", "visible", [("pub", True), ("shed", True)]), ("2", "hidden", [("priv", False)])])
        self.assertEqual((page["config"]["talk"], page["config"]["events"]), (True, "off"))

    def test_save(self):
        resp = self.post({"nvrs": {"1": {"default": "visible", "cameras": {"shed": "hidden"}},
                                   "2": {"default": "hidden"}},
                          "talk": False, "events": "since", "events_since": "2026-05-24T18:00"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["events_since"], "2026-05-24T18:00")
        cfg = policy_mod.stored()
        self.assertEqual((cfg["talk"], cfg["ptz"], cfg["events"]), (False, True, "since"))
        self.assertEqual(policy_mod.visible_camera_ids(), {"pub"})
        page = self.client.get(self.URL).context["page"]
        self.assertEqual(page["sites"][0]["cameras"][1], {"id": "shed", "name": "Shed", "visible": False})
        self.assertEqual(page["config"]["events_since"], "2026-05-24T18:00")

    def test_rejects_junk_and_guests(self):
        self.assertEqual(self.client.post(self.URL, "{nope", content_type="application/json").status_code, 400)
        self.assertIsNone(policy_mod.stored())
        self.is_admin = False
        self.assertEqual(self.client.get(self.URL).status_code, 404)
        self.assertEqual(self.post({"nvrs": {}}).status_code, 404)
        self.assertIsNone(policy_mod.stored())

    def test_main_settings_summary(self):
        self.guests(ptz=False, events="24h")
        resp = self.client.get("/cameras/settings/")
        self.assertEqual(resp.context["page"]["guests"],
                         {"visible": 2, "cameras": 3, "talk": True, "ptz": False, "events": "24h", "since": ""})
        self.assertContains(resp, 'href="/cameras/settings/guests/"')

# --- Door unlock (UniFi Access) ---

from . import access_api  # noqa: E402

DOOR_PIN = "ab" * 32
DOOR_SITES = [
    {"id": "1", "name": "Home", "host": "10.0.0.5", "api_key": "k", "access_host": "10.0.0.1",
     "access_token": "tok", "access_pin": DOOR_PIN,
     "door_map": {"pub": {"id": "d1", "name": "Front Door"}}},
    {"id": "2", "name": "Cabin", "host": "10.0.0.6", "api_key": "k", "access_host": "",
     "access_token": "", "access_pin": "", "door_map": {}},
]


class DoorUnlockViewTests(TestCase):
    def setUp(self):
        from django.test import RequestFactory
        self.factory = RequestFactory()
        self.is_admin = True
        self.sites = [dict(s) for s in DOOR_SITES]
        django_cache.clear()
        self.addCleanup(django_cache.clear)
        for target, kw in (
            ("cameras.policy.is_admin", {"side_effect": lambda request: self.is_admin}),
            ("cameras.config.protect_sites", {"side_effect": lambda: [dict(s) for s in self.sites]}),
            ("cameras.views.access_api.unlock", {"return_value": True}),
            ("cameras.views._hub_label", {"return_value": "Mercer Island"}),
            ("bdh_sdk.events.publish", {}),
        ):
            p = patch(target, **kw)
            setattr(self, target.rsplit(".", 1)[1], p.start())
            self.addCleanup(p.stop)

    def post(self, body, user="stefan"):
        from .views import door_unlock
        request = self.factory.post("/cameras/door/unlock/", json.dumps(body), content_type="application/json")
        request.user = MagicMock(username=user)
        resp = door_unlock(request)
        return resp.status_code, json.loads(resp.content)

    def test_guests_are_refused(self):
        self.is_admin = False
        self.assertEqual(self.post({"camera_id": "pub"})[0], 403)
        self.unlock.assert_not_called()

    def test_guests_are_refused_over_http(self):
        self.is_admin = False
        resp = self.client.post("/cameras/door/unlock/", json.dumps({"camera_id": "pub"}),
                                content_type="application/json")
        self.assertEqual(resp.status_code, 403)
        self.unlock.assert_not_called()

    def test_post_only(self):
        self.assertEqual(self.client.get("/cameras/door/unlock/").status_code, 405)

    def test_unmapped_camera(self):
        self.assertEqual(self.post({"camera_id": "shed"})[0], 404)
        self.assertEqual(self.post({})[0], 400)
        # A site without Access never unlocks, even with a stale map.
        self.sites[0]["access_token"] = ""
        self.assertEqual(self.post({"camera_id": "pub"})[0], 404)
        self.unlock.assert_not_called()

    def test_unlock_uses_the_server_side_door(self):
        status, body = self.post({"camera_id": "pub", "door_id": "evil", "host": "6.6.6.6"})
        self.assertEqual((status, body), (200, {"ok": True, "door": "Front Door"}))
        args = self.unlock.call_args.args
        self.assertEqual(args[:3], ("10.0.0.1", "tok", "d1"))
        self.assertEqual(args[5], DOOR_PIN)
        self.assertEqual(args[3], "bdh:stefan")
        self.assertIn("stefan", args[4])
        self.assertIn("Mercer Island", args[4])
        topic, data = self.publish.call_args.args
        self.assertEqual(topic, "cameras/door/unlocked")
        self.assertEqual(data["message"], "Front Door (Home) unlocked by stefan")
        self.assertNotIn("tok", json.dumps(data))

    def test_access_errors(self):
        for kind, status in (("unauthorized", 502), ("unreachable", 504), ("not_found", 502),
                             ("pin_mismatch", 502)):
            with self.subTest(kind=kind):
                self.unlock.side_effect = access_api.AccessError(kind)
                code, body = self.post({"camera_id": "pub"})
                self.assertEqual((code, body["ok"]), (status, False))
                self.assertNotIn("maybe_unlocked", body)
        self.publish.assert_not_called()

    def test_timeout_may_have_unlocked(self):
        self.unlock.side_effect = access_api.AccessError("timeout")
        code, body = self.post({"camera_id": "pub"})
        self.assertEqual((code, body["ok"], body["maybe_unlocked"]), (504, False, True))
        self.assertIn("may have unlocked", body["error"])
        self.assertEqual(self.unlock.call_count, 1)  # never retried
        self.assertEqual(self.publish.call_args.args[1]["result"], "timeout")

    def test_repeat_after_success_is_not_sent_again(self):
        self.assertEqual(self.post({"camera_id": "pub"})[1]["ok"], True)
        status, body = self.post({"camera_id": "pub"})
        self.assertEqual((status, body["ok"], body["duplicate"]), (200, True, True))
        self.assertEqual(self.unlock.call_count, 1)

    def test_repeat_after_failure_tries_again(self):
        self.unlock.side_effect = access_api.AccessError("unreachable")
        self.assertEqual(self.post({"camera_id": "pub"})[1]["ok"], False)
        self.unlock.side_effect = None
        self.assertEqual(self.post({"camera_id": "pub"}), (200, {"ok": True, "door": "Front Door"}))
        self.assertEqual(self.unlock.call_count, 2)

    def test_notification_failure_doesnt_fail_the_unlock(self):
        self.publish.side_effect = RuntimeError("broker down")
        self.assertEqual(self.post({"camera_id": "pub"}), (200, {"ok": True, "door": "Front Door"}))


class DoorButtonTemplateTests(GuestTestCase):
    """Only admins see the button, only for mapped cameras on NVRs with Access."""

    def setUp(self):
        super().setUp()
        self.guests()
        self.sites = [dict(s) for s in DOOR_SITES]
        p = patch("cameras.config.protect_sites", side_effect=lambda: [dict(s) for s in self.sites])
        p.start()
        self.addCleanup(p.stop)

    def feed(self):
        return self.client.get("/cameras/").content.decode()

    def popup(self):
        return self.client.get("/cameras/popup/pub/").content.decode()

    def test_guests_never_see_it(self):
        for html in (self.feed(), self.popup()):
            self.assertNotIn('class="cam-unlock"', html)
            self.assertNotIn("Front Door", html)

    def test_admins_see_it_on_mapped_cameras(self):
        self.is_admin = True
        html = self.feed()
        self.assertEqual(html.count('class="cam-unlock"'), 1)
        self.assertIn('data-door="Front Door"', html)
        popup = self.popup()
        self.assertIn('class="cam-unlock"', popup)
        self.assertIn('data-door="Front Door"', popup)
        self.assertNotIn('class="cam-unlock"', self.client.get("/cameras/popup/shed/").content.decode())

    def test_no_access_settings_no_button(self):
        self.is_admin = True
        self.sites[0].update(access_host="", access_token="")
        self.assertNotIn('class="cam-unlock"', self.feed())
        self.assertNotIn('class="cam-unlock"', self.popup())

    def test_guest_after_admin_has_no_door(self):
        self.is_admin = True
        self.assertIn("Front Door", self.feed())
        self.is_admin = False
        resp = self.client.get("/cameras/")
        self.assertNotIn("Front Door", resp.content.decode())
        self.assertTrue(all(not s.get("door_name") for site in resp.context["sites"] for s in site["streams"]))


class AccessApiTests(SimpleTestCase):
    """Against a local HTTPS server with a self-signed certificate."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        import http.server
        import ssl
        import subprocess
        import tempfile
        import threading
        from pathlib import Path

        cls.tmp = tempfile.TemporaryDirectory()
        cert, key = Path(cls.tmp.name, "c.pem"), Path(cls.tmp.name, "k.pem")
        try:
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                            "-subj", "/CN=access", "-keyout", str(key), "-out", str(cert)],
                           check=True, capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            cls.tmp.cleanup()
            raise unittest.SkipTest("openssl not available")
        cls.der = ssl.PEM_cert_to_DER_cert(cert.read_text())
        cls.requests = []
        test = cls

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self):
                length = int(self.headers.get("Content-Length") or 0)
                test.requests.append((self.command, self.path, self.headers.get("Authorization"),
                                      self.rfile.read(length) if length else b""))
                if self.headers.get("Authorization") != "Bearer good":
                    status, body = 401, {"code": "CODE_UNAUTHORIZED", "msg": "no"}
                elif self.path.endswith("/doors"):
                    status, body = 200, {"code": "SUCCESS", "data": [
                        {"id": "d2", "name": "Side Door", "door_lock_relay_status": "lock"},
                        {"id": "d1", "name": "Front Door", "full_name": "Home - Front Door"},
                        {"name": "no id"}]}
                elif self.path.endswith("/doors/gone/unlock"):
                    status, body = 200, {"code": "CODE_NOT_EXISTS", "msg": "no"}
                else:
                    status, body = 200, {"code": "SUCCESS", "data": None}
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_PUT = _reply

        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.server.handle_error = lambda *a: None  # fetch_pin hangs up after the handshake
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(cert), str(key))
        cls.server.socket = ctx.wrap_socket(cls.server.socket, server_side=True)
        cls.host = f"127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmp.cleanup()
        super().tearDownClass()

    def setUp(self):
        self.requests.clear()

    def test_pin_and_doors(self):
        import hashlib
        pin = access_api.fetch_pin(self.host)
        self.assertEqual(pin, hashlib.sha256(self.der).hexdigest())
        self.assertEqual(access_api.list_doors(self.host, "good", pin),
                         [{"id": "d1", "name": "Front Door"}, {"id": "d2", "name": "Side Door"}])
        self.assertEqual(self.requests[-1][:3], ("GET", "/api/v1/developer/doors", "Bearer good"))

    def test_pin_mismatch(self):
        with self.assertRaises(access_api.AccessError) as err:
            access_api.list_doors(self.host, "good", "00" * 32)
        self.assertEqual(err.exception.kind, "pin_mismatch")
        self.assertEqual(self.requests, [])
        with self.assertRaises(access_api.AccessError) as err:
            access_api.unlock(self.host, "good", "d1", "a", "b", "")
        self.assertEqual(err.exception.kind, "pin_mismatch")

    def test_unlock(self):
        pin = access_api.fetch_pin(self.host)
        self.assertTrue(access_api.unlock(self.host, "good", "d1", "bdh:stefan", "BDH \u2013 stefan", pin))
        method, path, _, body = self.requests[-1]
        self.assertEqual((method, path), ("PUT", "/api/v1/developer/doors/d1/unlock"))
        self.assertEqual(json.loads(body), {"actor_id": "bdh:stefan", "actor_name": "BDH \u2013 stefan"})
        for token, door, kind in (("bad", "d1", "unauthorized"), ("good", "gone", "not_found")):
            with self.assertRaises(access_api.AccessError) as err:
                access_api.unlock(self.host, token, door, "a", "b", pin)
            self.assertEqual(err.exception.kind, kind)

    def test_unreachable(self):
        import socket
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        with self.assertRaises(access_api.AccessError) as err:
            access_api.fetch_pin(f"127.0.0.1:{port}")
        self.assertEqual(err.exception.kind, "unreachable")
        with self.assertRaises(access_api.AccessError) as err:
            access_api.unlock(f"127.0.0.1:{port}", "good", "d1", "a", "b", DOOR_PIN)
        self.assertEqual(err.exception.kind, "unreachable")

    def test_parse_doors_rejects_junk(self):
        for body in (None, {}, {"data": "x"}):
            with self.assertRaises(access_api.AccessError):
                access_api.parse_doors(body)


# --- Pop-up start-up speed (issue #98) ---

from . import state as state_mod  # noqa: E402


class StateCacheTests(SimpleTestCase):
    """Settings reads go to the hub broker in a container; a pop-up must not pay for each one."""

    def setUp(self):
        state_mod.forget()
        self.addCleanup(state_mod.forget)
        self.store = {"settings": {"video_transport": "udp"}}
        backend = MagicMock()
        backend.get.side_effect = lambda key, default=None: self.store.get(key, default)
        backend.set.side_effect = lambda key, value: self.store.__setitem__(key, value)
        self.backend = backend
        self.enterContext(patch.object(state_mod, "app_state", return_value=backend))
        self.legacy = self.enterContext(patch.object(
            state_mod, "app_setting", side_effect=lambda app, name, default=None, **kw: default))

    def test_reads_through_the_broker_are_cached_until_the_app_saves(self):
        with patch.dict(os.environ, {"BDH_BROKER_URL": "http://hub/_broker"}):
            for _ in range(3):
                self.assertEqual(_config_mod.video_mode(), "webrtc")
            self.assertEqual(self.backend.get.call_count, 1)
            _config_mod.save_settings(video_transport="tcp")
            self.assertEqual(_config_mod.video_mode(), "webrtc/tcp")
            self.assertIsNone(state_mod.get("missing"))
            self.assertIsNone(state_mod.get("missing"))
            self.assertEqual([c.args[0] for c in self.backend.get.call_args_list].count("missing"), 1)

    def test_cached_values_are_copies(self):
        with patch.dict(os.environ, {"BDH_BROKER_URL": "http://hub/_broker"}):
            state_mod.get("settings")["video_transport"] = "tcp"
            self.assertEqual(state_mod.get("settings"), {"video_transport": "udp"})

    def test_cache_expires(self):
        with patch.dict(os.environ, {"BDH_BROKER_URL": "http://hub/_broker"}):
            state_mod.get("settings")
            self.store["settings"] = {"video_transport": "tcp"}
            with patch.object(state_mod.time, "monotonic", return_value=time.monotonic() + state_mod.TTL + 1):
                self.assertEqual(state_mod.get("settings"), {"video_transport": "tcp"})

    def test_no_cache_without_a_broker(self):
        with patch.dict(os.environ, {"BDH_BROKER_URL": ""}):
            state_mod.get("settings")
            state_mod.get("settings")
        self.assertEqual(self.backend.get.call_count, 2)

    def test_a_push_prefetches_what_the_popup_page_reads(self):
        self.store["guests"] = {"view": True}
        del self.store["settings"]  # an old install: the transport is still a flat setting
        with patch.dict(os.environ, {"BDH_BROKER_URL": "http://hub/_broker"}), \
                patch.object(_config_mod, "app_setting", state_mod.app_setting):
            popups_mod.prefetch_page().join(5)
            reads = self.backend.get.call_count + self.legacy.call_count
            self.assertEqual(reads, 3)
            self.assertEqual(_config_mod.video_mode(), "webrtc/tcp")
            self.assertEqual(state_mod.get("guests"), {"view": True})
            self.assertEqual(self.backend.get.call_count + self.legacy.call_count, reads)

    def test_a_read_that_overlaps_a_save_is_not_cached(self):
        def slow_read(key, default=None):
            value = self.store.get(key, default)
            state_mod.set("settings", {"video_transport": "tcp"})
            return value
        with patch.dict(os.environ, {"BDH_BROKER_URL": "http://hub/_broker"}):
            self.backend.get.side_effect = slow_read
            state_mod.prefetch("settings").join(5)
            self.backend.get.side_effect = lambda key, default=None: self.store.get(key, default)
            self.assertEqual(state_mod.get("settings"), {"video_transport": "tcp"})

    def test_no_prefetch_without_a_broker(self):
        with patch.dict(os.environ, {"BDH_BROKER_URL": ""}):
            self.assertIsNone(state_mod.prefetch("settings"))
        self.backend.get.assert_not_called()


class PopupPushPrefetchTests(SimpleTestCase):
    def test_ring_and_trigger_pushes_prefetch_the_page_settings(self):
        import contextlib
        import sys
        import types
        cam = {"camera_id": "cam1", "name": "Front", "stream_name": "front"}
        fake = types.ModuleType("bdh_sdk.alerts")
        fake.Alert = lambda **kw: kw
        fake.push = MagicMock()
        with patch.dict(sys.modules, {"bdh_sdk.alerts": fake}), \
                patch("bdh_sdk.alerts", fake, create=True), \
                patch.object(popups_mod, "prefetch_page") as prefetch:
            asyncio.run(ev_mod._push_popup("cam1", "Front", 45))
            prefetch.assert_called_once_with()
            prefetch.reset_mock()
            with patch.object(popups_mod, "_camera_by_id", return_value=cam), \
                    patch.object(state_mod, "get", return_value=None), \
                    patch.object(state_mod, "set"), \
                    contextlib.suppress(Exception):
                popups_mod._push(MagicMock(topic="ha/state/x", data={}), {}, "cam1")
            prefetch.assert_called_once_with()


# ---- #118: Cameras page blur, live cache bounds, A/B credentials --------

def _png(w=1920, h=1080):
    import io
    from PIL import Image
    out = io.BytesIO()
    Image.new('L', (w, h), 128).save(out, 'PNG')
    return out.getvalue()


class LiveBlurEndpointTests(GuestTestCase):
    """``snapshot/<id>/?live=blur``: only ever the tiny blur, under the
    guest rules, with every check before any cache or Protect work."""

    def setUp(self):
        super().setUp()
        frames_mod.clear()
        self.addCleanup(frames_mod.clear)
        self.source = _checker_jpeg()
        self.fetched = []

        def fetch(key):
            self.fetched.append(key)
            return self.source
        for p in (patch("cameras.frames._ensure_warmer"),
                  patch("cameras.views._fetch_live", side_effect=fetch)):
            p.start()
            self.addCleanup(p.stop)
        self.guests(events="24h")

    def get(self, cid, query="?live=blur"):
        return self.client.get(f"/cameras/snapshot/{cid}/{query}")

    def assertBlur(self, resp):
        import io
        from PIL import Image
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "image/jpeg")
        self.assertEqual(resp["Cache-Control"], "no-store")
        self.assertNotEqual(resp.content, self.source)
        self.assertLessEqual(len(resp.content), frames_mod.DERIVED_MAX_BYTES)
        self.assertLessEqual(Image.open(io.BytesIO(resp.content)).width, POPUP_POSTER_MAX_W)
        self.assertLess(_detail(resp.content), POPUP_POSTER_MAX_DETAIL)

    def test_cold_fetches_once_then_serves_the_cached_blur(self):
        before = frames_mod.stats["conversions"]
        self.assertBlur(self.get("pub"))
        self.assertBlur(self.get("pub"))
        self.assertEqual(self.fetched, [("pub", 640)])
        self.assertEqual(frames_mod.stats["conversions"] - before, 1)

    def test_admin_cold(self):
        self.is_admin = True
        self.assertBlur(self.get("priv"))

    def test_other_parameters_are_refused(self):
        for query in ("?live=blur&w=640", "?live=sharp", "?live=blur&ts=1", "?live="):
            with self.subTest(query=query):
                resp = self.get("pub", query)
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(resp["Cache-Control"], "no-store")
        self.assertEqual(self.fetched, [])

    def test_hidden_and_unknown_cameras_do_no_work(self):
        import time as _t
        frames_mod._live[("priv", 640)] = [_t.monotonic(), self.source, 0, _t.time()]
        with patch("cameras.frames.live_derive") as derive, patch("cameras.frames.live_peek_meta") as peek:
            self.assertEqual(self.get("priv").status_code, 404)
            self.assertEqual(self.get("nope").status_code, 404)
            self.is_admin = True
            self.assertEqual(self.get("nope").status_code, 404)  # can_view is True for admins
        derive.assert_not_called()
        peek.assert_not_called()
        self.assertEqual(self.fetched, [])

    def test_events_off_guest_is_refused_without_work(self):
        self.guests(events="off")
        with patch("cameras.frames.live_derive") as derive:
            resp = self.get("pub")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp["Cache-Control"], "no-store")
        derive.assert_not_called()
        self.assertEqual(self.fetched, [])

    def _since(self, minutes_ago):
        local = dj_tz.localtime(dj_tz.now() - timedelta(minutes=minutes_ago)).replace(tzinfo=None)
        self.guests(events="since", events_since=local.isoformat())

    def test_guest_window_covers_cached_stills(self):
        import time as _t
        self._since(30)
        # Cached before the window opened: not for this guest, live or not.
        frames_mod._live[("pub", 640)] = [_t.monotonic(), self.source, 0, _t.time() - 3600]
        resp = self.get("pub")
        self.assertEqual((resp.status_code, resp["X-Poster"]), (204, "window"))
        # Fetch time unknown (an entry from before b20): denied too.
        frames_mod._live[("pub", 640)] = [_t.monotonic(), self.source, 0]
        self.assertEqual(self.get("pub")["X-Poster"], "window")
        # Fetched inside the window: served.
        frames_mod._live[("pub", 640)] = [_t.monotonic(), self.source, 0, _t.time() - 60]
        self.assertBlur(self.get("pub"))
        self.assertEqual(self.fetched, [])
        # An admin isn't limited.
        self.is_admin = True
        frames_mod._live[("pub", 640)] = [_t.monotonic(), self.source, 0, _t.time() - 3600]
        self.assertBlur(self.get("pub"))

    def test_bad_stills_are_204_never_the_source(self):
        import time as _t
        for bad in (b"junk", b"\xff\xd8\xff\xe0garbage", _png(), _jpeg(1, 60000), _jpeg(8000, 2100),
                    b"x" * (frames_mod.BLUR_MAX_BYTES + 1)):
            with self.subTest(size=len(bad)):
                frames_mod.clear()
                frames_mod._live[("pub", 640)] = [_t.monotonic(), bad, 0, _t.time()]
                resp = self.get("pub")
                self.assertEqual(resp.status_code, 204)
                self.assertEqual(resp.content, b"")
                self.assertEqual(resp["X-Poster"], "failed")

    def test_fetch_failure_busy_and_missing(self):
        self.source = None
        resp = self.get("pub")
        self.assertEqual((resp.status_code, resp["X-Poster"]), (204, "missing"))
        # Backed off: refused at once, Protect isn't asked again.
        resp = self.get("pub")
        self.assertEqual((resp.status_code, resp["X-Poster"]), (204, "busy"))
        self.assertEqual(len(self.fetched), 1)
        with patch("cameras.frames.live_fetch", side_effect=frames_mod.Busy("x")):
            self.assertEqual(self.get("shed")["X-Poster"], "busy")


class CameraPageBlurTests(GuestTestCase):
    """The Cameras page's posters (#118): inline blur when cached, else the
    fallback, within the inline budget and the guest window."""

    def setUp(self):
        super().setUp()
        frames_mod.clear()
        self.addCleanup(frames_mod.clear)
        self.source = _checker_jpeg()
        for p in (patch("cameras.frames._ensure_warmer"),):
            p.start()
            self.addCleanup(p.stop)
        fetch = patch("cameras.views._fetch_live")
        self.fetch = fetch.start()
        self.addCleanup(fetch.stop)
        self.guests(events="24h")

    def prime(self, *cids, wall=None):
        import time as _t
        for cid in cids:
            frames_mod._live[(cid, 640)] = [_t.monotonic(), self.source, 0, wall or _t.time()]

    def page(self, query=""):
        html = self.client.get(f"/cameras/{query}").content.decode()
        assertCameraPagePostersBlurred(self, html, self.source)
        return html

    def test_cached_tiles_inline_the_blur_and_cold_ones_fall_back(self):
        self.prime("pub")
        html = self.page()
        self.assertEqual(html.count('data-kind="inline" src="data:image/jpeg;base64,'), 1)
        self.assertIn('data-src="/cameras/snapshot/shed/?live=blur"', html)
        self.fetch.assert_not_called()  # the page never fetches; the fallback does

    def test_inline_budget(self):
        self.prime("pub", "shed")
        with patch("cameras.views.INLINE_MAX_TILES", 1):
            html = self.page()
        self.assertEqual(html.count('data-kind="inline"'), 1)
        self.assertEqual(html.count('?live=blur"'), 1)
        with patch("cameras.views.INLINE_BUDGET_S", -1):
            html = self.page()
        self.assertEqual(html.count('data-kind="inline"'), 0)
        self.assertEqual(html.count('?live=blur"'), 2)

    def test_still_from_before_a_guests_window_is_not_shown(self):
        import time as _t
        local = dj_tz.localtime(dj_tz.now() - timedelta(minutes=30)).replace(tzinfo=None)
        self.guests(events="since", events_since=local.isoformat())
        self.prime("pub", wall=_t.time() - 3600)
        html = self.page()
        self.assertNotIn('data-kind="inline"', html)
        self.assertIn('data-kind="none"', html)
        self.assertNotIn('/snapshot/pub/?live=blur', html)

    def test_events_off_guest_gets_no_posters(self):
        self.guests(events="off")
        self.prime("pub", "shed")
        with patch("cameras.frames.live_derive") as derive:
            html = self.page()
        self.assertNotIn('class="cam-poster', html)
        derive.assert_not_called()

    def test_bad_still_has_no_poster_and_no_fallback(self):
        import time as _t
        frames_mod._live[("pub", 640)] = [_t.monotonic(), _png(), 0, _t.time()]
        html = self.page()
        self.assertIn('data-kind="none"', html)
        self.assertNotIn('/snapshot/pub/?live=blur', html)

    def test_url_cannot_pick_an_arm(self):
        self.prime("pub", "shed")
        for query in ("?poster=sharp", "?poster=none", "?arm=sharp", "?trial=nope"):
            with self.subTest(query=query):
                resp = self.client.get(f"/cameras/{query}")
                self.assertEqual(resp.context["poster_arm"], "blur")
                self.assertEqual(resp.context["trial_id"], "")
                assertCameraPagePostersBlurred(self, resp.content.decode(), self.source)

    def test_sharp_arm_serves_only_fresh_eligible_stills(self):
        """The A/B's sharp baseline obeys the blur arm's rules: no still
        from before a guest's window, none expired, nothing but a JPEG."""
        import time as _t
        from django.test import RequestFactory
        local = dj_tz.localtime(dj_tz.now() - timedelta(minutes=30)).replace(tzinfo=None)
        self.guests(events="since", events_since=local.isoformat())
        request = RequestFactory().get("/cameras/")

        def sharp(entry):
            frames_mod.clear()
            if entry is not None:
                frames_mod._live[("pub", 640)] = entry
            streams = [{"camera_id": "pub"}]
            views_mod._inline_posters(streams, request, "sharp")
            return streams[0].get("poster")
        now = _t.monotonic()
        self.assertIsNone(sharp([now, self.source, 0, _t.time() - 3600]))  # before the window
        self.assertIsNone(sharp([now, self.source, 0]))                      # fetch time unknown
        self.assertIsNone(sharp([now - frames_mod.LIVE_MAX_AGE - 1, self.source, 0, _t.time()]))
        self.assertIsNone(sharp([now, _png(), 0, _t.time()]))                # not a JPEG
        self.assertEqual(sharp([now, self.source, 0, _t.time()]), views_mod._data_uri(self.source))
        self.is_admin = True  # no window
        self.assertEqual(sharp([now, self.source, 0, _t.time() - 3600]), views_mod._data_uri(self.source))


class LiveBlurConcurrencyTests(SimpleTestCase):
    """N parallel cold ``?live=blur`` requests through the real view, on
    plain threads (no live server, no serial lock): one Protect fetch, one
    conversion, every request served the same blur (#118)."""

    N = 8

    def setUp(self):
        frames_mod.clear()
        self.addCleanup(frames_mod.clear)
        self.fetches = []
        self.lock = threading.Lock()
        source = _checker_jpeg()

        def fetch(key):
            with self.lock:
                self.fetches.append(key)
            time.sleep(0.3)  # every request arrives while it runs
            return source
        for target, kw in (
            ("cameras.frames._ensure_warmer", {}),
            ("cameras.views._fetch_live", {"side_effect": fetch}),
            ("cameras.views.get_protect_cameras", {"return_value": GUEST_SITES}),
            ("cameras.policy.is_admin", {"return_value": True}),
            ("cameras.policy.can_view", {"return_value": True}),
            ("cameras.policy.can_see_events", {"return_value": True}),
            ("cameras.policy.can_see_moment", {"return_value": True}),
        ):
            p = patch(target, **kw)
            p.start()
            self.addCleanup(p.stop)

    def test_parallel_cold_requests_fetch_and_convert_once(self):
        from django.test import RequestFactory
        factory = RequestFactory()
        before = frames_mod.stats["conversions"]
        go = threading.Barrier(self.N)
        results = []

        def ask():
            request = factory.get("/cameras/snapshot/pub/?live=blur")
            go.wait(5)
            resp = views_mod.snapshot(request, "pub")
            with self.lock:
                results.append((resp.status_code, resp.get("X-Poster"), resp.content))
        threads = [threading.Thread(target=ask) for _ in range(self.N)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(15)
        self.assertEqual(len(results), self.N)
        self.assertEqual({r[:2] for r in results}, {(200, "ok")})
        self.assertEqual(len({r[2] for r in results}), 1)
        self.assertEqual(self.fetches, [("pub", 640)])
        self.assertEqual(frames_mod.stats["conversions"] - before, 1)

    def test_fallback_popup_and_warmer_overlap_fetch_and_convert_once(self):
        """The Cameras page fallback, a doorbell pop-up and the warmer all ask
        for the same cold still at once (PR #122 review 2, item 2): still one
        Protect fetch and one conversion, and every fallback gets the blur."""
        from django.test import RequestFactory
        factory = RequestFactory()
        before = frames_mod.stats["conversions"]
        go = threading.Barrier(self.N)
        results, popups = [], []

        def fallback():
            request = factory.get("/cameras/snapshot/pub/?live=blur")
            go.wait(5)
            resp = views_mod.snapshot(request, "pub")
            with self.lock:
                results.append((resp.status_code, resp.get("X-Poster"), resp.content))

        def popup():
            go.wait(5)
            got = views_mod._cached_poster("pub")
            with self.lock:
                popups.append(got)

        def warmer():
            go.wait(5)
            frames_mod.live_warm(("pub", views_mod.POSTER_W), views_mod._fetch_live)
        kinds = [fallback, popup, warmer, fallback, popup, warmer, fallback, fallback]
        self.assertEqual(len(kinds), self.N)
        threads = [threading.Thread(target=k) for k in kinds]
        for t in threads:
            t.start()
        for t in threads:
            t.join(15)
        self.assertEqual(len(results), 4)
        self.assertEqual({r[:2] for r in results}, {(200, "ok")})
        self.assertEqual(len({r[2] for r in results}), 1)
        self.assertEqual(popups, [None, None])  # cold: black, never waits
        # A pop-up after the fetch gets the same blur, without converting again.
        self.assertEqual(views_mod._cached_poster("pub"),
                         "data:image/jpeg;base64," + __import__("base64").b64encode(results[0][2]).decode())
        self.assertEqual(self.fetches, [("pub", 640)])
        self.assertEqual(frames_mod.stats["conversions"] - before, 1)


class LiveCacheBoundsTests(SimpleTestCase):
    """One fetch and one conversion per still however many ask, and every
    queue and cache is bounded (#118)."""

    def setUp(self):
        frames_mod.clear()
        self.addCleanup(frames_mod.clear)
        p = patch("cameras.frames._ensure_warmer")
        p.start()
        self.addCleanup(p.stop)
        self.source = _checker_jpeg()

    def _wait_idle(self):
        for _ in range(250):
            with frames_mod._live_lock:
                if not frames_mod._live_busy:
                    return
            time.sleep(0.02)
        self.fail("fetches never finished")

    def test_parallel_requests_fetch_and_convert_once(self):
        import threading
        gate = threading.Event()
        fetches, conversions = [], []

        def fetch(key):
            fetches.append(key)
            gate.wait(5)
            return self.source

        def make(data):
            conversions.append(1)
            time.sleep(0.1)
            return frames_mod.blurred(data)

        key = ("cam1", 640)
        results = []

        def ask():
            still = frames_mod.live_fetch(key, fetch, wait=3)
            results.append((still is self.source,
                            frames_mod.live_derive(key, 'blur', make, wait=2)[1]))
        threads = [threading.Thread(target=ask) for _ in range(8)]
        for t in threads:
            t.start()
        time.sleep(0.1)
        gate.set()
        for t in threads:
            t.join(10)
        self.assertEqual(fetches, [key])
        self.assertEqual(len(conversions), 1)
        self.assertEqual(results, [(True, 'ok')] * 8)

    def test_admission_limits(self):
        import threading
        gate = threading.Event()
        self.addCleanup(gate.set)

        def hang(key):
            gate.wait(10)
            return None
        for i in range(frames_mod.LIVE_MAX_PENDING):
            self.assertIsNone(frames_mod.live_fetch((f"c{i}", 640), hang))
        with self.assertRaises(frames_mod.Busy):
            frames_mod.live_fetch(("one-more", 640), hang)
        # Joining a pending key is fine, but only so many may wait.
        frames_mod._waiters = frames_mod.LIVE_MAX_WAITERS
        try:
            with self.assertRaises(frames_mod.Busy):
                frames_mod.live_fetch(("c0", 640), hang, wait=1)
        finally:
            frames_mod._waiters = 0
        self.assertGreaterEqual(frames_mod.stats["refused"], 2)
        gate.set()
        self._wait_idle()

    def test_slow_fetch_times_out_as_busy(self):
        import threading
        gate = threading.Event()
        self.addCleanup(gate.set)
        with self.assertRaises(frames_mod.Busy):
            frames_mod.live_fetch(("c", 640), lambda k: gate.wait(5) and None, wait=0.05)
        gate.set()
        self._wait_idle()

    def test_failure_backs_off(self):
        calls = []

        def fail(key):
            calls.append(key)
            return None
        self.assertIsNone(frames_mod.live_get(("c", 640), fail))
        with self.assertRaises(frames_mod.Busy):
            frames_mod.live_get(("c", 640), fail)
        self.assertEqual(len(calls), 1)
        self.assertEqual(frames_mod.live_state()["backoff"], ["c:640"])
        # The harness's prime ignores a backoff.
        self.assertIsNone(frames_mod.live_refresh(("c", 640), fail, wait=2))
        self.assertEqual(len(calls), 2)

    def test_a_fetch_from_before_a_clear_is_not_published(self):
        import threading
        gate = threading.Event()

        def fetch(key):
            gate.wait(5)
            return self.source
        self.assertIsNone(frames_mod.live_fetch(("c", 640), fetch))
        frames_mod.live_clear()
        gate.set()
        self._wait_idle()
        self.assertIsNone(frames_mod.live_peek(("c", 640)))

    def test_a_conversion_from_before_a_refresh_is_not_published(self):
        key = ("c", 640)
        frames_mod._live[key] = [time.monotonic(), self.source, 0, time.time()]
        newer = _checker_jpeg(sq=20)

        def make(data):
            frames_mod._refresh(key, lambda k: newer)  # refreshed mid-conversion
            return b"old blur"
        self.assertEqual(frames_mod.live_derive(key, 'blur', make), (None, 'busy'))
        self.assertNotIn((key, 'blur'), frames_mod._derived)
        self.assertNotEqual(frames_mod.live_derived(key, 'blur', lambda d: b"new"), b"old blur")

    def test_waiters_on_a_fetch_from_before_a_clear_get_nothing(self):
        import threading
        gate, started = threading.Event(), threading.Event()

        def fetch(key):
            started.set()
            gate.wait(5)
            return self.source
        got = []
        waiter = threading.Thread(target=lambda: got.append(
            frames_mod.live_fetch(("c", 640), fetch, wait=5)))
        waiter.start()
        self.assertTrue(started.wait(5))
        frames_mod.live_clear()
        gate.set()
        waiter.join(5)
        self.assertEqual(got, [None])
        self.assertIsNone(frames_mod.live_peek(("c", 640)))
        self.assertEqual(frames_mod.live_state()["backoff"], [])

    def test_an_oversized_still_is_a_failed_fetch(self):
        big = b"\xff\xd8\xff" + b"x" * frames_mod.LIVE_MAX_STILL
        self.assertIsNone(frames_mod.live_get(("c", 640), lambda k: big))
        self.assertNotIn(("c", 640), frames_mod._live)
        self.assertEqual(frames_mod.live_state()["backoff"], ["c:640"])

    def test_backoff_is_bounded_and_pruned(self):
        for i in range(frames_mod.BACKOFF_MAX + 50):
            frames_mod.live_get((f"f{i}", 640), lambda k: None)
        self.assertLessEqual(len(frames_mod._backoff), frames_mod.BACKOFF_MAX)
        # The newest are kept; expired ones go on the next insert or warm pass.
        self.assertIn((f"f{frames_mod.BACKOFF_MAX + 49}", 640), frames_mod._backoff)
        later = time.monotonic() + frames_mod.LIVE_BACKOFF + 1
        with frames_mod._live_lock:
            frames_mod._prune_backoff(later)
        self.assertEqual(len(frames_mod._backoff), 0)
        clock = MagicMock(monotonic=lambda: later, sleep=MagicMock(side_effect=[None, StopIteration]))
        with frames_mod._live_lock:
            frames_mod._backoff[("x", 640)] = later - 1
        with patch("cameras.frames.time", clock):
            with self.assertRaises(StopIteration):
                frames_mod._warm_loop(lambda key: None)
        self.assertEqual(len(frames_mod._backoff), 0)

    def test_still_cache_is_bounded(self):
        big = b"x" * (1024 * 1024)
        now = time.monotonic()
        for i in range(12):
            with frames_mod._live_lock:
                frames_mod._publish((f"c{i}", 640), big, now + i)
        self.assertLessEqual(sum(len(e[1]) for e in frames_mod._live.values()), frames_mod.LIVE_MAX_BYTES)
        self.assertIn(("c11", 640), frames_mod._live)
        for i in range(frames_mod.LIVE_MAX_ENTRIES + 5):
            with frames_mod._live_lock:
                frames_mod._publish((f"d{i}", 640), b"s", now + 100 + i)
        self.assertLessEqual(len(frames_mod._live), frames_mod.LIVE_MAX_ENTRIES)
        self.assertIn((f"d{frames_mod.LIVE_MAX_ENTRIES + 4}", 640), frames_mod._live)

    def test_derived_and_negative_caches_are_bounded(self):
        now = time.monotonic()
        for i in range(frames_mod.DERIVED_MAX_ENTRIES + 10):
            frames_mod._live[(f"c{i}", 640)] = [now, bytes(bytearray(b"s")), 0, time.time()]
            frames_mod.live_derive((f"c{i}", 640), 'blur', lambda d: b"b")
        self.assertEqual(len(frames_mod._derived), frames_mod.DERIVED_MAX_ENTRIES)
        for i in range(frames_mod.NEGATIVE_MAX + 10):
            frames_mod._live[(f"n{i}", 640)] = [now, bytes(bytearray(b"s")), 0, time.time()]
            frames_mod.live_derive((f"n{i}", 640), 'blur', lambda d: None)
        self.assertEqual(len(frames_mod._negative), frames_mod.NEGATIVE_MAX)

    def test_a_real_blur_fits_the_output_cap(self):
        for still in (self.source, _checker_jpeg(1920, 1080, 40), _checker_jpeg(1080, 1920, 20)):
            self.assertLessEqual(len(frames_mod.blurred(still)), frames_mod.DERIVED_MAX_BYTES)

    def test_decode_slots_are_released(self):
        key = ("c", 640)
        frames_mod._live[key] = [time.monotonic(), self.source, 0, time.time()]
        frames_mod.live_derive(key, 'blur', frames_mod.blurred)
        frames_mod.live_reset_derived()
        frames_mod.live_derive(key, 'blur', lambda d: (_ for _ in ()).throw(OSError("x")))
        for _ in range(frames_mod.DECODE_SLOTS):
            self.assertTrue(frames_mod._decode_slots.acquire(blocking=False))
        for _ in range(frames_mod.DECODE_SLOTS):
            frames_mod._decode_slots.release()
        self.assertEqual(frames_mod._deriving, {})
        self.assertEqual(frames_mod._decoding, 0)


class TrialTests(TestCase):
    """The #118 A/B's credentials (b20 only): the app holds no hub secret,
    a load id loads one page of its arm and sends one report, and only the
    harness's control token reaches the cache operations."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)
        for p in (patch.dict(os.environ, {"BDH_DATA_DIR": self.tmp}),
                  patch("cameras.policy.is_admin", return_value=True),
                  patch("cameras.views.get_protect_cameras", return_value=GUEST_SITES),
                  patch("cameras.protect_api.get_protect_cameras", return_value=GUEST_SITES),
                  patch("cameras.config.protect_sites", return_value=[{"host": "10.0.0.1", "api_key": "k"}]),
                  patch("cameras.views._register_streams_with_go2rtc"),
                  patch("cameras.frames._ensure_warmer")):
            p.start()
            self.addCleanup(p.stop)
        frames_mod.clear()
        self.addCleanup(frames_mod.clear)
        from . import trial
        self.trial = trial

    def report(self, token, **extra):
        body = {"trial": token, "reason": "complete", "ttfb_ms": 80, "tiles": [
            {"cam": "pub", "first_ms": 900, "window_ms": 10000, "dropped": 1, "total": 300,
             "complete": True, "transport": "webrtc", "poster": "inline", "poster_w": 32}], **extra}
        return self.client.post("/cameras/trial/report/", json.dumps(body), content_type="application/json")

    def test_load_id_picks_its_arm_once(self):
        token = self.trial.mint_load("sharp", 600)
        resp = self.client.get(f"/cameras/?trial={token}")
        self.assertEqual((resp.context["poster_arm"], resp.context["trial_id"]), ("sharp", token))
        again = self.client.get(f"/cameras/?trial={token}")
        self.assertEqual((again.context["poster_arm"], again.context["trial_id"]), ("blur", ""))
        stored = (__import__("pathlib").Path(self.tmp) / "cameras-trial.json").read_text()
        self.assertNotIn(token, stored)

    def test_one_report_per_load_within_the_window(self):
        token = self.trial.mint_load("blur", 600)
        self.assertEqual(self.report(token).status_code, 404)  # not loaded yet
        self.client.get(f"/cameras/?trial={token}")
        self.assertEqual(self.report(token).status_code, 200)
        self.assertEqual(self.report(token).status_code, 404)
        lines = self.trial.reports_path().read_text().splitlines()
        self.assertEqual(len(lines), 1)
        rec = json.loads(lines[0])
        self.assertEqual((rec["arm"], rec["tag"]), ("blur", self.trial.tag(token)))
        self.assertNotIn(token, lines[0])
        late = self.trial.mint_load("blur", 600)
        self.client.get(f"/cameras/?trial={late}")
        with patch("cameras.trial.time.time", return_value=time.time() + self.trial.REPORT_WINDOW + 1):
            self.assertEqual(self.report(late).status_code, 404)

    def test_consume_is_atomic(self):
        import threading
        token = self.trial.mint_load("none", 600)
        got = []
        threads = [threading.Thread(target=lambda: got.append(self.trial.consume_load(token)))
                   for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual((len(got), got.count("none"), got.count(None)), (8, 1, 7))

    def test_control_needs_the_header_token(self):
        control = self.trial.mint_control(600)
        load = self.trial.mint_load("blur", 600)
        url = "/cameras/trial/control/state/"
        self.assertEqual(self.client.post(url).status_code, 404)
        self.assertEqual(self.client.post(f"{url}?token={control}").status_code, 404)
        self.assertEqual(self.client.post(url, HTTP_X_CAMERAS_TRIAL_CONTROL=load).status_code, 404)
        self.assertEqual(self.client.post("/cameras/trial/control/nope/",
                                          HTTP_X_CAMERAS_TRIAL_CONTROL=control).status_code, 404)
        self.assertEqual(self.client.get(url, HTTP_X_CAMERAS_TRIAL_CONTROL=control).status_code, 405)
        resp = self.client.post(url, HTTP_X_CAMERAS_TRIAL_CONTROL=control)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("stats", resp.json())
        # A load id can't report as a control token either, nor the other way round.
        self.assertEqual(self.report(control).status_code, 404)

    def test_control_operations(self):
        control = self.trial.mint_control(600)
        h = {"HTTP_X_CAMERAS_TRIAL_CONTROL": control}
        url = "/cameras/trial/control/prime/"
        # PR #122 review 3, item 3: prime and the roster come from one
        # pinned tab, by exact slug; another NVR's camera never enters it.
        with patch("cameras.views._fetch_live", return_value=_checker_jpeg()) as fetch:
            self.assertEqual(self.client.post(url, **h).status_code, 400)
            self.assertEqual(self.client.post(url + "?site=nowhere", **h).status_code, 400)
            self.assertEqual(fetch.call_count, 0)
            primed = self.client.post(url + "?site=home", **h).json()
        self.assertEqual((primed["site"], primed["roster"]), ("home", ["pub", "shed"]))
        self.assertEqual(primed["primed"], {"pub": True, "shed": True})
        self.assertEqual(sorted(primed["state"]["stills"]), ["pub:640", "shed:640"])
        self.assertEqual(fetch.call_count, 2)
        state = self.client.post("/cameras/trial/control/state/?site=cabin", **h).json()
        self.assertEqual((state["site"], state["roster"]), ("cabin", ["priv"]))
        frames_mod.live_derive(("pub", 640), 'blur', frames_mod.blurred)
        state = self.client.post("/cameras/trial/control/reset/", **h).json()
        self.assertEqual((state["derived"], len(state["stills"])), (0, 2))
        state = self.client.post("/cameras/trial/control/clear/", **h).json()
        self.assertEqual((state["stills"], state["epoch"] > 0), ({}, True))

    def test_load_snapshot_matches_the_control_roster(self):
        """The page's load-time record lists the same tab's cameras the
        control op primes, so the harness can compare them."""
        control = self.trial.mint_control(600)
        h = {"HTTP_X_CAMERAS_TRIAL_CONTROL": control}
        roster = self.client.post("/cameras/trial/control/state/?site=home", **h).json()["roster"]
        token = self.trial.mint_load("blur", 600)
        self.client.get(f"/cameras/?site=home&trial={token}")
        _, info = self.trial.consume_report(token)
        self.assertEqual((info["site"], sorted(info["cams"])), ("home", sorted(roster)))
    def test_expired_credentials(self):
        token = self.trial.mint_load("blur", 60)
        control = self.trial.mint_control(60)
        with patch("cameras.trial.time.time", return_value=time.time() + 120):
            self.assertIsNone(self.trial.consume_load(token))
            self.assertEqual(self.client.post("/cameras/trial/control/state/",
                                              HTTP_X_CAMERAS_TRIAL_CONTROL=control).status_code, 404)

    def test_report_schema(self):
        clean = self.trial.clean_report
        self.assertIsNone(clean({"tiles": "x"}))
        out = clean({"tiles": [{"cam": "a" * 100, "first_ms": -5, "window_ms": 9999, "dropped": 1e9,
                                "complete": True, "transport": "evil", "poster": "inline", "x": 1}] * 40,
                     "ttfb_ms": "1", "reason": "nope", "extra": "dropped"})
        self.assertEqual(len(out["tiles"]), self.trial.MAX_TILES)
        tile = out["tiles"][0]
        self.assertEqual((len(tile["cam"]), tile["first_ms"], tile["dropped"]), (64, 0, self.trial.FRAMES_MAX))
        self.assertFalse(tile["complete"])  # a window under 10 s is never complete
        self.assertEqual((tile["transport"], tile["poster"]), ("", "inline"))
        self.assertNotIn("x", tile)
        self.assertNotIn("extra", out)
        self.assertEqual((out["ttfb_ms"], out["reason"]), (None, ""))
        token = self.trial.mint_load("blur", 600)
        self.client.get(f"/cameras/?trial={token}")
        big = self.client.post("/cameras/trial/report/", "x" * (self.trial.MAX_REPORT_BYTES + 1),
                               content_type="application/json")
        self.assertEqual(big.status_code, 400)

    def test_load_ids_stay_out_of_the_log(self):
        token = self.trial.mint_load("blur", 600)
        with self.assertLogs("cameras", level="INFO") as logs:
            self.client.get(f"/cameras/?trial={token}")
            self.report(token)
        self.assertTrue(any(self.trial.tag(token) in line for line in logs.output))
        self.assertFalse(any(token in line for line in logs.output))

    def test_management_command(self):
        import io
        from django.core.management import call_command
        out = io.StringIO()
        call_command("cameras_trial", "mint-load", "--arm", "sharp", "--count", "3", "--ttl", "5m", stdout=out)
        tokens = out.getvalue().split()
        self.assertEqual(len(set(tokens)), 3)
        self.assertEqual([self.trial.consume_load(t) for t in tokens], ["sharp"] * 3)
        out = io.StringIO()
        call_command("cameras_trial", "mint-control", stdout=out)
        self.assertEqual(len(out.getvalue().split()), 1)

    def test_trial_page_is_not_stored_or_referred(self):
        token = self.trial.mint_load("blur", 600)
        for query in (f"?trial={token}", "?trial=spent-or-bogus"):
            with self.subTest(query=query[:12]):
                resp = self.client.get(f"/cameras/{query}")
                self.assertEqual(resp["Cache-Control"], "no-store")
                self.assertEqual(resp["Referrer-Policy"], "no-referrer")
        self.assertNotIn("Referrer-Policy", self.client.get("/cameras/"))

    def test_requests_never_create_the_store_and_fail_closed(self):
        """A ?trial= request can't write to /data, and an unusable data dir is
        no credential (the default page), never a 500."""
        resp = self.client.get("/cameras/?trial=nope")
        self.assertEqual((resp.status_code, resp.context["poster_arm"]), (200, "blur"))
        self.assertEqual(os.listdir(self.tmp), [])
        self.assertEqual(self.report("nope").status_code, 404)
        self.assertEqual(os.listdir(self.tmp), [])
        token = self.trial.mint_load("sharp", 600)
        with patch.object(self.trial, "_locked", side_effect=PermissionError(13, "denied")):
            self.assertIsNone(self.trial.consume_load(token))
            self.assertIsNone(self.trial.consume_report(token))
            resp = self.client.get(f"/cameras/?trial={token}")
            self.assertEqual((resp.status_code, resp.context["poster_arm"]), (200, "blur"))
            self.assertEqual(self.client.post(
                "/cameras/trial/control/state/", HTTP_X_CAMERAS_TRIAL_CONTROL="x").status_code, 404)

    def test_non_finite_numbers_are_refused(self):
        clean = self.trial.clean_report
        out = clean({"ttfb_ms": float("inf"), "tiles": [
            {"first_ms": float("nan"), "window_ms": float("inf"), "dropped": float("-inf"),
             "total": 300, "complete": True}]})
        tile = out["tiles"][0]
        self.assertEqual((out["ttfb_ms"], tile["first_ms"], tile["window_ms"], tile["dropped"]),
                         (None, None, None, None))
        self.assertFalse(tile["complete"])
        token = self.trial.mint_load("blur", 600)
        self.client.get(f"/cameras/?trial={token}")
        for literal in ("NaN", "Infinity", "-Infinity"):
            body = ('{"trial": "%s", "tiles": [{"cam": "pub", "first_ms": %s, "window_ms": 10000,'
                    ' "dropped": 0, "total": 300, "complete": true}]}' % (token, literal))
            resp = self.client.post("/cameras/trial/report/", body, content_type="application/json")
            self.assertEqual(resp.status_code, 400, literal)
        # Refused bodies don't use up the load's one report.
        self.assertEqual(self.report(token).status_code, 200)

    def test_huge_integers_are_clamped_not_a_server_error(self):
        """A JSON integer too big for float() (math.isfinite raised
        OverflowError -> 500) is clamped as an integer; one too long for
        Python's int parser is a 400 (PR #122 review 2, item 6)."""
        clean = self.trial.clean_report
        huge = 10 ** 400
        out = clean({"ttfb_ms": huge, "tiles": [{"first_ms": huge, "dropped": -huge, "total": huge}]})
        tile = out["tiles"][0]
        self.assertEqual((out["ttfb_ms"], tile["first_ms"], tile["dropped"]),
                         (self.trial.MS_MAX, self.trial.MS_MAX, 0))
        self.assertEqual(tile["total"], self.trial.FRAMES_MAX)
        self.assertIsInstance(tile["first_ms"], int)
        token = self.trial.mint_load("blur", 600)
        self.client.get(f"/cameras/?trial={token}")
        too_long = '{"trial": "%s", "tiles": [], "ttfb_ms": 1%s}' % (token, "0" * 5000)
        resp = self.client.post("/cameras/trial/report/", too_long, content_type="application/json")
        self.assertEqual(resp.status_code, 400)
        body = ('{"trial": "%s", "reason": "complete", "ttfb_ms": 1%s, "tiles": [{"cam": "pub",'
                ' "first_ms": 1%s, "window_ms": 10000, "dropped": 0, "total": 300, "complete": true}]}'
                % (token, "0" * 400, "0" * 400))
        resp = self.client.post("/cameras/trial/report/", body, content_type="application/json")
        self.assertEqual(resp.status_code, 200)
        rec = json.loads(self.trial.reports_path().read_text().splitlines()[-1])
        self.assertEqual(rec["ttfb_ms"], self.trial.MS_MAX)

    def test_filtered_is_kept_only_as_a_bool_and_loads_record_their_cameras(self):
        clean = self.trial.clean_report
        self.assertIs(clean({"tiles": [], "filtered": False})["filtered"], False)
        self.assertIs(clean({"tiles": [], "filtered": True})["filtered"], True)
        for bad in (None, 0, "no", [False]):
            self.assertIsNone(clean({"tiles": [], "filtered": bad})["filtered"], bad)
        self.assertIsNone(clean({"tiles": []})["filtered"])
        token = self.trial.mint_load("blur", 600)
        self.client.get(f"/cameras/?trial={token}")
        arm, info = self.trial.consume_report(token)
        self.assertEqual(arm, "blur")
        self.assertEqual(sorted(info), ["cache", "cams", "role", "show_events", "site"])
        self.assertTrue(all(isinstance(c, str) and c for c in info["cams"]))

    def test_unobserved_windows_are_incomplete(self):
        base = {"first_ms": 900, "window_ms": 10000, "dropped": 0, "total": 300, "complete": True}
        clean = self.trial.clean_report
        self.assertTrue(clean({"tiles": [base]})["tiles"][0]["complete"])
        for why in ("hidden", "no_counters", "no_frame", "short", "replaced"):
            self.assertFalse(clean({"tiles": [{**base, "unobserved": why}]})["tiles"][0]["complete"], why)
        self.assertFalse(clean({"tiles": [{**base, "total": None}]})["tiles"][0]["complete"])

    def test_gap_censored_is_kept_only_as_true(self):
        clean = self.trial.clean_report
        self.assertIs(clean({"tiles": [{"gap_ms": 31000, "gap_censored": True}]})["tiles"][0]["gap_censored"], True)
        for bad in (False, None, 1, "yes"):
            self.assertIs(clean({"tiles": [{"gap_censored": bad}]})["tiles"][0]["gap_censored"], False, bad)

    def test_store_is_locked_across_processes_and_written_atomically(self):
        import multiprocessing
        ctx = multiprocessing.get_context("fork")
        token = self.trial.mint_load("sharp", 600)
        results = ctx.Queue()

        def consume(q):
            q.put(self.trial.consume_load(token) or "")
        procs = [ctx.Process(target=consume, args=(results,)) for _ in range(6)]
        for p in procs:
            p.start()
        got = sorted(results.get(timeout=20) for _ in procs)
        for p in procs:
            p.join(10)
        self.assertEqual(got, [""] * 5 + ["sharp"])
        # Concurrent mints from several processes all land (no lost update).
        minted = ctx.Queue()
        procs = [ctx.Process(target=lambda q: q.put(self.trial.mint_load("blur", 600)), args=(minted,))
                 for _ in range(6)]
        for p in procs:
            p.start()
        tokens = [minted.get(timeout=20) for _ in procs]
        for p in procs:
            p.join(10)
        self.assertEqual([self.trial.consume_load(t) for t in tokens], ["blur"] * 6)
        # A failed write leaves the old store whole and no temp file behind.
        path = __import__("pathlib").Path(self.tmp) / "cameras-trial.json"
        before = path.read_text()
        with patch("cameras.trial.os.replace", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                self.trial.mint_load("blur", 600)
        self.assertEqual(path.read_text(), before)
        self.assertEqual(sorted(p.name for p in path.parent.iterdir() if p.name.endswith(".tmp")), [])