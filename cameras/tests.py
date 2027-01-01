import contextlib
import json
import unittest
import urllib.request
import urllib.parse
from django.test import SimpleTestCase, TestCase, TransactionTestCase, Client, override_settings, tag
from django.test.testcases import LiveServerThread
from django.core.servers.basehttp import ThreadedWSGIServer
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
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


def _no_real_nvr(real):
    """``requests.<method>`` that refuses any host but this machine.

    A test that forgets to mock Protect used to reach for a real address
    (10.0.0.5) and wait out a 15 s connect timeout in a background refresh,
    holding the shared refresh for the tests after it (#118 review of
    c50d394). Tests patch requests.get/post themselves; this is what's
    underneath when they don't.
    """
    import urllib.parse
    import requests

    def call(url, *args, **kwargs):
        if urllib.parse.urlsplit(str(url)).hostname not in ("127.0.0.1", "localhost", "::1"):
            raise requests.ConnectionError(f"tests don't reach a real host: {url}")
        return real(url, *args, **kwargs)
    return call


import requests as _requests  # noqa: E402

_network_patches = [patch.object(_requests, name, _no_real_nvr(getattr(_requests, name)))
                    for name in ("get", "post", "put", "patch", "delete")]


def setUpModule():
    # The real sites come from app state and the vault (see NvrSettingsTests);
    # the rest of this file configures sites with ``protect_settings``.
    _sites_patch.start()
    for p in _network_patches:
        p.start()


def tearDownModule():
    _sites_patch.stop()
    for p in _network_patches:
        p.stop()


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

        mock_register.assert_called_once_with('http://localhost:1984', cameras, ANY)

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
        self._sync_streams.assert_called_once_with('http://h:11900', {'front_door_talk': source}, ANY)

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

        self.assertIn('class="ptz-controls ptz-card"', content)
        self.assertIn('class="ptz-controls ptz-flow"', content)
        # Cached before preset lists: "Preset 1..4" chips, in the tile and in the phone flow
        self.assertEqual(content.count('class="ptz-btn"'), 8)
        for n in range(1, 5):
            self.assertIn(f'aria-label="Preset {n}"', content)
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

        self.assertNotIn('class="ptz-controls', content)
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

    def test_hub_proxy_model_keeps_only_the_apps_own_cookies(self):
        """hub_proxy_cookies() (the reload tests' model of the hub's app proxy)
        lets the session and CSRF cookies through and nothing else (#128)."""
        from django.conf import settings
        from django.test import RequestFactory

        header = f'{settings.SESSION_COOKIE_NAME}=s; cameras_site=mercer_island; {settings.CSRF_COOKIE_NAME}=c'
        with hub_proxy_cookies():
            request = RequestFactory().get('/cameras/', HTTP_COOKIE=header)
            self.assertEqual(request.COOKIES, {settings.SESSION_COOKIE_NAME: 's', settings.CSRF_COOKIE_NAME: 'c'})
        self.assertIn('cameras_site', RequestFactory().get('/cameras/', HTTP_COOKIE=header).COOKIES)

    @patch("cameras.views._register_streams_with_go2rtc")
    @patch("cameras.views.get_protect_cameras")
    def test_tabs_carry_an_unambiguous_site_key(self, mock_cameras, mock_register):
        """The page remembers the tab by the NVR's uid (#128): not a slug of
        its name ("Sun Peaks" and "Sun-Peaks" are both allowed), not its id (a
        slot a re-added NVR gets again). A site without one isn't remembered."""
        mock_cameras.return_value = [
            {'id': '1', 'uid': 'a1', 'name': 'Sun Peaks', 'host': '192.168.10.1', 'cameras': []},
            {'id': '2', 'uid': 'b2', 'name': 'Sun-Peaks', 'host': '192.168.1.26', 'cameras': []},
            {'id': '3', 'name': 'No Uid', 'host': '192.168.1.27', 'cameras': []},
        ]
        response = self.client.get("/cameras/")
        content = response.content.decode()
        self.assertEqual(response.context['site_keys'], ['site:a1', 'site:b2', ''])
        self.assertIn('data-site="0" data-site-name="Sun Peaks" data-site-key="site:a1"', content)
        self.assertIn('data-site="1" data-site-name="Sun-Peaks" data-site-key="site:b2"', content)
        self.assertIn('data-site="2" data-site-name="No Uid" data-site-key=""', content)
        self.assertIn('<script id="cam-site-keys" type="application/json">["site:a1", "site:b2", ""]</script>',
                      content)
        self.assertNotIn("document.cookie", content)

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

        # Once for the whole grid, on one go2rtc budget (review of 8fd068a).
        from cameras.deadline import Deadline
        mock_register.assert_called_once_with('http://localhost:1984', cams1 + cams2, ANY)
        self.assertIsInstance(mock_register.call_args.args[2], Deadline)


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


def hub_proxy_cookies():
    """Serve the live server's pages with the cookies a real hub lets through.

    On a hub an app is reached only through the hub's app proxy, which forwards
    the app's own session and CSRF cookies and drops every other one
    (BlackDiamondHub broker/proxy.py ``app_cookies``). A page that keeps state
    in its own cookie works against the bare live server and not on a hub
    (#128), so tests of state that must survive a reload run behind this.
    """
    from django.conf import settings
    from django.core.handlers.wsgi import WSGIRequest
    from django.http import parse_cookie

    def cookies(request):
        keep = {settings.SESSION_COOKIE_NAME, settings.CSRF_COOKIE_NAME}
        return {k: v for k, v in parse_cookie(request.META.get('HTTP_COOKIE', '')).items() if k in keep}
    return patch.object(WSGIRequest, 'COOKIES', property(cookies))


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


class _LiveServerHooks:
    """A WSGI wrapper for test-only server behaviour: the hub proxy's
    framing headers and a page delivered in two parts. Requests run
    concurrently, as on a hub (no turn-taking: the selenium job runs on
    Postgres, one connection per request thread, bdh-sdk#102)."""

    split = None  # see split_page_delivery
    hub_origin = None  # see hub_proxy_frame_headers

    def __init__(self, app):
        self.app = app

    def __call__(self, environ, start_response):
        hub_origin = _LiveServerHooks.hub_origin
        if hub_origin:
            start_response = _framed_by(hub_origin, start_response)
        result = self.app(environ, start_response)
        split = _LiveServerHooks.split
        if not (split and environ.get("PATH_INFO") == split[0]):
            return result
        try:
            body = b"".join(result)
        finally:
            if hasattr(result, "close"):
                result.close()
        return _slow_tail(body, *split[1:])

def _slow_tail(body, marker, pause):
    """``body`` up to the first ``<script`` after the last ``marker``, then
    ``pause`` seconds, then the rest (the server writes each part as it comes)."""
    cut = body.find(b"<script", body.rfind(marker))
    if cut < 0:
        yield body
        return
    yield body[:cut]
    time.sleep(pause)
    yield body[cut:]


@contextlib.contextmanager
def split_page_delivery(path, marker=b'class="camera-grid site-panel', pause=1.0):
    """Deliver the page at ``path`` the way a slow proxy can: the site tabs
    and every panel arrive, then nothing for ``pause`` seconds, then the
    scripts after the panels and the rest of the page. The browser paints the
    part it has in the meantime."""
    _LiveServerHooks.split = (path, marker, pause)
    try:
        yield
    finally:
        _LiveServerHooks.split = None


def _framed_by(hub_origin, start_response):
    def rewritten(status, headers, exc_info=None):
        headers = [(k, v) for k, v in headers if k.lower() != 'x-frame-options']
        headers.append(('Content-Security-Policy', f'frame-ancestors {hub_origin}'))
        return start_response(status, headers, exc_info)
    return rewritten


@contextlib.contextmanager
def hub_proxy_frame_headers(hub_origin):
    """The hub's app proxy's framing headers on every response: the app's
    X-Frame-Options dropped, ``frame-ancestors <hub origin>`` added
    (BlackDiamondHub broker/proxy.py DROP_RESPONSE and response_headers),
    so the hub shell on another origin can frame the app."""
    _LiveServerHooks.hub_origin = hub_origin
    try:
        yield
    finally:
        _LiveServerHooks.hub_origin = None


class _LiveServerHooksServer(ThreadedWSGIServer):
    def set_app(self, application):
        super().set_app(_LiveServerHooks(application))


class _LiveServerHooksThread(LiveServerThread):
    server_class = _LiveServerHooksServer


class WebsocketLiveServerTestCase(StaticLiveServerTestCase):
    """The live server, with the app's websockets (see :class:`WebsocketFront`).

    Live-server tests are tagged selenium and run on Postgres (bdh-sdk#102),
    where each request thread has its own database connection, so requests
    may overlap the way they do on a hub.
    """

    server_thread_class = _LiveServerHooksThread

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.ws_front = WebsocketFront(cls.server_thread.port, cls.server_thread.connections_override)
        cls.addClassCleanup(cls.ws_front.stop)

    @classproperty
    def live_server_url(cls):
        return f"http://{cls.host}:{cls.ws_front.port}"


@tag('selenium')
@override_settings(**protect_settings([]))
class LiveServerOverlapTests(WebsocketLiveServerTestCase):
    """The class of the talk and unlock flakes: pages whose requests overlap
    (the hub's display heartbeat and load reports, the page's own diag
    beacons) must keep their session, so their next POST passes CSRF.

    Tagged selenium so it runs on Postgres with real overlapping requests;
    on in-memory SQLite they share one connection (bdh-sdk#102)."""

    def test_overlapping_page_loads_keep_their_session(self):
        import re
        import requests
        from concurrent.futures import ThreadPoolExecutor

        cams = [{'name': 'Test Site', 'host': '192.168.10.1', 'cameras': [
            {'name': 'Test Cam', 'stream_name': 'test_cam', 'rtsp_url': 'rtsps://x',
             'rtsp_url_low': '', 'camera_id': 'cam1', 'is_ptz': False, 'ptz_presets': 0}]}]
        for p in (patch('cameras.views.get_protect_cameras', return_value=cams),
                  patch('cameras.views._register_streams_with_go2rtc'),
                  patch('cameras.views._cached_poster', return_value=None)):
            p.start()
            self.addCleanup(p.stop)
        url = self.live_server_url
        body = json.dumps({'maxStreams': 1, 'events': []})

        def visit(_):
            out = []
            with requests.Session() as s:
                page = s.get(f'{url}/cameras/', timeout=30)
                out.append(('page', page.status_code))
                token = re.search(r"'X-CSRFToken': '([^']+)'", page.text)
                if not token:
                    return out + [('no token', None)]
                for _ in range(3):
                    r = s.post(f'{url}/cameras/diag/events/', data=body, timeout=30,
                               headers={'Content-Type': 'application/json',
                                        'X-CSRFToken': token[1]})
                    out.append(('post', r.status_code))
            return out

        with self.assertLogs('cameras.views', 'WARNING'):
            with ThreadPoolExecutor(16) as pool:
                results = list(pool.map(visit, range(32)))
        bad = [r for r in results if r != [('page', 200)] + [('post', 204)] * 3]
        self.assertEqual(bad, [], f'{len(bad)} of {len(results)} visits failed')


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
        if CameraStreamSeleniumTests._touched:
            self._fresh_tab()
        self.driver.get('about:blank')
        self._reset_browser()

    # Set by _touch_on. After a pinch, headless Chrome can stop giving CDP touches to any
    # later page in that tab (they arrive as a bare click, no touch or pointer events); it
    # survives navigation and switching touch emulation off and on. A new tab doesn't have it.
    _touched = False

    def _fresh_tab(self):
        old = self.driver.current_window_handle
        self.driver.switch_to.new_window('tab')
        new = self.driver.current_window_handle
        self.driver.switch_to.window(old)
        self.driver.close()
        self.driver.switch_to.window(new)
        CameraStreamSeleniumTests._touched = False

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
            "localStorage.setItem('cameras.onlyStreams', 'x');"
            "localStorage.setItem('cameras.site', 'second_site');")
        self.driver.get('about:blank')
        self.setUp()
        self.assertEqual(self.driver.execute_cdp_cmd('Network.getAllCookies', {})['cookies'], [])
        self.driver.get(f'{self.live_server_url}/no-such-page/')  # any page on the origin
        self.assertEqual(self.driver.execute_script("return localStorage.length"), 0)
        self.driver.get('about:blank')

    def test_touch_reaches_the_next_test_after_a_pinch(self):
        """The class of the zoom-test flake: a pinch on one page left CDP touches arriving at
        the next test's page as a bare click, with no touch or pointer events."""
        import time

        self._popup_poster_open(stream_name='no_such_stream')
        self._touch_on()
        size = self.driver.execute_script("return [innerWidth, innerHeight]")
        self._pinch((size[0] / 2, size[1] / 2), 200, 400)
        self.doCleanups()
        self.tearDown()
        self.setUp()
        card = self._open_talk_page(bridge=False)
        self._touch_on()
        r = card.rect
        self._tap(r['x'] + r['width'] / 2, r['y'] + r['height'] / 2)
        time.sleep(.5)
        log = self.driver.execute_script("return __czlog")
        self.assertTrue(any(s.startswith('pointerdown:') and ':touch:' in s for s in log), log)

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

    # --- The site tab picked last on this device (#128) ---

    SHELL_SANDBOX = 'allow-scripts allow-same-origin allow-forms allow-popups'

    @staticmethod
    def _site(nvr_id, name, cameras=(), uid=None):
        return {'id': nvr_id, 'uid': uid or f'uid{nvr_id}', 'name': name, 'host': f'192.168.{nvr_id}.1',
                'cameras': [{'name': f'{name} cam', 'stream_name': 'test_cam', 'camera_id': ''} for _ in cameras]}

    @contextlib.contextmanager
    def _serving_sites(self, sites):
        """The Cameras page for ``sites`` (a list the test may change), as an
        admin, behind the hub proxy's cookie filter."""
        with hub_proxy_cookies(), \
                patch('cameras.policy.is_admin', return_value=True), \
                patch('cameras.config.protect_sites', side_effect=lambda: [{'name': s['name']} for s in sites]), \
                patch('cameras.views.get_protect_cameras', side_effect=lambda: [dict(s) for s in sites]), \
                patch('cameras.views._register_streams_with_go2rtc'):
            yield

    def _site_shown(self):
        return self.driver.execute_script(
            "return document.readyState === 'complete' && "
            "[document.querySelector('.site-tab.active')?.dataset.site, "
            "document.querySelector('.site-panel.active')?.dataset.site, "
            "document.querySelectorAll('.site-tab.active').length, "
            "document.querySelectorAll('.site-panel.active').length, "
            "document.documentElement.classList.contains('cam-site-pending')]")

    def _assert_tab(self, expected, why):
        """Tab and panel ``expected`` are the one shown, and nothing is left hidden."""
        from selenium.common.exceptions import TimeoutException
        from selenium.webdriver.support.ui import WebDriverWait

        want = [expected, expected, 1, 1, False]
        try:
            WebDriverWait(self.driver, 10).until(lambda d: self._site_shown() == want)
        except TimeoutException:
            pass  # the assertion below says what was shown instead
        self.assertEqual(self._site_shown(), want, why)

    def _tap_tab(self, index):
        from selenium.webdriver.common.by import By
        self.driver.find_element(By.CSS_SELECTOR, f'.site-tab[data-site="{index}"]').click()
        self._assert_tab(str(index), f'tapped tab {index}')

    def _on_new_document(self, source):
        """Run ``source`` in every new document before its own scripts."""
        ident = self.driver.execute_cdp_cmd('Page.addScriptToEvaluateOnNewDocument', {'source': source})
        self.addCleanup(self.driver.execute_cdp_cmd, 'Page.removeScriptToEvaluateOnNewDocument', ident)

    def _in_shell(self, path='/cameras/'):
        """Open the page as the hub does and switch into it.

        broker/templates/broker/shell.html serves the app in an iframe with
        these sandbox and allow attributes, on the app's own port
        (broker/views.py ``_app_src``: ``remote.app_origin(spec.port, ...)``),
        so the app is a different origin of the same site as the shell, and
        the app proxy's headers let the shell frame it. Here the shell is the
        live server's own port and the app the front port; the calling test
        wraps this in ``hub_proxy_frame_headers(self._shell_origin())``.
        """
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support import expected_conditions as EC
        from selenium.webdriver.support.ui import WebDriverWait

        self.driver.switch_to.default_content()
        self.driver.get(f'{self._shell_origin()}/no-such-page/')
        self.driver.execute_script(
            "const f = document.createElement('iframe');"
            "f.id = 'bdh-app-frame'; f.setAttribute('sandbox', arguments[1]);"
            "f.setAttribute('allow', 'autoplay; fullscreen');"
            "f.style.width = '1280px'; f.style.height = '800px';"
            "f.src = arguments[0]; document.body.replaceChildren(f);",
            self.live_server_url + path, self.SHELL_SANDBOX)
        WebDriverWait(self.driver, 10).until(EC.frame_to_be_available_and_switch_to_it((By.ID, 'bdh-app-frame')))
        self.assertNotEqual(self.driver.execute_script("return location.origin"),
                            self._shell_origin(), 'the app is on its own origin')
        WebDriverWait(self.driver, 10).until(
            lambda d: d.execute_script("return !!document.querySelector('.site-tab')"),
            'the shell frames the Cameras page')

    def _shell_origin(self):
        return f'http://{self.host}:{self.server_thread.port}'

    def test_picked_site_tab_survives_every_reload_and_refresh(self):
        """The class of #128: a background reload or refresh must not reset the
        user's site tab. Served as a real hub serves it (only the app's own
        cookies get through), the tab picked last stays open across each path
        that reloads or refreshes the page; an explicit ?site= still wins."""
        from selenium.webdriver.support.ui import WebDriverWait

        page = f'{self.live_server_url}/cameras/'
        sites = [self._site('1', 'Sun Peaks'), self._site('2', 'Mercer Island')]
        try:
            with self._serving_sites(sites), hub_proxy_frame_headers(self._shell_origin()):
                self.driver.get(page)
                self._assert_tab('0', 'a device that never picked a tab opens the first')
                self._tap_tab(1)

                # In-page refreshes: the events rail and push resync, stream
                # reconnects, fullscreen exit, the screen waking.
                self.driver.execute_script(
                    "document.dispatchEvent(new Event('visibilitychange'));"
                    "document.dispatchEvent(new Event('fullscreenchange'));"
                    "window.dispatchEvent(new Event('pageshow'));"
                    "window.dispatchEvent(new Event('online'));"
                    "window.dispatchEvent(new Event('focus'));")
                time.sleep(1)
                self._assert_tab('1', 'in-page refresh events')

                # The hub's update, sign-in and remote reloads: location.reload().
                self.driver.execute_script("location.reload()")
                WebDriverWait(self.driver, 10).until(
                    lambda d: d.execute_script("return performance.getEntriesByType('navigation')[0]?.type")
                    == 'reload')
                self._assert_tab('1', 'location.reload()')
                self.driver.refresh()
                self._assert_tab('1', 'browser refresh')

                # A fresh load of the app URL (the app restarting behind the
                # hub's "starting" page).
                self.driver.get('about:blank')
                self.driver.get(page)
                self._assert_tab('1', 'fresh load')

                # ?site= picks the tab explicitly, without replacing the pick.
                self.driver.get(page + '?site=sun_peaks')
                self._assert_tab('0', '?site= wins')
                self.driver.get(page)
                self._assert_tab('1', 'the pick outlives a ?site= visit')

                # In the hub's shell: pick inside the iframe, then the shell
                # reloads and re-creates it, both ways.
                self._in_shell()
                self._tap_tab(0)
                self._in_shell()
                self._assert_tab('0', 'shell reloaded after picking the first tab in its iframe')
                self._tap_tab(1)
                self._in_shell()
                self._assert_tab('1', 'shell reloaded after picking the second tab in its iframe')

                # The framed app and the app opened on its own share the pick.
                self._tap_tab(0)
                self.driver.switch_to.default_content()
                self.driver.get(page)
                self._assert_tab('0', 'opened on its own after picking in the shell')
        finally:
            self.driver.switch_to.default_content()

    def test_picked_site_tab_paints_and_streams_first(self):
        """The restored tab is the first one painted and the first whose
        players start: the default (home) site is never shown or started,
        even while a slow response has delivered the tabs but not the rest."""
        from selenium.webdriver.support.ui import WebDriverWait

        page = f'{self.live_server_url}/cameras/'
        sites = [self._site('1', 'Sun Peaks', cameras=[1]), self._site('2', 'Mercer Island', cameras=[1])]
        with self._serving_sites(sites):
            self.driver.get(page)
            self._tap_tab(1)
            self.driver.get('about:blank')
            # Every frame's pre-paint state, and each player as it starts.
            self._on_new_document("""
                window.__painted = []; window.__started = [];
                const visible = el => el && getComputedStyle(el).visibility === 'visible'
                    && getComputedStyle(el).display !== 'none';
                (function sample() {
                    const tab = document.querySelector('.site-tab.active');
                    const panel = document.querySelector('.site-panel.active');
                    if (visible(document.querySelector('.sitebar')) && tab) __painted.push('tab' + tab.dataset.site);
                    if (visible(panel)) __painted.push('panel' + panel.dataset.site);
                    requestAnimationFrame(sample);
                })();
                new MutationObserver(records => records.forEach(r => {
                    if (r.target.dataset.active) __started.push(r.target.dataset.site);
                })).observe(document, {subtree: true, attributes: true, attributeFilter: ['data-active']});
            """)
            with split_page_delivery('/cameras/'):
                self.driver.get(page)
                WebDriverWait(self.driver, 20).until(
                    lambda d: d.execute_script("return window.__started.length > 0"), 'no player started')
            self._assert_tab('1', 'restored')
            painted = set(self.driver.execute_script("return window.__painted"))
            self.assertEqual(painted, {'tab1', 'panel1'}, 'only the restored tab was ever paintable')
            self.assertEqual(self.driver.execute_script("return window.__started")[0], '1')
            self.assertNotIn('0', self.driver.execute_script("return window.__started"),
                             "the default site's players never started")

    def test_blocked_storage_opens_the_default_tab_without_errors(self):
        """Storage that throws (blocked, disabled) leaves the server's tab,
        tabs still switch, and no script error escapes."""
        page = f'{self.live_server_url}/cameras/'
        sites = [self._site('1', 'Sun Peaks'), self._site('2', 'Mercer Island')]
        self._on_new_document("""
            window.__errors = []; window.__blocked = 0;
            addEventListener('error', e => __errors.push(String(e.message)));
            addEventListener('unhandledrejection', e => __errors.push(String(e.reason)));
            Object.defineProperty(window, 'localStorage', {configurable: true, get() {
                window.__blocked++; throw new DOMException('c128 storage blocked', 'SecurityError');
            }});
        """)
        with self._serving_sites(sites):
            self.driver.get(page)
            self._assert_tab('0', 'default tab')
            self._tap_tab(1)
            self.driver.refresh()
            self._assert_tab('0', 'nothing could be stored: the default tab')
            self._tap_tab(1)
            self.assertGreater(self.driver.execute_script("return window.__blocked"), 0, 'storage was blocked')
            errors = self.driver.execute_script("return window.__errors")
            self.assertEqual([e for e in errors if 'storage blocked' in e], [], errors)

    def test_stored_site_is_matched_exactly_and_ignored_when_gone(self):
        """Names that slug alike ("Sun Peaks", "Sun-Peaks") reopen the right
        tab; a stored site that is unknown, was removed, or was removed and
        another added in its slot (same NVR id, new uid) opens the default."""
        page = f'{self.live_server_url}/cameras/'
        sites = [self._site('1', 'Sun Peaks'), self._site('2', 'Sun-Peaks')]
        with self._serving_sites(sites):
            self.driver.get(page)
            self._tap_tab(1)
            self.driver.refresh()
            self._assert_tab('1', 'Sun-Peaks, not the first site with its slug')

            self.driver.execute_script("localStorage.setItem('cameras.site', 'site:gone')")
            self.driver.refresh()
            self._assert_tab('0', 'an unknown stored site')

            self._tap_tab(1)
            sites[1:] = [self._site('2', 'Lodge', uid='uid2-readded')]  # removed, another added in slot 2
            self.driver.refresh()
            self._assert_tab('0', 'the stored site was removed and its slot reused')

            self._tap_tab(1)
            sites[1:] = [self._site('3', 'Mercer Island')]  # removed
            self.driver.refresh()
            self._assert_tab('0', 'the stored site was removed')
            self._tap_tab(1)
            self.driver.refresh()
            self._assert_tab('1', 'the new pick replaces the stale one')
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

        The test taps a camera with a low-res stream, so fullscreen opens a
        new high-res connection, and requires a socket opened after the tap
        to be up within 5 seconds.  We check the connection rather than
        video.readyState because Chrome headless may not render video in
        fullscreen mode, but the connection, which is what safeDisconnect
        protects, is fully testable.  If the race condition regresses, the
        new socket gets killed and won't reopen for 15s, failing the wait.
        """
        card = self._open_hi_low_grid()
        self._enter_fullscreen_new_stream(card, timeout=5)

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

    # Chromium sets document.fullscreenElement before it fires
    # fullscreenchange (next animation frame), and the page applies sound,
    # talk and stream state in its fullscreenchange handlers. Waiting on
    # fullscreenElement alone can act or assert before they ran (#116).
    # This listener is added after the page's, so it runs after them.
    FS_WATCH = """
        if (!window.__fsHandled) {
            window.__fsHandled = {n: 0, el: null};
            document.addEventListener('fullscreenchange', () => {
                window.__fsHandled.n++;
                window.__fsHandled.el = document.fullscreenElement;
            });
        }
        return window.__fsHandled.n;
    """

    def _watch_fullscreen(self):
        """Start counting handled fullscreenchanges; returns the count so far."""
        return self.driver.execute_script(self.FS_WATCH)

    def _wait_fullscreen_handled(self, since, element, timeout=3):
        """Wait until the page has handled a fullscreenchange after `since`
        that left `element` (None: nothing) in fullscreen.

        CI's Chrome supports fullscreen, so not getting there is a failure,
        never a skip."""
        from selenium.webdriver.support.ui import WebDriverWait

        WebDriverWait(self.driver, timeout).until(
            lambda d: d.execute_script(
                "const h = window.__fsHandled;"
                "return h.n > arguments[1] && h.el === arguments[0]"
                " && document.fullscreenElement === arguments[0];", element, since),
            'the page never handled ' + ('leaving fullscreen' if element is None
                                         else 'entering fullscreen on the tapped card'))

    def _open_talk_page(self, bridge=True, mic_only=False):
        """Camera page in fullscreen on the door1 camera, once the page has
        handled entering it."""
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        self._patch_talk_cams(bridge, mic_only)
        self.driver.get(f'{self.live_server_url}/cameras/')
        card = WebDriverWait(self.driver, 10).until(
            lambda d: d.find_element(By.CSS_SELECTOR, '.cam-card[data-camera-id="door1"]'))
        seen = self._watch_fullscreen()
        card.find_element(By.CSS_SELECTOR, '.cam-touch-overlay').click()
        self._wait_fullscreen_handled(seen, card)
        return card

    # The fullscreen stream tests watch the transition itself, so they need
    # one: with a low-res stream the grid plays test_cam_low and fullscreen
    # opens test_cam in a second, new player (hiStream), and leaving
    # fullscreen restarts the grid player. A camera without one keeps its
    # grid stream on entry, and the tests could pass on that old connection.
    def _use_hi_low_cam(self):
        """test_cam as a camera with a low-res stream (go2rtc test_cam_low)."""
        # Its own size gives it its own ffmpeg command and RTSP path (see
        # test_fullscreen_close_after_next_exits_completely).
        source = urllib.parse.quote('ffmpeg:virtual?video&size=320x240#video=h264', safe='')
        req = urllib.request.Request(
            f'{GO2RTC_CI_URL}/api/streams?name=test_cam_low&src={source}', method='PUT', data=b'')
        with urllib.request.urlopen(req, timeout=10):
            pass
        self.addCleanup(lambda: urllib.request.urlopen(urllib.request.Request(
            f'{GO2RTC_CI_URL}/api/streams?src=test_cam_low', method='DELETE'), timeout=10))
        cams = [{'name': 'Test Site', 'host': '192.168.10.1', 'cameras': [
            {'name': 'Test Cam', 'stream_name': 'test_cam', 'rtsp_url': 'rtsps://x',
             'rtsp_url_low': 'rtsps://x_low', 'camera_id': 'cam1', 'is_ptz': False,
             'ptz_presets': 0},
        ]}]
        for p in (
            patch('cameras.config.protect_sites', return_value=[{'name': 'Test Site'}]),
            patch('cameras.views.get_protect_cameras', return_value=cams),
            patch('cameras.views._register_streams_with_go2rtc'),
            patch('cameras.views._cached_poster', return_value=None),
        ):
            p.start()
            self.addCleanup(p.stop)
        # Cleanups run LIFO: leave the page before test_cam_low goes away.
        self.addCleanup(self.driver.get, 'about:blank')

    # Logs every socket that opens (with its go2rtc stream) and every socket
    # error, so a test can require a connection opened after a point.
    SOCKETS = """
        if (!window.__ws) {
            window.__ws = {opened: [], errors: []};
            const Orig = window.WebSocket;
            const Tracked = function (url, protocols) {
                const ws = protocols ? new Orig(url, protocols) : new Orig(url);
                const src = new URL(url, location.href).searchParams.get('src');
                ws.addEventListener('open', () => window.__ws.opened.push(src));
                ws.addEventListener('error', () => window.__ws.errors.push(
                    {url, time: Date.now(), readyState: ws.readyState}));
                return ws;
            };
            Tracked.prototype = Orig.prototype;
            for (const k of ['CONNECTING', 'OPEN', 'CLOSING', 'CLOSED']) Tracked[k] = Orig[k];
            window.WebSocket = Tracked;
        }
        return window.__ws.opened.length;
    """

    def _track_sockets(self):
        """Start logging sockets; returns how many have opened so far."""
        return self.driver.execute_script(self.SOCKETS)

    def _open_hi_low_grid(self):
        """The camera page with test_cam's grid tile showing frames; returns the card."""
        from selenium.webdriver.common.by import By

        self._use_hi_low_cam()
        self.driver.get(f'{self.live_server_url}/cameras/')
        self._wait_for_grid_video()
        self._track_sockets()
        return self.driver.find_element(By.CSS_SELECTOR, '.cam-card[data-camera-id="cam1"]')

    def _enter_fullscreen_new_stream(self, card, timeout=5):
        """Tap the tile and require a NEW high-res connection, opened after
        the tap and still up (a socket the page killed doesn't count)."""
        from selenium.webdriver.common.by import By

        opened = self._track_sockets()
        seen = self._watch_fullscreen()
        card.find_element(By.CSS_SELECTOR, '.cam-touch-overlay').click()
        self._wait_fullscreen_handled(seen, card)
        self._until(timeout, """
                const [card, since] = arguments;
                const hi = card.querySelector('video-stream.cam-hi');
                if (!hi || !hi.dataset.active) return false;
                if (!window.__ws.opened.slice(since).includes('test_cam')) return false;
                // video-rtc closes and nulls ws once WebRTC wins, so
                // either transport being up counts as connected.
                return hi.pcState === WebSocket.OPEN ||
                    (!!hi.ws && hi.ws.readyState === WebSocket.OPEN);
            """, (card, opened),
            f'no new high-res connection up within {timeout}s of entering fullscreen '
            '(safeDisconnect may be broken)', card, opened)

    STREAM_STATE = """
        const [card, since] = arguments;
        return {state: card.dataset.state, classes: card.className,
                opened: window.__ws.opened.slice(since), errors: window.__ws.errors.length,
                afterExit: window.__afterExit || null,
                players: [...card.querySelectorAll('video-stream')].map(el => ({
                    cls: el.className, mode: el.mode, active: !!el.dataset.active,
                    ws: el.ws ? el.ws.readyState : null, pc: el.pc ? el.pc.connectionState : null,
                    ready: el.video ? el.video.readyState : null,
                    t: el.video ? el.video.currentTime : null}))};
    """

    def _until(self, timeout, script, args, message, card, since):
        """WebDriverWait on a script; on timeout fail with the card's players,
        their transports and the sockets opened since `since`."""
        from selenium.common.exceptions import TimeoutException
        from selenium.webdriver.support.ui import WebDriverWait

        try:
            WebDriverWait(self.driver, timeout).until(lambda d: d.execute_script(script, *args))
        except TimeoutException:
            self.fail(f'{message}; page: {self.driver.execute_script(self.STREAM_STATE, card, since)}')

    # Armed by leaving fullscreen: notes what the grid player had at that
    # moment, then counts frames it presents from a different source, so
    # frames buffered before the transition never count.
    GRID_AFTER_EXIT = """
        const el = arguments[0], v = el.video;
        const src = () => v.srcObject || v.src;
        const a = window.__afterExit = {armed: false, old: null, frames: 0};
        document.addEventListener('fullscreenchange', () => {
            if (document.fullscreenElement || a.armed) return;
            Object.assign(a, {armed: true, old: src(), active: !!el.dataset.active,
                              framed: el.classList.contains('has-frame')});
        });
        const tick = () => {
            if (a.armed && src() && src() !== a.old) a.frames++;
            v.requestVideoFrameCallback(tick);
        };
        v.requestVideoFrameCallback(tick);
    """

    def _exit_fullscreen_grid_recovers(self, card, timeout=10):
        """Leave fullscreen and require the grid tile to be stopped, then
        reconnected (a new socket) and showing new frames."""
        from selenium.webdriver.support.ui import WebDriverWait

        low = card.find_element('css selector', 'video-stream:not(.cam-hi)')
        self.driver.execute_script(self.GRID_AFTER_EXIT, low)
        opened = self._track_sockets()
        seen = self._watch_fullscreen()
        self.driver.execute_script("document.exitFullscreen()")
        self._wait_fullscreen_handled(seen, None)
        at_exit = self.driver.execute_script("return window.__afterExit")
        self.assertTrue(at_exit['armed'])
        self.assertEqual((at_exit['active'], at_exit['framed']), (False, False),
                         'leaving fullscreen must stop the grid player and hide its old frame')
        WebDriverWait(self.driver, 2).until(
            lambda d: d.execute_script("return !document.querySelector('.cam-card.fs-pending')"),
            'fullscreen cover left on a tile after exit')
        self._until(
            timeout,
            "return window.__ws.opened.slice(arguments[0]).includes('test_cam_low')"
            " && window.__afterExit.frames >= 2", (opened,),
            f'grid stream did not reconnect and show new frames within {timeout}s of leaving fullscreen',
            card, opened)

    def _wait_talk_started(self):
        """Wait for the first bridge call and check it started talk.

        A failed talk-prepare POST also reaches the bridge, as a lone
        ['stop'] from talkFailed; waiting for "any call" took that for a
        start and failed later on a missing second call (#116)."""
        from selenium.webdriver.support.ui import WebDriverWait

        WebDriverWait(self.driver, 5).until(
            lambda d: d.execute_script("return window.__talkCalls.length > 0"))
        self.assertEqual(self.driver.execute_script("return window.__talkCalls"),
                         [['start', 'tk1', self._page_port()]],
                         'talk never started (the prepare POST failed?)')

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
        self._wait_talk_started()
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

        card = self._open_talk_page()
        card.find_element(By.CSS_SELECTOR, '.cam-talk').click()
        self._wait_talk_started()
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

    def _open_ptz_page(self, home=None, return_home_ms=None, others=(), kiosk=None, list_ms=None,
                       poll_ms=None, presets=None):
        """Admin camera page with one PTZ camera ("hot1"): Hottub (picture) and Stairs (none).
        Slot 1 fails to move. Returns the card. kiosk True: as on the wall display (window.BDHDisplay);
        True or False: the hub's messages (bdh.on) are caught in window.__bdhOn[type] and also
        delivered from window messages {bdh: 1, type}, as the SDK does. A threading.Event in
        self.move_gates[slot] holds that move's answer until set. self.ptz_cam is the camera
        dict the app reads (change it to change what Protect "has"); self.ptz_pending is what the
        app says about a background read (True: under way), self.list_calls counts list requests."""
        import io
        from PIL import Image
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        buf = io.BytesIO()
        Image.new('RGB', (64, 36), (40, 120, 200)).save(buf, 'JPEG')
        presets = presets if presets is not None else [{'slot': 0, 'label': 'Hottub', 'hash': 'ab12', 'picture': True},
                                                       {'slot': 1, 'label': 'Stairs', 'hash': '', 'picture': False}]
        cam = {'name': 'Hot Tub', 'stream_name': 'test_cam', 'rtsp_url': 'rtsps://x', 'rtsp_url_low': '',
               'camera_id': 'hot1', 'is_ptz': True, 'ptz_presets': len(presets), 'presets': presets, 'ptz_home': home}
        self.ptz_cam = cam
        extra = [{'name': name, 'stream_name': 'test_cam', 'rtsp_url': 'rtsps://x', 'rtsp_url_low': '',
                  'camera_id': f'other{i}', 'is_ptz': False, 'ptz_presets': 0} for i, name in enumerate(others)]
        cams = [{'id': '1', 'name': 'Test Site', 'host': '192.168.10.1', 'cameras': [cam] + extra}]
        self.moves = []
        self.move_gates = {}
        self.ptz_pending = False
        self.list_calls = 0

        def running(cid):
            self.list_calls += 1
            return self.ptz_pending
        self.addCleanup(lambda: [g.set() for g in self.move_gates.values()])

        def goto(cid, slot):
            self.moves.append(slot)
            gate = self.move_gates.get(slot)
            if gate:
                gate.wait(10)
            return slot == 0

        for p in (
            patch('cameras.policy.is_admin', return_value=True),
            patch('cameras.config.protect_sites', return_value=[{'id': '1', 'host': '192.168.10.1'}]),
            patch('cameras.views.get_protect_cameras', return_value=cams),
            patch('cameras.protect_api.get_protect_cameras', return_value=cams),
            patch('cameras.views._register_streams_with_go2rtc'),
            patch('cameras.views._cached_poster', return_value=None),
            patch('cameras.views.ptz_goto_preset', side_effect=goto),
            patch('cameras.views.ptz_mod.picture', return_value=(buf.getvalue(), '"p1"')),
            patch('cameras.views.ptz_mod.running', side_effect=running),
        ):
            p.start()
            self.addCleanup(p.stop)
        init = ''
        if return_home_ms:
            init += f'window.__ptzReturnHomeMs = {int(return_home_ms)};'
        if list_ms is not None:
            init += f'window.__ptzListMs = {int(list_ms)};'
        if poll_ms:
            init += f'window.__ptzPollMs = {int(poll_ms)};'
        if kiosk is not None:
            init += ('window.BDHDisplay = {};' if kiosk else '') + (
                'window.__bdhOn = {};'
                'window.bdh = {on: (type, fn) => { window.__bdhOn[type] = fn;'
                ' addEventListener("message", e => e.data && e.data.bdh === 1 && e.data.type === type && fn(e.data)); }};')
        if init:
            sid = self.driver.execute_cdp_cmd('Page.addScriptToEvaluateOnNewDocument', {'source': init})['identifier']
            self.addCleanup(self.driver.execute_cdp_cmd, 'Page.removeScriptToEvaluateOnNewDocument',
                            {'identifier': sid})
        django_cache.clear()
        clear = ('Storage.clearDataForOrigin', {'origin': self.live_server_url, 'storageTypes': 'local_storage'})
        self.driver.execute_cdp_cmd(*clear)
        self.addCleanup(self.driver.execute_cdp_cmd, *clear)
        self.driver.get(f'{self.live_server_url}/cameras/')
        return WebDriverWait(self.driver, 10).until(
            lambda d: d.find_element(By.CSS_SELECTOR, '.cam-card[data-camera-id="hot1"]'))

    def _pressed(self):
        """Slots shown as where the camera is, per copy of the row (in the tile, under it)."""
        return self.driver.execute_script("""
            return [...document.querySelectorAll('.ptz-controls')].map(g =>
                [...g.querySelectorAll('.ptz-btn[aria-pressed="true"]')].map(b => Number(b.dataset.slot)));
        """)

    def _tap_preset(self, slot):
        self.driver.execute_script(
            "document.querySelector('.ptz-card .ptz-btn[data-slot=\"' + arguments[0] + '\"]').click();", slot)

    def test_ptz_highlight_follows_the_camera(self):
        """The tapped preset lights up once the camera accepts; a refused move keeps the
        old highlight and says so; after the return-home time it goes to home (none here)."""
        from selenium.webdriver.support.ui import WebDriverWait

        self._open_ptz_page(home=None, return_home_ms=2500)
        self.assertEqual(self._pressed(), [[], []], "nothing lit before any tap when home is no preset")
        self._tap_preset(0)
        WebDriverWait(self.driver, 5).until(lambda d: self._pressed() == [[0], [0]])
        # On the grid the hub draws the notice (bdh.toast); in fullscreen, see below.
        self.driver.execute_script(
            "window.__toasts = []; window.bdh = window.bdh || {};"
            "bdh.toast = (m, l) => { __toasts.push([m, l]); return true; };")
        self._tap_preset(1)
        WebDriverWait(self.driver, 5).until(lambda d: d.execute_script("return window.__toasts.length"))
        self.assertEqual(self.driver.execute_script("return window.__toasts"),
                         [["Couldn't move the camera. Try again.", "error"]])
        self.assertFalse(self._shown(self.driver.find_element('css selector', '.ptz-card'), '.ptz-toast'))
        self.assertEqual(self._pressed(), [[0], [0]], "a refused move leaves the highlight where it was")
        self.assertEqual(self.moves, [0, 1])
        WebDriverWait(self.driver, 6).until(lambda d: self._pressed() == [[], []])

    def test_ptz_home_preset_and_pictures_in_fullscreen(self):
        """On load the preset at home is lit; it comes back there after the return-home time.
        Fullscreen shows the saved picture from the app's endpoint, a number where there is none."""
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        card = self._open_ptz_page(home=1, return_home_ms=2500)
        self.assertEqual(self._pressed(), [[1], [1]])
        self._tap_preset(0)
        WebDriverWait(self.driver, 5).until(lambda d: self._pressed() == [[0], [0]])
        WebDriverWait(self.driver, 6).until(lambda d: self._pressed() == [[1], [1]])

        self.assertIsNone(card.find_element(By.CSS_SELECTOR, '.ptz-btn[data-slot="0"] img').get_dom_attribute('src'),
                          "pictures load only in fullscreen")
        seen = self._watch_fullscreen()
        card.find_element(By.CSS_SELECTOR, '.cam-touch-overlay').click()
        self._wait_fullscreen_handled(seen, card)
        # Hidden by default: only "Views"; tapping it shows the cards without leaving fullscreen.
        self.assertTrue(self._shown(card, '.ptz-views'))
        self.assertFalse(self._shown(card, '.ptz-body'))
        card.find_element(By.CSS_SELECTOR, '.ptz-views').click()
        self.assertTrue(self._shown(card, '.ptz-body'))
        self.assertTrue(self.driver.execute_script("return document.fullscreenElement === arguments[0];", card))
        WebDriverWait(self.driver, 5).until(lambda d: d.execute_script(
            "const i = arguments[0].querySelector('.ptz-btn[data-slot=\"0\"] img');"
            "return i.complete && i.naturalWidth === 64 && i.getClientRects().length > 0;", card))
        src = card.find_element(By.CSS_SELECTOR, '.ptz-btn[data-slot="0"] img').get_attribute('src')
        self.assertTrue(src.startswith(f'{self.live_server_url}/cameras/ptz/thumb/hot1/0/'), src)
        self.assertTrue(self._shown(card, '.ptz-btn[data-slot="1"] .ptz-num'), "no picture: the number")
        self.assertTrue(self._shown(card, '.ptz-head'))
        self.assertEqual(card.find_element(By.CSS_SELECTOR, '.ptz-head').text.strip(), 'Point the camera at')

        # A fullscreen tile hides the hub's notices, so a failed move says so on the tile.
        self.driver.execute_script("bdh.toast = () => { throw new Error('hub toast used in fullscreen'); };")
        card.find_element(By.CSS_SELECTOR, '.ptz-btn[data-slot="1"]').click()
        WebDriverWait(self.driver, 5).until(lambda d: self._shown(card, '.ptz-toast.show'))
        self.assertEqual(card.find_element(By.CSS_SELECTOR, '.ptz-toast').text, "Couldn't move the camera. Try again.")
        self.assertEqual(self._pressed()[0], [1], "still lit where the camera is")

    def test_ptz_chips_never_cover_the_name_at_desktop_widths(self):
        """1280-1920 px with a long preset name: the chips stay inside the tile, clear of
        the camera's name (moved above it when they don't fit beside it), and the long
        name is cut with an ellipsis, not wrapped. Both as the hero tile and as an
        ordinary tile (chips on hover)."""
        from selenium.webdriver.common.action_chains import ActionChains
        from selenium.webdriver.support.ui import WebDriverWait

        long_name = 'Top of the World looking down the valley'
        orig = self.driver.get_window_size()
        self.addCleanup(self.driver.set_window_size, orig['width'], orig['height'])
        layouts = {
            'hero': ['Backyard', 'Garage', 'Deck', 'Driveway'],             # PTZ camera is the hero tile
            'tile': ['Doorbell', 'Backyard', 'Garage', 'Deck', 'Driveway'],  # the doorbell is (Sun Peaks)
        }
        for layout, others in layouts.items():
            with patch('cameras.views._page_presets', return_value=[
                    {'slot': i, 'number': i + 1, 'label': name, 'picture_url': ''}
                    for i, name in enumerate(['Hottub', long_name, 'Stairs', 'Preset 4'])]):
                card = self._open_ptz_page(others=others)
            self.assertEqual('hero' in card.get_attribute('class'), layout == 'hero')
            for width in (1280, 1440, 1680, 1920):
                with self.subTest(layout=layout, width=width):
                    self.driver.set_window_size(width, 1080)
                    WebDriverWait(self.driver, 3).until(lambda d: d.execute_script(
                        "return window.innerWidth <= arguments[0];", width))
                    if layout == 'hero':
                        # Hidden: one 48 px "Views" pill in the corner, clear of the name.
                        self.driver.execute_script(
                            "arguments[0].querySelector('.ptz-card').dataset.ptzState = 'hidden';"
                            "arguments[0].dispatchEvent(new MouseEvent('mouseenter'));", card)
                        WebDriverWait(self.driver, 3).until(lambda d: d.execute_script("""
                            const card = arguments[0], r = e => card.querySelector(e).getBoundingClientRect();
                            const c = card.getBoundingClientRect(), p = r('.ptz-card .ptz-views'), l = r('.cam-label');
                            const inside = p.height >= 48 && p.left >= c.left && p.right <= c.right
                                && p.top >= c.top && p.bottom <= c.bottom && c.right - p.right <= 20;
                            const clear = p.right <= l.left || p.left >= l.right || p.bottom <= l.top || p.top >= l.bottom;
                            return inside && clear;
                        """, card), f'Views pill clipped or over the name at {width}px')
                        self.driver.execute_script(
                            "arguments[0].querySelector('.ptz-card').dataset.ptzState = 'shown';", card)
                    ActionChains(self.driver).move_to_element(card).perform()
                    self.driver.execute_script("arguments[0].dispatchEvent(new MouseEvent('mouseenter'));", card)
                    WebDriverWait(self.driver, 3).until(lambda d: d.execute_script("""
                        const card = arguments[0], r = e => card.querySelector(e).getBoundingClientRect();
                        const c = card.getBoundingClientRect(), p = r('.ptz-card .ptz-list'), l = r('.cam-label');
                        const inside = p.width > 0 && p.left >= c.left && p.right <= c.right
                            && p.top >= c.top && p.bottom <= c.bottom;
                        const clear = p.right <= l.left || p.left >= l.right || p.bottom <= l.top || p.top >= l.bottom;
                        return inside && clear;
                    """, card), f'{layout}: chips overlap the name or leave the tile at {width}px')
                    text = self.driver.execute_script(
                        "const t = arguments[0].querySelector('.ptz-card .ptz-btn[data-slot=\"1\"] .ptz-text');"
                        "const s = getComputedStyle(t), b = t.closest('.ptz-btn');"
                        "return [s.webkitLineClamp, t.getBoundingClientRect().height <= 2.6 * parseFloat(s.fontSize),"
                        " t.getBoundingClientRect().height > 1.5 * parseFloat(s.fontSize),"
                        " b.getBoundingClientRect().height >= 48, b.getAttribute('aria-label')];", card)
                    self.assertEqual(text, ['2', True, True, True, long_name])
                    self.assertFalse(self._shown(card, '.ptz-card .ptz-glyph') if layout == 'hero' else False,
                                     'no crosshair on the hero row')

    def test_ptz_views_toggle_is_kept_shared_and_reset_by_the_screensaver(self):
        """Hero tile: hidden by default behind "Views". Showing it survives a reload and is the
        same state in fullscreen; neither toggle opens or closes fullscreen; focus moves to the
        other toggle. On the wall display the screensaver hides it again."""
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        orig = self.driver.get_window_size()
        self.addCleanup(self.driver.set_window_size, orig['width'], orig['height'])
        self.driver.set_window_size(1920, 1080)
        others = ['Backyard', 'Garage', 'Deck', 'Driveway']
        card = self._open_ptz_page(others=others, kiosk=True)
        self.assertIn('hero', card.get_attribute('class'))
        views = card.find_element(By.CSS_SELECTOR, '.ptz-views')
        self.assertTrue(self._shown(card, '.ptz-views'))
        self.assertFalse(self._shown(card, '.ptz-body'))
        self.assertEqual(views.get_attribute('aria-label'), 'Show camera views (2)')
        self.assertEqual(views.get_attribute('aria-expanded'), 'false')

        views.click()
        self.assertTrue(self._shown(card, '.ptz-body'))
        self.assertFalse(self._shown(card, '.ptz-views'))
        self.assertIsNone(self.driver.execute_script("return document.fullscreenElement;"))
        self.assertTrue(self.driver.execute_script(
            "return document.activeElement === arguments[0].querySelector('.ptz-hide-row');", card))
        self.assertEqual(self.driver.execute_script("return localStorage.getItem('cameras.ptzPresets.hot1');"),
                         'shown')

        self.driver.refresh()
        card = WebDriverWait(self.driver, 10).until(
            lambda d: d.find_element(By.CSS_SELECTOR, '.cam-card[data-camera-id="hot1"]'))
        WebDriverWait(self.driver, 5).until(lambda d: self._shown(card, '.ptz-body'))

        # Fullscreen shows the same state; hiding there stays in fullscreen.
        seen = self._watch_fullscreen()
        card.find_element(By.CSS_SELECTOR, '.cam-touch-overlay').click()
        self._wait_fullscreen_handled(seen, card)
        self.assertTrue(self._shown(card, '.ptz-hide-head'))
        self.assertFalse(self._shown(card, '.ptz-hide-row'))
        card.find_element(By.CSS_SELECTOR, '.ptz-hide-head').click()
        self.assertFalse(self._shown(card, '.ptz-body'))
        self.assertTrue(self.driver.execute_script("return document.fullscreenElement === arguments[0];", card))
        self.assertTrue(self.driver.execute_script(
            "return document.activeElement === arguments[0].querySelector('.ptz-views');", card))
        card.find_element(By.CSS_SELECTOR, '.ptz-views').click()
        self.assertTrue(self._shown(card, '.ptz-body'))
        self.assertTrue(self.driver.execute_script("return document.fullscreenElement === arguments[0];", card))
        self.driver.execute_script("return document.exitFullscreen();")
        WebDriverWait(self.driver, 5).until(lambda d: d.execute_script("return !document.fullscreenElement;"))
        self.assertTrue(self._shown(card, '.ptz-body'), "the grid keeps what fullscreen chose")

        # The wall's screensaver (the hub's {bdh: 1, type: 'screensaver'} message): every camera's
        # saved state goes back to hidden, also cameras not on this page.
        self.driver.execute_script("localStorage.setItem('cameras.ptzPresets.gone9', 'shown');"
                                   "localStorage.setItem('other.key', 'shown');"
                                   "window.postMessage({bdh: 1, type: 'screensaver', on: true}, '*');")
        WebDriverWait(self.driver, 3).until(lambda d: not self._shown(card, '.ptz-body'))
        self.assertTrue(self._shown(card, '.ptz-views'))
        self.assertEqual(self.driver.execute_script(
            "return ['cameras.ptzPresets.hot1', 'cameras.ptzPresets.gone9', 'other.key']"
            ".map(k => localStorage.getItem(k));"), ['hidden', 'hidden', 'shown'])

    def test_ptz_views_state_is_not_reset_off_the_wall(self):
        """Phones and desktops keep their choice: only the kiosk listens for the screensaver."""
        from selenium.webdriver.common.by import By

        orig = self.driver.get_window_size()
        self.addCleanup(self.driver.set_window_size, orig['width'], orig['height'])
        self.driver.set_window_size(1920, 1080)
        card = self._open_ptz_page(others=['Backyard', 'Garage', 'Deck', 'Driveway'], kiosk=False)
        card.find_element(By.CSS_SELECTOR, '.ptz-views').click()
        self.assertTrue(self._shown(card, '.ptz-body'))
        self.assertFalse(self.driver.execute_script("return 'screensaver' in window.__bdhOn;"))

    def test_ptz_phone_landscape_fullscreen_fits_beside_the_arrows(self):
        """844x390 fullscreen: "Views" and the shown presets stay on screen, 48 px tall, and
        clear of the camera arrows and the camera name (they used to run off the top)."""
        from selenium.webdriver.common.by import By

        # An exact viewport: headless window sizes include browser chrome and a minimum size.
        self.driver.execute_cdp_cmd('Emulation.setDeviceMetricsOverride',
                                    {'width': 844, 'height': 390, 'deviceScaleFactor': 1, 'mobile': False})
        self.addCleanup(self.driver.execute_cdp_cmd, 'Emulation.clearDeviceMetricsOverride', {})
        card = self._open_ptz_page(others=['Backyard'])
        self.assertEqual(self.driver.execute_script("return [innerWidth, innerHeight];"), [844, 390])
        seen = self._watch_fullscreen()
        card.find_element(By.CSS_SELECTOR, '.cam-touch-overlay').click()
        self._wait_fullscreen_handled(seen, card)
        boxes = """
            const card = arguments[0], box = e => { const b = e.getBoundingClientRect(); return [b.left, b.top, b.right, b.bottom]; },
              r = s => { const e = card.querySelector(s); return e && e.getClientRects().length ? box(e) : null; };
            const vis = [...card.querySelectorAll(arguments[1])].filter(e => e.getClientRects().length).map(box);
            return {card: box(card), prev: r('.cam-fs-prev'), next: r('.cam-fs-next'), label: r('.cam-label'),
                    close: r('.cam-fs-close'), vis};"""
        hit = lambda a, b: a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]
        for state, sel in (('hidden', '.ptz-views'), ('shown', '.ptz-controls')):
            if state == 'shown':
                card.find_element(By.CSS_SELECTOR, '.ptz-views').click()
            m = self.driver.execute_script(boxes, card, sel)
            self.assertGreaterEqual(m['next'][1] - m['close'][3], 8, "next arrow and close need a gap")
            self.assertTrue(m['vis'], state)
            for b in m['vis']:
                c = m['card']
                self.assertTrue(c[0] <= b[0] and c[1] <= b[1] and b[2] <= c[2] and b[3] <= c[3], (state, b, c))
                for other in ('prev', 'next', 'label'):
                    self.assertIsNotNone(m[other], other)
                    self.assertFalse(hit(b, m[other]), (state, other, b, m[other]))
        sizes = self.driver.execute_script(
            "return [...arguments[0].querySelectorAll('.ptz-btn, .ptz-hide-head')]"
            ".filter(e => e.getClientRects().length).map(e => e.getBoundingClientRect().height);", card)
        self.assertGreaterEqual(len(sizes), 2)
        self.assertTrue(all(h >= 48 for h in sizes), sizes)
        widths = self.driver.execute_script(
            "return [...arguments[0].querySelectorAll('.ptz-btn')].filter(e => e.getClientRects().length)"
            ".map(e => Math.round(e.getBoundingClientRect().width));", card)
        self.assertGreater(len(set(widths)), 1, f"chips as wide as their names, not equal boxes: {widths}")
        self.assertFalse(self._shown(card, '.ptz-glyph'), "no crosshair on the landscape chips")

    def _btn(self, slot):
        return self.driver.execute_script(
            "const b = document.querySelector('.ptz-card .ptz-btn[data-slot=\"' + arguments[0] + '\"]');"
            "return {pending: b.classList.contains('pending'), spinning: b.classList.contains('spinning'),"
            " width: b.offsetWidth, rowTop: b.offsetTop, nameOpacity: getComputedStyle(b.querySelector('.ptz-name')).opacity,"
            " textColor: getComputedStyle(b.querySelector('.ptz-text')).color,"
            " ring: getComputedStyle(b, '::after').animationName};", slot)

    def test_ptz_moves_go_one_at_a_time(self):
        """Pressed look at once, spinner only after 250 ms without moving anything; a tap while a
        move is on its way waits for it; the accepted move lights up even when the next is refused."""
        import time as _time
        from selenium.webdriver.support.ui import WebDriverWait

        orig = self.driver.get_window_size()
        self.addCleanup(self.driver.set_window_size, orig['width'], orig['height'])
        self.driver.set_window_size(1280, 900)
        self._open_ptz_page(others=['Backyard', 'Garage', 'Deck', 'Driveway'])
        self.driver.execute_script(
            "document.querySelector('.ptz-card .ptz-views').click();"
            "window.__toasts = []; window.bdh = window.bdh || {};"
            "bdh.toast = (m, l) => { __toasts.push([m, l]); return true; };")
        before = self._btn(0)
        gate = self.move_gates[0] = threading.Event()
        self._tap_preset(0)
        now = self._btn(0)
        self.assertEqual((now['pending'], now['spinning']), (True, False), "pressed at once, no spinner yet")
        _time.sleep(0.45)
        spin = self._btn(0)
        self.assertTrue(spin['spinning'])
        self.assertEqual((spin['width'], spin['rowTop']), (before['width'], before['rowTop']),
                         "the spinner changes neither the chip's width nor the row")
        self.assertEqual(spin['ring'], 'ptz-spin', "an amber ring runs round the chip")
        self.assertEqual((spin['nameOpacity'], spin['textColor']), (before['nameOpacity'], before['textColor']),
                         "the name keeps its full contrast while the camera moves")
        self.assertEqual(spin['nameOpacity'], '1')
        self._tap_preset(0)
        self.assertTrue(self._btn(0)['spinning'], "tapping it again keeps the spinner")

        self._tap_preset(1)
        _time.sleep(0.4)
        self.assertEqual(self.moves, [0], "waits for the move on its way")
        self.assertTrue(self._btn(1)['pending'])
        self.assertEqual(self._pressed(), [[], []], "nothing lit before the camera accepts")
        gate.set()
        WebDriverWait(self.driver, 5).until(lambda d: self.driver.execute_script("return window.__toasts.length"))
        self.assertEqual(self.moves, [0, 1])
        self.assertEqual(self.driver.execute_script("return window.__toasts"),
                         [["Couldn't move the camera. Try again.", "error"]])
        self.assertEqual(self._pressed(), [[0], [0]], "the accepted move stays lit when the next is refused")
        for slot in (0, 1):
            self.assertEqual((self._btn(slot)['pending'], self._btn(slot)['spinning']), (False, False))

    def test_ptz_sun_peaks_layout(self):
        """As at Sun Peaks: the PTZ camera is an ordinary tile, the doorbell the hero. Desktop
        hover shows its chips (with the crosshair), no "Views" on the tile; fullscreen follows the
        saved state; a touch screen (hover: none) never shows the hover chips."""
        from selenium.webdriver.common.action_chains import ActionChains
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        orig = self.driver.get_window_size()
        self.addCleanup(self.driver.set_window_size, orig['width'], orig['height'])
        self.driver.set_window_size(1920, 1080)
        card = self._open_ptz_page(others=['Doorbell', 'Backyard', 'Garage', 'Deck', 'Driveway'])
        self.assertNotIn('hero', card.get_attribute('class'))
        self.assertFalse(self._shown(card, '.ptz-views'))
        self.assertFalse(self._shown(card, '.ptz-card .ptz-list'))

        # A touch (headless Chrome reports hover: none, as the wall and phones do): no chips.
        self.driver.execute_cdp_cmd('Emulation.setTouchEmulationEnabled', {'enabled': True, 'maxTouchPoints': 1})
        self.addCleanup(self.driver.execute_cdp_cmd, 'Emulation.setTouchEmulationEnabled', {'enabled': False})
        r = self.driver.execute_script("const b = arguments[0].getBoundingClientRect();"
                                       "return [b.left + b.width / 2, b.top + 20];", card)
        point = [{'x': r[0], 'y': r[1]}]
        self.driver.execute_cdp_cmd('Input.dispatchTouchEvent', {'type': 'touchStart', 'touchPoints': point})
        self.assertFalse(self._shown(card, '.ptz-card .ptz-list'), "no hover chips from a touch")
        self.driver.execute_cdp_cmd('Input.dispatchTouchEvent', {'type': 'touchCancel', 'touchPoints': []})
        self.assertFalse(self.driver.execute_script(
            "return document.documentElement.classList.contains('ptz-hover');"))
        self.driver.execute_cdp_cmd('Emulation.setTouchEmulationEnabled', {'enabled': False})

        # A mouse: hover chips with the crosshair, still no "Views".
        ActionChains(self.driver).move_to_element(card).perform()
        WebDriverWait(self.driver, 3).until(lambda d: self._shown(card, '.ptz-card .ptz-list'))
        self.assertTrue(self._shown(card, '.ptz-card .ptz-btn .ptz-glyph'), "standalone chips keep the crosshair")
        self.assertFalse(self._shown(card, '.ptz-views'))

        seen = self._watch_fullscreen()
        card.find_element(By.CSS_SELECTOR, '.cam-touch-overlay').click()
        self._wait_fullscreen_handled(seen, card)
        self.assertTrue(self._shown(card, '.ptz-views'), "saved state: hidden")
        self.assertFalse(self._shown(card, '.ptz-body'))
        card.find_element(By.CSS_SELECTOR, '.ptz-views').click()
        self.assertTrue(self._shown(card, '.ptz-body'))
        self.assertFalse(self._shown(card, '.ptz-glyph'), "no crosshair on the cards")
        self.driver.execute_script("return document.exitFullscreen();")
        WebDriverWait(self.driver, 5).until(lambda d: d.execute_script("return !document.fullscreenElement;"))
        self.assertEqual(self.driver.execute_script("return localStorage.getItem('cameras.ptzPresets.hot1');"), 'shown')
        seen = self._watch_fullscreen()
        card.find_element(By.CSS_SELECTOR, '.cam-touch-overlay').click()
        self._wait_fullscreen_handled(seen, card)
        self.assertTrue(self._shown(card, '.ptz-body'), "fullscreen again: still shown")
        self.driver.execute_script("return document.exitFullscreen();")
        WebDriverWait(self.driver, 5).until(lambda d: d.execute_script("return !document.fullscreenElement;"))

    def test_ptz_fullscreen_from_a_stacked_hero(self):
        """1280 px with long names stacks the chips above the name on the grid; fullscreen has
        its own layout (cards 24 px from the edge), not the grid's stacking."""
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        orig = self.driver.get_window_size()
        self.addCleanup(self.driver.set_window_size, orig['width'], orig['height'])
        self.driver.set_window_size(1280, 900)
        names = ['Hottub and the deck stairs', 'Top of the World looking down the valley',
                 'Stairs down to the road', 'The parking lot by the gate']
        card = self._open_ptz_page(others=['Backyard', 'Garage', 'Deck', 'Driveway'], presets=[
            {'slot': i, 'label': n, 'hash': '', 'picture': False} for i, n in enumerate(names)])
        self.assertIn('hero', card.get_attribute('class'))
        card.find_element(By.CSS_SELECTOR, '.ptz-card .ptz-views').click()
        WebDriverWait(self.driver, 3).until(lambda d: 'ptz-stack' in card.get_attribute('class'))
        seen = self._watch_fullscreen()
        card.find_element(By.CSS_SELECTOR, '.cam-touch-overlay').click()
        self._wait_fullscreen_handled(seen, card)
        WebDriverWait(self.driver, 3).until(lambda d: 'ptz-stack' not in card.get_attribute('class'))
        gap = self.driver.execute_script(
            "const c = arguments[0].getBoundingClientRect(), p = arguments[0].querySelector('.ptz-card').getBoundingClientRect();"
            "return [Math.round(c.right - p.right), Math.round(c.bottom - p.bottom)];", card)
        self.assertTrue(16 <= gap[0] <= 32, gap)
        self.assertTrue(self._shown(card, '.ptz-head'))
        self.driver.execute_script("return document.exitFullscreen();")
        WebDriverWait(self.driver, 5).until(lambda d: 'ptz-stack' in card.get_attribute('class'))

    def test_ptz_open_page_picks_up_new_pictures_and_names(self):
        """A page left open: showing the row or opening fullscreen asks for the list again, so a
        re-saved picture (same hash, new version), a new hash and a new name all show."""
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        orig = self.driver.get_window_size()
        self.addCleanup(self.driver.set_window_size, orig['width'], orig['height'])
        self.driver.set_window_size(1920, 1080)
        card = self._open_ptz_page(others=['Backyard', 'Garage', 'Deck', 'Driveway'], list_ms=0)
        img = "return arguments[0].querySelector('.ptz-card .ptz-btn[data-slot=\"0\"] img').dataset.src;"
        src = "return arguments[0].querySelector('.ptz-card .ptz-btn[data-slot=\"0\"] img').getAttribute('src');"
        self.assertTrue(self.driver.execute_script(img, card).endswith('?v=ab12'))
        preset = self.ptz_cam['presets'][0]

        preset['version'] = 'v1'  # Protect's ETag gave new bytes, same hash
        card.find_element(By.CSS_SELECTOR, '.ptz-card .ptz-views').click()
        WebDriverWait(self.driver, 5).until(lambda d: d.execute_script(img, card).endswith('?v=v1'))

        preset.update(hash='cd34', version='v2')  # re-saved with a new hash
        seen = self._watch_fullscreen()
        card.find_element(By.CSS_SELECTOR, '.cam-touch-overlay').click()
        self._wait_fullscreen_handled(seen, card)
        WebDriverWait(self.driver, 5).until(lambda d: (d.execute_script(src, card) or '').endswith('?v=v2'))

        preset['label'] = 'Hot tub deck'  # renamed
        card.find_element(By.CSS_SELECTOR, '.ptz-hide-head').click()
        card.find_element(By.CSS_SELECTOR, '.ptz-views').click()
        WebDriverWait(self.driver, 5).until(lambda d: card.find_element(
            By.CSS_SELECTOR, '.ptz-card .ptz-btn[data-slot="0"]').get_attribute('aria-label') == 'Hot tub deck')
        self.assertEqual(card.find_element(By.CSS_SELECTOR, '.ptz-card .ptz-btn[data-slot="0"] .ptz-text')
                         .get_attribute('textContent'), 'Hot tub deck')

    def test_ptz_reopen_shows_the_read_that_ends_afterwards(self):
        """Reopening asks for the list while the app is still reading Protect: the answer is the
        old list plus "pending", and the page asks again until the read is done. The data changes
        only AFTER the reopen, so the new picture can only come from that follow-up."""
        import time as _time
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        orig = self.driver.get_window_size()
        self.addCleanup(self.driver.set_window_size, orig['width'], orig['height'])
        self.driver.set_window_size(1920, 1080)
        card = self._open_ptz_page(others=['Backyard', 'Garage', 'Deck', 'Driveway'], list_ms=0, poll_ms=300)
        img = "return arguments[0].querySelector('.ptz-card .ptz-btn[data-slot=\"0\"] img').dataset.src;"
        self.ptz_pending = True
        card.find_element(By.CSS_SELECTOR, '.ptz-card .ptz-views').click()
        WebDriverWait(self.driver, 5).until(lambda d: self.list_calls >= 2)  # the reopen, then a follow-up
        self.assertTrue(self.driver.execute_script(img, card).endswith('?v=ab12'), "still the old list")

        self.ptz_cam['presets'][0].update(hash='cd34', version='v2')  # the read finishes
        self.ptz_pending = False
        WebDriverWait(self.driver, 5).until(lambda d: d.execute_script(img, card).endswith('?v=v2'))
        calls = self.list_calls
        _time.sleep(1)
        self.assertEqual(self.list_calls, calls, "no more asking once the read is done")

        # Hidden again while a read is under way: no asking in the background.
        self.ptz_pending = True
        card.find_element(By.CSS_SELECTOR, '.ptz-hide-row').click()
        card.find_element(By.CSS_SELECTOR, '.ptz-views').click()
        WebDriverWait(self.driver, 5).until(lambda d: self.list_calls > calls)
        card.find_element(By.CSS_SELECTOR, '.ptz-hide-row').click()
        _time.sleep(0.8)
        calls = self.list_calls
        _time.sleep(1)
        self.assertEqual(self.list_calls, calls, "stops while hidden")

    def _rows(self):
        """Per copy of the row (tile, under the tile): [(slot, label, number shown)], and whether it's empty."""
        return self.driver.execute_script("""
            return [...document.querySelectorAll('.ptz-controls[data-camera-id="hot1"]')].map(g => ({
                empty: g.classList.contains('ptz-empty'),
                views: (g.querySelector('.ptz-views') || {getAttribute: () => null}).getAttribute('aria-label'),
                btns: [...g.querySelectorAll('.ptz-list .ptz-btn')].map(b => [Number(b.dataset.slot),
                    b.getAttribute('aria-label'), (b.querySelector('.ptz-num') || {}).textContent || null])}));
        """)

    def test_ptz_open_page_row_follows_the_slot_list(self):
        """The row is rebuilt to the returned slots: "Preset 1..4" (no account yet) to Protect's
        sparse slots, a deleted slot, a reused slot (new name and picture, same button), and an
        empty list (no row, no "Views"). New buttons move the camera like the others."""
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        orig = self.driver.get_window_size()
        self.addCleanup(self.driver.set_window_size, orig['width'], orig['height'])
        self.driver.set_window_size(1920, 1080)
        fallback = [{'slot': i, 'label': f'Preset {i + 1}', 'hash': '', 'picture': False} for i in range(4)]
        card = self._open_ptz_page(others=['Backyard', 'Garage', 'Deck', 'Driveway'], list_ms=0, presets=fallback)
        self.assertEqual(self._rows()[0]['views'], 'Show camera views (4)')

        def reopen(presets):
            self.ptz_cam['presets'][:] = presets
            calls = self.list_calls
            if self._shown(card, '.ptz-hide-row'):
                card.find_element(By.CSS_SELECTOR, '.ptz-hide-row').click()
            card.find_element(By.CSS_SELECTOR, '.ptz-views').click()
            WebDriverWait(self.driver, 5).until(lambda d: self.list_calls > calls)

        sparse = [{'slot': 0, 'label': 'Hottub', 'hash': 'ab12', 'picture': True},
                  {'slot': 2, 'label': 'Stairs', 'hash': '', 'picture': False},
                  {'slot': 5, 'label': 'Deck', 'hash': 'ef56', 'picture': True}]
        reopen(sparse)
        want = [(0, 'Hottub', '1'), (2, 'Stairs', '3'), (5, 'Deck', '6')]
        WebDriverWait(self.driver, 5).until(lambda d: [tuple(b) for b in self._rows()[0]['btns']] == want)
        rows = self._rows()
        self.assertEqual([[tuple(b)[:2] for b in r['btns']] for r in rows], [[w[:2] for w in want]] * len(rows),
                         "tile and phone copies both follow")
        self.assertEqual(rows[0]['views'], 'Show camera views (3)')
        self.assertTrue(self._shown(card, '.ptz-hide-row'), "the hide chevron stays first")
        self.assertEqual(self.driver.execute_script(
            "return arguments[0].querySelector('.ptz-card .ptz-list').firstElementChild.className;", card),
            'ptz-toggle ptz-hide ptz-hide-row')
        self.driver.execute_script(
            "arguments[0].querySelector('.ptz-card .ptz-btn[data-slot=\"5\"]').click();", card)
        WebDriverWait(self.driver, 5).until(lambda d: self.moves == [5])
        self.driver.execute_script(
            "arguments[0].querySelector('.ptz-card .ptz-btn[data-slot=\"0\"]').dataset.mark = 'same';", card)

        reopen(sparse[:2])  # slot 5 deleted in Protect
        WebDriverWait(self.driver, 5).until(lambda d: [b[0] for b in self._rows()[0]['btns']] == [0, 2])

        reopen([{'slot': 0, 'label': 'Front deck', 'hash': '9a9a', 'picture': True, 'version': 'r1'}])  # slot reused
        WebDriverWait(self.driver, 5).until(lambda d: [tuple(b)[:2] for b in self._rows()[0]['btns']] == [(0, 'Front deck')])
        reused = card.find_element(By.CSS_SELECTOR, '.ptz-card .ptz-btn[data-slot="0"]')
        self.assertEqual(reused.get_attribute('data-mark'), 'same', "the same button, updated")
        self.assertTrue(self.driver.execute_script(
            "return arguments[0].querySelector('img').dataset.src;", reused).endswith('?v=r1'))

        reopen([])
        WebDriverWait(self.driver, 5).until(lambda d: all(r['empty'] for r in self._rows()))
        self.assertEqual([r['btns'] for r in self._rows()], [[]] * len(self._rows()))
        self.assertFalse(self._shown(card, '.ptz-views'), "no presets: no Views")
        self.assertFalse(self._shown(card, '.ptz-controls'))

    def test_ptz_hover_chips_only_after_a_mouse(self):
        """The hover-chip class comes only from a mouse pointer; touch and pen never set it."""
        self._open_ptz_page(others=['Doorbell', 'Backyard'])
        has = "return document.documentElement.classList.contains('ptz-hover');"
        move = "document.dispatchEvent(new PointerEvent('pointermove', {pointerType: arguments[0], bubbles: true}));"
        self.assertFalse(self.driver.execute_script(has), "not from the screen's media features")
        for kind in ('touch', 'pen', ''):
            self.driver.execute_script(move, kind)
            self.assertFalse(self.driver.execute_script(has), kind)
        self.driver.execute_script(move, 'mouse')
        self.assertTrue(self.driver.execute_script(has))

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
        seen = self._watch_fullscreen()
        card.find_element(By.CSS_SELECTOR, '.cam-touch-overlay').click()
        self._wait_fullscreen_handled(seen, card)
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
        self._wait_talk_started()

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

    def test_mic_camera_sound_choice_is_remembered(self):
        """Mic-only cameras open with sound on; muting sticks for that camera."""
        from selenium.webdriver.common.by import By

        self.driver.get(f'{self.live_server_url}/cameras/')
        self.driver.execute_script("localStorage.clear()")
        card = self._open_talk_page(mic_only=True)
        spk = card.find_element(By.CSS_SELECTOR, '.cam-spk')
        self.assertEqual(spk.get_attribute('aria-pressed'), 'true')
        spk.click()
        self.assertEqual(spk.get_attribute('aria-pressed'), 'false')

        seen = self._watch_fullscreen()
        self.driver.execute_script("document.exitFullscreen()")
        self._wait_fullscreen_handled(seen, None)
        seen = self._watch_fullscreen()
        card.find_element(By.CSS_SELECTOR, '.cam-touch-overlay').click()
        self._wait_fullscreen_handled(seen, card)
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
        seen = self._watch_fullscreen()
        first.find_element(By.CSS_SELECTOR, '.cam-touch-overlay').click()
        self._wait_fullscreen_handled(seen, first)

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
        grid streams without getting stuck in a reconnect loop.  Recovery
        means a new grid connection and new frames: the frame and source
        the player had before leaving fullscreen don't count.
        """
        card = self._open_hi_low_grid()
        self._enter_fullscreen_new_stream(card)
        self._exit_fullscreen_grid_recovers(card, timeout=10)

    def test_no_websocket_errors_during_fullscreen_cycle(self):
        """No WebSocket connection failures occur during fullscreen enter/exit.

        Monitors every socket for errors that would indicate the race
        condition where onclose() kills the new WebSocket or the video error
        handler closes it prematurely.
        """
        import time

        card = self._open_hi_low_grid()
        self._enter_fullscreen_new_stream(card)
        self._exit_fullscreen_grid_recovers(card)

        # Give a brief moment for any deferred errors to fire
        time.sleep(1)

        ws_errors = self.driver.execute_script("return window.__ws.errors")
        self.assertEqual(
            len(ws_errors), 0,
            f"WebSocket errors occurred during fullscreen cycle: {ws_errors}"
        )

    # ---- Pinch to zoom (#137) -------------------------------------------
    # Touches go through Chrome's real input pipeline (CDP Input.*), so the
    # page sees the same pointer events, click synthesis and touch-action
    # handling as on the wall display or a phone.

    def _touch_on(self, points=5):
        CameraStreamSeleniumTests._touched = True
        self.driver.execute_cdp_cmd('Emulation.setTouchEmulationEnabled',
                                    {'enabled': True, 'maxTouchPoints': points})
        self.addCleanup(self.driver.execute_cdp_cmd, 'Emulation.setTouchEmulationEnabled', {'enabled': False})
        # Runs first (cleanups are LIFO): a finger a failed step left down makes Chrome drop
        # every later CDP touch in this browser, which is shared by the tests that follow.
        self.addCleanup(self._lift)
        # A short trail of pointer events for failure messages.
        self.driver.execute_script("""
            window.__czlog = [];
            const log = s => { window.__czlog.push(s); window.__czlog = window.__czlog.slice(-16); };
            for (const t of ['pointerdown', 'pointerup', 'pointercancel', 'pointermove'])
                document.addEventListener(t, e => {
                    const s = t + ':' + e.pointerId + ':' + e.pointerType + ':' + (e.target.className || e.target.tagName);
                    if (t !== 'pointermove' || window.__czlog[window.__czlog.length - 1] !== s) log(s);
                }, true);
            for (const t of ['touchstart', 'touchend', 'touchcancel', 'click'])
                document.addEventListener(t, e => log(t + ':' + (e.touches ? e.touches.length : e.target.className)), true);
        """)

    def _touch(self, kind, points=()):
        self._fingers = len(points) if kind in ('touchStart', 'touchMove') else 0
        self.driver.execute_cdp_cmd('Input.dispatchTouchEvent', {
            'type': kind, 'touchPoints': [{'x': x, 'y': y, 'id': i} for i, (x, y) in enumerate(points)]})

    def _lift(self):
        if getattr(self, '_fingers', 0):
            self._touch('touchCancel')

    def _pinch(self, centre, d0, d1, steps=6, lift=True, shift=(0, 0)):
        """Two fingers side by side around centre, from d0 to d1 px apart, the
        midpoint moving by shift on the way."""
        def pts(d, k):
            cx, cy = centre[0] + shift[0] * k, centre[1] + shift[1] * k
            return [(cx - d / 2, cy), (cx + d / 2, cy)]
        self._touch('touchStart', pts(d0, 0))
        for i in range(1, steps + 1):
            self._touch('touchMove', pts(d0 + (d1 - d0) * i / steps, i / steps))
        if lift:
            self._touch('touchEnd')

    def _drag(self, start, end, steps=6):
        """A finger drag that stops before it lifts (no fling: CDP touches carry no timing, so a
        flick at full speed would fling, and Chrome eats the tap that stops a fling)."""
        import time
        self._touch('touchStart', [start])
        for i in range(1, steps + 1):
            k = i / steps
            self._touch('touchMove', [(start[0] + (end[0] - start[0]) * k, start[1] + (end[1] - start[1]) * k)])
        time.sleep(.15)
        self._touch('touchMove', [(end[0] + 1, end[1])])
        self._touch('touchEnd')

    def _tap(self, x, y):
        """A real tap (touchstart/touchend): Chrome makes the pointer events and the click."""
        self._touch('touchStart', [(x, y)])
        self._touch('touchEnd')

    def _zoom(self, card):
        return self.driver.execute_script("return arguments[0]._zoom.view()", card)

    def _zoomed(self, card):
        return 'cam-zoomed' in card.get_attribute('class')

    def _fs(self):
        return self.driver.execute_script("return document.fullscreenElement")

    def _open_zoom(self, card):
        """Enlarge card (by a click on its picture) and wait until it's live, so gestures are on."""
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        if self._fs() != card:
            seen = self._watch_fullscreen()
            card.find_element(By.CSS_SELECTOR, '.cam-touch-overlay').click()
            self._wait_fullscreen_handled(seen, card)
        WebDriverWait(self.driver, 20).until(
            lambda d: d.execute_script("return !!arguments[0]._zoomLive", card),
            'the enlarged camera never showed a live frame')
        # Let the fullscreen resize reach the compositor before any touch.
        self.driver.execute_script("return new Promise(r => requestAnimationFrame(() => requestAnimationFrame("
                                   "() => setTimeout(r, 300))))")
        return self.driver.execute_script(
            "const r = arguments[0].getBoundingClientRect(); return [r.width, r.height];", card)

    def _zoom_in(self, card, size, d0=200, d1=400):
        from selenium.webdriver.support.ui import WebDriverWait

        self._pinch((size[0] / 2, size[1] / 2), d0, d1)
        try:
            WebDriverWait(self.driver, 3).until(lambda d: self._zoomed(card))
        except Exception:
            state = self.driver.execute_script(
                "const c = arguments[0]; return {view: c._zoom.view(), cls: c.className, fs: document.fullscreenElement"
                " === c, state: c.dataset.state, live: c._zoomLive, on: c._zoom.enabled(),"
                " size: [innerWidth, innerHeight], log: window.__czlog || null};", card)
            self.fail(f'the pinch never zoomed in: {state}')

    def test_zoom_math(self):
        """The pure parts: the contain rectangle, per-axis clamping (centred, or at a lifted
        object-position, while smaller than the frame; edges kept inside once bigger), zoom about a
        point, and the level shown on the pill."""
        self._open_talk_page(bridge=False)
        r = self.driver.execute_script("""
            const Z = bdhZoom, F = {w: 1920, h: 1080}, C = {x: .5, y: .5}, L = {x: .5, y: .22};
            const out = {};
            out.wide = Z.contentRect(F, {w: 1920, h: 1080}, C);
            out.pillar = Z.contentRect(F, {w: 1440, h: 1080}, C);
            out.none = Z.contentRect(F, null, C);
            // Portrait phone, 16:9 picture lifted to 22%.
            const P = {w: 390, h: 844}, pr = Z.contentRect(P, {w: 1920, h: 1080}, L);
            out.lifted = pr;
            out.lift15 = Z.clamp({s: 1.5, x: 0, y: 999}, P, pr, L);
            out.big = Z.clamp({s: 2, x: 500, y: -5000}, F, out.pillar, C);
            out.small = Z.clamp({s: 1.2, x: 300, y: 0}, F, out.pillar, C);
            out.max = Z.clamp({s: 9, x: 0, y: 0}, F, out.wide, C);
            out.min = Z.clamp({s: .5, x: 40, y: 40}, F, out.wide, C);
            out.about = Z.zoomAbout({s: 1, x: 0, y: 0}, 2, {x: 960, y: 540}, {x: 960, y: 540});
            out.pan = Z.zoomAbout({s: 2, x: -960, y: -540}, 2, {x: 960, y: 540}, {x: 1000, y: 500});
            out.labels = [1, 2, 2.5, 2.04, 2.96, 4].map(Z.label);
            out.pos = [Z.parsePosition('50% 22%'), Z.parsePosition('50% 50%'), Z.parsePosition('')];
            return out;
        """)
        self.assertEqual(r['wide'], {'x': 0, 'y': 0, 'w': 1920, 'h': 1080})
        self.assertEqual(r['pillar'], {'x': 240, 'y': 0, 'w': 1440, 'h': 1080})
        self.assertEqual(r['none'], {'x': 0, 'y': 0, 'w': 1920, 'h': 1080})
        lifted = r['lifted']
        self.assertAlmostEqual(lifted['h'], 219.375)
        self.assertAlmostEqual(lifted['y'], (844 - 219.375) * .22)
        # 1.5x: 585 px wide, wider than the 390 px frame, so x is held to the edges (0 here);
        # 329 px tall, shorter than 844, so y stays on the 22% line, not centred.
        s = 1.5
        self.assertAlmostEqual(r['lift15']['y'], (844 - s * lifted['h']) * .22 - s * lifted['y'])
        self.assertAlmostEqual(r['lift15']['x'], 0)
        # 2x pillarboxed: 2880 px wide, left edge may not come in past 0, top may not go past 1080.
        self.assertEqual(r['big'], {'s': 2, 'x': -480, 'y': -1080})
        # 1.2x pillarboxed: 1728 px, narrower than 1920, so it stays centred whatever the pan.
        self.assertAlmostEqual(r['small']['x'], (1920 - 1.2 * 1440) / 2 - 1.2 * 240)
        self.assertEqual(r['max']['s'], 4)
        self.assertEqual(r['min'], {'s': 1, 'x': 0, 'y': 0})
        self.assertEqual(r['about'], {'s': 2, 'x': -960, 'y': -540})
        self.assertEqual(r['pan'], {'s': 2, 'x': -920, 'y': -580})
        self.assertEqual(r['labels'], ['1', '2', '2.5', '2', '3', '4'])
        self.assertEqual(r['pos'], [{'x': .5, 'y': .22}, {'x': .5, 'y': .5}, {'x': .5, 'y': .5}])

    def test_pinch_zooms_picture_only_and_clamps(self):
        """A pinch zooms about the fingers' midpoint and only the picture scales; 4x is a hard
        stop; a drag can't pull the picture's edge into the frame; the pill shows the level
        and resets with its ease; tap while zoomed doesn't close, tap at 1x does."""
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        orig = self.driver.get_window_size()
        self.addCleanup(self.driver.set_window_size, orig['width'], orig['height'])
        self.driver.set_window_size(1920, 1080)
        card = self._open_talk_page(bridge=False)
        size = self._open_zoom(card)
        w, h = size
        close = card.find_element(By.CSS_SELECTOR, '.cam-fs-close')
        close_rect = close.rect
        self._touch_on()
        self.assertFalse(self._shown(card, '.cam-zoom-pill'))
        self.assertTrue(self._shown(card, '.cam-fs-clock'))

        self._zoom_in(card, size)
        z = self._zoom(card)
        self.assertAlmostEqual(z['s'], 2, delta=.05)
        # The point under the midpoint stays under it: (mid - t) / s is still the centre.
        self.assertAlmostEqual((w / 2 - z['x']) / z['s'], w / 2, delta=2)
        self.assertAlmostEqual((h / 2 - z['y']) / z['s'], h / 2, delta=2)
        WebDriverWait(self.driver, 3).until(lambda d: self._shown(card, '.cam-zoom-pill'))
        self.assertFalse(self._shown(card, '.cam-fs-clock'), 'the pill takes the clock\'s place')
        pill = card.find_element(By.CSS_SELECTOR, '.cam-zoom-pill')
        self.assertEqual(pill.find_element(By.CSS_SELECTOR, '.cz-level').text, '2×')
        self.assertIn('Reset zoom', pill.text)
        self.assertEqual(pill.get_attribute('aria-label'), 'Reset zoom, now 2 times')
        self.assertEqual(pill.rect['height'], 56)
        # Picture layers scale; the card, its buttons and labels don't.
        scales = self.driver.execute_script("""
            const c = arguments[0], m = el => new DOMMatrix(getComputedStyle(el).transform);
            return {video: m(c.querySelector('video-stream')).a, card: m(c).a,
                    label: m(c.querySelector('.cam-label')).a};
        """, card)
        self.assertAlmostEqual(scales['video'], z['s'], delta=.01)
        self.assertEqual(scales['card'], 1)
        self.assertEqual(scales['label'], 1)
        self.assertEqual(close.rect, close_rect)

        # Way past 4x: stops at 4.
        self._pinch((w / 2, h / 2), 100, 900)
        self.assertEqual(self._zoom(card)['s'], 4)
        self.assertEqual(pill.find_element(By.CSS_SELECTOR, '.cz-level').text, '4×')

        # Drag far right and down: the picture's left/top edges stop at the frame's
        # (at 4x the picture is bigger than the frame both ways).
        rect = self.driver.execute_script("""
            const c = arguments[0], v = c.querySelector('video-stream').video;
            return bdhZoom.contentRect({w: c.clientWidth, h: c.clientHeight},
                                       {w: v.videoWidth, h: v.videoHeight}, {x: .5, y: .5});""", card)
        for _ in range(4):
            self._drag((w * .3, h * .3), (w - 10, h - 10))
        z = self._zoom(card)
        self.assertEqual(z['s'], 4)
        self.assertAlmostEqual(z['x'], -4 * rect['x'], delta=1)
        self.assertAlmostEqual(z['y'], -4 * rect['y'], delta=1)
        # And the other way (far enough for the right/bottom edges to stop it).
        for _ in range(4):
            self._drag((w - 10, h - 10), (10, 10))
        z = self._zoom(card)
        self.assertAlmostEqual(z['x'], w - 4 * (rect['x'] + rect['w']), delta=1)
        self.assertAlmostEqual(z['y'], h - 4 * (rect['y'] + rect['h']), delta=1)

        # A tap while zoomed does nothing.
        self._tap(w / 2, h / 2)
        self.driver.execute_script("return new Promise(r => setTimeout(r, 400))")
        self.assertEqual(self._fs(), card, 'a tap while zoomed must not close')
        self.assertEqual(self._zoom(card)['s'], 4)

        # The pill goes back to 1x with its 200 ms ease, and doesn't close.
        self.driver.execute_script(
            "window.__eased = false; new MutationObserver(() => { if (arguments[0].classList.contains("
            "'cam-zoom-ease')) window.__eased = true; }).observe(arguments[0], {attributes: true});", card)
        self._tap(pill.rect['x'] + 20, pill.rect['y'] + 20)
        WebDriverWait(self.driver, 3).until(lambda d: not self._zoomed(card))
        self.assertTrue(self.driver.execute_script("return window.__eased"))
        self.assertEqual(self._zoom(card), {'s': 1, 'x': 0, 'y': 0})
        self.assertEqual(self._fs(), card)
        WebDriverWait(self.driver, 3).until(lambda d: self._shown(card, '.cam-fs-clock'))
        self.assertFalse(self._shown(card, '.cam-zoom-pill'))

        # Positive control: at 1x the same tap closes, as before.
        seen = self._watch_fullscreen()
        self._tap(w / 2, h / 2)
        self._wait_fullscreen_handled(seen, None)

    def test_pinch_snap_back_and_a_pinch_never_closes(self):
        """Letting go below 1.15x goes back to 1x; pinching back to 1x and lifting doesn't close
        (a touch that had two fingers is never a tap); a one-finger drag at 1x does nothing."""
        from selenium.webdriver.support.ui import WebDriverWait

        card = self._open_talk_page(bridge=False)
        size = self._open_zoom(card)
        self._touch_on()
        centre = (size[0] / 2, size[1] / 2)

        self._pinch(centre, 200, 220, lift=False)  # 1.1x
        self.assertAlmostEqual(self._zoom(card)['s'], 1.1, delta=.02)
        self._touch('touchEnd')
        self.assertEqual(self._zoom(card), {'s': 1, 'x': 0, 'y': 0})
        self.assertFalse(self._zoomed(card))

        self._pinch(centre, 200, 400, lift=False)
        for d in (350, 300, 250, 200, 150):  # back in, past 1x
            self._touch('touchMove', [(centre[0] - d / 2, centre[1]), (centre[0] + d / 2, centre[1])])
        self.assertEqual(self._zoom(card)['s'], 1)
        self._touch('touchEnd')
        self.driver.execute_script("return new Promise(r => setTimeout(r, 400))")
        self.assertEqual(self._fs(), card, 'pinching back to 1x and letting go must not close')

        self._drag(centre, (centre[0] + 200, centre[1] + 100))
        self.driver.execute_script("return new Promise(r => setTimeout(r, 400))")
        self.assertEqual(self._zoom(card), {'s': 1, 'x': 0, 'y': 0})
        self.assertEqual(self._fs(), card, 'a drag is not a tap')
        WebDriverWait(self.driver, 1).until(lambda d: not self._zoomed(card))

        # A pointer whose up never reached the picture (it ended on a button, or across the
        # fullscreen switch) doesn't count as a finger still down: the next pinch works. So
        # does a reconnect: the last frame stays up.
        self.driver.execute_script("arguments[0].dataset.state = 'reconnecting'", card)
        self.driver.execute_script("arguments[0].querySelector('.cam-touch-overlay').dispatchEvent(new PointerEvent("
                                   "'pointerdown', {pointerId: 99, pointerType: 'touch', isPrimary: true,"
                                   " clientX: 10, clientY: 10}))", card)
        self._zoom_in(card, size)

    def test_two_fingers_resting_do_nothing(self):
        """Two fingers that settle (gap changes < 16 px, a little drift) neither zoom, pan nor close."""
        card = self._open_talk_page(bridge=False)
        size = self._open_zoom(card)
        self._touch_on()
        self._pinch((size[0] / 2, size[1] / 2), 200, 214, shift=(8, 6))
        self.driver.execute_script("return new Promise(r => setTimeout(r, 400))")
        self.assertEqual(self._zoom(card), {'s': 1, 'x': 0, 'y': 0})
        self.assertFalse(self._zoomed(card))
        self.assertEqual(self._fs(), card)
        # Zoomed, a resting pair doesn't move the picture either.
        self._zoom_in(card, size)
        before = self._zoom(card)
        self._pinch((size[0] / 2, size[1] / 2), 300, 312, shift=(0, 0))
        self.assertEqual(self._zoom(card), before)

    def test_three_fingers_toggle_stats_and_keep_the_zoom(self):
        card = self._open_talk_page(bridge=False)
        size = self._open_zoom(card)
        self._touch_on()
        self._zoom_in(card, size)
        before = self._zoom(card)
        cx, cy = size[0] / 2, size[1] / 2
        self._touch('touchStart', [(cx - 150, cy), (cx + 150, cy)])
        self._touch('touchStart', [(cx - 150, cy), (cx + 150, cy), (cx, cy + 150)])
        for k in range(1, 4):
            self._touch('touchMove', [(cx - 150 - 30 * k, cy), (cx + 150 + 30 * k, cy), (cx, cy + 150)])
        self._touch('touchEnd')
        self.assertTrue(self.driver.execute_script("return document.body.classList.contains('show-stats')"))
        self.assertEqual(self._zoom(card), before, 'a third finger cancels the pinch, keeps the zoom')
        self.assertEqual(self._fs(), card)

    # Holds back every video frame callback, so players play (the badge says LIVE)
    # but never mark a presented frame (.has-frame), until __releaseFrames().
    HOLD_FRAMES = """
        (() => {
            const orig = HTMLVideoElement.prototype.requestVideoFrameCallback;
            if (!orig) return;
            window.__held = [];
            window.__holdFrames = true;
            HTMLVideoElement.prototype.requestVideoFrameCallback = function (cb) {
                if (window.__holdFrames) { window.__held.push([this, cb]); return 0; }
                return orig.call(this, cb);
            };
            window.__releaseFrames = () => {
                window.__holdFrames = false;
                for (const [v, cb] of window.__held.splice(0)) orig.call(v, cb);
            };
        })();
    """

    def _frame_settle(self, ms=150):
        self.driver.execute_script(
            f"return new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => setTimeout(r, {ms}))))")

    def test_zoom_waits_for_a_visible_frame(self):
        """Playing isn't showing: with LIVE on the badge but no frame presented yet, a pinch
        does nothing; the first presented frame arms it."""
        from selenium.webdriver.support.ui import WebDriverWait

        sid = self.driver.execute_cdp_cmd('Page.addScriptToEvaluateOnNewDocument',
                                          {'source': self.HOLD_FRAMES})['identifier']
        self.addCleanup(self.driver.execute_cdp_cmd, 'Page.removeScriptToEvaluateOnNewDocument', {'identifier': sid})
        card = self._open_talk_page(bridge=False)
        WebDriverWait(self.driver, 20).until(lambda d: card.get_attribute('data-state') == 'live',
                                             'the player never started')
        self.assertFalse(self.driver.execute_script(
            "return arguments[0].querySelector('video-stream').classList.contains('has-frame')", card))
        self._frame_settle(300)
        self._touch_on()
        size = self.driver.execute_script(
            "const r = arguments[0].getBoundingClientRect(); return [r.width, r.height];", card)
        self._pinch((size[0] / 2, size[1] / 2), 200, 400)
        self._frame_settle()
        self.assertEqual(self._zoom(card)['s'], 1, 'no zoom before a frame shows')
        self.assertEqual(self._fs(), card, 'and no close')

        self.driver.execute_script("__releaseFrames()")
        size = self._open_zoom(card)
        self._zoom_in(card, size)

    def test_two_fingers_moving_together_do_not_pan(self):
        """Two fingers that move in the same input sample, their gap changing by less than
        16 px, neither pan nor zoom, however far they go."""
        card = self._open_talk_page(bridge=False)
        size = self._open_zoom(card)
        self._touch_on()
        self._zoom_in(card, size)
        before = self._zoom(card)
        cx, cy = size[0] / 2, size[1] / 2
        self._touch('touchStart', [(cx - 100, cy), (cx + 100, cy)])
        for k in (1, 2, 3):
            # Both fingers 40 px right and 24 px down a sample, the gap 200 -> 210.
            self._touch('touchMove', [(cx - 100 + 40 * k, cy + 24 * k), (cx + 110 + 40 * k, cy + 24 * k)])
            self._frame_settle(30)
        self._touch('touchEnd')
        self.assertEqual(self._zoom(card), before)
        self.assertEqual(self._fs(), card)

    def test_a_finger_on_a_control_arms_nothing(self):
        """A finger down on a button first, then one dragging over the picture: no pan, no
        pinch, no close, and the button keeps its press."""
        from selenium.webdriver.common.by import By

        card = self._open_talk_page(bridge=False)
        size = self._open_zoom(card)
        self._touch_on()
        self._zoom_in(card, size)
        before = self._zoom(card)
        spk = card.find_element(By.CSS_SELECTOR, '.cam-spk')
        self.driver.execute_script("""
            window.__spk = [];
            for (const t of ['pointerdown', 'pointerup', 'pointercancel'])
                arguments[0].addEventListener(t, () => __spk.push(t));
        """, spk)
        sx, sy = spk.rect['x'] + spk.rect['width'] / 2, spk.rect['y'] + spk.rect['height'] / 2
        cx, cy = size[0] / 2, size[1] / 2
        self._touch('touchStart', [(sx, sy)])
        self._touch('touchStart', [(sx, sy), (cx, cy)])
        for k in range(1, 5):
            self._touch('touchMove', [(sx, sy), (cx + 20 * k, cy + 15 * k)])
            self._frame_settle(30)
        self._touch('touchMove', [(sx, sy)])   # the picture finger (id 1) lifts first
        self._frame_settle()
        self.assertEqual(self._zoom(card), before, 'a finger on a control arms no gesture')
        self._touch('touchEnd')
        self._frame_settle()
        self.assertEqual(self._zoom(card), before)
        self.assertEqual(self._fs(), card)
        self.assertEqual(self.driver.execute_script("return __spk"), ['pointerdown', 'pointerup'],
                         "the button's press is its own")

    def test_a_control_after_the_picture_ends_the_gesture(self):
        """A finger panning the picture, then one on a button: the pan stops there and
        doesn't come back, even once the button finger lifts, until every finger is up.
        No close; the button keeps its press; the next touch pans again."""
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        card = self._open_talk_page(bridge=False)
        size = self._open_zoom(card)
        self._touch_on()
        self._zoom_in(card, size)
        start = self._zoom(card)
        spk = card.find_element(By.CSS_SELECTOR, '.cam-spk')
        self.driver.execute_script("""
            window.__spk = [];
            for (const t of ['pointerdown', 'pointerup', 'pointercancel'])
                arguments[0].addEventListener(t, () => __spk.push(t));
        """, spk)
        sx, sy = spk.rect['x'] + spk.rect['width'] / 2, spk.rect['y'] + spk.rect['height'] / 2
        cx, cy = size[0] / 2, size[1] / 2
        self._touch('touchStart', [(cx, cy)])
        for k in range(1, 5):
            self._touch('touchMove', [(cx - 15 * k, cy - 10 * k)])
            self._frame_settle(30)
        px, py = cx - 60, cy - 40
        self._frame_settle()
        panned = self._zoom(card)
        self.assertNotEqual(panned, start, 'the picture finger pans before the button goes down')
        self._touch('touchStart', [(px, py), (sx, sy)])     # Sound is id 1
        self._frame_settle()
        for k in range(1, 5):
            self._touch('touchMove', [(px - 15 * k, py - 10 * k), (sx, sy)])
            self._frame_settle(30)
        self._frame_settle()
        self.assertEqual(self._zoom(card), panned, 'a finger on a control ends the pan')
        px, py = px - 60, py - 40
        self._touch('touchMove', [(px, py)])                 # Sound lifts; the picture finger stays
        for k in range(1, 5):
            self._touch('touchMove', [(px - 15 * k, py - 10 * k)])
            self._frame_settle(30)
        self._frame_settle()
        self.assertEqual(self._zoom(card), panned, 'no pan until every finger is up')
        self._touch('touchEnd')
        self._frame_settle()
        self.assertEqual(self._zoom(card), panned)
        self.assertEqual(self._fs(), card, 'it is not a tap')
        self.assertEqual(self.driver.execute_script("return __spk"), ['pointerdown', 'pointerup'],
                         "the button's press is its own")
        self._drag((cx, cy), (cx - 80, cy - 60), steps=6)
        WebDriverWait(self.driver, 3).until(lambda d: self._zoom(card) != panned,
                                            'a fresh touch pans again')

    def test_cancel_capture_loss_and_reset_end_the_touch(self):
        """A cancelled touch, one that loses its capture, and one under way when something
        resets the zoom: each stops driving the picture, and the next gesture starts clean."""
        card = self._open_talk_page(bridge=False)
        size = self._open_zoom(card)
        self._touch_on()
        self.driver.execute_script(
            "arguments[0].querySelector('.cam-touch-overlay').addEventListener('pointerdown',"
            " e => { window.__czId = e.pointerId; })", card)
        self._zoom_in(card, size)
        cx, cy = size[0] / 2, size[1] / 2

        def pan_start():
            self._touch('touchStart', [(cx, cy)])
            self._touch('touchMove', [(cx + 30, cy + 20)])
            self._frame_settle(30)
            self._touch('touchMove', [(cx + 60, cy + 40)])
            self._frame_settle(30)
            self.assertIn('cam-zoom-drag', card.get_attribute('class'))
            return self._zoom(card)

        # Cancelled by the browser.
        pan_start()
        self._touch('touchCancel')
        self._frame_settle()
        self.assertNotIn('cam-zoom-drag', card.get_attribute('class'))
        self.assertEqual(self._fs(), card)

        # Capture lost mid-pan: that finger drives nothing more.
        at = pan_start()
        self.driver.execute_script(
            "arguments[0].querySelector('.cam-touch-overlay').releasePointerCapture(window.__czId)", card)
        self._touch('touchMove', [(cx + 120, cy + 80)])
        self._frame_settle(30)
        self._touch('touchMove', [(cx + 160, cy + 100)])
        self._frame_settle()
        self.assertEqual(self._zoom(card), at, 'a finger that lost its capture does not pan')
        self.assertNotIn('cam-zoom-drag', card.get_attribute('class'))
        self._touch('touchEnd')
        self._frame_settle()
        self.assertEqual(self._fs(), card, 'and is never a tap')

        # Reset mid-pan (a preset, the screensaver): the drag ends with it.
        pan_start()
        self.driver.execute_script("arguments[0]._zoom.reset()", card)
        self._frame_settle(30)
        self.assertNotIn('cam-zoom-drag', card.get_attribute('class'))
        self._touch('touchMove', [(cx + 120, cy + 80)])
        self._frame_settle()
        self.assertEqual(self._zoom(card), {'s': 1, 'x': 0, 'y': 0})
        self._touch('touchEnd')
        self._frame_settle()
        self.assertEqual(self._fs(), card, 'the rest of that touch is not a tap')

        # The next gesture starts clean.
        self._zoom_in(card, size)

    def test_zoom_resets(self):
        """Back to 1x on: the screensaver (not its end), a preset move, replay, previous/next and
        closing. Replay turns gestures off. Every open starts at 1x."""
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        card = self._open_ptz_page(kiosk=True, others=['Doorbell'])
        size = self._open_zoom(card)
        self._touch_on()
        # The admin scrubber hides after 5 s idle; keep it up so nothing here is a reveal tap.
        self.driver.execute_script("setInterval(() => document.dispatchEvent(new PointerEvent('pointermove',"
                                   " {pointerType: 'mouse'})), 1000)")

        self._zoom_in(card, size)
        # As the hub sends it (bdh.on gets window messages; __bdhOn keeps only the last handler).
        saver = "window.postMessage({bdh: 1, type: 'screensaver', on: arguments[0]}, '*')"
        self.driver.execute_script(saver, False)
        self.driver.execute_script("return new Promise(r => setTimeout(r, 300))")
        self.assertTrue(self._zoomed(card), 'the screensaver ending is not a reset')
        self.driver.execute_script(saver, True)
        WebDriverWait(self.driver, 3).until(lambda d: self._zoom(card)['s'] == 1, 'the screensaver resets')

        self._zoom_in(card, size)
        self._tap_preset(0)
        WebDriverWait(self.driver, 3).until(lambda d: self._zoom(card)['s'] == 1)
        WebDriverWait(self.driver, 5).until(lambda d: self.moves == [0], 'the preset never moved')

        self._zoom_in(card, size)
        self.driver.execute_script("arguments[0].classList.add('replaying')", card)
        self.assertEqual(self._zoom(card)['s'], 1)
        self._pinch((size[0] / 2, size[1] / 2), 200, 400)
        self.assertEqual(self._zoom(card)['s'], 1, 'no zoom in replay')
        self.driver.execute_script("arguments[0].classList.remove('replaying')", card)

        self._zoom_in(card, size)
        other = self.driver.find_element(By.CSS_SELECTOR, '.cam-card[data-camera-id="other0"]')
        seen = self._watch_fullscreen()
        self.driver.execute_script("arguments[0].click()", card.find_element(By.CSS_SELECTOR, '.cam-fs-next'))
        self._wait_fullscreen_handled(seen, other)
        self.assertEqual(self._zoom(card)['s'], 1)
        self.assertFalse(self._zoomed(card))
        self._open_zoom(other)
        self._zoom_in(other, size)
        seen = self._watch_fullscreen()
        self.driver.execute_script("arguments[0].click()", other.find_element(By.CSS_SELECTOR, '.cam-fs-close'))
        self._wait_fullscreen_handled(seen, None)
        self.assertEqual(self._zoom(other)['s'], 1)
        self.assertFalse(self._zoomed(other))

    def test_admin_hidden_scrubber_lets_pinch_through(self):
        """With the admin scrubber hidden, a pinch zooms (it used to be swallowed) and leaves
        the scrubber hidden; a plain tap only brings the scrubber back, zoomed or not."""
        from selenium.webdriver.support.ui import WebDriverWait

        # The hub's push.js isn't served here; without it the scrubber's script stops early.
        sid = self.driver.execute_cdp_cmd('Page.addScriptToEvaluateOnNewDocument', {
            'source': 'window.BDHPush = {live() {}};'})['identifier']
        self.addCleanup(self.driver.execute_cdp_cmd, 'Page.removeScriptToEvaluateOnNewDocument', {'identifier': sid})
        card = self._open_ptz_page()
        size = self._open_zoom(card)
        self.assertTrue(self.driver.execute_script("return !!arguments[0].querySelector('.cam-scrub')", card))
        self._touch_on()
        hide = "arguments[0].classList.add('chrome-hidden')"
        hidden = "return arguments[0].classList.contains('chrome-hidden')"
        settle = "return new Promise(r => setTimeout(r, 500))"  # past any click delay
        self.driver.execute_script(hide, card)

        self._zoom_in(card, size)
        self.driver.execute_script(settle)
        self.assertTrue(self.driver.execute_script(hidden, card), 'a pinch is not a reveal tap')
        self._drag((size[0] / 2, size[1] / 2), (size[0] / 2 + 100, size[1] / 2))
        self.driver.execute_script(settle)
        self.assertTrue(self.driver.execute_script(hidden, card), 'nor a drag')
        self._tap(size[0] / 2, size[1] / 3)
        WebDriverWait(self.driver, 2).until(lambda d: not d.execute_script(hidden, card),
                                            'a tap brings the scrubber back')
        self.assertTrue(self._zoomed(card))
        self.assertEqual(self._fs(), card)

        self.driver.execute_script("arguments[0]._zoom.reset()", card)
        self.driver.execute_script(hide, card)
        self._tap(size[0] / 2, size[1] / 3)
        WebDriverWait(self.driver, 2).until(lambda d: not d.execute_script(hidden, card))
        self.driver.execute_script(settle)
        self.assertEqual(self._fs(), card, 'at 1x the reveal tap still must not close')
        seen = self._watch_fullscreen()
        self._tap(size[0] / 2, size[1] / 3)
        self._wait_fullscreen_handled(seen, None)

    def test_popup_pinch_zoom(self):
        """The pop-up: no gestures while CONNECTING; once live, the same pinch, pill and reset.
        Zoom doesn't hold the pop-up open."""
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        orig = self.driver.get_window_size()
        self.addCleanup(self.driver.set_window_size, orig['width'], orig['height'])
        self.driver.set_window_size(1280, 800)
        # A stream that never plays: no gestures before the first frame.
        self._popup_poster_open(stream_name='no_such_stream')
        self._touch_on()
        size = self.driver.execute_script("return [innerWidth, innerHeight]")
        card = self.driver.find_element(By.CSS_SELECTOR, '.cam-card')
        self.assertEqual(self.driver.execute_script("return getComputedStyle(arguments[0]).touchAction",
                                                    card.find_element(By.CSS_SELECTOR, '.cam-touch-overlay')),
                         'none')
        self._pinch((size[0] / 2, size[1] / 2), 200, 400)
        self.assertEqual(self.driver.execute_script("return document.body.dataset.state"), 'connecting')
        self.assertEqual(self._zoom(card)['s'], 1, 'no zoom before the first frame')

        self._popup_poster_open()
        self._touch_on()
        card = self.driver.find_element(By.CSS_SELECTOR, '.cam-card')
        WebDriverWait(self.driver, 20).until(
            lambda d: d.execute_script("return document.body.dataset.state") == 'live')
        # Once it has played, a reconnect keeps the last frame up, and gestures with it.
        self.driver.execute_script("document.body.dataset.state = 'reconnecting'")
        self._zoom_in(card, size)
        self.assertAlmostEqual(self._zoom(card)['s'], 2, delta=.05)
        WebDriverWait(self.driver, 3).until(lambda d: self._shown(card, '.cam-zoom-pill'))
        pill = card.find_element(By.CSS_SELECTOR, '.cam-zoom-pill')
        self.assertEqual((pill.rect['x'], pill.rect['y']), (16, 16))
        self.assertAlmostEqual(self.driver.execute_script(
            "return new DOMMatrix(getComputedStyle(document.querySelector('video-stream.cam-main')).transform).a"),
            2, delta=.05)
        self._tap(pill.rect['x'] + 20, pill.rect['y'] + 20)
        WebDriverWait(self.driver, 3).until(lambda d: not self._zoomed(card))

    def _phone(self, w=390, h=844):
        """A phone (390x844, or 844x390 on its side). Headless fullscreen takes the screen's
        size, so the screen is a phone's too. The real window stays bigger than the emulated
        viewport, so every point of it is on the real surface."""
        orig = self.driver.get_window_size()
        self.addCleanup(self.driver.set_window_size, orig['width'], orig['height'])
        self.driver.set_window_size(w + 210, h + 256)
        self.driver.execute_cdp_cmd('Emulation.setDeviceMetricsOverride', {
            'width': w, 'height': h, 'deviceScaleFactor': 1, 'mobile': False,
            'screenWidth': w, 'screenHeight': h})
        self.addCleanup(self.driver.execute_cdp_cmd, 'Emulation.clearDeviceMetricsOverride', {})

    def test_phone_grid_swipe_scrolls(self):
        """390 px: a swipe on a tile still scrolls the page (zoom is only in the enlarged view)."""
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        self._phone()
        self._open_ptz_page(others=['Doorbell', 'Backyard', 'Garage', 'Deck', 'Driveway'])
        self._touch_on()
        tile = self.driver.find_element(By.CSS_SELECTOR, '.cam-card[data-camera-id="other1"]')
        self.assertEqual(self.driver.execute_script(
            "return getComputedStyle(arguments[0].querySelector('.cam-touch-overlay')).touchAction", tile), 'auto')
        r = self.driver.execute_script("const b = arguments[0].getBoundingClientRect();"
                                       "return [b.left + b.width / 2, Math.min(b.top + b.height / 2, 600)];", tile)
        scrolled = ("return Math.max(window.scrollY, document.body.scrollTop,"
                    " document.documentElement.scrollTop)")
        self.assertEqual(self.driver.execute_script(scrolled), 0)
        self._drag((r[0], r[1]), (r[0], r[1] - 300), steps=12)
        WebDriverWait(self.driver, 3).until(lambda d: d.execute_script(scrolled) > 0,
                                            'a swipe on a tile at 1x must scroll the page')
        self.assertIsNone(self._fs(), 'a swipe is not a tap')

    def _phone_pill(self, w, h):
        """Enlarged on a phone and zoomed: the pill is the short one ("Reset", no level, the
        full name kept for screen readers) and stays 8 px or more clear of the status label
        at its widest (RECONNECTING)."""
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        self._phone(w, h)
        card = self._open_ptz_page(others=['Doorbell', 'Backyard'])
        self._touch_on()
        size = self._open_zoom(card)
        self.assertEqual(size, [w, h])
        self._zoom_in(card, size, 100, 200)
        WebDriverWait(self.driver, 3).until(lambda d: self._shown(card, '.cam-zoom-pill'))
        pill = card.find_element(By.CSS_SELECTOR, '.cam-zoom-pill')
        self.assertEqual(pill.rect['height'], 48)
        self.assertEqual(pill.rect['x'], 16)
        self.assertEqual(pill.text, 'Reset')
        self.assertRegex(pill.get_attribute('aria-label'), r'^Reset zoom, now [\d.]+ times$')
        self.driver.execute_script("arguments[0].dataset.state = 'reconnecting'", card)
        b = self.driver.execute_script("""
            const r = s => arguments[0].querySelector(s).getBoundingClientRect();
            const p = r('.cam-zoom-pill'), t = r('.cam-status');
            return {gap: t.left - p.right, rows: p.top < t.bottom && t.top < p.bottom,
                    label: getComputedStyle(arguments[0].querySelector('.cam-status'), '::after').content};
        """, card)
        self.assertEqual(b['label'], '"RECONNECTING"')
        if b['rows']:
            self.assertGreaterEqual(b['gap'], 8, b)

    def test_phone_enlarged_pill(self):
        self._phone_pill(390, 844)

    def test_phone_landscape_enlarged_pill(self):
        self._phone_pill(844, 390)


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
        # First (visible) site's stills load eagerly with the page
        self.assertIn('<img class="cam-poster" alt="" src="/cameras/snapshot/cam1/?w=640">', html)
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
        cached = {("cam1", 640): [time.monotonic(), b"jpg", 0]}
        with patch("cameras.policy.is_admin", return_value=True), \
                patch.dict(frames._live, cached, clear=True):
            html = Client().get("/cameras/").content.decode()
            stale = {("cam1", 640): [time.monotonic() - frames.LIVE_MAX_AGE - 1, b"jpg", 0]}
            with patch.dict(frames._live, stale, clear=True):
                old = Client().get("/cameras/").content.decode()
        self.assertIn('<img class="cam-poster" alt="" src="data:image/jpeg;base64,anBn">', html)
        self.assertIn('src="/cameras/snapshot/cam1/?w=640"', old)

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

    def test_camera_page_posters_unchanged(self):
        # The Cameras page keeps the sharp still, even after a pop-up blurred it.
        import base64
        self.popup()
        with patch("cameras.policy.is_admin", return_value=True):
            html = Client().get("/cameras/").content.decode()
        self.assertIn('<img class="cam-poster" alt="" src="data:image/jpeg;base64,'
                      f'{base64.b64encode(self.source).decode()}">', html)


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
        self.assertEqual(frames_mod.live_derived(self.KEY, 'blur', slow), b"blur:one")
        self.assertNotIn((self.KEY, 'blur'), frames_mod._derived)
        self.assertEqual(self.derive(), b"blur:two")

    def test_failure_and_busy_are_none(self):
        def boom(data):
            raise OSError("bad jpeg")
        self.assertIsNone(frames_mod.live_derived(self.KEY, 'blur', boom))
        self.assertIsNone(frames_mod.live_derived(self.KEY, 'blur', lambda d: b""))
        with frames_mod._derive_slot:
            self.assertIsNone(self.derive())
        self.assertEqual(self.made, [])
        self.assertEqual(self.derive(), b"blur:one")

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

        real = frames_mod._derive_slot
        derive = self.derive

        class Hooked:
            fired = False

            def acquire(self, blocking=True):
                return real.acquire(blocking)

            def release(self):
                real.release()
                if not Hooked.fired:
                    Hooked.fired = True
                    other = threading.Thread(target=derive)
                    other.start()
                    other.join()

        with patch("cameras.frames._derive_slot", Hooked()):
            self.assertEqual(self.derive(), b"blur:one")
        self.assertTrue(Hooked.fired)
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
            import threading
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
            sites = config.protect_sites()
            uids = [n["uid"] for n in self.broker.state[("cameras", "nvrs")]]
            self.assertEqual(sites, [
                {"id": "2", "uid": uids[0], "host": "10.0.0.2", "api_key": "k", "name": "Shop",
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

    def test_saved_nvrs_get_a_uid_once(self):
        """NVRs saved before the uid get one on the first read, stored, and
        the same one ever after."""
        from . import config
        self.broker.state[("cameras", "nvrs")] = [
            {"id": "1", "host": "10.0.0.1", "name": "Home", "username": ""},
            {"id": "2", "host": "10.0.0.2", "name": "Cabin", "username": "", "uid": "kept"}]
        first = [n["uid"] for n in config.nvrs()]
        self.assertRegex(first[0], r"^[0-9a-f]{16}$")
        self.assertEqual(first[1], "kept")
        self.assertEqual([n["uid"] for n in self.broker.state[("cameras", "nvrs")]], first)
        writes = len(self.broker.ops("state.set"))
        self.assertEqual([n["uid"] for n in config.nvrs()], first)
        self.assertEqual(len(self.broker.ops("state.set")), writes, "filled once, not on every read")

    def test_a_failed_uid_backfill_still_serves_the_sites(self):
        """Fault injection (#128 review): the uid is optional, so when storing
        it fails the read still returns the sites, as read (no uid, so the
        tab isn't remembered), warns once, and a later read stores it.
        An explicit settings save still reports the failure."""
        from . import config, state
        legacy = [{"id": "1", "host": "10.0.0.1", "name": "Home", "username": ""},
                  {"id": "2", "host": "10.0.0.2", "name": "Cabin", "username": "", "uid": "kept"}]
        self.broker.state[("cameras", "nvrs")] = [dict(n) for n in legacy]
        self.broker.secrets.update({("cameras", "protect_api_key_1"): "k1",
                                    ("cameras", "protect_api_key_2"): "k2"})
        self.addCleanup(config.forget_sites)
        config._uid_warned = False
        self.addCleanup(setattr, config, "_uid_warned", False)
        real_set = state.set
        with patch.object(state, "set", side_effect=RuntimeError("broker said no")), \
                patch.object(config, "protect_sites", _real_protect_sites), \
                self.assertLogs("cameras.config", "WARNING") as logs:
            for _ in range(3):
                self.assertEqual([(n["id"], n.get("uid")) for n in config.nvrs()],
                                 [("1", None), ("2", "kept")])
                config.forget_sites()
                self.assertEqual([(s["id"], s["uid"]) for s in config.protect_sites()],
                                 [("1", ""), ("2", "kept")])
            with self.assertRaises(RuntimeError):
                config.save_nvrs(legacy)
        self.assertEqual(len(logs.records), 1, "warned once, not on every read")
        self.assertNotIn("broker said no", logs.output[0])
        self.assertEqual(self.broker.state[("cameras", "nvrs")], legacy, "nothing stored")

        self.assertIs(state.set, real_set)
        uids = [n["uid"] for n in config.nvrs()]
        self.assertRegex(uids[0], r"^[0-9a-f]{16}$")
        self.assertEqual(uids[1], "kept")
        self.assertEqual([n["uid"] for n in self.broker.state[("cameras", "nvrs")]], uids,
                         "the later read stored it")
        self.assertEqual([n["uid"] for n in config.nvrs()], uids)

    def test_a_re_added_nvr_is_a_new_site_on_the_cameras_page(self):
        """The class of the #128 review's slot bug: an NVR removed and another
        added gets the same id (the slot), but never the same uid, so the
        Cameras page's remembered tab can't follow the slot to it. Editing
        an NVR keeps its uid."""
        from . import config
        self._nvr_admin()

        def page_keys():
            with patch("cameras.views.get_protect_cameras",
                       side_effect=lambda: [{**s, "cameras": []} for s in config.protect_sites()]), \
                    patch("cameras.views._register_streams_with_go2rtc"):
                return self.client.get("/cameras/").context["site_keys"]

        self._post("save", {"name": "Home", "host": "10.0.0.1", "api_key": "k1"})
        self._post("save", {"name": "Cabin", "host": "10.0.0.2", "api_key": "k2"})
        home, cabin = page_keys()
        self.assertRegex(cabin, r"^site:[0-9a-f]{16}$")

        self._post("save", {"id": "2", "name": "The Cabin", "host": "10.0.0.3"})
        self.assertEqual(page_keys(), [home, cabin], "an edit (name, host) keeps the key")

        self._post("remove", {"id": "2"})
        self._post("save", {"name": "Lodge", "host": "10.0.0.4", "api_key": "k3"})
        self.assertEqual([n["id"] for n in config.nvrs()], ["1", "2"], "the slot is reused")
        keys = page_keys()
        self.assertEqual(keys[0], home)
        self.assertNotIn(keys[1], (home, cabin, ""))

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

GUEST_PRESETS = [{"slot": 0, "label": "Hottub", "hash": "ab12", "picture": True},
                 {"slot": 1, "label": "Preset 2", "hash": "cd34", "picture": False}]
GUEST_SITES = [
    {"id": "1", "name": "Home", "ok": True, "cameras": [
        {"camera_id": "pub", "name": "Porch", "stream_name": "porch", "rtsp_url": "rtsps://x",
         "is_ptz": True, "ptz_presets": 2, "has_mic": True, "has_speaker": True, "presets": GUEST_PRESETS,
         "talkback": {"url": "rtp://1.2.3.4:7004", "codec": "opus", "rate": 24000}},
        {"camera_id": "shed", "name": "Shed", "stream_name": "shed", "rtsp_url": "rtsps://x"}]},
    {"id": "2", "name": "Cabin", "ok": True, "cameras": [
        {"camera_id": "priv", "name": "Cabin Door", "stream_name": "cabin_door", "rtsp_url": "rtsps://x",
         "is_ptz": True, "ptz_presets": 2, "has_speaker": True, "presets": GUEST_PRESETS,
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
            ("cameras.views.ptz_mod.picture", {"return_value": (b"jpg", '"e1"')}),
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
        "ptz_thumb": lambda self, cid: self.client.get(f"/cameras/ptz/thumb/{cid}/0/").status_code,
        "ptz_presets": lambda self, cid: self.client.get(f"/cameras/ptz/presets/{cid}/").status_code,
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
        self.assertEqual(self.ROUTES["ptz_thumb"](self, "pub"), 403)
        self.assertEqual(self.ROUTES["ptz_presets"](self, "pub"), 403)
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


# --- Thread budget (#118) ---

class _ThreadBudget:
    """Patches Thread.start so app threads past ``cap`` fail as the pid limit does.

    Threads named ``burst-*`` (the test's own request threads, standing in
    for the server's) aren't counted. App threads already running when the
    budget starts (shared pools from earlier tests) are.
    """
    APP_PREFIXES = ("live-fetch", "go2rtc-put", "protect-", "poster-warmer", "ThreadPoolExecutor")

    def __init__(self, cap):
        import threading
        self.cap = cap
        self.lock = threading.Lock()
        self.live = sum(1 for t in threading.enumerate()
                        if t.is_alive() and t.name.startswith(self.APP_PREFIXES))
        self.peak = self.live
        self.refused = 0
        self._real = threading.Thread.start
        self._patch = patch.object(threading.Thread, "start", lambda thread: self._start(thread))

    def _start(self, thread):
        if thread.name.startswith("burst-"):
            return self._real(thread)
        with self.lock:
            if self.live >= self.cap:
                self.refused += 1
                raise RuntimeError("can't start new thread")
            self.live += 1
            self.peak = max(self.peak, self.live)
        run = thread.run

        def counted():
            try:
                run()
            finally:
                with self.lock:
                    self.live -= 1
        thread.run = counted
        try:
            return self._real(thread)
        except BaseException:
            with self.lock:
                self.live -= 1
            raise

    def __enter__(self):
        self._patch.start()
        return self

    def __exit__(self, *exc):
        self._patch.stop()


BURST_SITES = [{"host": "10.9.0.1", "api_key": "k1", "name": "North"},
               {"host": "10.9.0.2", "api_key": "k2", "name": "South"}]


# Sessions in a signed cookie: the test database is SQLite's shared
# in-memory cache, which locks whole tables under a burst of threads.
@override_settings(SESSION_ENGINE="django.contrib.sessions.backends.signed_cookies",
                   **protect_settings(BURST_SITES))
class ThreadBurstTests(TransactionTestCase):
    """A burst of page, still and pop-up requests never answers 500 (#118).

    The cameras container has a 128 pid limit shared by the server's request
    threads and every thread the app starts. b20 started threads per request
    (go2rtc registration pools, Protect refresh pools, live still fetches),
    so the on-device stress run ran out and pages answered 500 ("can't start
    new thread"). The app's own threads must stay inside a fixed budget, and
    a request that can't get a thread must still be served.
    """
    CAP = 24          # app threads, well under the 128 pid limit
    REQUESTS = 48
    CAMS = 3          # per site

    def setUp(self):
        import time
        from cameras import frames, views
        clear_cache()
        frames.clear()
        self.addCleanup(frames.clear)
        self.addCleanup(clear_cache)
        self.jpeg = _checker_jpeg(320, 240)

        def listing(method, url, **kw):
            host = url.split("/")[2]
            time.sleep(0.05)
            return _make_mock_response([
                {"id": f"{host}-c{n}", "name": f"Cam {n}", "type": "UVC G4 Bullet",
                 "featureFlags": {}} for n in range(self.CAMS)])

        def rtsps(host, api_key, cid):
            time.sleep(0.05)
            return {"high": f"rtsps://{host}:7441/{cid}", "low": f"rtsps://{host}:7441/{cid}_low"}

        def fetch_live(key):
            time.sleep(0.1)
            return self.jpeg

        def put(go2rtc_url, name, srcs, **kw):
            time.sleep(0.02)

        import urllib.error
        # App state is a database table in tests; SQLite's shared in-memory
        # cache locks it under a burst of threads, which production's
        # broker-backed state doesn't. Defaults are what a fresh install has.
        for p in (patch("cameras.policy.is_admin", return_value=True),
                  patch("cameras.state.get", side_effect=lambda key, default=None: default),
                  patch("cameras.config.remember_detections"),
                  patch("cameras.protect_api._request", side_effect=listing),
                  patch("cameras.protect_api._get_rtsps_url", side_effect=rtsps),
                  patch("cameras.protect_api._is_ptz_camera", return_value=False),
                  patch("cameras.protect_api._get_talkback", return_value=None),
                  patch("cameras.views._fetch_live", side_effect=fetch_live),
                  patch("cameras.views._put_stream", side_effect=put),
                  patch("cameras.views.urllib.request.urlopen",
                        side_effect=urllib.error.URLError("no go2rtc")),
                  patch("cameras.frames._ensure_warmer"),
                  patch("cameras.frames.LIVE_FRESH", 0),  # every hit refreshes in the background
                  patch.dict(views._wanted, {}, clear=True)):
            p.start()
            self.addCleanup(p.stop)

    def _urls(self):
        cams = [f"{site['host']}-c{n}" for site in BURST_SITES for n in range(self.CAMS)]
        widths = (160, 240, 320, 480, 640, 800, 960, 1280)
        urls = []
        for i in range(self.REQUESTS):
            kind = i % 4
            cam = cams[i % len(cams)]
            if kind == 0:
                urls.append("/cameras/")
            elif kind == 1:
                urls.append(f"/cameras/popup/{cam}/")
            else:
                urls.append(f"/cameras/snapshot/{cam}/?w={widths[i % len(widths)]}")
        return urls

    def _burst(self, cap):
        import threading
        from django.db import connection
        statuses = {}
        start = threading.Barrier(self.REQUESTS)

        def one(i, url):
            try:
                start.wait(10)
                statuses[i] = (url, Client().get(url).status_code)
            except BaseException as err:  # an exception escaping a view is a 500
                statuses[i] = (url, f"{type(err).__name__}: {err}")
            finally:
                connection.close()

        with _ThreadBudget(cap) as budget:
            threads = [threading.Thread(target=one, args=(i, url), name=f"burst-{i}", daemon=True)
                       for i, url in enumerate(self._urls())]
            for t in threads:
                t.start()
            for t in threads:
                t.join(60)
            # A second wave on warm (and, with LIVE_FRESH 0, stale) stills
            # runs the background refreshes too.
            start.reset()
            threads = [threading.Thread(target=one, args=(i, url),
                                        name=f"burst-{i}", daemon=True)
                       for i, url in enumerate(self._urls())]
            first = dict(statuses)
            statuses.clear()
            for t in threads:
                t.start()
            for t in threads:
                t.join(60)
            self.assertFalse(any(t.is_alive() for t in threads), "a request hung")
        bad = [r for r in list(first.values()) + list(statuses.values()) if r[1] not in (200, 204)]
        return budget, bad, len(first) + len(statuses)

    def test_burst_stays_inside_the_thread_budget(self):
        budget, bad, served = self._burst(self.CAP)
        self.assertEqual(served, 2 * self.REQUESTS)
        self.assertEqual(bad, [], f"requests that weren't 200/204: {bad[:5]}")
        self.assertLessEqual(budget.peak, self.CAP)
        self.assertEqual(budget.refused, 0, "the app asked for more threads than its budget")

    def test_no_thread_to_spare_still_serves_every_request(self):
        # The pid limit is already reached (say by request threads): every
        # thread the app tries to start fails, and every request still works.
        # Fresh pools, so threads earlier tests left in the shared ones
        # don't do the work.
        from cameras.pool import Pool
        for name, size in (("views._PUT_POOL", 4), ("protect_api._REFRESHER", 1),
                           ("protect_api._SITE_POOL", 2), ("protect_api._CALL_POOL", 4)):
            p = patch(f"cameras.{name}", Pool(size, thread_name_prefix="fresh"), create=True)
            p.start()
            self.addCleanup(p.stop)
        budget, bad, served = self._burst(0)
        self.assertEqual(served, 2 * self.REQUESTS)
        # No thread for the Protect refresh, and a request never fetches
        # itself (review of 3a3e809, item 2): a pop-up for a camera nobody
        # has listed yet is unavailable (404), never an error.
        bad = [r for r in bad if not (r[1] == 404 and "/popup/" in r[0])]
        self.assertEqual(bad, [], f"requests that weren't 200/204: {bad[:5]}")
        self.assertGreater(budget.refused, 0)  # the app did try, and coped

    def test_no_thread_to_spare_cached_cameras_still_open(self):
        # The accepted 404 is only for a camera that isn't cached: once the
        # cameras are listed, every pop-up, page and still answers 200/204
        # even with no thread to spare (review of 2407c63).
        from cameras.pool import Pool
        from cameras.protect_api import get_protect_cameras
        self.assertTrue(all(s["ok"] for s in get_protect_cameras()))  # listed, on the normal pools
        for name, size in (("views._PUT_POOL", 4), ("protect_api._REFRESHER", 1),
                           ("protect_api._SITE_POOL", 2), ("protect_api._CALL_POOL", 4)):
            p = patch(f"cameras.{name}", Pool(size, thread_name_prefix="fresh"), create=True)
            p.start()
            self.addCleanup(p.stop)
        budget, bad, served = self._burst(0)
        self.assertEqual(served, 2 * self.REQUESTS)
        self.assertEqual(bad, [], f"requests that weren't 200/204: {bad[:5]}")


class PoolTests(SimpleTestCase):
    """The shared pool's bounds and its no-thread fallback (#118)."""

    def test_never_more_than_max_workers(self):
        import threading
        import time
        from cameras.pool import Pool
        running, peak, lock = [0], [0], threading.Lock()

        def work(i):
            with lock:
                running[0] += 1
                peak[0] = max(peak[0], running[0])
            time.sleep(0.01)
            with lock:
                running[0] -= 1
            return i

        with Pool(3, thread_name_prefix="pool-test") as pool:
            self.assertEqual(pool.map(work, range(30)), list(range(30)))
            self.assertLessEqual(pool.thread_count(), 3)
        self.assertLessEqual(peak[0], 3)

    def test_runs_inline_when_no_thread_starts(self):
        import threading
        from cameras.pool import Pool
        ran_in = []
        with _ThreadBudget(0) as budget, Pool(4, thread_name_prefix="pool-test") as pool:
            out = pool.map(lambda i: ran_in.append(threading.current_thread()) or i * 2, range(5))
        self.assertEqual(out, [0, 2, 4, 6, 8])
        self.assertEqual(set(ran_in), {threading.current_thread()})
        self.assertEqual(pool.inline, 5)
        self.assertGreater(budget.refused, 0)

    def test_work_runs_once_when_only_some_threads_start(self):
        # One worker starts, the rest are refused: work queues for that
        # worker and nothing runs twice.
        from cameras.pool import Pool
        calls = []
        cap = _ThreadBudget(0).live + 1
        with _ThreadBudget(cap), Pool(4, thread_name_prefix="pool-test") as pool:
            out = pool.map(lambda i: calls.append(i) or i, range(10))
        self.assertEqual(out, list(range(10)))
        self.assertEqual(sorted(calls), list(range(10)))

    def test_errors_reach_the_caller(self):
        from cameras.pool import Pool

        def boom():
            raise ValueError("x")
        with Pool(2, thread_name_prefix="pool-test") as pool:
            with self.assertRaises(ValueError):
                pool.submit(boom).result()


class LiveFetcherPoolTests(SimpleTestCase):
    """Background still refreshes run on LIVE_FETCHERS threads, not one per key (#118)."""

    def setUp(self):
        frames_mod.clear()
        self.addCleanup(frames_mod.clear)
        warmer = patch("cameras.frames._ensure_warmer")
        warmer.start()
        self.addCleanup(warmer.stop)

    def _idle(self):
        for _ in range(500):
            with frames_mod._live_lock:
                if not frames_mod._live_busy:
                    return
            time.sleep(0.01)
        self.fail("refreshes never finished")

    def test_many_stale_keys_use_the_fixed_fetchers(self):
        import threading
        gate = threading.Event()
        names = set()

        def fetch(key):
            names.add(threading.current_thread().name)
            gate.wait(5)
            return b"jpg"

        now = time.monotonic()
        keys = [(f"cam{i % 3}", 160 + 40 * i) for i in range(frames_mod.LIVE_MAX_PENDING)]
        with frames_mod._live_lock:
            for key in keys:
                frames_mod._live[key] = [now - frames_mod.LIVE_FRESH - 1, b"old", now]
        for key in keys:
            self.assertEqual(frames_mod.live_get(key, fetch), b"old")
        time.sleep(0.1)
        fetchers = [t for t in threading.enumerate() if t.name == "live-fetcher"]
        self.assertLessEqual(len(fetchers), frames_mod.LIVE_FETCHERS)
        gate.set()
        self._idle()
        self.assertEqual(names, {"live-fetcher"})
        self.assertTrue(all(frames_mod.live_peek(k) == b"jpg" for k in keys))

    def test_overflow_is_dropped_and_a_later_ask_queues_it(self):
        import threading
        gate = threading.Event()
        fetched = []

        def fetch(key):
            gate.wait(5)
            fetched.append(key)
            return b"new"

        now = time.monotonic()
        keys = [("cam", 160 + i) for i in range(frames_mod.LIVE_MAX_PENDING + 1)]
        with frames_mod._live_lock:
            for key in keys:
                frames_mod._live[key] = [now - frames_mod.LIVE_FRESH - 1, b"old", now]
        for key in keys:
            frames_mod.live_get(key, fetch)
        with frames_mod._live_lock:
            self.assertNotIn(keys[-1], frames_mod._live_busy)
            self.assertEqual(len(frames_mod._live_busy), frames_mod.LIVE_MAX_PENDING)
        gate.set()
        self._idle()
        self.assertNotIn(keys[-1], fetched)
        with frames_mod._live_lock:
            frames_mod._live[keys[-1]][0] = time.monotonic() - frames_mod.LIVE_FRESH - 1
        frames_mod.live_get(keys[-1], fetch)
        self._idle()
        self.assertIn(keys[-1], fetched)

    def test_clear_forgets_queued_refreshes(self):
        import threading
        gate = threading.Event()
        fetched = []

        def fetch(key):
            gate.wait(5)
            fetched.append(key)
            return b"new"

        now = time.monotonic()
        keys = [("cam", 160 + i) for i in range(6)]
        with frames_mod._live_lock:
            for key in keys:
                frames_mod._live[key] = [now - frames_mod.LIVE_FRESH - 1, b"old", now]
        for key in keys:
            frames_mod.live_get(key, fetch)
        time.sleep(0.1)  # the fetchers hold the first LIVE_FETCHERS keys
        frames_mod.clear()
        with frames_mod._live_lock:
            self.assertEqual(len(frames_mod._fetch_queue), 0)
        gate.set()
        self._idle()
        self.assertLessEqual(len(fetched), frames_mod.LIVE_FETCHERS)

    def test_no_fetcher_thread_forgets_the_queue(self):
        now = time.monotonic()
        key = ("cam", 160)
        with frames_mod._live_lock:
            frames_mod._live[key] = [now - frames_mod.LIVE_FRESH - 1, b"old", now]
            fetchers, frames_mod._fetchers[:] = list(frames_mod._fetchers), []
        try:
            with _ThreadBudget(0):
                self.assertEqual(frames_mod.live_get(key, lambda k: b"new"), b"old")
            with frames_mod._live_lock:
                self.assertNotIn(key, frames_mod._live_busy)
                self.assertEqual(len(frames_mod._fetch_queue), 0)
        finally:
            with frames_mod._live_lock:
                frames_mod._fetchers[:] = fetchers + frames_mod._fetchers


@override_settings(**protect_settings(BURST_SITES))
class ProtectSingleFlightTests(SimpleTestCase):
    """Concurrent cold page loads refresh the camera list once (#118)."""

    def setUp(self):
        clear_cache()
        self.addCleanup(clear_cache)
        remember = patch("cameras.protect_api.config.remember_detections")
        remember.start()
        self.addCleanup(remember.stop)

    def _parallel(self, n, fetch):
        import threading
        out = []
        ready = threading.Barrier(n)

        def load():
            ready.wait(5)
            out.append(get_protect_cameras())
        with patch("cameras.protect_api._fetch_cameras_from_site_ex", side_effect=fetch) as m:
            threads = [threading.Thread(target=load) for _ in range(n)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
        return m, out

    def test_cold_burst_fetches_each_site_once(self):
        def fetch(host, api_key, name):
            time.sleep(0.1)
            return [{"name": "A", "stream_name": f"{host}_a", "camera_id": f"{host}-a"}], True
        m, out = self._parallel(10, fetch)
        self.assertEqual(sorted(c.args[0] for c in m.call_args_list), ["10.9.0.1", "10.9.0.2"])
        self.assertEqual(len(out), 10)
        self.assertTrue(all([s["ok"] for s in r] == [True, True] for r in out))

    def test_waiters_share_a_failed_refresh(self):
        # A failed site isn't cached; callers that waited on the refresh
        # take its answer rather than each retrying for a timeout.
        def fetch(host, api_key, name):
            time.sleep(0.1)
            return None, False
        m, out = self._parallel(8, fetch)
        self.assertEqual(m.call_count, 2)
        self.assertTrue(all([s["ok"] for s in r] == [False, False] for r in out))
        # A later load (no refresh in flight) does try again.
        with patch("cameras.protect_api._fetch_cameras_from_site_ex", return_value=(None, False)) as again:
            get_protect_cameras()
        self.assertEqual(again.call_count, 2)


@override_settings(**protect_settings(BURST_SITES))
class ProtectDeadlineAndPublishTests(SimpleTestCase):
    """One deadline per caller, single flight under bad timing, and one place
    that publishes a refresh (review of 8fd068a, items 2-4)."""

    def setUp(self):
        from cameras import protect_api
        self.protect_api = protect_api
        clear_cache()
        self.addCleanup(clear_cache)
        self.remember = self._patch("cameras.protect_api.config.remember_detections")
        self.release = __import__("threading").Event()
        self.addCleanup(self._idle)
        self.addCleanup(self.release.set)

    def _patch(self, *args, **kwargs):
        # Not patch.stopall: that also stops the module's protect_sites patch.
        p = patch(*args, **kwargs)
        started = p.start()
        self.addCleanup(p.stop)
        return started

    def _idle(self):
        import threading
        # Time-based: the tests patch nothing in time, but keep it like the others.
        until = time.monotonic() + 10
        while time.monotonic() < until:
            if self.protect_api._flight is None:
                threading.Event().wait(0.05)  # an inline refresh's site fetch, released
                return
            threading.Event().wait(0.01)
        self.fail("the Protect refresh never finished")

    @staticmethod
    def _cams(host):
        return [{"name": "A", "stream_name": f"{host}_a", "camera_id": f"{host}-a",
                 "detections": {"supported": ["person"], "enabled": ["person"]}}]

    def test_no_refresh_thread_no_protect_io_in_the_request(self):
        # Review of 3a3e809, item 2: a requests timeout is per read, so a
        # request never fetches from Protect itself. With no thread for the
        # refresh (nor for the site fetches), it answers at once from the
        # cache: what's cached is ok, the rest unavailable.
        import threading
        from django.core.cache import cache
        from cameras.pool import Pool
        from cameras.protect_api import CACHE_KEY_PREFIX
        cache.set(f"{CACHE_KEY_PREFIX}10.9.0.2", self._cams("10.9.0.2"), 60)
        fetched_on = []

        def fetch(host, api_key, name):
            fetched_on.append(threading.current_thread().name)
            return self._cams(host), True

        no_thread = Pool(1, thread_name_prefix="none")
        no_thread.try_submit = lambda *a, **k: None
        self._patch("cameras.protect_api._fetch_cameras_from_site_ex", side_effect=fetch)
        self._patch("cameras.protect_api.REFRESH_WAIT", 5.0)
        self._patch("cameras.protect_api._SITE_POOL", no_thread)
        with patch("cameras.protect_api._REFRESHER", MagicMock(**{"try_submit.return_value": None})):
            sites = get_protect_cameras()
        self.assertNotIn(threading.current_thread().name, fetched_on,
                         "the request fetched from Protect in its own thread")
        self.assertEqual(fetched_on, [])
        self.assertEqual([s["ok"] for s in sites], [False, True])
        self.assertIsNone(self.protect_api._flight)

    def test_a_cache_hit_doesnt_wait_for_a_publish(self):
        # Review of 2407c63, item 1: a refresh publishes its detections over
        # the broker. A request whose cameras are cached answers within its
        # budget however long that takes.
        import threading
        from django.core.cache import cache
        from cameras.protect_api import CACHE_KEY_PREFIX
        in_broker, go = threading.Event(), threading.Event()
        self.addCleanup(go.set)

        def remember(nvr_id, cameras):
            in_broker.set()
            go.wait(10)

        self.remember.side_effect = remember
        self._patch("cameras.protect_api._fetch_cameras_from_site_ex",
                    side_effect=lambda host, k, n: (self._cams(host), True))
        self._patch("cameras.protect_api.REFRESH_WAIT", 0.15)
        first = threading.Thread(target=get_protect_cameras, name="caller-first")
        first.start()
        self.assertTrue(in_broker.wait(5), "the refresh never published")
        for host in ("10.9.0.1", "10.9.0.2"):  # the cache is written before the detections
            self.assertIsNotNone(cache.get(f"{CACHE_KEY_PREFIX}{host}"))
        out, done = {}, threading.Event()

        def hit():
            out["sites"] = get_protect_cameras()
            done.set()

        reader = threading.Thread(target=hit, name="caller-hit")
        reader.start()
        answered = done.wait(5)  # the publish stays paused until after this
        go.set()
        reader.join(5)
        first.join(5)
        self.assertTrue(answered, "a cache hit waited for the refresh's broker write")
        self.assertEqual([s["ok"] for s in out["sites"]], [True, True])

    def test_an_nvr_list_read_before_a_change_doesnt_refill_the_cache(self):
        # Review of 3a3e809, item 3: a caller reads the NVR list, pauses
        # before its refresh starts; the API key changes and the cache is
        # cleared. Nothing it fetches with the old key may be cached.
        import threading
        from cameras import protect_api
        from cameras.protect_api import CACHE_KEY_PREFIX
        real_cache = protect_api.django_cache
        paused, go = threading.Event(), threading.Event()
        key = ["old-key"]
        base = _sites_from_test_settings()

        class PausingCache:
            def get(self, k, *a, **kw):
                if threading.current_thread().name == "caller-old" and not paused.is_set():
                    paused.set()
                    go.wait(5)
                return real_cache.get(k, *a, **kw)

            def __getattr__(self, name):
                return getattr(real_cache, name)

        def fetch(host, api_key, name):
            return [dict(c, camera_id=f"{host}-{api_key}") for c in self._cams(host)], True

        self._patch("cameras.config.protect_sites",
                    side_effect=lambda: [dict(s, api_key=key[0]) for s in base])
        self._patch("cameras.protect_api._fetch_cameras_from_site_ex", side_effect=fetch)
        self._patch("cameras.protect_api.django_cache", PausingCache())
        caller = threading.Thread(target=get_protect_cameras, name="caller-old")
        caller.start()
        self.assertTrue(paused.wait(5))
        key[0] = "new-key"
        clear_cache()
        go.set()
        caller.join(5)
        self.assertFalse(caller.is_alive())
        self._idle()
        for host in ("10.9.0.1", "10.9.0.2"):
            cached = real_cache.get(f"{CACHE_KEY_PREFIX}{host}") or []
            self.assertNotIn(f"{host}-old-key", [c["camera_id"] for c in cached],
                             f"{host}: the old NVR list refilled the cache")

    def test_failure_that_starts_during_the_scan_answers_the_caller(self):
        # B reads "nothing in flight", then stalls in its cache scan while A
        # starts a refresh that fails. B takes that failure rather than fetch
        # again; C, arriving after, does try again.
        import threading
        from cameras import protect_api
        calls = []
        stalled, a_done = threading.Event(), threading.Event()
        real_cache = protect_api.django_cache
        held = []

        class StallingCache:
            def get(self, key, *a, **kw):
                if threading.current_thread().name == "caller-B" and not held:
                    held.append(key)
                    stalled.set()
                    a_done.wait(5)
                return real_cache.get(key, *a, **kw)

            def __getattr__(self, name):
                return getattr(real_cache, name)

        def fetch(host, api_key, name):
            calls.append(host)
            return None, False

        out = {}
        self._patch("cameras.protect_api._fetch_cameras_from_site_ex", side_effect=fetch)
        self._patch("cameras.protect_api.django_cache", StallingCache())
        b = threading.Thread(target=lambda: out.setdefault("B", get_protect_cameras()), name="caller-B")
        b.start()
        self.assertTrue(stalled.wait(5))
        self.assertIsNone(protect_api._flight)  # B arrived with nothing in flight
        out["A"] = get_protect_cameras()
        a_done.set()
        b.join(5)
        self.assertEqual(sorted(calls), ["10.9.0.1", "10.9.0.2"],
                         "B's scan overlapped A's failed refresh: it must take that answer")
        self.assertEqual([s["ok"] for s in out["B"]], [False, False])
        calls.clear()
        get_protect_cameras()
        self.assertEqual(sorted(calls), ["10.9.0.1", "10.9.0.2"])

    def test_refresh_publishes_detections_after_its_caller_gave_up(self):
        import threading
        self._patch("cameras.protect_api.REFRESH_WAIT", 0.2)
        fetched = threading.Event()

        def fetch(host, api_key, name):
            time.sleep(0.5)
            fetched.set()
            return self._cams(host), True

        self._patch("cameras.protect_api._fetch_cameras_from_site_ex", side_effect=fetch)
        sites = get_protect_cameras()
        self.assertEqual([s["ok"] for s in sites], [False, False])  # it gave up waiting
        self._idle()
        self.assertEqual(sorted(c.args[1][0]["camera_id"] for c in self.remember.call_args_list),
                         ["10.9.0.1-a", "10.9.0.2-a"], "the refresh dropped the detections")
        self.assertEqual([s["ok"] for s in get_protect_cameras()], [True, True])  # and cached them

    def test_cleared_cache_isnt_refilled_by_an_old_refresh(self):
        # The refresh passes its "still current" check, pauses, and
        # clear_cache() runs before it writes: the cache stays clear.
        import threading
        from cameras import protect_api
        from cameras.protect_api import CACHE_KEY_PREFIX
        real_cache = protect_api.django_cache
        in_set, go = threading.Event(), threading.Event()

        class PausingCache:
            def set(self, *a, **kw):
                if threading.current_thread().name.startswith("protect-") and not in_set.is_set():
                    in_set.set()
                    go.wait(5)
                return real_cache.set(*a, **kw)

            def __getattr__(self, name):
                return getattr(real_cache, name)

        self._patch("cameras.protect_api._fetch_cameras_from_site_ex",
                    side_effect=lambda host, k, n: (self._cams(host), True))
        self._patch("cameras.protect_api.django_cache", PausingCache())
        caller = threading.Thread(target=get_protect_cameras)
        caller.start()
        self.assertTrue(in_set.wait(5))
        cleared = threading.Thread(target=clear_cache)
        cleared.start()
        time.sleep(0.1)  # clear_cache has run, or is waiting for the publish
        go.set()
        cleared.join(5)
        caller.join(5)
        self.assertFalse(cleared.is_alive())
        for host in ("10.9.0.1", "10.9.0.2"):
            self.assertIsNone(real_cache.get(f"{CACHE_KEY_PREFIX}{host}"), f"{host} refilled after the clear")


class SitesCacheTests(SimpleTestCase):
    """An NVR list read across a change isn't cached (review of 3a3e809, item 3)."""

    def test_a_read_that_overlaps_forget_sites_isnt_stored(self):
        import threading
        from cameras import config
        reading, go = threading.Event(), threading.Event()

        def nvrs():
            reading.set()
            go.wait(5)
            return [{"id": "1", "host": "10.9.0.1", "name": "Old"}]

        config.forget_sites()
        self.addCleanup(config.forget_sites)
        with patch("cameras.config.nvrs", side_effect=nvrs), \
                patch("bdh_sdk.secrets.get", return_value="key"):
            t = threading.Thread(target=_real_protect_sites)
            t.start()
            self.assertTrue(reading.wait(5))
            config.forget_sites()  # the NVRs changed while it read them
            go.set()
            t.join(5)
        self.assertIsNone(config._sites_cache, "an old NVR list was cached after forget_sites()")


class TrialCleanupTests(SimpleTestCase):
    """b21 removes what b20's blur trial left in the data dir (#118)."""

    def test_trial_files_are_removed_and_nothing_else(self):
        import os
        import tempfile
        from pathlib import Path
        from cameras.apps import remove_trial_files
        with tempfile.TemporaryDirectory() as d:
            names = ["cameras-trial.json", "cameras-trial-reports.jsonl", "cameras-trial.lock",
                     ".cameras-trial.abc123.tmp"]
            keep = ["cameras-clips.json", "other.lock"]
            for name in names + keep:
                Path(d, name).write_text("x")
            with patch.dict(os.environ, {"BDH_DATA_DIR": d}):
                remove_trial_files()
                remove_trial_files()  # nothing left: no error
            self.assertEqual(sorted(os.listdir(d)), sorted(keep))

    def _ready(self, env, argv):
        import os
        import tempfile
        from pathlib import Path
        from django.apps import apps
        from cameras import events, popups, views
        with tempfile.TemporaryDirectory() as d:
            Path(d, "cameras-trial.json").write_text("x")
            with patch.dict(os.environ, dict(env, BDH_DATA_DIR=d)), \
                    patch.object(events.sys, "argv", argv), \
                    patch.object(events, "start") as start, \
                    patch.object(popups, "start"), \
                    patch.object(views, "start_stream_keeper"):
                apps.get_app_config("cameras").ready()
            return os.listdir(d), start.called

    def test_server_start_cleans_up_with_events_off(self):
        runtime = ["/app/.venv/lib/python3.12/site-packages/bdh_sdk/runtime/__main__.py"]
        self.assertEqual(self._ready({"BDH_CAMERAS_EVENTS": "off"}, runtime), ([], False))
        self.assertEqual(self._ready({"BDH_CAMERAS_EVENTS": ""}, runtime), ([], True))
        # Not the server (tests, migrate): nothing is touched.
        self.assertEqual(self._ready({"BDH_CAMERAS_EVENTS": ""}, ["manage.py", "migrate"]),
                         (["cameras-trial.json"], False))

    def test_missing_data_dir_is_fine(self):
        import os
        from cameras.apps import remove_trial_files
        with patch.dict(os.environ, {"BDH_DATA_DIR": "/nonexistent/cameras-data"}):
            remove_trial_files()


class Go2rtcDeadlineTests(SimpleTestCase):
    """A page load's go2rtc registration is coalesced and bounded (review of c50d394, item 1)."""

    URL = "http://localhost:1984"
    CAMS = [{"name": "Front Door", "stream_name": "front_door",
             "rtsp_url": "rtsps://host:7441/abc", "rtsp_url_low": "rtsps://host:7441/abc_low"}]
    WAIT = 0.3

    def setUp(self):
        from cameras import views
        from cameras.pool import Pool
        self.views = views
        pool = Pool(4, thread_name_prefix="go2rtc-put")
        self.addCleanup(pool.shutdown)  # else its idle threads count in later thread budgets
        for p in (patch.dict(views._wanted, {}, clear=True),
                  patch("cameras.views.PAGE_STREAM_WAIT", self.WAIT, create=True),
                  patch("cameras.views._PUT_POOL", pool)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self._settle)

    def _settle(self):
        # PUTs outlive the page load that asked for them; let them finish.
        for _ in range(500):
            if not getattr(self.views, "_put_inflight", {}) and not getattr(self.views, "_list_inflight", {}):
                break
            time.sleep(0.01)
        time.sleep(0.05)

    def _listing(self, streams=None):
        resp = MagicMock()
        resp.read.return_value = json.dumps(streams or {}).encode()
        resp.__enter__ = lambda s: s
        resp.__exit__ = MagicMock(return_value=False)
        return resp

    def _timed(self, n):
        import threading
        took = []
        ready = threading.Barrier(n)

        def load():
            ready.wait(5)
            t0 = time.monotonic()
            _register_streams_with_go2rtc(self.URL, self.CAMS)
            took.append(time.monotonic() - t0)
        threads = [threading.Thread(target=load, name=f"burst-{i}") for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        return took

    def test_slow_companion_one_put_per_stream_and_pages_render(self):
        puts = []

        def put(go2rtc_url, name, srcs, **kw):
            puts.append(name)
            time.sleep(1.5)  # a companion that takes its time
        with patch("cameras.views.urllib.request.urlopen", return_value=self._listing()), \
                patch("cameras.views._put_stream", side_effect=put):
            took = self._timed(10)
            self._settle()
        self.assertEqual(len(took), 10)
        self.assertLess(max(took), self.WAIT + 0.5, f"page loads waited {max(took):.1f}s")
        self.assertEqual(sorted(puts), ["front_door", "front_door_low"])

    def test_unavailable_companion_doesnt_hold_the_page(self):
        import urllib.error

        def hang(req, timeout=None):
            time.sleep(min(timeout or 30, 2))
            raise urllib.error.URLError("timed out")
        # Listing and PUTs (the real _put_stream) both hang to their timeout.
        with patch("cameras.views.urllib.request.urlopen", side_effect=hang):
            took = self._timed(4)
            self.assertLess(max(took), self.WAIT + 0.5, f"page loads waited {max(took):.1f}s")
            self._settle()

    def test_no_thread_no_go2rtc_io_in_the_request(self):
        # With no thread to spare a request doesn't list or PUT in its own
        # thread (a socket timeout is per read, not wall clock); the keeper,
        # a background thread, registers what it remembered.
        urlopen = MagicMock(return_value=self._listing())
        with patch("cameras.views.urllib.request.urlopen", urlopen), \
                patch("cameras.views._put_stream", return_value=True) as put, \
                patch("cameras.views._seed_from_protect"), _ThreadBudget(0):
            t0 = time.monotonic()
            _register_streams_with_go2rtc(self.URL, self.CAMS)
            took = time.monotonic() - t0
            self.assertEqual((urlopen.call_count, put.call_count), (0, 0))
            self.assertIn("front_door", self.views._wanted[self.URL])
            self.views.keep_streams_once()
        self.assertLess(took, 0.1, f"the request waited {took:.2f}s")
        self.assertEqual(sorted(c.args[1] for c in put.call_args_list), ["front_door", "front_door_low"])

    def test_listing_is_wall_clock_bounded(self):
        # A companion that trickles its listing a byte at a time never trips
        # a per-read socket timeout; the request still answers on time.
        server = _TrickleGo2rtc(seconds=2.0)
        self.addCleanup(server.close)
        t0 = time.monotonic()
        _register_streams_with_go2rtc(server.url, self.CAMS)
        took = time.monotonic() - t0
        self.assertLess(took, self.WAIT + 0.3, f"a trickled listing held the request {took:.2f}s")

    def test_stale_listing_doesnt_put_a_registered_stream_again(self):
        # B's listing started while A's PUT was in flight and came back after
        # it finished: the streams aren't in it, but they aren't missing.
        import threading
        listings, puts = [], []
        put_go, b_listing = threading.Event(), threading.Event()

        def urlopen(req, timeout=None):
            listings.append(time.monotonic())
            if len(listings) == 2:
                b_listing.wait(5)  # B's listing is slow
            return self._listing()

        def put(go2rtc_url, name, srcs, **kw):
            puts.append(name)
            put_go.wait(5)
            return True

        def until(cond):
            for _ in range(500):
                if cond():
                    return
                time.sleep(0.01)
            self.fail("timed out")
        with patch("cameras.views.urllib.request.urlopen", side_effect=urlopen), \
                patch("cameras.views._put_stream", side_effect=put), \
                patch("cameras.views.PAGE_STREAM_WAIT", 3.0):
            a = threading.Thread(target=_register_streams_with_go2rtc, args=(self.URL, self.CAMS))
            a.start()
            until(lambda: len(puts) == 2)  # A's PUTs are in flight
            b = threading.Thread(target=_register_streams_with_go2rtc, args=(self.URL, self.CAMS))
            b.start()
            until(lambda: len(listings) == 2)  # B is listing
            put_go.set()
            a.join(5)
            b_listing.set()
            b.join(5)
            self._settle()
        self.assertEqual(sorted(puts), ["front_door", "front_door_low"], "B registered them again")

    def test_a_put_that_finishes_before_the_reservation_isnt_sent_again(self):
        # Review of 3a3e809, item 1: A finds the streams missing, then pauses
        # before it reserves their PUTs; B lists, PUTs and finishes them.
        # A, resumed, must not PUT them again.
        import threading
        from cameras.deadline import Deadline
        puts = []
        a_paused, b_done = threading.Event(), threading.Event()
        real = self.views._register

        def register(*args, **kwargs):
            if threading.current_thread().name == "caller-A":
                a_paused.set()
                self.assertTrue(b_done.wait(5))
            return real(*args, **kwargs)

        def put(go2rtc_url, name, srcs, **kw):
            puts.append(name)
            return True

        with patch("cameras.views.urllib.request.urlopen", side_effect=lambda *a, **k: self._listing()), \
                patch("cameras.views._put_stream", side_effect=put), \
                patch("cameras.views._register", side_effect=register):
            a = threading.Thread(target=_register_streams_with_go2rtc, name="caller-A",
                                 args=(self.URL, self.CAMS, Deadline(5)))
            a.start()
            self.assertTrue(a_paused.wait(5))
            _register_streams_with_go2rtc(self.URL, self.CAMS, Deadline(5))  # B, start to finish
            self.assertEqual(sorted(puts), ["front_door", "front_door_low"])
            b_done.set()
            a.join(5)
            self.assertFalse(a.is_alive())
            self._settle()
        self.assertEqual(sorted(puts), ["front_door", "front_door_low"], "A registered them again")


class _TrickleGo2rtc:
    """A loopback go2rtc that sends its stream listing one byte at a time
    over ``seconds`` and answers anything else at once."""

    def __init__(self, seconds):
        import socket
        import threading
        self.seconds = seconds
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        self.closed = threading.Event()
        threading.Thread(target=self._serve, name="burst-trickle", daemon=True).start()

    def _serve(self):
        import threading
        while not self.closed.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._answer, args=(conn,), name="burst-trickle-conn", daemon=True).start()

    def _answer(self, conn):
        with conn:
            try:
                head = conn.recv(65536).decode("latin-1")
                if head.startswith("GET /api/streams"):
                    body = b"{" + b" " * 38 + b"}"
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                                 b"Content-Length: %d\r\nConnection: close\r\n\r\n" % len(body))
                    for i in range(len(body)):
                        if self.closed.wait(self.seconds / len(body)):
                            return
                        conn.sendall(body[i:i + 1])
                else:
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass

    def close(self):
        self.closed.set()
        self.sock.close()


class RequestStreamWaitTests(TestCase):
    """Every request that registers go2rtc streams answers within
    PAGE_STREAM_WAIT, however slow the companion: page, pop-up and talk.
    talk_prepare used to wait for every PUT (the same unbounded wait as the
    page before e397bcc)."""

    WAIT = 0.3
    TALKBACK = {'url': 'rtp://192.168.1.135:7004', 'codec': 'opus', 'rate': 24000}
    CAM = {'name': 'Front Door', 'stream_name': 'front_door', 'camera_id': 'door1',
           'rtsp_url': 'rtsps://host:7441/abc', 'rtsp_url_low': 'rtsps://host:7441/abc_low',
           'is_ptz': False, 'ptz_presets': 0, 'has_mic': True, 'has_speaker': True,
           'talkback': TALKBACK}
    # view name -> (method, url) that reaches it
    REQUESTS = {
        'camera_feed_view': ('get', '/cameras/'),
        'popup': ('get', '/cameras/popup/door1/'),
        'talk_prepare': ('post', '/cameras/api/talk/prepare/?camera=door1'),
    }

    def setUp(self):
        from cameras import views
        from cameras.pool import Pool
        self.views = views
        sites = [{'id': '1', 'name': 'Test Site', 'host': '192.168.10.1', 'cameras': [self.CAM]}]
        pool = Pool(4, thread_name_prefix='go2rtc-put')
        self.addCleanup(pool.shutdown)  # else its idle threads count in later thread budgets
        for p in (patch.dict(views._wanted, {}, clear=True),
                  patch('cameras.views.PAGE_STREAM_WAIT', self.WAIT),
                  patch('cameras.views._PUT_POOL', pool),
                  patch('cameras.policy.is_admin', return_value=True),
                  patch('cameras.config.protect_sites', return_value=[{'id': '1', 'name': 'Test Site'}]),
                  patch('cameras.views.get_protect_cameras', return_value=sites),
                  patch('cameras.views.refresh_talkback', return_value=self.CAM),
                  patch('cameras.views._cached_poster', return_value=None)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self._settle)

    def _settle(self):
        for _ in range(500):
            if not self.views._put_inflight and not getattr(self.views, "_list_inflight", {}):
                break
            time.sleep(0.01)
        time.sleep(0.05)

    @staticmethod
    def _listing():
        resp = MagicMock()
        resp.read.return_value = b'{}'
        resp.__enter__ = lambda s: s
        resp.__exit__ = MagicMock(return_value=False)
        return resp

    def test_every_request_path_is_covered(self):
        """A new view that reaches _sync_streams must be added to REQUESTS."""
        import ast
        import inspect
        from cameras import urls, views

        tree = ast.parse(inspect.getsource(views))
        calls = {}
        for node in tree.body:
            if isinstance(node, ast.FunctionDef):
                calls[node.name] = {n.func.id for n in ast.walk(node)
                                    if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
        reaches = {'_sync_streams'}
        while True:
            more = {f for f, called in calls.items() if called & reaches} - reaches
            if not more:
                break
            reaches |= more
        routed = {p.callback.__name__ for p in urls.urlpatterns}
        self.assertEqual(reaches & routed, set(self.REQUESTS))

    def test_only_the_keeper_waits_without_a_deadline(self):
        # Every routed request makes one Deadline and passes it down; only the
        # keeper (a background thread) passes NEVER.
        import ast
        import inspect
        from cameras import views

        unbounded, undeadlined = [], []
        targets = {'_sync_streams', '_register_streams_with_go2rtc', 'get_go2rtc_streams'}
        for node in ast.walk(ast.parse(inspect.getsource(views))):
            if isinstance(node, ast.FunctionDef):
                for call in ast.walk(node):
                    if (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                            and call.func.id in targets):
                        args = [*call.args, *(k.value for k in call.keywords)]
                        if any(isinstance(a, ast.Name) and a.id == 'NEVER' for a in args):
                            unbounded.append(node.name)
                        elif node.name in self.REQUESTS and not any(
                                isinstance(a, ast.Call) and getattr(a.func, 'id', '') == 'Deadline'
                                for a in args):
                            undeadlined.append(node.name)
        self.assertEqual(unbounded, ['keep_streams_once'])
        self.assertEqual(undeadlined, [], 'requests must pass their one Deadline')

    def test_grid_shares_one_budget_across_nvrs(self):
        import urllib.error
        sites = [{'id': str(i), 'name': f'Site {i}', 'host': f'192.168.10.{i}',
                  'cameras': [dict(self.CAM, camera_id=f'c{i}', stream_name=f'cam_{i}', talkback=None)]}
                 for i in range(1, 5)]

        def hang(req, timeout=None):
            time.sleep(min(timeout or 30, 2))
            raise urllib.error.URLError('timed out')
        with patch('cameras.views.get_protect_cameras', return_value=sites), \
                patch('cameras.views.urllib.request.urlopen', side_effect=hang):
            t0 = time.monotonic()
            response = self.client.get('/cameras/')
            took = time.monotonic() - t0
            self._settle()
        self.assertEqual(response.status_code, 200)
        self.assertLess(took, self.WAIT + 0.4, f'4 NVRs waited {took:.2f}s (one budget each?)')

    def test_slow_companion_doesnt_hold_any_request(self):
        def put(go2rtc_url, name, srcs, **kw):
            time.sleep(1.5)
        with patch('cameras.views.urllib.request.urlopen', return_value=self._listing()), \
                patch('cameras.views._put_stream', side_effect=put):
            for view, (method, url) in self.REQUESTS.items():
                with self.subTest(view=view):
                    t0 = time.monotonic()
                    response = getattr(self.client, method)(url)
                    took = time.monotonic() - t0
                    self.assertEqual(response.status_code, 200)
                    self.assertLess(took, self.WAIT + 0.7, f'{view} waited {took:.1f}s')
                    self._settle()

    def test_unavailable_companion_doesnt_hold_any_request(self):
        import urllib.error

        def hang(req, timeout=None):
            time.sleep(min(timeout or 30, 2))
            raise urllib.error.URLError('timed out')
        with patch('cameras.views.urllib.request.urlopen', side_effect=hang):
            for view, (method, url) in self.REQUESTS.items():
                with self.subTest(view=view):
                    t0 = time.monotonic()
                    response = getattr(self.client, method)(url)
                    took = time.monotonic() - t0
                    self.assertEqual(response.status_code, 200)
                    self.assertLess(took, self.WAIT + 0.7, f'{view} waited {took:.1f}s')
                    self._settle()


MANY_SITES = [{"host": f"10.9.1.{i}", "api_key": f"k{i}", "name": f"Site {i}"} for i in range(1, 10)]


@override_settings(**protect_settings(MANY_SITES))
class ProtectRefreshBoundsTests(SimpleTestCase):
    """Many NVRs and a long Retry-After keep to fixed threads and a bounded wait
    (review of c50d394, item 2)."""

    WAIT = 0.6

    def setUp(self):
        from cameras import protect_api
        self.protect_api = protect_api
        clear_cache()
        self.addCleanup(clear_cache)
        for p in (patch("cameras.protect_api.config.remember_detections"),
                  patch("cameras.protect_api.REFRESH_WAIT", self.WAIT, create=True)):
            p.start()
            self.addCleanup(p.stop)

    def _idle(self):
        import threading
        # The refresh outlives the caller's wait; don't leave it to the next test.
        # Time-based: time.sleep may be patched (it's protect_api.time.sleep too).
        until = time.monotonic() + 30
        while time.monotonic() < until:
            if getattr(self.protect_api, "_flight", None) is None:
                return
            threading.Event().wait(0.01)
        self.fail("the Protect refresh never finished")

    def test_many_nvrs_long_retry_after(self):
        import threading
        import requests
        sleeps, peak = [], [0]

        def rate_limited(url, **kw):
            n = sum(1 for t in threading.enumerate() if t.name.startswith("protect-") and t.is_alive())
            peak[0] = max(peak[0], n)
            time.sleep(0.05)
            resp = MagicMock(status_code=429, headers={"Retry-After": "120"})
            resp.raise_for_status.side_effect = requests.HTTPError("429")
            return resp

        real_sleep = time.sleep  # protect_api.time is this time module

        def sleep(delay):
            sleeps.append(delay)
            real_sleep(min(delay, 5) / 50)

        with patch("cameras.protect_api.requests.get", side_effect=rate_limited), \
                patch("cameras.protect_api.time.sleep", side_effect=sleep):
            t0 = time.monotonic()
            sites = get_protect_cameras()
            took = time.monotonic() - t0
            self._idle()
        self.assertEqual(len(sites), len(MANY_SITES))
        self.assertTrue(all(not s["ok"] for s in sites))
        self.assertLess(took, self.WAIT + 0.5, f"the page waited {took:.1f}s")
        self.assertTrue(sleeps and max(sleeps) <= 5.0, f"slept {max(sleeps or [0])}s")
        self.assertLessEqual(peak[0], 7, "Protect threads must not grow with the NVR count")


@override_settings(**protect_settings(BURST_SITES))
class ProtectFlightBindingTests(SimpleTestCase):
    """A caller is bound to the refresh in progress when it arrived (review of c50d394, item 3)."""

    def setUp(self):
        clear_cache()
        self.addCleanup(clear_cache)
        remember = patch("cameras.protect_api.config.remember_detections")
        remember.start()
        self.addCleanup(remember.stop)

    def test_overlapping_caller_gets_the_failure_later_caller_retries(self):
        import threading
        from cameras import protect_api
        entered, release, a_done = threading.Event(), threading.Event(), threading.Event()
        calls, out = [], {}

        def fetch(host, api_key, name):
            calls.append(host)
            entered.set()
            release.wait(5)
            return None, False

        real_cache = protect_api.django_cache
        held = []

        class StallingCache:
            # B's cache scan stalls until A's refresh has failed and finished.
            # (django.core.cache.cache is a per-thread proxy, so patching
            # its .get would only reach the test's own thread.)
            def get(self, key, *a, **kw):
                if threading.current_thread().name == "caller-B" and not held:
                    held.append(key)
                    a_done.wait(5)
                return real_cache.get(key, *a, **kw)

            def __getattr__(self, name):
                return getattr(real_cache, name)

        def run(name):
            out[name] = get_protect_cameras()
            if name == "caller-A":
                a_done.set()

        with patch("cameras.protect_api._fetch_cameras_from_site_ex", side_effect=fetch), \
                patch("cameras.protect_api.django_cache", StallingCache()):
            a = threading.Thread(target=run, args=("caller-A",), name="caller-A")
            a.start()
            self.assertTrue(entered.wait(5))
            b = threading.Thread(target=run, args=("caller-B",), name="caller-B")
            b.start()
            time.sleep(0.1)  # B has arrived and is in its cache scan
            release.set()
            a.join(10)
            b.join(10)
            self.assertTrue(held, "B's cache scan never stalled")
            self.assertEqual(sorted(calls), ["10.9.0.1", "10.9.0.2"],
                             "B overlapped A's refresh and must take its answer, not refetch")
            self.assertEqual([s["ok"] for s in out["caller-B"]], [False, False])
            # C arrives with nothing in flight: it tries again.
            calls.clear()
            out["caller-C"] = get_protect_cameras()
            self.assertEqual(sorted(calls), ["10.9.0.1", "10.9.0.2"])

    def test_refresh_for_other_sites_is_waited_out_then_led(self):
        # A refresh for North only is running when South's cache expires: a
        # caller missing South waits it out and refreshes South itself,
        # rather than taking North's refresh as South's answer.
        import threading
        from django.core.cache import cache
        from cameras.protect_api import CACHE_KEY_PREFIX
        south = [{"name": "S", "stream_name": "south_s", "camera_id": "s"}]
        north = [{"name": "N", "stream_name": "north_n", "camera_id": "n"}]
        cache.set(f"{CACHE_KEY_PREFIX}10.9.0.2", south, 60)
        entered, release = threading.Event(), threading.Event()
        calls, out = [], {}

        def fetch(host, api_key, name):
            calls.append(host)
            if host == "10.9.0.1":
                entered.set()
                release.wait(5)
                return north, True
            return south, True

        with patch("cameras.protect_api._fetch_cameras_from_site_ex", side_effect=fetch):
            a = threading.Thread(target=lambda: out.setdefault("a", get_protect_cameras()))
            a.start()
            self.assertTrue(entered.wait(5))
            cache.delete(f"{CACHE_KEY_PREFIX}10.9.0.2")
            b = threading.Thread(target=lambda: out.setdefault("b", get_protect_cameras()))
            b.start()
            time.sleep(0.1)
            release.set()
            a.join(10)
            b.join(10)
        self.assertEqual(calls, ["10.9.0.1", "10.9.0.2"])
        self.assertEqual([s["ok"] for s in out["b"]], [True, True])
        self.assertEqual([s["cameras"] for s in out["b"]], [north, south])

    def test_clear_cache_detaches_the_refresh_in_progress(self):
        # The NVRs changed mid-refresh: later callers start their own, and
        # the old refresh's answer isn't cached.
        import threading
        from django.core.cache import cache
        from cameras.protect_api import CACHE_KEY_PREFIX, clear_cache as protect_clear
        old = [{"name": "Old", "stream_name": "old", "camera_id": "old"}]
        new = [{"name": "New", "stream_name": "new", "camera_id": "new"}]
        entered, release = threading.Event(), threading.Event()
        calls, out = [], {}

        def fetch(host, api_key, name):
            calls.append(host)
            if len(calls) <= 2:
                entered.set()
                release.wait(5)
                return old, True
            return new, True

        with patch("cameras.protect_api._fetch_cameras_from_site_ex", side_effect=fetch):
            a = threading.Thread(target=lambda: out.setdefault("a", get_protect_cameras()))
            a.start()
            self.assertTrue(entered.wait(5))
            protect_clear()
            b = threading.Thread(target=lambda: out.setdefault("b", get_protect_cameras()))
            b.start()
            time.sleep(0.2)
            release.set()
            a.join(10)
            b.join(10)
        self.assertEqual([s["cameras"] for s in out["b"]], [new, new])
        self.assertEqual(cache.get(f"{CACHE_KEY_PREFIX}10.9.0.1"), new)


class NoRealNetworkTests(SimpleTestCase):
    """Nothing in this file reaches a real host unless a test mocks it (see _no_real_nvr)."""

    def test_protect_requests_fail_fast(self):
        import requests
        t0 = time.monotonic()
        with self.assertRaises(requests.ConnectionError):
            requests.get("https://10.0.0.5/proxy/protect/integration/v1/cameras", timeout=15)
        self.assertLess(time.monotonic() - t0, 1)


class PopupRetrySurvivesEveryFailureTests(unittest.TestCase):
    """An attempt that raises, at any step, never ends pop-ups: not the retry thread, not
    :func:`popups.start` (the first attempt) and not :func:`popups.reload` (a settings save).
    Pop-ups come back with exactly one handler per trigger, and none after stop.

    ``_retry`` had a try/finally with no except, so anything but the settings read failing (the
    hub restarting under it, say) ended the thread and pop-ups stayed off until the next settings
    save or app restart; ``start`` and ``reload`` ran their first attempt outside any guard.
    """

    FAILS = 3  # attempts that fail before the step recovers
    DOORS = ("front_door", "back_door", "side_door")
    CONFIG = {"enabled": True, "cameras": {"cam1": {"kinds": [], "triggers": [
        {"entity_id": f"binary_sensor.{d}"} for d in DOORS]}}}

    @staticmethod
    def _broker_down(*args, **kwargs):
        from bdh_sdk.rpc import BrokerError
        raise BrokerError("broker connection failed after connecting: RemoteDisconnected", "unavailable",
                          maybe_sent=True)

    @staticmethod
    def _boom(*args, **kwargs):
        raise RuntimeError("boom")

    def _steps(self):
        from . import state
        # Every call in one attempt that a hub restart (or a bug) can make raise, including the ones
        # outside _subscribe's own try blocks. events.subscribe is local: see the registration test.
        return (
            ("settings read (broker down)", state, "get", self._broker_down),
            ("targets", popups_mod, "_targets", self._boom),
            ("subscribe pass", popups_mod, "_subscribe", self._boom),
            ("close connections", popups_mod, "close_old_connections", self._boom),
        )

    def setUp(self):
        import types
        from bdh_sdk import events
        from . import state
        events.reset()
        popups_mod.stop()
        self.addCleanup(events.reset)
        self.addCleanup(popups_mod.stop)
        self.sleeps, self.died, self.reached, self.handled = [], [], {}, []
        real_get = state.get
        cfg = lambda: self.CONFIG  # noqa: E731 - read at call time, so a test can swap CONFIG

        def sleep(seconds):
            self.sleeps.append(seconds)
            if len(self.sleeps) > 10:  # a runaway retry: end it so the test fails rather than hangs
                popups_mod._started = False

        for p in (patch.object(popups_mod, "time", types.SimpleNamespace(sleep=sleep)),
                  patch.object(state, "get",
                               lambda key, *a, **k: cfg() if key == popups_mod.STATE_KEY else real_get(key, *a, **k)),
                  patch.object(popups_mod, "handle",
                               lambda event, trigger, camera_id: self.handled.append(trigger["entity_id"]))):
            p.start()
            self.addCleanup(p.stop)

    def _reset(self):
        from bdh_sdk import events
        popups_mod.stop()
        events.reset()
        for seen in (self.sleeps, self.died, self.reached, self.handled):
            seen.clear()

    def _failing(self, failing, fails_while):
        """Patch each failing step to fail while ``fails_while()``, then work; counts every call."""
        stack = contextlib.ExitStack()
        for label, owner, name, fn in failing:
            real = getattr(owner, name)

            def run(*args, _label=label, _fn=fn, _real=real, **kwargs):
                self.reached[_label] = self.reached.get(_label, 0) + 1
                return _fn(*args, **kwargs) if fails_while() else _real(*args, **kwargs)
            stack.enter_context(patch.object(owner, name, run))
        return stack

    def _join_retry(self):
        import threading
        for t in threading.enumerate():
            if t.name == "cameras-popups-retry":
                t.join(10)
                self.assertFalse(t.is_alive(), "the retry never ended")

    def _run_retry(self, failing, loop_body=None):
        """Run popups._retry in a thread; each failing step fails the first FAILS attempts, then works.
        Returns (attempts, uncaught errors)."""
        import threading
        with popups_mod._lock:
            popups_mod._started = True
            popups_mod._generation += 1
            generation = popups_mod._generation
        with self._failing(failing, lambda: len(self.sleeps) <= self.FAILS), \
                patch.object(threading, "excepthook", lambda a: self.died.append(a.exc_type)), \
                (patch.object(popups_mod, "_guarded_attempt", loop_body) if loop_body else contextlib.nullcontext()):
            t = threading.Thread(target=popups_mod._retry, args=(generation,), daemon=True)
            t.start()
            t.join(10)
            self.assertFalse(t.is_alive(), "the retry never ended")
        return len(self.sleeps), self.died

    def _run_start(self, failing, run=None):
        """``popups.start()`` (or ``run``) with each failing step failing the first FAILS attempts
        (the first one in start itself, the rest in the retry thread). Returns the attempts made."""
        import threading
        with self._failing(failing, lambda: len(self.sleeps) < self.FAILS), \
                patch.object(threading, "excepthook", lambda a: self.died.append(a.exc_type)):
            (run or popups_mod.start)()
            self._join_retry()
        return len(self.sleeps) + 1

    def _fire(self):
        """One event per trigger; returns the doors whose handler ran (once per handler)."""
        from bdh_sdk import events
        self.handled.clear()
        for d in self.DOORS:
            events.deliver(f"ha/state/binary_sensor.{d}", {"state": "on"})
        events.flush()
        return sorted(self.handled)

    def assert_back_once(self, label=""):
        self.assertEqual(self._fire(), sorted(f"binary_sensor.{d}" for d in self.DOORS),
                         f"{label}: not exactly one handler per trigger")
        popups_mod.stop()
        self.assertEqual(self._fire(), [], f"{label}: a handler outlived stop()")

    def test_every_step_that_raises_leaves_the_retry_running_until_pop_ups_are_back(self):
        for step in self._steps():
            label = step[0]
            with self.subTest(step=label):
                self._reset()
                attempts, died = self._run_retry([step])
                self.assertEqual(died, [], f"{label}: the retry thread died")
                if label == "close connections":  # runs after a successful subscribe: nothing to retry
                    self.assertEqual((attempts, self.reached.get(label)), (1, 1))
                else:
                    self.assertEqual(attempts, self.FAILS + 1, f"{label}: the next attempt didn't run")
                    self.assertGreaterEqual(self.reached.get(label, 0), self.FAILS, f"{label}: never ran")
                self.assert_back_once(label)

    def test_every_step_that_raises_in_start_falls_back_to_the_retry(self):
        for step in self._steps():
            label = step[0]
            with self.subTest(step=label):
                self._reset()
                attempts = self._run_start([step])  # start() raising would error the test here
                self.assertEqual(self.died, [], f"{label}: the retry thread died")
                want = 1 if label == "close connections" else self.FAILS + 1
                self.assertEqual(attempts, want, f"{label}: attempts")
                self.assert_back_once(label)

    def test_a_settings_save_reload_that_raises_falls_back_to_the_retry(self):
        popups_mod.start()
        for step in self._steps():
            label = step[0]
            with self.subTest(step=label):
                self.sleeps.clear()
                self._run_start([step], run=popups_mod.reload)
                self.assertEqual(self.died, [])
                self.assertEqual(self._fire(), sorted(f"binary_sensor.{d}" for d in self.DOORS), label)
        self.assert_back_once("reload")

    def test_every_step_raising_at_once_still_retries_with_backoff(self):
        attempts, died = self._run_retry(list(self._steps()))
        self.assertEqual((attempts, died), (self.FAILS + 1, []))
        # Never a tight loop: the usual backoff, doubling.
        self.assertEqual(self.sleeps, [popups_mod.RETRY_FIRST * 2 ** i for i in range(self.FAILS + 1)])
        self.assert_back_once()

    def test_a_trigger_that_cant_be_registered_is_skipped_not_retried(self):
        """``events.subscribe`` is local (the SDK retries the hub side itself): a trigger it refuses is
        skipped and logged, the others work, and nothing is retried or registered twice."""
        from bdh_sdk import events
        real = events.subscribe

        def subscribe(pattern, handler):
            if pattern.endswith("back_door"):
                raise TypeError("bad handler")
            return real(pattern, handler)

        with patch.object(events, "subscribe", subscribe), \
                self.assertLogs("cameras.popups", level="ERROR") as logs:
            popups_mod.start()
            self._join_retry()
        self.assertEqual(self.sleeps, [], "a local registration failure isn't retried")
        self.assertIn("TypeError", "\n".join(logs.output))
        self.assertEqual(self._fire(), ["binary_sensor.front_door", "binary_sensor.side_door"])
        popups_mod.stop()
        self.assertEqual(self._fire(), [])

    def test_negative_control_an_unguarded_retry_dies(self):
        from bdh_sdk.rpc import BrokerError
        step = ("subscribe pass", popups_mod, "_subscribe", self._broker_down)
        attempts, died = self._run_retry([step], loop_body=popups_mod._attempt)
        self.assertEqual((attempts, died), (1, [BrokerError]))

    def test_negative_control_an_unguarded_start_raises(self):
        from bdh_sdk.rpc import BrokerError
        step = ("subscribe pass", popups_mod, "_subscribe", self._broker_down)
        with patch.object(popups_mod, "_guarded_attempt", popups_mod._attempt), self.assertRaises(BrokerError):
            self._run_start([step])

    def test_the_failure_is_logged_by_type_only(self):
        step = ("subscribe pass", popups_mod, "_subscribe", self._broker_down)
        with self.assertLogs("cameras.popups", level="WARNING") as logs:
            self._run_start([step])
        text = "\n".join(logs.output)
        self.assertIn("BrokerError", text)
        self.assertNotIn("RemoteDisconnected", text)


# --- PTZ presets: names, home match, saved pictures (cameras/ptz.py) ---

from concurrent.futures import Future as _Future  # noqa: E402
from . import ptz as ptz_mod  # noqa: E402

PTZ_RAW = [  # Sun Peaks "Hot Tub", trimmed (GET /proxy/protect/api/cameras/<id>/ptz/preset)
    {"id": "p2", "slot": 2, "name": "Stairs", "ptz": {"pan": 26262, "tilt": 9464, "zoom": 730},
     "snapshot": "/cameras/cam1/ptz/snapshot/2?hash=1fa60aca64270dadd8d978d50449221e"},
    {"id": "p0", "slot": 0, "name": "Hottub", "ptz": {"pan": 17385, "tilt": 10582, "zoom": 0},
     "snapshot": "/cameras/cam1/ptz/snapshot/0?hash=19d830f8572b011ca3d037def35a9f93"},
    {"id": "p1", "slot": 1, "name": "Top of the World", "ptz": {"pan": 14818, "tilt": 8188, "zoom": 730},
     "snapshot": "/cameras/cam1/ptz/snapshot/1?hash=62a1eb3557cafaf0fd0cd6674797d21f"},
    {"id": "p3", "slot": 3, "name": "Preset", "ptz": {"pan": 26262, "tilt": 9464, "zoom": 0},
     "snapshot": "/cameras/cam1/ptz/snapshot/3?hash=1b1f22291145b16e1fc2ba13461d824e"},
]
PTZ_HOME = {"slot": -1, "name": "HomeView", "ptz": {"pan": 16479, "tilt": 11373, "zoom": 0}}


class PtzParseTests(SimpleTestCase):
    def test_labels(self):
        cases = [("Hottub", 0, "Hottub"), ("Preset", 3, "Preset 4"), ("preset", 0, "Preset 1"),
                 ("Preset 7", 1, "Preset 7"), ("Preset  ", 4, "Preset 5"), ("PRESET", 2, "Preset 3"), ("", 2, "Preset 3"), (None, 0, "Preset 1"),
                 ("  ", 0, "Preset 1"), ("Preset of the deck", 0, "Preset of the deck"),
                 ("top of the WORLD", 0, "top of the WORLD")]
        for name, slot, want in cases:
            with self.subTest(name=name):
                self.assertEqual(ptz_mod.label(name, slot), want)

    def test_parse_real_list(self):
        presets = ptz_mod.parse(PTZ_RAW)
        self.assertEqual([p["slot"] for p in presets], [0, 1, 2, 3])
        self.assertEqual([p["label"] for p in presets], ["Hottub", "Top of the World", "Stairs", "Preset 4"])
        self.assertEqual(presets[0]["hash"], "19d830f8572b011ca3d037def35a9f93")
        self.assertEqual(presets[1]["pos"], (14818, 8188, 730))

    def test_parse_drops_junk(self):
        raw = [{"slot": 1, "name": "A"}, {"slot": 1, "name": "dup"}, {"slot": -1, "name": "HomeView"},
               {"slot": True, "name": "bool"}, {"slot": "2", "name": "str"}, {"name": "no slot"},
               "junk", None, {"slot": 0, "name": "B", "snapshot": "/x?hash=../../etc"}]
        presets = ptz_mod.parse(raw)
        self.assertEqual([(p["slot"], p["label"]) for p in presets], [(0, "B"), (1, "A")])
        self.assertEqual(presets[0]["hash"], "", "a hash that isn't hex is ignored")
        for bad in (None, {}, "x", 3):
            self.assertEqual(ptz_mod.parse(bad), [])

    def test_fallback(self):
        self.assertEqual([p["label"] for p in ptz_mod.fallback()], ["Preset 1", "Preset 2", "Preset 3", "Preset 4"])
        self.assertEqual(ptz_mod.fallback(1), [{"slot": 0, "label": "Preset 1", "hash": ""}])
        self.assertEqual(ptz_mod.fallback(0), [])

    def test_home_slot(self):
        presets = ptz_mod.parse(PTZ_RAW)
        self.assertIsNone(ptz_mod.home_slot(presets, PTZ_HOME), "Sun Peaks' home is no preset")
        near = {"ptz": {"pan": 14818 + ptz_mod.HOME_TOLERANCE, "tilt": 8188 - 5, "zoom": 730}}
        self.assertEqual(ptz_mod.home_slot(presets, near), 1)
        off = {"ptz": {"pan": 14818 + ptz_mod.HOME_TOLERANCE + 1, "tilt": 8188, "zoom": 730}}
        self.assertIsNone(ptz_mod.home_slot(presets, off))
        zoomed = {"ptz": {"pan": 26262, "tilt": 9464, "zoom": 0}}
        self.assertEqual(ptz_mod.home_slot(presets, zoomed), 3, "zoom tells slots 2 and 3 apart")
        for bad in (None, {}, {"ptz": None}, {"ptz": {"pan": "x"}}, []):
            self.assertIsNone(ptz_mod.home_slot(presets, bad))


import re  # noqa: E402
import threading  # noqa: E402

H0 = "19d830f8572b011ca3d037def35a9f93"  # Sun Peaks Hot Tub slot 0


def _v(data):
    import hashlib
    return hashlib.sha1(data).hexdigest()[:12]


class _FakeWorker:
    """Runs submitted coroutines at once, on a fresh loop."""

    def __init__(self, client=None, ready=True):
        self.ready = ready
        self.client = client if client is not None else object()

    def submit(self, coro_fn):
        fut = _Future()
        try:
            fut.set_result(asyncio.run(coro_fn(self.client)))
        except Exception as err:
            fut.set_exception(err)
        return fut


class _LoopWorker:
    """Like the events worker: a loop on its own thread; submit() gives a concurrent Future."""

    def __init__(self, client):
        self.ready = True
        self.client = client
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

    def submit(self, coro_fn):
        return asyncio.run_coroutine_threadsafe(coro_fn(self.client), self.loop)

    def close(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(2)


def _ptz_tmp(test):
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    p = patch.dict("os.environ", {"BDH_DATA_DIR": tmp.name})
    p.start()
    test.addCleanup(p.stop)
    ptz_mod._lists.clear()
    test.addCleanup(ptz_mod._lists.clear)
    return os.path.join(tmp.name, "ptz")


class PtzRefreshTests(SimpleTestCase):
    """The background read: list, home, pictures (missing, re-saved, gone), bounds, pruning."""

    HOST = "10.0.0.1"

    def setUp(self):
        self.dir = _ptz_tmp(self)
        self.raw = json.loads(json.dumps(PTZ_RAW))
        self.home = PTZ_HOME
        self.list_error = None
        self.api_calls = []
        self.protect = {0: ('W/"0"', b"pic-0"), 1: ('W/"1"', b"pic-1"), 3: ('W/"3"', b"pic-3")}
        self.asked = []    # (slot, etag sent)
        self.slow = set()  # slots whose picture never comes

        async def api(path):
            self.api_calls.append(path)
            if self.list_error:
                raise self.list_error
            return self.raw if path.endswith("/preset") else self.home
        self.client = MagicMock()
        self.client.api_request = AsyncMock(side_effect=api)
        self.worker = _FakeWorker(self.client)
        p = patch.object(ev_mod, "_workers", {self.HOST: self.worker})
        p.start()
        self.addCleanup(p.stop)

        async def fetch(client, host, camera_id, slot, etag):
            self.asked.append((slot, etag))
            if slot in self.slow:
                await asyncio.sleep(5)
            if slot not in self.protect:
                return 404, None, None
            now_etag, data = self.protect[slot]
            if etag and etag == now_etag:
                return 304, etag, None
            return 200, now_etag, data
        p = patch.object(ptz_mod, "_fetch_picture", fetch)
        p.start()
        self.addCleanup(p.stop)

    def refresh(self):
        return ptz_mod.refresh(self.HOST, "cam1")

    def presets(self):
        return ptz_mod.current(self.HOST, "cam1")[0]

    def version(self, slot):
        return next(p["version"] for p in self.presets() if p["slot"] == slot)

    def age(self, slot, hash_):
        meta = ptz_mod._meta_path("cam1", slot, hash_)
        m = json.loads(meta.read_text())
        m["checked"] -= ptz_mod.REVALIDATE_S + 1
        meta.write_text(json.dumps(m))

    def set_hash(self, slot, h):
        for p in self.raw:
            if p["slot"] == slot:
                p["snapshot"] = f"/cameras/cam1/ptz/snapshot/{slot}?hash={h}"

    def files(self, slot=None):
        if not os.path.isdir(self.dir):
            return []
        prefix = "cam1_" if slot is None else f"cam1_{slot}_"
        return sorted(f for f in os.listdir(self.dir) if f.startswith(prefix))

    def test_reads_names_home_and_pictures(self):
        self.assertTrue(self.refresh())
        presets = self.presets()
        self.assertEqual([(p["slot"], p["label"], p["picture"]) for p in presets],
                         [(0, "Hottub", True), (1, "Top of the World", True), (2, "Stairs", False), (3, "Preset 4", True)])
        self.assertEqual(presets[0]["version"], _v(b"pic-0"))
        self.assertEqual(presets[2]["version"], "")
        self.assertNotIn("pos", presets[0])
        self.assertIsNone(ptz_mod.current(self.HOST, "cam1")[1], "Sun Peaks' home is no preset")
        self.assertEqual(sorted(self.asked), [(0, ""), (1, ""), (2, ""), (3, "")])
        self.assertEqual(ptz_mod.picture("cam1", 0, H0)[0], b"pic-0")
        self.assertEqual(self.client.api_request.await_count, 2, "list + home, on the worker's session")

    def test_fresh_pictures_are_not_asked_again(self):
        self.refresh()
        self.refresh()
        self.assertEqual(self.asked[4:], [(2, "")], "only the one without a picture")

    def test_same_hash_new_etag_gets_a_new_version(self):
        """A re-save that keeps the hash still shows up: the ETag check catches it."""
        self.refresh()
        old = self.version(0)
        self.protect[0] = ('W/"0b"', b"pic-0b")
        self.refresh()
        self.assertEqual(self.version(0), old, "not due yet")
        self.age(0, H0)
        self.refresh()
        self.assertIn((0, 'W/"0"'), self.asked, "revalidates with the stored ETag")
        self.assertEqual(self.version(0), _v(b"pic-0b"))
        self.assertNotEqual(self.version(0), old)
        self.assertEqual(ptz_mod.picture("cam1", 0, H0)[0], b"pic-0b")
        self.age(0, H0)
        self.refresh()
        self.assertIn((0, 'W/"0b"'), self.asked, "and the new ETag is what's sent next time")

    def test_unchanged_picture_answers_304_and_is_kept(self):
        self.refresh()
        old = self.version(0)
        self.age(0, H0)
        self.refresh()
        self.assertIn((0, 'W/"0"'), self.asked)
        self.assertEqual(self.version(0), old)
        n = len([a for a in self.asked if a[0] == 0])
        self.refresh()
        self.assertEqual(len([a for a in self.asked if a[0] == 0]), n, "a 304 counts as a fresh check")

    def test_new_hash_fetches_at_once_and_drops_the_old_picture(self):
        self.refresh()
        old = self.version(0)
        self.set_hash(0, "aa11")
        self.protect[0] = ('W/"0c"', b"pic-0c")
        self.refresh()
        self.assertEqual(self.asked[-4:].count((0, "")), 1, "no waiting for REVALIDATE_S when the hash changed")
        self.assertEqual(self.presets()[0]["hash"], "aa11")
        self.assertNotEqual(self.version(0), old)
        self.assertEqual(self.files(0), ["cam1_0_aa11.jpg", "cam1_0_aa11.json"])

    def test_preset_gone_from_the_list_drops_its_picture(self):
        self.refresh()
        self.assertTrue(self.files(1))
        self.raw = [p for p in self.raw if p["slot"] != 1]
        self.refresh()
        self.assertEqual([p["slot"] for p in self.presets()], [0, 2, 3])
        self.assertEqual(self.files(1), [])
        self.assertTrue(self.files(3))

    def test_picture_gone_in_protect(self):
        self.refresh()
        self.age(0, H0)
        del self.protect[0]
        self.refresh()
        self.assertFalse(self.presets()[0]["picture"])
        self.assertEqual(self.files(0), [])

    def test_protect_errors_keep_what_is_stored(self):
        self.refresh()
        old = self.version(0)
        self.age(0, H0)

        async def boom(*a):
            raise RuntimeError("NVR down")
        with patch.object(ptz_mod, "_fetch_picture", boom), self.assertLogs("cameras.ptz", "WARNING"):
            self.assertTrue(self.refresh())
        self.assertEqual((self.presets()[0]["picture"], self.version(0)), (True, old))
        self.assertFalse(self.presets()[2]["picture"], "nothing stored, nothing shown")

    def test_failed_list_keeps_the_last_list(self):
        self.refresh()
        good = self.presets()
        self.list_error = RuntimeError("rate limited")
        with self.assertLogs("cameras.ptz", "WARNING"):
            self.assertFalse(self.refresh())
        self.assertEqual(self.presets(), good)
        self.assertTrue(self.files(0))

    def test_a_slow_picture_never_holds_up_the_others(self):
        self.slow = {1}
        t0 = time.monotonic()
        with patch.object(ptz_mod, "PICTURE_TIMEOUT", 0.2), self.assertLogs("cameras.ptz", "WARNING"):
            self.assertTrue(self.refresh())
        self.assertLess(time.monotonic() - t0, 2)
        self.assertEqual([p["picture"] for p in self.presets()], [True, False, False, True])

    def test_an_overrun_is_cancelled(self):
        cancelled = threading.Event()

        async def api(path):
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled.set()
                raise
        self.client.api_request = AsyncMock(side_effect=api)
        worker = _LoopWorker(self.client)
        self.addCleanup(worker.close)
        t0 = time.monotonic()
        with patch.object(ptz_mod, "REFRESH_TIMEOUT", 0.3), self.assertLogs("cameras.ptz", "WARNING"):
            self.assertFalse(ptz_mod.refresh(self.HOST, "cam1", worker))
        self.assertLess(time.monotonic() - t0, 2)
        self.assertTrue(cancelled.wait(2), "the read on the worker's loop was cancelled")
        self.assertIsNone(ptz_mod.last_read(self.HOST, "cam1"))

    def test_unsafe_camera_ids_make_no_calls(self):
        for cid in ("../x", "", "a/b", "x" * 65, None):
            with self.subTest(cid=cid):
                self.assertFalse(ptz_mod.refresh(self.HOST, cid))
                self.assertFalse(ptz_mod.schedule(self.HOST, cid))
                self.assertEqual(ptz_mod.current(self.HOST, cid), (ptz_mod.fallback(), None))
        self.assertEqual(self.api_calls, [])
        self.assertEqual(self.asked, [])

    def test_no_local_account_offers_numbered_presets(self):
        self.refresh()
        with patch.object(ev_mod, "_workers", {}):
            self.assertIsNone(ptz_mod.last_read(self.HOST, "cam1"))
            self.assertEqual(ptz_mod.current(self.HOST, "cam1"), (ptz_mod.fallback(), None))
            self.assertFalse(ptz_mod.refresh(self.HOST, "cam1"))
        self.assertEqual(ptz_mod.current("10.9.9.9", "cam1"), (ptz_mod.fallback(), None), "another site's camera")

    def test_home_preset(self):
        self.home = {"ptz": {"pan": 17385, "tilt": 10582, "zoom": 0}}
        self.refresh()
        self.assertEqual(ptz_mod.current(self.HOST, "cam1")[1], 0)

    def test_home_unreadable_still_gives_the_list(self):
        async def api(path):
            if path.endswith("/home"):
                raise RuntimeError("no home")
            return self.raw
        self.client.api_request = AsyncMock(side_effect=api)
        self.assertTrue(self.refresh())
        self.assertEqual(len(self.presets()), 4)

    def test_empty_and_single(self):
        self.raw = []
        self.refresh()
        self.assertEqual(self.presets(), [])
        self.raw = PTZ_RAW[1:2]
        self.refresh()
        self.assertEqual([p["label"] for p in self.presets()], ["Hottub"])

    def test_prune_forgets_cameras_gone_from_the_site(self):
        self.refresh()
        ptz_mod.prune(self.HOST, ["cam1", "other"])
        self.assertTrue(self.files())
        ptz_mod.prune("10.9.9.9", [])
        self.assertTrue(self.files(), "another site's list leaves this one alone")
        ptz_mod.prune(self.HOST, ["other"])
        self.assertEqual(self.files(), [])
        self.assertFalse(os.path.exists(os.path.join(self.dir, "cam1.list.json")))
        self.assertIsNone(ptz_mod.last_read(self.HOST, "cam1"))

    def test_etag_is_the_apps_own(self):
        self.protect[0] = ('W/"6e74-protect"', b"pic-0")
        self.refresh()
        data, etag = ptz_mod.picture("cam1", 0, H0)
        self.assertNotIn("protect", etag)
        self.assertEqual(etag, f'"{self.version(0)}"')


class PtzScheduleTests(SimpleTestCase):
    """schedule(): never waits, one read per camera at a time, not too often."""

    def setUp(self):
        for name, value in (("_running", set()), ("_last", {})):
            p = patch.object(ptz_mod, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(ev_mod, "_workers", {"10.0.0.1": _FakeWorker()})
        p.start()
        self.addCleanup(p.stop)
        self.gate = threading.Event()
        self.addCleanup(self.gate.set)
        self.calls = []

        def refresh(host, camera_id):
            self.calls.append((host, camera_id))
            self.gate.wait(5)
        p = patch.object(ptz_mod, "refresh", refresh)
        p.start()
        self.addCleanup(p.stop)

    def idle(self):
        for _ in range(100):
            if not ptz_mod._running:
                return
            time.sleep(0.02)
        self.fail("refresh still running")

    def test_once_at_a_time_and_not_too_often(self):
        t0 = time.monotonic()
        self.assertTrue(ptz_mod.schedule("10.0.0.1", "cam1"))
        self.assertLess(time.monotonic() - t0, 0.5, "never waits for the read")
        self.assertTrue(ptz_mod.running("cam1"))
        self.assertFalse(ptz_mod.schedule("10.0.0.1", "cam1", min_interval=0), "one at a time")
        self.assertTrue(ptz_mod.schedule("10.0.0.1", "cam2"), "other cameras aren't held up")
        self.gate.set()
        self.idle()
        self.assertFalse(ptz_mod.running("cam1"))
        self.assertFalse(ptz_mod.schedule("10.0.0.1", "cam1"), "ran less than MIN_INTERVAL_S ago")
        self.assertTrue(ptz_mod.schedule("10.0.0.1", "cam1", min_interval=0))
        self.idle()
        self.assertEqual(sorted(self.calls), [("10.0.0.1", "cam1"), ("10.0.0.1", "cam1"), ("10.0.0.1", "cam2")])

    def test_no_local_account_no_read(self):
        self.assertFalse(ptz_mod.schedule("10.9.9.9", "cam1"))
        self.assertEqual(self.calls, [])

    def test_a_crash_is_logged_and_frees_the_camera(self):
        def boom(host, camera_id):
            raise RuntimeError("bug")
        with patch.object(ptz_mod, "refresh", boom), self.assertLogs("cameras.ptz", "ERROR"):
            self.assertTrue(ptz_mod.schedule("10.0.0.1", "cam1"))
            self.idle()
        self.assertTrue(ptz_mod.schedule("10.0.0.1", "cam1", min_interval=0))
        self.gate.set()
        self.idle()  # never leave a run behind for the next test's patches


class PtzFetchPictureTests(SimpleTestCase):
    """_fetch_picture sends If-None-Match on the worker's own session (no new login)."""

    def run_fetch(self, status, etag_sent, etag_back='W/"2"', body=b"jpg"):
        seen = {}

        class Resp:
            def __init__(self):
                self.status = status
                self.headers = {"ETag": etag_back}

            async def read(self):
                return body

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        class Session:
            def get(self, url, headers=None, ssl=None):
                seen.update(url=url, headers=headers, ssl=ssl)
                return Resp()

        client = MagicMock()
        client.headers = {"cookie": "TOKEN=x", "x-csrf-token": "c"}
        client.ensure_authenticated = AsyncMock()
        client.get_session = AsyncMock(return_value=Session())
        out = asyncio.run(ptz_mod._fetch_picture(client, "10.0.0.1", "cam1", 2, etag_sent))
        client.ensure_authenticated.assert_awaited_once()
        return out, seen

    def test_conditional_get(self):
        out, seen = self.run_fetch(304, 'W/"1"')
        self.assertEqual(out, (304, 'W/"1"', None))
        self.assertEqual(seen["url"], "https://10.0.0.1/proxy/protect/api/cameras/cam1/ptz/snapshot/2")
        self.assertEqual(seen["headers"]["If-None-Match"], 'W/"1"')
        self.assertEqual(seen["headers"]["cookie"], "TOKEN=x", "the worker's session cookie")
        self.assertFalse(seen["ssl"])

    def test_first_fetch_and_changes(self):
        out, seen = self.run_fetch(200, "")
        self.assertEqual(out, (200, 'W/"2"', b"jpg"))
        self.assertNotIn("If-None-Match", seen["headers"])
        self.assertEqual(self.run_fetch(404, "")[0], (404, None, None))


class FetchCamerasPresetListTests(TestCase):
    """The camera list carries each PTZ camera's last-read presets and never waits for a read."""

    HOST = '192.168.10.1'

    def setUp(self):
        django_cache.clear()
        self.dir = _ptz_tmp(self)
        # The shared mock NVR's ids ("cam_front") have an underscore; Protect's are hex.
        p = patch.object(ptz_mod, "_SAFE", re.compile(r"^[A-Za-z0-9_]{1,64}$"))
        p.start()
        self.addCleanup(p.stop)

    def fetch(self):
        def post(url, **kwargs):
            if 'cam_front/ptz/goto/1000' in url:
                return _make_mock_response({'error': 'not found'}, status_code=404)
            return _mock_post_non_ptz(url, **kwargs)
        from .protect_api import _fetch_cameras_from_site_ex
        with patch('cameras.protect_api.requests.get', side_effect=_mock_get_side_effect), \
                patch('cameras.protect_api.requests.post', side_effect=post):
            cams, complete = _fetch_cameras_from_site_ex(self.HOST, 'k')
        return {c['camera_id']: c for c in cams}, complete

    def test_presets_land_on_ptz_cameras_only(self):
        presets = [{"slot": 0, "label": "Hottub", "hash": "aa", "picture": True, "version": "v1"}]
        with patch('cameras.protect_api.ptz.schedule') as schedule, \
                patch('cameras.protect_api.ptz.current', return_value=(presets, 0)):
            cams, complete = self.fetch()
        schedule.assert_called_once_with(self.HOST, 'cam_front')
        self.assertEqual((cams['cam_front']['presets'], cams['cam_front']['ptz_home'],
                          cams['cam_front']['ptz_presets']), (presets, 0, 1))
        self.assertNotIn('presets', cams['cam_back'])
        self.assertTrue(complete)

    def test_no_presets_means_no_row(self):
        with patch('cameras.protect_api.ptz.schedule'), patch('cameras.protect_api.ptz.current', return_value=([], None)):
            cams, _ = self.fetch()
        self.assertEqual(cams['cam_front']['ptz_presets'], 0)
        self.assertTrue(cams['cam_front']['is_ptz'])

    def test_a_crash_never_loses_the_camera_or_shortens_the_cache(self):
        with patch('cameras.protect_api.ptz.schedule', side_effect=RuntimeError("bug")), \
                self.assertLogs("cameras.protect_api", "WARNING"):
            cams, complete = self.fetch()
        self.assertEqual(cams['cam_front']['ptz_presets'], 4)
        self.assertTrue(complete)

    def test_a_slow_private_api_never_holds_up_the_list(self):
        """Protect's private API hangs: the list (detections, streams) comes back at once,
        complete, with "Preset 1..4"; the background read is cancelled when it overruns."""
        started, cancelled = threading.Event(), threading.Event()

        async def api(path):
            started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled.set()
                raise
        client = MagicMock()
        client.api_request = AsyncMock(side_effect=api)
        worker = _LoopWorker(client)
        self.addCleanup(worker.close)
        with patch.object(ev_mod, '_workers', {self.HOST: worker}), patch.object(ptz_mod, 'REFRESH_TIMEOUT', 1), \
                patch.object(ptz_mod, '_last', {}), patch.object(ptz_mod, '_running', set()), \
                self.assertLogs("cameras.ptz", "WARNING") as logs:
            t0 = time.monotonic()
            cams, complete = self.fetch()
            took = time.monotonic() - t0
            self.assertTrue(started.wait(2), "the read was started")
            self.assertTrue(cancelled.wait(3), "and cancelled after REFRESH_TIMEOUT")
            for _ in range(100):
                if not ptz_mod._running:
                    break
                time.sleep(0.02)
        self.assertLess(took, 0.9, "the list waited for the private API")
        self.assertTrue(complete, "a slow preset read never shortens the cache")
        self.assertIn('detections', cams['cam_front'])
        self.assertIn('detections', cams['cam_back'])
        self.assertEqual(cams['cam_front']['presets'], ptz_mod.fallback())
        self.assertIn("cancelled", "\n".join(logs.output))

    def test_a_finished_read_shows_on_the_next_list(self):
        presets = [{"slot": 0, "label": "Hottub", "hash": "aa", "picture": False, "version": ""}]
        with patch.object(ev_mod, '_workers', {self.HOST: _FakeWorker()}), patch('cameras.protect_api.ptz.schedule'):
            os.makedirs(self.dir)
            with open(os.path.join(self.dir, 'cam_front.list.json'), 'w') as f:
                json.dump({'host': self.HOST, 'presets': presets, 'home': 0}, f)
            cams, _ = self.fetch()
        self.assertEqual((cams['cam_front']['presets'], cams['cam_front']['ptz_home']), (presets, 0))

    def test_cameras_gone_from_the_site_are_forgotten(self):
        os.makedirs(self.dir)
        for name, body in (('gone.list.json', {'host': self.HOST, 'presets': [], 'home': None}),
                           ('gone_0_aa.jpg', None), ('gone_0_aa.json', {}),
                           ('far.list.json', {'host': '10.9.9.9', 'presets': [], 'home': None}), ('far_0_aa.jpg', None)):
            with open(os.path.join(self.dir, name), 'w') as f:
                f.write(json.dumps(body) if body is not None else 'jpg')
        with patch('cameras.protect_api.ptz.schedule'):
            self.fetch()
        self.assertEqual(sorted(os.listdir(self.dir)), ['far.list.json', 'far_0_aa.jpg'])

    def test_a_failed_camera_list_forgets_nothing(self):
        with patch('cameras.protect_api.ptz.prune') as prune, \
                patch('cameras.protect_api.requests.get', side_effect=_requests.ConnectionError("down")), \
                self.assertLogs("cameras.protect_api", "ERROR"):
            from .protect_api import _fetch_cameras_from_site_ex
            self.assertEqual(_fetch_cameras_from_site_ex(self.HOST, 'k'), (None, False))
        prune.assert_not_called()


class PtzPageTests(GuestTestCase):
    """Preset chips/cards on the page: names, pictures through the app, fallbacks."""

    def page(self, presets, home=None, admin=True):
        self.is_admin = admin
        sites = [{"id": "1", "name": "Home", "host": "10.0.0.1", "ok": True, "cameras": [
            {"camera_id": "pub", "name": "Hot Tub", "stream_name": "hot_tub", "rtsp_url": "rtsps://x",
             "is_ptz": True, "ptz_presets": len(presets or []), "presets": presets, "ptz_home": home}]}]
        with patch("cameras.views.get_protect_cameras", return_value=sites):
            return self.client.get("/cameras/").content.decode()

    def test_names_pictures_and_home(self):
        html = self.page([{"slot": 0, "label": "Hottub", "hash": "ab12", "picture": True},
                          {"slot": 3, "label": "A very long preset name that will not fit", "hash": "", "picture": False}],
                         home=0)
        self.assertIn('aria-label="Point the camera at"', html)
        self.assertIn('>Point the camera at<', html)
        self.assertIn('data-src="/cameras/ptz/thumb/pub/0/?v=ab12"', html)
        self.assertNotIn("/ptz/thumb/pub/3/", html, "no picture: the numbered tile")
        self.assertIn('<span class="ptz-num">4</span>', html)
        self.assertIn('aria-label="A very long preset name that will not fit"', html)
        self.assertIn('data-home-slot="0"', html)
        self.assertNotIn("10.0.0.1", html, "no Protect address in the page")
        self.assertNotIn("snapshot/0?hash", html)
        self.assertNotIn('class="ptz-btn active"', html)

    def test_one_preset_still_gets_a_row_and_none_gets_none(self):
        self.assertEqual(self.page([{"slot": 0, "label": "Deck", "hash": "", "picture": False}]).count('class="ptz-btn"'), 2)
        html = self.page([])
        self.assertNotIn('class="ptz-controls', html)
        self.assertNotRegex(html, r'class="cam-card[^"]*has-ptz')

    def test_no_home_match_highlights_nothing(self):
        html = self.page(ptz_mod.fallback())
        self.assertNotIn("data-home-slot", html)
        self.assertNotRegex(html, r'class="ptz-btn"[^>]*aria-pressed="true"')
        self.assertRegex(html, r'class="cam-card[^"]*has-ptz')

    def test_views_toggle_starts_hidden_and_points_at_the_row(self):
        """One "Views" toggle per tile (none under the tile on phones), hidden by default,
        counting the presets; both toggles control the tile's row. Also without an account."""
        import re

        for presets, n in (([{"slot": 0, "label": "Hottub", "hash": "", "picture": False},
                             {"slot": 2, "label": "Stairs", "hash": "", "picture": False}], 2),
                           (ptz_mod.fallback(), len(ptz_mod.fallback()))):
            with self.subTest(n=n):
                html = self.page(presets)
                self.assertEqual(html.count('class="ptz-toggle ptz-views"'), 1)
                self.assertIn(f'aria-label="Show camera views ({n})"', html)
                self.assertEqual(len(re.findall(r'class="ptz-controls ptz-(?:card|flow)"[^>]*data-ptz-state="hidden"', html)), 2)
                self.assertEqual(html.count('aria-label="Hide camera views"'), 2)
                controls = set(re.findall(r'class="ptz-toggle[^"]*"[^>]*aria-controls="([^"]+)"', html))
                self.assertEqual(controls, {"ptz-card-pub"})
                self.assertIn('class="ptz-body" id="ptz-card-pub"', html)
                self.assertIn('class="ptz-body" id="ptz-flow-pub"', html)

    def test_the_last_read_wins_over_the_cached_camera_list(self):
        """A read that finished after the camera list was cached shows on the next page load."""
        read = ([{"slot": 0, "label": "New name", "hash": "ab12", "picture": True, "version": "0123456789ab"}], 0)
        with patch.object(ptz_mod, "last_read", return_value=read):
            html = self.page(ptz_mod.fallback())
        self.assertIn('aria-label="New name"', html)
        self.assertIn('data-src="/cameras/ptz/thumb/pub/0/?v=0123456789ab"', html)
        self.assertIn('data-home-slot="0"', html)
        self.assertNotIn("Preset 2", html)


class PtzThumbViewTests(GuestTestCase):
    """The app's own picture and preset-list endpoints: same checks as moving the camera."""

    def setUp(self):
        super().setUp()
        self.is_admin = True
        _ptz_tmp(self)
        self.sites = [{"id": "1", "name": "Home", "host": "10.0.0.1", "ok": True, "cameras": [
            {"camera_id": "pub", "name": "Hot Tub", "stream_name": "hot_tub", "is_ptz": True,
             "presets": [{"slot": 0, "label": "Hottub", "hash": "ab12", "picture": True}]},
            {"camera_id": "plain", "name": "Deck", "stream_name": "deck", "is_ptz": False}]}]
        for target in ("cameras.views.get_protect_cameras", "cameras.protect_api.get_protect_cameras"):
            p = patch(target, return_value=self.sites)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(ptz_mod, "schedule")
        self.schedule = p.start()
        self.addCleanup(p.stop)

    def store(self, data=b"jpg-1"):
        ptz_mod._dir().mkdir(parents=True, exist_ok=True)
        return ptz_mod._write("pub", 0, "ab12", data, 'W/"1"')

    def read(self, **preset):
        """As if the background read had stored this preset 0."""
        p = {"slot": 0, "label": "Hottub", "hash": "ab12", "picture": True, "version": "", **preset}
        return patch.object(ptz_mod, "last_read", return_value=([p], None))

    def test_serves_the_stored_picture_and_revalidates(self):
        self.store()
        resp = self.client.get("/cameras/ptz/thumb/pub/0/?v=ab12")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "image/jpeg")
        self.assertEqual(resp.content, b"jpg-1")
        self.assertIn("no-cache", resp["Cache-Control"])
        etag = resp["ETag"]
        again = self.client.get("/cameras/ptz/thumb/pub/0/", HTTP_IF_NONE_MATCH=etag)
        self.assertEqual(again.status_code, 304)
        self.store(b"jpg-2")
        changed = self.client.get("/cameras/ptz/thumb/pub/0/", HTTP_IF_NONE_MATCH=etag)
        self.assertEqual((changed.status_code, changed.content), (200, b"jpg-2"))

    def test_the_versioned_url_is_always_rechecked(self):
        """The browser may keep the picture but must ask first, so the permission check runs."""
        version = self.store()
        with self.read(version=version):
            for url in (f"/cameras/ptz/thumb/pub/0/?v={version}", "/cameras/ptz/thumb/pub/0/?v=old"):
                cc = self.client.get(url)["Cache-Control"]
                self.assertIn("no-cache", cc)
                self.assertNotIn("max-age", cc)

    def test_a_permission_change_stops_the_same_versioned_url(self):
        """Admin, then a guest without PTZ on the same browser: the same URL with the ETag the
        browser kept gets 403, not 304; a guest with PTZ gets the 304 again."""
        version = self.store()
        url = f"/cameras/ptz/thumb/pub/0/?v={version}"
        with self.read(version=version):
            first = self.client.get(url)
            self.assertEqual(first.status_code, 200)
            etag = first["ETag"]
            self.assertEqual(self.client.get(url, HTTP_IF_NONE_MATCH=etag).status_code, 304)
            self.is_admin = False
            self.guests(ptz=False)
            self.assertEqual(self.client.get(url, HTTP_IF_NONE_MATCH=etag).status_code, 403)
            self.assertEqual(self.client.get(url).status_code, 403)
            self.guests(ptz=True)
            self.assertEqual(self.client.get(url, HTTP_IF_NONE_MATCH=etag).status_code, 304)

    def test_a_miss_asks_for_a_read_and_never_waits(self):
        resp = self.client.get("/cameras/ptz/thumb/pub/0/")
        self.assertEqual(resp.status_code, 404)
        self.schedule.assert_called_once_with("10.0.0.1", "pub")

    def test_missing(self):
        self.store()
        self.assertEqual(self.client.get("/cameras/ptz/thumb/pub/5/").status_code, 404, "no such preset")
        self.assertIn(self.client.get("/cameras/ptz/thumb/nope/0/").status_code, (403, 404))

    def test_same_checks_as_moving_the_camera(self):
        self.store()
        self.is_admin = False
        for url in ("/cameras/ptz/thumb/pub/0/", "/cameras/ptz/presets/pub/"):
            with self.subTest(url=url):
                self.guests(ptz=False)
                self.assertEqual(self.client.get(url).status_code, 403)
                self.guests(ptz=True, nvrs={"1": {"default": "hidden"}})
                self.assertEqual(self.client.get(url).status_code, 403)
                self.guests(ptz=True)
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_preset_list_for_a_page_open_a_while(self):
        resp = self.client.get("/cameras/ptz/presets/pub/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"presets": [
            {"slot": 0, "number": 1, "label": "Hottub", "picture_url": "/cameras/ptz/thumb/pub/0/?v=ab12"}],
            "home": None, "pending": False})
        self.assertIn("no-store", resp["Cache-Control"])
        self.assertNotIn("10.0.0.1", resp.content.decode())
        self.schedule.assert_called_once_with("10.0.0.1", "pub", min_interval=60)
        self.assertEqual(self.client.get("/cameras/ptz/presets/plain/").status_code, 404, "not a PTZ camera")

    def test_preset_list_says_when_a_read_is_under_way(self):
        """The page polls while pending, so it shows the read's result without a reload."""
        with patch.object(ptz_mod, "running", return_value=True) as running:
            self.assertTrue(self.client.get("/cameras/ptz/presets/pub/").json()["pending"])
        running.assert_called_once_with("pub")
        self.assertFalse(self.client.get("/cameras/ptz/presets/pub/").json()["pending"])

    def test_preset_list_follows_a_new_hash_and_a_new_etag(self):
        """The picture URL changes when the hash changes and when Protect's ETag gave new bytes."""
        urls = []
        for preset in ({"version": "v1"}, {"hash": "cd34", "version": "v2"}, {"hash": "cd34", "version": "v3"},
                       {"label": "Hot tub", "hash": "cd34", "version": "v3"}):
            with self.read(**preset):
                body = self.client.get("/cameras/ptz/presets/pub/").json()
            urls.append(body["presets"][0]["picture_url"])
        self.assertEqual(urls[:3], ["/cameras/ptz/thumb/pub/0/?v=v1", "/cameras/ptz/thumb/pub/0/?v=v2",
                                    "/cameras/ptz/thumb/pub/0/?v=v3"])
        self.assertEqual(body["presets"][0]["label"], "Hot tub")
