# backend/tests/test_routes_settings.py
"""
Unit tests for Settings API routes
"""
import asyncio
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from unittest.mock import Mock, AsyncMock, patch
from backend.api.models import HardwareAudioRequest, HardwareConfigRequest
from backend.api.responses import BulkSettingsResponse
from backend.api.settings import create_settings_router
from backend.core.models.audio_state import AudioSource
from backend.core.models.ws_events import SpotifySettingsConfig
from backend.core.settings import SettingsService

# A PUT /mac-roc carries the whole link: roc-recv's three values, then the
# four Milo-Mac applies to its roc-vad sender.
MAC_ROC_BODY = {
    "target_latency_ms": 100,
    "latency_profile": "responsive",
    "frame_length_ms": 6,
    "packet_length_ms": 3,
    "fec_block_source": 10,
    "fec_block_repair": 5,
    "packet_interleaving": False,
}


class TestSettingsRoutes:
    """Tests for settings routes"""

    @pytest.fixture
    def mock_volume_service(self):
        """Volume service mock"""
        service = Mock()
        service.reload_volume_limits = AsyncMock(return_value=True)
        service.reload_config = AsyncMock(return_value=True)
        return service

    @pytest.fixture
    def mock_state_machine(self):
        """State machine mock"""
        sm = Mock()
        sm.system_state = Mock()
        sm.system_state.active_source = Mock()
        sm.system_state.active_source.value = "none"
        sm.transition_to_source = AsyncMock(return_value=True)
        sm.restart_source_if_active = AsyncMock(return_value=None)
        sm.get_current_state = Mock(return_value={"active_source": "none"})
        sm.get_source = Mock(return_value=None)
        sm.broadcast = AsyncMock()
        sm.reload_auto_stop_for_all_sources = AsyncMock(return_value=True)
        return sm

    @pytest.fixture
    def mock_screen_controller(self):
        """Screen controller mock"""
        controller = Mock()
        controller.reload_timeout_config = AsyncMock(return_value=True)
        controller.write_kiosk_env = AsyncMock(return_value=True)
        controller.restart_kiosk = AsyncMock()
        controller.take_reopen_screen_settings = Mock(return_value=True)
        controller.brightness_on = 5
        controller.screen_type = "official"
        controller.screen_on = True
        controller.timeout_seconds = 10
        controller.last_activity_time = 0
        controller.apply_screen_config = AsyncMock(return_value=True)
        controller.on_touch_detected = AsyncMock()
        return controller

    @pytest.fixture
    def mock_systemd_manager(self):
        """Systemd manager mock"""
        manager = Mock()
        manager.start = AsyncMock(return_value=True)
        manager.stop = AsyncMock(return_value=True)
        manager.restart = AsyncMock(return_value=True)
        manager.probe_active = AsyncMock(return_value=True)
        return manager

    @pytest.fixture
    def mock_routing_service(self):
        """Routing service mock"""
        service = Mock()
        service.set_multiroom_enabled = AsyncMock(return_value=True)
        return service

    @pytest.fixture
    def mock_hardware_service(self):
        """Hardware service mock"""
        service = Mock()
        service.get_screen_info = Mock(return_value={
            "type": "official",
            "resolution": {"width": 800, "height": 480},
            "color_correction": None,
            "pixels_per_mm": None
        })
        service.get_full_config = Mock(return_value={
            "audio": {"id": "hifiberry_amp2"},
            "screen": {"type": "waveshare_7_usb", "resolution": {"width": 1024, "height": 600}},
            "rotary_encoder": {"enabled": True, "clk_pin": 22, "dt_pin": 27, "sw_pin": 23},
            "ir_remote": {"enabled": False, "gpio_pin": 17},
            "power_button": {"enabled": False, "led_gpio_pin": 26},
        })
        service.power_button_supported = Mock(return_value=True)
        return service

    @pytest.fixture
    def mock_multiroom_equalizer_service(self):
        """Multiroom equalizer service mock — owns the dock's master toggle."""
        service = Mock()
        service.set_local_equalizer_effects_enabled = AsyncMock(return_value=True)
        return service

    @pytest.fixture
    def client(
        self,
        mock_volume_service,
        mock_state_machine,
        mock_screen_controller,
        mock_systemd_manager,
        mock_routing_service,
        mock_hardware_service,
        mock_multiroom_equalizer_service,
        tmp_path,
    ):
        """Fixture to create a TestClient with mocks"""
        app = FastAPI()

        # The real service on a temporary file, its reads and writes spied: a
        # route announces what the validator stored, so a stand-in answering
        # the defaults would put the stand-in under test.
        mock_settings = SettingsService()
        mock_settings.settings_file = str(tmp_path / "settings.json")
        for name in ("get_setting", "set_setting", "set_settings"):
            setattr(mock_settings, name, AsyncMock(wraps=getattr(mock_settings, name)))

        install_service = Mock()
        router = create_settings_router(
            volume_service=mock_volume_service,
            state_machine=mock_state_machine,
            screen_controller=mock_screen_controller,
            systemd_manager=mock_systemd_manager,
            routing_service=mock_routing_service,
            hardware_service=mock_hardware_service,
            settings_service=mock_settings,
            multiroom_equalizer_service=mock_multiroom_equalizer_service,
            mac_link_calibration=Mock(),
            install_service=install_service,
        )

        app.include_router(router, prefix="/api/settings")

        client = TestClient(app)
        client._install_service = install_service
        # The network peer is the outside world `_from_kiosk` judges: the address
        # uvicorn hands the app once it has resolved nginx's X-Forwarded-For, or
        # the LAN device's own when it reaches :8000 directly.
        client._peer = lambda host: TestClient(app, client=(host, 50000))
        client._mock_settings = mock_settings

        def seed(key, value):
            """Store a value as an earlier request would have, out of the spies' sight."""
            assert asyncio.run(mock_settings.set_setting(key, value))
            mock_settings.set_setting.reset_mock()
            mock_settings.set_settings.reset_mock()
        client._seed = seed
        client._mock_state_machine = mock_state_machine
        client._mock_multiroom_equalizer_service = mock_multiroom_equalizer_service
        return client

    # ===================
    # LANGUAGE TESTS
    # ===================

    def test_get_language(self, client):
        """Test GET /language"""
        client._mock_settings.get_setting = AsyncMock(return_value='french')
        response = client.get("/api/settings/language")
        assert response.status_code == 200
        assert response.json()["status"] == "success"

    def test_set_language_valid_french(self, client):
        """Test PUT /language with valid language (french)"""
        response = client.put("/api/settings/language", json={"language": "french"})
        assert response.status_code == 200
        assert response.json()["status"] == "success"

    def test_set_language_valid_english(self, client):
        """Test PUT /language with valid language (english)"""
        response = client.put("/api/settings/language", json={"language": "english"})
        assert response.status_code == 200
        assert response.json()["status"] == "success"

    def test_set_language_invalid(self, client):
        """Test PUT /language with invalid language - should return 422"""
        response = client.put("/api/settings/language", json={"language": "klingon"})
        assert response.status_code == 422

    def test_set_language_missing_field(self, client):
        """Test PUT /language without language field - should return 422"""
        response = client.put("/api/settings/language", json={})
        assert response.status_code == 422

    # ===================
    # VOLUME LIMITS TESTS (dB-based)
    # ===================

    def test_set_volume_limits_valid(self, client):
        """Test PUT /volume-limits with valid values"""
        response = client.put("/api/settings/volume-limits", json={
            "min_db": -50.0,
            "max_db": -15.0
        })
        assert response.status_code == 200
        assert response.json()["status"] == "success"

    def test_set_volume_limits_invalid_range(self, client):
        """Test PUT /volume-limits with range < 6 dB - should return 422"""
        response = client.put("/api/settings/volume-limits", json={
            "min_db": -25.0,
            "max_db": -23.0
        })
        assert response.status_code == 422

    def test_set_volume_limits_min_greater_than_max(self, client):
        """Test PUT /volume-limits with min > max - should return 422"""
        response = client.put("/api/settings/volume-limits", json={
            "min_db": -15.0,
            "max_db": -50.0
        })
        assert response.status_code == 422

    def test_set_volume_limits_out_of_range(self, client):
        """Test PUT /volume-limits with out of range values - should return 422"""
        response = client.put("/api/settings/volume-limits", json={
            "min_db": -90.0,
            "max_db": 10.0
        })
        assert response.status_code == 422

    # Note: /volume-limits/toggle route does not exist - removed tests

    # ===================
    # VOLUME STARTUP TESTS
    # ===================

    def test_set_volume_startup_valid(self, client):
        """Test PUT /volume-startup with valid values (in dB)"""
        response = client.put("/api/settings/volume-startup", json={
            "startup_volume_db": -30.0,
            "restore_last_volume": True
        })
        assert response.status_code == 200
        assert response.json()["status"] == "success"

    def test_set_volume_startup_out_of_range(self, client):
        """Test PUT /volume-startup with out of range volume - should return 422"""
        response = client.put("/api/settings/volume-startup", json={
            "startup_volume_db": 10.0,  # Above 0 dB max
            "restore_last_volume": False
        })
        assert response.status_code == 422

    # ===================
    # VOLUME STEPS TESTS
    # ===================

    def test_set_volume_steps_valid(self, client):
        """Test PUT /volume-steps with valid value (in dB)"""
        response = client.put("/api/settings/volume-steps", json={
            "step_interface_db": 3.0
        })
        assert response.status_code == 200

    def test_set_volume_steps_out_of_range(self, client):
        """Test PUT /volume-steps with out of range value - should return 422"""
        response = client.put("/api/settings/volume-steps", json={
            "step_interface_db": 10.0  # Max is 6 dB
        })
        assert response.status_code == 422

    # ===================
    # ROTARY STEPS TESTS
    # ===================

    def test_set_rotary_steps_valid(self, client):
        """Test PUT /rotary-steps with valid value (in dB)"""
        response = client.put("/api/settings/rotary-steps", json={
            "step_rotary_db": 2.0
        })
        assert response.status_code == 200

    def test_set_rotary_steps_out_of_range(self, client):
        """Test PUT /rotary-steps with out of range value - should return 422"""
        response = client.put("/api/settings/rotary-steps", json={
            "step_rotary_db": 10.0  # Max is 6 dB
        })
        assert response.status_code == 422

    # ===================
    # DOCK APPS TESTS
    # ===================

    def test_set_dock_apps_valid(self, client):
        """Test PUT /dock-apps with valid apps"""
        client._seed("dock.enabled_apps", ["spotify", "bluetooth"])
        response = client.put("/api/settings/dock-apps", json={
            "enabled_apps": ["spotify", "bluetooth", "settings"]
        })
        assert response.status_code == 200

    def test_enabling_a_source_queues_its_component(self, client):
        """A component the image does not carry is asked for at the Dock, so
        the first selection finds it — and only for the source just enabled."""
        client._seed("dock.enabled_apps", ["bluetooth", "settings"])
        response = client.put("/api/settings/dock-apps", json={
            "enabled_apps": ["spotify", "bluetooth", "equalizer", "settings"]
        })
        assert response.status_code == 200
        client._install_service.want.assert_called_once_with(["spotify"])

    def test_set_dock_apps_no_audio_source(self, client):
        """Test PUT /dock-apps without audio source - should return 422"""
        response = client.put("/api/settings/dock-apps", json={
            "enabled_apps": ["settings", "equalizer"]
        })
        assert response.status_code == 422

    def test_set_dock_apps_persists_the_effects_that_did_run(self, client, mock_routing_service):
        """A batch that dies halfway must leave the tile list describing what ran.

        The whole list used to be written after the loop, so a failure on the
        second operation kept a tile for the function the first one had just
        switched off — a dock advertising something already gone, and the
        consumers never told.
        """
        client._seed("dock.enabled_apps", ["spotify", "multiroom", "volume"])
        # Disables run first: multiroom goes, then the equalizer enable fails.
        client._mock_multiroom_equalizer_service.set_local_equalizer_effects_enabled = AsyncMock(
            return_value=False
        )

        response = client.put("/api/settings/dock-apps", json={
            "enabled_apps": ["spotify", "equalizer", "volume"]
        })

        assert response.status_code == 500
        mock_routing_service.set_multiroom_enabled.assert_awaited_once()

        dock_writes = [
            c.args[1] for c in client._mock_settings.set_setting.call_args_list
            if c.args[0] == "dock.enabled_apps"
        ]
        assert dock_writes == [["spotify", "volume"]], "the applied disable was not persisted on its own"

        broadcasts = [c.args[0] for c in client._mock_state_machine.broadcast.call_args_list]
        assert [b.config.enabled_apps for b in broadcasts] == [["spotify", "volume"]]

    def test_set_dock_apps_reports_a_failed_multiroom_transition(self, client, mock_routing_service):
        """A 200 on a transition that did not happen leaves the UI permanently wrong.

        Swallowing a False persisted "multiroom on" against an appliance still in
        direct mode — a disagreement no later action reconciles, and one the user
        has no way to see. Nothing ran before the failure here, so nothing at all
        may be written (the partial case is the test above).
        """
        client._seed("dock.enabled_apps", ["spotify"])
        mock_routing_service.set_multiroom_enabled = AsyncMock(return_value=False)

        response = client.put("/api/settings/dock-apps", json={
            "enabled_apps": ["spotify", "multiroom"]
        })

        assert response.status_code == 500
        written = [c.args[0] for c in client._mock_settings.set_setting.call_args_list]
        assert "dock.enabled_apps" not in written

    def test_set_dock_apps_reports_a_failed_equalizer_toggle(self, client):
        """Same contract on the equalizer branch, which has its own service call —
        again with the failure as the first operation, so nothing is written."""
        client._seed("dock.enabled_apps", ["spotify", "equalizer"])
        client._mock_multiroom_equalizer_service.set_local_equalizer_effects_enabled = AsyncMock(
            return_value=False
        )

        response = client.put("/api/settings/dock-apps", json={
            "enabled_apps": ["spotify"]
        })

        assert response.status_code == 500
        written = [c.args[0] for c in client._mock_settings.set_setting.call_args_list]
        assert "dock.enabled_apps" not in written

    def test_set_dock_apps_without_volume_writes_the_list_once(self, client):
        """A list without Volume is not a request to disable it: Volume has no
        switch of its own, and the validator puts it back (before Settings).
        Counted as a disable, the route would run the effects of one and write
        twice; it writes the list once, and the dock it announces still holds Volume."""
        client._seed("dock.enabled_apps", ["spotify", "radio", "volume"])

        response = client.put("/api/settings/dock-apps", json={"enabled_apps": ["radio", "spotify"]})

        assert response.status_code == 200, response.text
        dock_writes = [
            c.args[1] for c in client._mock_settings.set_setting.call_args_list
            if c.args[0] == "dock.enabled_apps"
        ]
        assert dock_writes == [["radio", "spotify"]]
        assert response.json()["config"]["enabled_apps"] == ["radio", "spotify", "volume"]

    def test_set_dock_apps_invalid_app(self, client):
        """Test PUT /dock-apps with invalid app - should return 422"""
        response = client.put("/api/settings/dock-apps", json={
            "enabled_apps": ["spotify", "invalid_app"]
        })
        assert response.status_code == 422

    # ===================
    # AUDIO STOP TESTS (global)
    # ===================

    def test_set_audio_stop_valid(self, client):
        """Test PUT /audio-stop with valid value"""
        response = client.put("/api/settings/audio-stop", json={
            "auto_stop_delay": 15.0
        })
        assert response.status_code == 200
        client._mock_state_machine.reload_auto_stop_for_all_sources.assert_awaited()

    def test_set_audio_stop_zero_disable(self, client):
        """Test PUT /audio-stop with 0 (disabled)"""
        response = client.put("/api/settings/audio-stop", json={
            "auto_stop_delay": 0.0
        })
        assert response.status_code == 200

    def test_set_audio_stop_negative(self, client):
        """Test PUT /audio-stop with negative value - should return 422"""
        response = client.put("/api/settings/audio-stop", json={
            "auto_stop_delay": -5.0
        })
        assert response.status_code == 422

    # ===================
    # AUDIO NORMALIZATION
    # ===================

    NORMALIZATION_BODY = {"radio": False, "podcast": True, "cd": True, "music_library": False,
                          "spotify": False}

    @staticmethod
    def _normalization_sources(client, told=None, spotify_took=True):
        """One source per switch, the way each one takes it: an mpv source
        reloads its mpv, Spotify rewrites go-librespot's config (and restarts
        it only when asked). `told` records the stored switch each one read
        when it was told."""
        sources = {}

        def source_for(audio_source):
            if audio_source.value in sources:
                return sources[audio_source.value]

            async def read_stored(*_):
                if told is not None:
                    told[audio_source.value] = await client._mock_settings.get_setting(
                        f"audio.normalization.{audio_source.value}")
                return spotify_took if audio_source is AudioSource.SPOTIFY else True

            if audio_source is AudioSource.SPOTIFY:
                source = Mock(on_spotify_settings_changed=AsyncMock(side_effect=read_stored),
                              normalization_applied=True)
            else:
                source = Mock(reload_normalization=AsyncMock(side_effect=read_stored))
            sources[audio_source.value] = source
            return source

        client._mock_state_machine.get_source = Mock(side_effect=source_for)
        return sources

    def test_set_audio_normalization_reaches_each_source_after_the_write(self, client):
        """Each source takes its switch from settings.json, so it must be told
        once the value is stored, not before — a reload read ahead of the
        write would put the old filter back in a running mpv, or the old key
        in go-librespot's config."""
        told = {}
        sources = self._normalization_sources(client, told)
        response = client.put("/api/settings/audio-normalization", json=self.NORMALIZATION_BODY)

        assert response.status_code == 200
        assert response.json()["reload_success"] is True
        assert told == self.NORMALIZATION_BODY
        event = client._mock_state_machine.broadcast.await_args.args[0]
        assert event.TYPE == "audio_normalization_changed"
        assert event.config.model_dump() == {
            **self.NORMALIZATION_BODY, "spotify_applied": sources["spotify"].normalization_applied,
        }

    def test_set_audio_normalization_reports_a_source_whose_mpv_refused(self, client):
        refused = Mock(reload_normalization=AsyncMock(return_value=False))
        took = Mock(reload_normalization=AsyncMock(return_value=True),
                    on_spotify_settings_changed=AsyncMock(return_value=True),
                    normalization_applied=True)
        client._mock_state_machine.get_source = Mock(
            side_effect=lambda source: refused if source is AudioSource.CD else took)

        response = client.put("/api/settings/audio-normalization", json=self.NORMALIZATION_BODY)

        assert response.status_code == 200
        assert response.json()["reload_success"] is False
        refused.reload_normalization.assert_awaited_once()

    @pytest.mark.parametrize("apply_now", [False, True])
    def test_set_audio_normalization_restarts_spotify_only_when_asked(self, client, apply_now):
        """Spotify's switch takes a go-librespot restart, which cuts what
        plays: a save hands the source the page's `apply_now` and nothing
        else, and the stored section never holds the action."""
        sources = self._normalization_sources(client)
        body = {**self.NORMALIZATION_BODY, "apply_now": apply_now}

        response = client.put("/api/settings/audio-normalization", json=body)

        assert response.status_code == 200
        sources["spotify"].on_spotify_settings_changed.assert_awaited_once_with(apply_now)
        stored = client._mock_settings.set_setting.await_args.args
        assert stored[0] == "audio.normalization"
        assert "apply_now" not in stored[1]

    def test_set_audio_normalization_carries_the_switch_the_restart_applied(self, client):
        """"Restart to apply" disappears once the restarted daemon reads the
        stored switch: the answer and the event are built after the restart,
        from the source."""
        spotify = Mock(normalization_applied=True)

        async def restart(apply_now):
            spotify.normalization_applied = not apply_now
            return True

        spotify.on_spotify_settings_changed = AsyncMock(side_effect=restart)
        mpv = Mock(reload_normalization=AsyncMock(return_value=True))
        client._mock_state_machine.get_source = Mock(
            side_effect=lambda source: spotify if source is AudioSource.SPOTIFY else mpv)

        response = client.put("/api/settings/audio-normalization",
                              json={**self.NORMALIZATION_BODY, "apply_now": True})

        assert response.json()["config"]["spotify_applied"] == spotify.normalization_applied
        event = client._mock_state_machine.broadcast.await_args.args[0]
        assert event.config.spotify_applied == spotify.normalization_applied

    def test_set_audio_normalization_refuses_a_source_it_does_not_know(self, client):
        response = client.put("/api/settings/audio-normalization",
                              json={**self.NORMALIZATION_BODY, "tidal": True})
        assert response.status_code == 422

    # ===================
    # SCREEN TESTS
    # ===================

    def test_set_screen_timeout_valid(self, client):
        """Test PUT /screen-timeout with valid value"""
        response = client.put("/api/settings/screen-timeout", json={
            "screen_timeout_enabled": True,
            "screen_timeout_seconds": 30
        })
        assert response.status_code == 200

    def test_set_screen_timeout_zero_disable(self, client):
        """Test PUT /screen-timeout with 0 (disabled)"""
        response = client.put("/api/settings/screen-timeout", json={
            "screen_timeout_enabled": False,
            "screen_timeout_seconds": 0
        })
        assert response.status_code == 200

    def test_set_screen_brightness_valid(self, client):
        """Test PUT /screen-brightness with valid value"""
        response = client.put("/api/settings/screen-brightness", json={
            "brightness_on": 7
        })
        assert response.status_code == 200

    def test_set_screen_brightness_out_of_range(self, client):
        """Test PUT /screen-brightness with out of range value - should return 422"""
        response = client.put("/api/settings/screen-brightness", json={
            "brightness_on": 15
        })
        assert response.status_code == 422

    def test_apply_brightness_reports_a_panel_that_refused(self, client, mock_screen_controller):
        """The route used to manufacture its own success: it awaited the apply
        and answered "brightness_applied" whatever the backlight had done."""
        mock_screen_controller.apply_screen_config = AsyncMock(return_value=False)

        response = client.post("/api/settings/screen-brightness/apply", json={
            "brightness_on": 7
        })

        assert response.status_code == 502

    def test_apply_brightness_success(self, client):
        response = client.post("/api/settings/screen-brightness/apply", json={
            "brightness_on": 7
        })
        assert response.status_code == 200
        assert response.json()["brightness_applied"] == 7

    def test_screen_sleep_answers_under_the_key_the_kiosk_reads(self, client, mock_screen_controller):
        """settingsStore.loadScreenSleeping reads `sleeping`; under any other
        key it reads undefined, and a resync never raises the wake shield."""
        mock_screen_controller.sleeping = True

        response = client.get("/api/settings/screen-sleep")

        assert response.status_code == 200
        assert response.json() == {"status": "success", "sleeping": True}

    # ===================
    # SCREEN AUTO PLAYER TESTS
    # ===================

    def test_set_screen_auto_player_valid(self, client):
        """Test PUT /screen-auto-player with valid values"""
        response = client.put("/api/settings/screen-auto-player", json={
            "auto_player_enabled": True,
            "auto_player_delay_seconds": 30
        })
        assert response.status_code == 200
        assert response.json()["status"] == "success"

    def test_set_screen_auto_player_partial(self, client):
        """Test PUT /screen-auto-player with partial update (only enabled)"""
        response = client.put("/api/settings/screen-auto-player", json={
            "auto_player_enabled": False
        })
        assert response.status_code == 200
        assert response.json()["status"] == "success"

    def test_set_screen_auto_player_delay_out_of_range(self, client):
        """Test PUT /screen-auto-player with delay < 5 - should return 422"""
        response = client.put("/api/settings/screen-auto-player", json={
            "auto_player_delay_seconds": 2
        })
        assert response.status_code == 422

    # ===================
    # MAC ROC TESTS
    # ===================

    def test_set_mac_roc_valid(self, client):
        """Test PUT /mac-roc with valid values"""
        # MacEnv.regenerate() writes mac.env to /var/lib/milo — mock it for hermeticity
        with patch("backend.api.settings.MacEnv.regenerate"):
            response = client.put("/api/settings/mac-roc", json=MAC_ROC_BODY)
        assert response.status_code == 200

    def test_set_mac_roc_latency_out_of_range(self, client):
        """Test PUT /mac-roc with latency > 500 - should return 422"""
        response = client.put("/api/settings/mac-roc", json={**MAC_ROC_BODY, "target_latency_ms": 1000})
        assert response.status_code == 422

    # ===================
    # RADIO SETTINGS TESTS
    # ===================

    def test_set_radio_settings_valid(self, client):
        """Test PUT /radio-settings with valid value"""
        response = client.put("/api/settings/radio-settings", json={
            "shazam_enabled": False
        })
        assert response.status_code == 200
        assert response.json()["status"] == "success"

    def test_set_radio_settings_missing_field(self, client):
        """Test PUT /radio-settings with missing field - should return 422"""
        response = client.put("/api/settings/radio-settings", json={})
        assert response.status_code == 422

    # ===================
    # INFO ENDPOINTS TESTS
    # ===================

    def test_get_hardware_info(self, client):
        """Test GET /hardware-info"""
        response = client.get("/api/settings/hardware-info")
        assert response.status_code == 200
        assert "hardware" in response.json()

    # ===================
    # MAC ROC EFFECTS
    # ===================

    @staticmethod
    def _reroute(client, carried=True):
        """The state machine's restart as the route drives it: the env written
        between RELEASE and ACQUIRE, answering whether Mac came back."""
        async def restart(source, apply):
            await apply()
            return carried
        client._mock_state_machine.restart_source_if_active = AsyncMock(side_effect=restart)
        return client._mock_state_machine.restart_source_if_active

    def test_set_mac_roc_applies_the_four_effects_it_documents(self, client, mock_systemd_manager):
        """PUT /mac-roc's whole body is unobserved by a status-code assertion.

        The route persists the link, writes mac.env, has the Mac source carry
        roc-recv across a restart onto it, and broadcasts the link Milo-Mac
        applies its half of. Each effect is the only thing that makes one half
        of the setting reach its end at all.
        """
        reroute = self._reroute(client)
        with patch("backend.api.settings.MacEnv.regenerate", new=AsyncMock()) as regenerate:
            response = client.put("/api/settings/mac-roc", json=MAC_ROC_BODY)

        expected = dict(MAC_ROC_BODY)
        assert response.json() == {
            "status": "success", "config": expected, "service_restarted": True
        }
        client._mock_settings.set_setting.assert_awaited_once_with("mac", expected)
        regenerate.assert_awaited_once_with(expected)
        assert reroute.await_args.args[0] is AudioSource.MAC

        broadcast = client._mock_state_machine.broadcast.call_args.args[0]
        assert broadcast.TYPE == "mac_roc_changed"
        assert broadcast.config.model_dump() == expected

    def test_set_mac_roc_never_restarts_the_receiver_behind_the_sources_back(self, client, mock_systemd_manager):
        """Restarted by systemd directly, roc-recv's exit under a live session
        read as the daemon dying: an error banner on every Apply, measured
        2026-09-26. The restart belongs to the source, through the reroute."""
        self._reroute(client)
        with patch("backend.api.settings.MacEnv.regenerate", new=AsyncMock()):
            client.put("/api/settings/mac-roc", json=MAC_ROC_BODY)

        mock_systemd_manager.restart.assert_not_awaited()
        mock_systemd_manager.start.assert_not_awaited()

    def test_set_mac_roc_leaves_roc_recv_alone_when_only_the_macs_half_changed(self, client):
        """roc-recv reads the target, profile and frame; toggling interleaving
        restarted it anyway and cut the sound for a change it never reads."""
        client._mock_settings.get_setting = AsyncMock(return_value={**MAC_ROC_BODY, "packet_interleaving": True})
        restart = self._reroute(client)

        with patch("backend.api.settings.MacEnv.regenerate", new=AsyncMock()) as regenerate:
            response = client.put("/api/settings/mac-roc", json=MAC_ROC_BODY)

        assert response.json()["service_restarted"] is False
        restart.assert_not_awaited()
        regenerate.assert_awaited_once()
        client._mock_state_machine.broadcast.assert_awaited_once()

    def test_set_mac_roc_refuses_when_the_save_fails(self, client):
        """A 200 on a save that did not happen leaves the Mac panel showing a
        latency the daemon was never given, and no later action reconciles it.
        Nothing after the save may run either — mac.env must not describe a
        configuration settings.json does not hold."""
        client._mock_settings.set_setting = AsyncMock(return_value=False)
        reroute = self._reroute(client)

        with patch("backend.api.settings.MacEnv.regenerate", new=AsyncMock()) as regenerate:
            response = client.put("/api/settings/mac-roc", json=MAC_ROC_BODY)

        assert response.status_code == 500
        regenerate.assert_not_awaited()
        reroute.assert_not_awaited()

    @pytest.mark.parametrize("carried", [None, False], ids=["not_playing", "did_not_come_back"])
    def test_set_mac_roc_reports_a_receiver_it_did_not_restart(self, client, carried):
        """mac.env IS written when Mac is not playing (or did not come back), so
        this is a 200 — `service_restarted` is what tells the panel the running
        receiver, if any, is still on the old values."""
        self._reroute(client, carried=carried)

        with patch("backend.api.settings.MacEnv.regenerate", new=AsyncMock()) as regenerate:
            response = client.put("/api/settings/mac-roc", json=MAC_ROC_BODY)

        assert response.status_code == 200
        assert response.json()["service_restarted"] is False
        regenerate.assert_awaited_once()
        client._mock_state_machine.broadcast.assert_awaited_once()

    # ===================
    # SCREEN ACTIVITY (the loopback guard)
    # ===================

    def test_screen_activity_from_the_kiosk_wakes_the_panel(self, client, mock_screen_controller):
        """The Pi's own kiosk loads http://localhost, so nginx forwards
        X-Real-IP: 127.0.0.1. That is the only case that may touch the screen."""
        response = client._peer("127.0.0.1").post(
            "/api/settings/screen-activity", headers={"X-Real-IP": "127.0.0.1"}
        )

        assert response.json() == {"status": "success", "activity_time_reset": True}
        mock_screen_controller.on_touch_detected.assert_awaited_once()

    def test_screen_activity_from_ipv6_loopback_wakes_the_panel(self, client, mock_screen_controller):
        """`::1` is the same kiosk reached over IPv6; leaving it out would make
        waking the panel depend on which family the loopback resolved to."""
        response = client._peer("::1").post(
            "/api/settings/screen-activity", headers={"X-Real-IP": "::1"}
        )

        assert response.json()["activity_time_reset"] is True
        mock_screen_controller.on_touch_detected.assert_awaited_once()

    def test_screen_activity_from_a_remote_browser_is_acknowledged_and_ignored(
        self, client, mock_screen_controller
    ):
        """The same frontend runs on milo.local from a phone. Without this guard
        every remote tap lights the panel in the room — at night, with nobody
        there, and with no trace anywhere that a remote client caused it."""
        response = client._peer("192.168.1.42").post(
            "/api/settings/screen-activity", headers={"X-Real-IP": "192.168.1.42"}
        )

        assert response.json() == {"status": "success", "activity_time_reset": False}
        mock_screen_controller.on_touch_detected.assert_not_awaited()

    def test_screen_activity_from_nginx_trusts_the_header_over_the_socket(
        self, client, mock_screen_controller
    ):
        """A request still carrying nginx's own loopback address as its peer (its
        X-Forwarded-For not resolved) is named by X-Real-IP. Reading that peer
        instead would wake the panel for every remote tap."""
        response = client._peer("127.0.0.1").post(
            "/api/settings/screen-activity", headers={"X-Real-IP": "10.0.0.7"}
        )

        assert response.json()["activity_time_reset"] is False
        mock_screen_controller.on_touch_detected.assert_not_awaited()

    def test_screen_activity_ignores_a_real_ip_header_from_a_lan_peer(
        self, client, mock_screen_controller
    ):
        """uvicorn listens on 0.0.0.0:8000, so a LAN device can skip nginx and
        send its own X-Real-IP. Believed, it lights the panel at will and
        consumes the kiosk's one-shot resume answer."""
        lan = client._peer("192.168.1.50")

        activity = lan.post("/api/settings/screen-activity", headers={"X-Real-IP": "127.0.0.1"})
        resume = lan.post("/api/settings/kiosk-resume", headers={"X-Real-IP": "127.0.0.1"})
        scale = lan.put("/api/settings/screen-ui-scale", json={"ui_scale": 1.2},
                        headers={"X-Real-IP": "127.0.0.1"})

        assert activity.json()["activity_time_reset"] is False
        mock_screen_controller.on_touch_detected.assert_not_awaited()
        assert resume.json()["reopen_screen_settings"] is False
        mock_screen_controller.take_reopen_screen_settings.assert_not_called()
        assert scale.status_code == 200
        assert mock_screen_controller.restart_kiosk.await_args.kwargs["reopen_screen_settings"] is False

    # ===================
    # THE SHARED SETTINGS SPINE (_handle_setting_update)
    # ===================

    def test_a_setting_that_could_not_be_saved_is_a_500(self, client):
        """One spine serves sixteen settings routes. A save that returns False
        answering 200 would leave every settings panel showing a value
        settings.json does not hold."""
        client._mock_settings.set_setting = AsyncMock(return_value=False)

        response = client.put("/api/settings/language", json={"language": "french"})

        assert response.status_code == 500
        client._mock_state_machine.broadcast.assert_not_awaited()

    def test_a_reload_that_raises_is_reported_not_swallowed(self, client, mock_volume_service):
        """The value IS stored when the reload fails, so the write stands and the
        event goes out — `reload_success` in the HTTP response is the only channel
        that tells the panel the running service is still on the old limits.
        useSettingsAPI reads it there and nowhere else."""
        mock_volume_service.reload_volume_limits = AsyncMock(side_effect=RuntimeError("nope"))

        response = client.put("/api/settings/volume-limits", json={"min_db": -60.0, "max_db": -20.0})

        assert response.status_code == 200
        assert response.json()["reload_success"] is False
        client._mock_state_machine.broadcast.assert_awaited_once()

    # ===================
    # THE PARTIAL-UPDATE TWIN: SCREEN COLOR FILTER
    # ===================

    def test_set_screen_color_filter_writes_both_keys(self, client):
        """Same shape as /screen-auto-player, and the only route pair in this
        file where the setter builds its own update dict — a key spelled wrong
        here writes nothing and still answers 200."""
        response = client.put("/api/settings/screen-color-filter", json={
            "enabled": True, "warmth": 72
        })

        assert response.status_code == 200
        client._mock_settings.set_settings.assert_awaited_once_with({
            "screen.color_filter_enabled": True,
            "screen.color_filter_warmth": 72,
        })
        assert response.json()["config"] == {"enabled": True, "warmth": 72}

    def test_set_screen_color_filter_leaves_the_omitted_half_alone(self, client):
        """A partial payload must not write the key it does not carry, and the
        broadcast must still describe the whole filter — the stored value for the
        half that was not sent, not a null the UI would render as off."""
        response = client.put("/api/settings/screen-color-filter", json={"warmth": 72})

        client._mock_settings.set_settings.assert_awaited_once_with(
            {"screen.color_filter_warmth": 72}
        )
        stored = SettingsService().defaults["screen"]
        assert response.json()["config"] == {
            "enabled": stored["color_filter_enabled"], "warmth": 72
        }

    def test_set_screen_color_filter_refuses_a_key_it_does_not_declare(self, client):
        """Both fields are optional, so a misspelled one used to be dropped and
        the body read as empty: 200, nothing written, and the slider snapped
        back to the old value on the echo. A key the model does not declare is
        refused instead, and nothing is stored."""
        response = client.put("/api/settings/screen-color-filter", json={"warmth_pct": 72})

        assert response.status_code == 422
        client._mock_settings.set_settings.assert_not_awaited()
        client._mock_state_machine.broadcast.assert_not_awaited()

    # ===================
    # THE KIOSK THEME
    # ===================

    def test_set_screen_theme_writes_the_key_and_broadcasts_it(self, client):
        """The kiosk applies the theme from the event alone; a value stored but
        broadcast under another type would leave the panel on the old theme
        until its next resync."""
        response = client.put("/api/settings/screen-theme", json={"theme": "dark"})

        assert response.status_code == 200
        client._mock_settings.set_setting.assert_awaited_once_with("screen.theme", "dark")
        event = client._mock_state_machine.broadcast.call_args.args[0]
        assert event.TYPE == "screen_theme_changed"
        assert response.json()["config"] == {"theme": "dark"}

    def test_set_screen_theme_refuses_a_theme_the_frontend_cannot_draw(self, client):
        """`useTheme` knows light, dark and auto; anything else stored would
        put a `data-theme` no token block answers."""
        response = client.put("/api/settings/screen-theme", json={"theme": "sepia"})

        assert response.status_code == 422
        client._mock_settings.set_setting.assert_not_awaited()

    # ===================
    # THE REMAINING WRITE ROUTES
    # ===================

    def test_set_bt_remote_steps_writes_the_bt_key(self, client):
        """Four step routes share one spine and differ only by the key they
        write; a copy-paste between them is silent and moves the wrong remote."""
        response = client.put("/api/settings/bt-remote-steps", json={"step_bt_remote_db": 3.0})

        assert response.status_code == 200
        client._mock_settings.set_setting.assert_awaited_once_with("volume.step_bt_remote_db", 3.0)
        assert client._mock_state_machine.broadcast.call_args.args[0].TYPE == "bt_remote_steps_changed"

    def test_set_ir_remote_steps_writes_the_ir_key(self, client):
        """The IR half of the pair above."""
        response = client.put("/api/settings/ir-remote-steps", json={"step_ir_remote_db": 3.0})

        assert response.status_code == 200
        client._mock_settings.set_setting.assert_awaited_once_with("volume.step_ir_remote_db", 3.0)
        assert client._mock_state_machine.broadcast.call_args.args[0].TYPE == "ir_remote_steps_changed"

    def test_set_screen_ui_scale_writes_the_scale(self, client, mock_screen_controller):
        """Chromium reads the factor only at launch: a scale stored but never
        written to kiosk.env, or written with no kiosk restart, leaves the panel
        at the old scale with the setting showing the new one."""
        response = client.put("/api/settings/screen-ui-scale", json={"ui_scale": 1.15})

        assert response.status_code == 200
        client._mock_settings.set_setting.assert_awaited_once_with("screen.ui_scale", 1.15)
        assert response.json()["config"] == {"ui_scale": 1.15}
        mock_screen_controller.write_kiosk_env.assert_awaited_once_with(1.15)
        mock_screen_controller.restart_kiosk.assert_awaited_once()

    def test_set_language_reaches_the_kiosk_env(self, client, mock_screen_controller):
        """The rescue page a kiosk shows when the backend never comes up reads
        Chromium's languages, which kiosk.env sets: a language stored but not
        written there opens that page in the previous one."""
        client.put("/api/settings/language", json={"language": "german"})

        mock_screen_controller.write_kiosk_env.assert_awaited_once_with(language="german")
        mock_screen_controller.restart_kiosk.assert_not_awaited()

    def test_only_a_scale_changed_on_the_kiosk_reopens_its_screen_settings(
        self, client, mock_screen_controller
    ):
        """Changed from a phone, the kiosk restarts too — but nobody there was
        in the Screen settings, so it must not come back on them."""
        client._peer("127.0.0.1").put("/api/settings/screen-ui-scale", json={"ui_scale": 1.2},
                                      headers={"X-Real-IP": "127.0.0.1"})
        client._peer("192.168.1.20").put("/api/settings/screen-ui-scale", json={"ui_scale": 1.25},
                                         headers={"X-Real-IP": "192.168.1.20"})

        asked = [c.kwargs["reopen_screen_settings"]
                 for c in mock_screen_controller.restart_kiosk.await_args_list]
        assert asked == [True, False]

    def test_a_remote_browser_cannot_take_the_kiosks_resume(self, client, mock_screen_controller):
        """The answer is given once; a phone opening the app while the kiosk
        restarts would otherwise consume it."""
        remote = client._peer("192.168.1.20").post(
            "/api/settings/kiosk-resume", headers={"X-Real-IP": "192.168.1.20"}
        )
        kiosk = client._peer("127.0.0.1").post(
            "/api/settings/kiosk-resume", headers={"X-Real-IP": "127.0.0.1"}
        )

        assert remote.json()["reopen_screen_settings"] is False
        mock_screen_controller.take_reopen_screen_settings.assert_called_once()
        assert kiosk.json()["reopen_screen_settings"] is True

    def test_an_unwritten_kiosk_env_restarts_nothing(self, client, mock_screen_controller):
        """A restart would relaunch Chromium at the old factor: a black screen
        for nothing, reported as applied."""
        mock_screen_controller.write_kiosk_env = AsyncMock(side_effect=OSError("read-only"))

        response = client.put("/api/settings/screen-ui-scale", json={"ui_scale": 1.2})

        assert response.json()["reload_success"] is False
        mock_screen_controller.restart_kiosk.assert_not_awaited()

    def test_set_dock_volume_keeps_the_dock_order_beside_it(self, client):
        """The switches share the `dock` section with enabled_apps, which the
        Dock settings write separately: storing them must leave the dock's
        order as it was, and the event every open Dock redraws from carries the
        switches alone."""
        client._seed("dock.enabled_apps", ["radio", "volume", "settings"])

        response = client.put("/api/settings/dock-volume", json={
            "milo_screen": False, "desktop_browser": True,
            "phone_browser": True, "ios_app": True,
        })

        assert response.status_code == 200, response.text
        stored = asyncio.run(client._mock_settings.get_setting("dock"))
        assert stored["enabled_apps"] == ["radio", "volume", "settings"]
        broadcast = client._mock_state_machine.broadcast.call_args.args[0]
        assert broadcast.TYPE == "dock_volume_changed"
        assert broadcast.config.model_dump() == {
            "milo_screen": False, "desktop_browser": True,
            "phone_browser": True, "ios_app": True,
        }

    def test_set_music_library_settings_writes_the_section(self, client):
        """Decides whether the library shows one tab per storage space or one
        merged catalog — a stored value the browse view reads on every open."""
        response = client.put("/api/settings/music-library-settings", json={
            "separate_storages": False
        })

        assert response.status_code == 200
        client._mock_settings.set_setting.assert_awaited_once_with(
            "music_library", {"separate_storages": False}
        )
        assert response.json()["config"] == {"separate_storages": False}

    def test_set_qobuz_settings_hands_the_flag_to_the_running_source(self, client, mock_state_machine):
        """The flag decides whether qobuz-proxy keeps unity gain (CamillaDSP owns
        volume) or follows the Qobuz app's slider. Storing it without telling the
        running source leaves the two disagreeing until the next restart."""
        source = Mock()
        source.on_allow_app_volume_changed = AsyncMock(return_value=True)
        mock_state_machine.get_source = Mock(return_value=source)

        response = client.put("/api/settings/qobuz-settings", json={"allow_app_volume": True})

        assert response.status_code == 200
        client._mock_settings.set_setting.assert_awaited_once_with(
            "qobuz", {"allow_app_volume": True}
        )
        source.on_allow_app_volume_changed.assert_awaited_once_with(True)
        assert response.json()["reload_success"] is True

    def test_set_qobuz_settings_survives_a_source_that_refuses(self, client, mock_state_machine):
        """The write stands and the event goes out; only `reload_success` says
        the running proxy did not take it."""
        source = Mock()
        source.on_allow_app_volume_changed = AsyncMock(side_effect=RuntimeError("no proxy"))
        mock_state_machine.get_source = Mock(return_value=source)

        response = client.put("/api/settings/qobuz-settings", json={"allow_app_volume": True})

        assert response.status_code == 200
        assert response.json()["reload_success"] is False
        client._mock_state_machine.broadcast.assert_awaited_once()

    def test_set_spotify_settings_passes_apply_now_not_the_duration(self, client, mock_state_machine):
        """`apply_now` is request-only: True restarts go-librespot so the new
        crossfade takes effect at once, False just stores it. Handing the source
        the duration instead would restart on every save."""
        source = Mock(crossfade_applied_duration=0)
        source.on_spotify_settings_changed = AsyncMock(return_value=True)
        mock_state_machine.get_source = Mock(return_value=source)

        response = client.put("/api/settings/spotify-settings", json={
            "crossfade_duration": 6000, "allow_app_volume": True, "apply_now": True
        })

        assert response.status_code == 200
        client._mock_settings.set_setting.assert_awaited_once_with(
            "spotify", {"crossfade_duration": 6000, "allow_app_volume": True}
        )
        source.on_spotify_settings_changed.assert_awaited_once_with(True)
        assert response.json()["config"] == {
            "crossfade_duration": 6000, "allow_app_volume": True, "crossfade_applied_duration": 0,
        }

    def test_the_spotify_settings_answer_carries_the_crossfade_the_restart_applied(
        self, client, mock_state_machine
    ):
        """"Restart to apply" disappears once the restarted daemon reads the
        stored crossfade: the answer and the event are built after the restart,
        from the source, so the page sees the value the new run plays with."""
        source = Mock(crossfade_applied_duration=0)

        async def restart(apply_now):
            source.crossfade_applied_duration = 6000 if apply_now else 0
            return True

        source.on_spotify_settings_changed = AsyncMock(side_effect=restart)
        mock_state_machine.get_source = Mock(return_value=source)

        response = client.put("/api/settings/spotify-settings", json={
            "crossfade_duration": 6000, "allow_app_volume": True, "apply_now": True
        })

        assert response.json()["config"]["crossfade_applied_duration"] == source.crossfade_applied_duration
        event = mock_state_machine.broadcast.await_args.args[0]
        assert event.config.crossfade_applied_duration == source.crossfade_applied_duration

    # ===================
    # HARDWARE CONFIG (read side)
    # ===================

    def test_hardware_config_offers_no_pin_its_own_validator_rejects(self, client):
        """The dropdown's pins and the request model's checks are two spellings
        of one list per card. When they drift the page offers a pin that comes
        back 422 with no field to blame — or one the card's overlay holds, which
        the validator refuses and the page would have let the user pick."""
        from backend.hardware.registry import AUDIO_CARDS, SCREENS

        def accepted(audio_id):
            try:
                HardwareAudioRequest(id=audio_id)
            except ValidationError:
                return False
            return True

        options = client.get("/api/settings/hardware-config").json()["options"]
        pins = [entry["value"] for entry in options["gpio_pins"]]

        assert len(pins) >= 10, f"only {len(pins)} pins offered — the route is not building them"
        # A card offered and refused is a pick that answers 422 — `none`, the
        # satellite's "not configured yet", was one.
        offered_cards = {entry["value"] for entry in options["audio_cards"]}
        assert offered_cards == {card for card in AUDIO_CARDS if accepted(card)}
        assert len(offered_cards) >= 5, f"only {offered_cards} offered"
        assert {entry["value"] for entry in options["screens"]} == set(SCREENS)
        held = {entry["value"]: set(entry["reserved_pins"]) for entry in options["audio_cards"]}
        # The Amp100's overlay resets its codec on GPIO 17 (read with dtc).
        assert 17 in held["hifiberry_amp100"], "the route is not serving the cards' reserved pins"

        def payload(audio_id, ir_pin, free):
            spares = [p for p in free if p != ir_pin][:3]
            return {
                "audio": {"id": audio_id},
                "screen": {"type": "waveshare_7_usb"},
                "rotary_encoder": {
                    "enabled": True,
                    "clk_pin": spares[0], "dt_pin": spares[1], "sw_pin": spares[2],
                },
                "ir_remote": {"enabled": True, "gpio_pin": ir_pin},
                "power_button": {"enabled": False},
            }

        for audio_id, reserved in held.items():
            offered = [p for p in pins if p not in reserved]
            for pin in offered:
                HardwareConfigRequest(**payload(audio_id, pin, offered))
            for pin in reserved:
                assert pin in pins, f"{audio_id} holds GPIO {pin}, outside the selectable range"
                with pytest.raises(ValidationError):
                    HardwareConfigRequest(**payload(audio_id, pin, offered))

class TestHardwareConfigRequest:
    """PUT /hardware-config's request model — checked without the route, which
    applies the config and reboots the unit."""

    @staticmethod
    def _payload(ir_gpio_pin, ir_enabled=True, power_button=False, sw_pin=23, led_pin=26):
        """A config valid in every respect but the IR data line."""
        return {
            "audio": {"id": "hifiberry_amp2"},
            "screen": {"type": "waveshare_7_usb"},
            "rotary_encoder": {"enabled": True, "clk_pin": 22, "dt_pin": 27, "sw_pin": sw_pin},
            "ir_remote": {"enabled": ir_enabled, "gpio_pin": ir_gpio_pin},
            "power_button": {"enabled": power_button, "led_gpio_pin": led_pin},
        }

    def test_a_free_pin_is_accepted(self):
        """The negative case below has to fail for its own reason, not because
        the rest of the payload was invalid."""
        assert HardwareConfigRequest(**self._payload(17)).ir_remote.gpio_pin == 17

    def test_the_ir_line_cannot_reuse_a_rotary_pin(self):
        """Two peripherals, one GPIO header, one form. Nothing else compares
        them, and the route reboots — so an accepted collision comes back as a
        remote (or an encoder) that simply does not respond."""
        with pytest.raises(ValidationError):
            HardwareConfigRequest(**self._payload(22))

    def test_a_disabled_ir_remote_frees_its_pin(self):
        """The stored pin of a disabled remote drives nothing; rejecting it
        would block a legitimate encoder config."""
        assert HardwareConfigRequest(**self._payload(22, ir_enabled=False))

    def test_the_power_button_led_cannot_share_the_ir_line(self):
        """config.txt holds the LED's GPIO low from the firmware on, so an IR
        receiver on it reads a line pinned to ground: a remote that never
        answers, after a reboot nothing explains."""
        with pytest.raises(ValidationError, match="power button LED"):
            HardwareConfigRequest(**self._payload(17, power_button=True, led_pin=17))

    def test_the_power_button_led_cannot_share_an_encoder_pin(self):
        """Same line, the other peripheral: an encoder push that never fires."""
        with pytest.raises(ValidationError, match="power button LED"):
            HardwareConfigRequest(**self._payload(17, power_button=True, led_pin=23))

    def test_the_power_button_led_moves_off_a_pin_another_peripheral_wants(self):
        """The pin is the LED's only while it is set there: an IR receiver on
        the default LED pin is legitimate once the LED is wired elsewhere."""
        assert HardwareConfigRequest(**self._payload(26, power_button=True, led_pin=5))

    def test_without_a_power_button_its_led_pin_is_free(self):
        """No button declared, no LED block in config.txt: the stored pin
        drives nothing and refusing it would take a GPIO off every unit."""
        assert HardwareConfigRequest(**self._payload(17, led_pin=17))


class TestBulkSettings:
    """`GET /api/settings/bulk` driven against the real SettingsService document.

    Why it exists: four rules already surround this route and not one of them
    runs it. The two in tests/architecture/test_settings_defaults.py read its
    AST, the frontend's settingsBulkContract.test.js reads api/responses.py as
    text, and tests/contracts/test_response_models.py feeds
    `BulkSettingsResponse` a hand-written dict. So the failure the route's design
    deliberately chooses — no fallback anywhere, because a default restated here
    could only ever disagree with `SettingsService.defaults` — was the one
    nothing could see: a key the validator stops emitting raises inside the
    handler and answers 500, and this is the single read that fills every
    settings panel and the only settings route Milo-Mac calls.

    The stored document comes from the production validator, never a fixture, so
    a section renamed in `SettingsService.defaults` surfaces here.
    """

    # Wire path → stored path. The route's own content is a projection, so the
    # pairing IS the contract.
    PROJECTION = {
        ("language",): ("language",),
        ("volume_limits", "min_db"): ("volume", "limit_min_db"),
        ("volume_limits", "max_db"): ("volume", "limit_max_db"),
        ("volume_startup", "startup_volume_db"): ("volume", "startup_volume_db"),
        ("volume_startup", "restore_last_volume"): ("volume", "restore_last_volume"),
        ("volume_steps", "step_interface_db"): ("volume", "step_interface_db"),
        ("rotary_steps", "step_rotary_db"): ("volume", "step_rotary_db"),
        ("bt_remote_steps", "step_bt_remote_db"): ("volume", "step_bt_remote_db"),
        ("ir_remote_steps", "step_ir_remote_db"): ("volume", "step_ir_remote_db"),
        ("dock_apps", "enabled_apps"): ("dock", "enabled_apps"),
        ("dock_volume", "milo_screen"): ("dock", "volume", "milo_screen"),
        ("dock_volume", "desktop_browser"): ("dock", "volume", "desktop_browser"),
        ("dock_volume", "phone_browser"): ("dock", "volume", "phone_browser"),
        ("dock_volume", "ios_app"): ("dock", "volume", "ios_app"),
        ("audio_stop", "auto_stop_delay"): ("audio", "auto_stop_delay"),
        ("audio_normalization", "radio"): ("audio", "normalization", "radio"),
        ("audio_normalization", "podcast"): ("audio", "normalization", "podcast"),
        ("audio_normalization", "cd"): ("audio", "normalization", "cd"),
        ("audio_normalization", "music_library"): ("audio", "normalization", "music_library"),
        ("audio_normalization", "spotify"): ("audio", "normalization", "spotify"),
        ("screen_timeout", "screen_timeout_seconds"): ("screen", "timeout_seconds"),
        ("screen_brightness", "brightness_on"): ("screen", "brightness_on"),
        ("screen_ui_scale", "ui_scale"): ("screen", "ui_scale"),
        ("screen_auto_player", "auto_player_enabled"): ("screen", "auto_player_enabled"),
        ("screen_auto_player", "auto_player_delay_seconds"): ("screen", "auto_player_delay_seconds"),
        ("screen_color_filter", "enabled"): ("screen", "color_filter_enabled"),
        ("screen_color_filter", "warmth"): ("screen", "color_filter_warmth"),
        ("screen_edge_inset", "edge_inset_mm"): ("screen", "edge_inset_mm"),
        ("screen_theme", "theme"): ("screen", "theme"),
        ("radio_settings", "shazam_enabled"): ("radio", "shazam_enabled"),
        ("music_library_settings", "separate_storages"): ("music_library", "separate_storages"),
        ("qobuz_settings", "allow_app_volume"): ("qobuz", "allow_app_volume"),
        ("spotify_settings", "crossfade_duration"): ("spotify", "crossfade_duration"),
        ("spotify_settings", "allow_app_volume"): ("spotify", "allow_app_volume"),
        ("mac_roc", "target_latency_ms"): ("mac", "target_latency_ms"),
        ("mac_roc", "latency_profile"): ("mac", "latency_profile"),
        ("mac_roc", "frame_length_ms"): ("mac", "frame_length_ms"),
        ("mac_roc", "packet_length_ms"): ("mac", "packet_length_ms"),
        ("mac_roc", "fec_block_source"): ("mac", "fec_block_source"),
        ("mac_roc", "fec_block_repair"): ("mac", "fec_block_repair"),
        ("mac_roc", "packet_interleaving"): ("mac", "packet_interleaving"),
        ("log_retention", "log_retention_days"): ("system", "log_retention_days"),
    }

    @staticmethod
    def _stored():
        """The document `SettingsService` guarantees for a unit with no file yet."""
        return SettingsService()._validate_and_merge({})

    @staticmethod
    def _client(document, spotify=None):
        """The real router over a settings service that holds `document`, and
        `spotify` as the registered Spotify source (none by default)."""
        settings = Mock()
        settings.get_all_settings = AsyncMock(return_value=document)
        settings.get_setting = AsyncMock(side_effect=lambda key: document.get(key))

        app = FastAPI()
        app.include_router(
            create_settings_router(
                volume_service=Mock(),
                state_machine=Mock(get_source=Mock(return_value=spotify)),
                screen_controller=Mock(),
                systemd_manager=Mock(),
                routing_service=Mock(),
                hardware_service=Mock(),
                settings_service=settings,
                multiroom_equalizer_service=Mock(),
                mac_link_calibration=Mock(),
            ),
            prefix="/api/settings",
        )
        return TestClient(app)

    def test_bulk_serves_every_category_the_response_model_declares(self):
        """The key set is read off `BulkSettingsResponse`, which is what FastAPI
        enforces on the way out and what the frontend store destructures. A
        category the route stops building comes back as a 500, not a partial
        payload — response_model declares every field required."""
        response = self._client(self._stored()).get("/api/settings/bulk")

        assert response.status_code == 200, response.text
        declared = set(BulkSettingsResponse.model_fields)
        assert len(declared) >= 15, f"{len(declared)} fields declared — the model is not the bulk one"
        assert set(response.json()) == declared

    # A different value of the same type for each leaf that needs one spelled out.
    NUDGES = {
        ("language",): "french",
        ("mac", "latency_profile"): "intact",
        ("mac", "frame_length_ms"): 6,
        ("dock", "enabled_apps"): ["radio"],
        ("screen", "theme"): "dark",
        ("system", "log_retention_days"): 30,
    }

    @classmethod
    def _nudge(cls, path, value):
        if path in cls.NUDGES:
            return cls.NUDGES[path]
        if isinstance(value, bool):
            return not value
        if isinstance(value, float):
            return value + 1.0
        if isinstance(value, int):
            return value + 1
        raise AssertionError(f"no nudge for {path}: {value!r} — extend NUDGES")

    @staticmethod
    def _leaves(body):
        """Every wire path of the bulk payload, minus the envelope."""
        out = {}
        for key, value in body.items():
            if key == "status":
                continue
            if isinstance(value, dict):
                out.update({(key, k): v for k, v in value.items()})
            else:
                out[(key,)] = value
        return out

    @classmethod
    def _read(cls, tree, path):
        for key in path:
            tree = tree[key]
        return tree

    @classmethod
    def _write(cls, tree, path, value):
        for key in path[:-1]:
            tree = tree[key]
        tree[path[-1]] = value

    def test_each_stored_leaf_moves_exactly_the_wire_leaf_it_feeds(self):
        """One stored value changed at a time, against the whole payload.

        Asserting `body[group][key] == stored[section][stored_key]` cannot see a
        swap between two leaves that hold the same value — and the four
        `step_*_db` all default to 2.0, `auto_player_enabled` and
        `shazam_enabled` are both True. Moving one leaf and requiring exactly one
        wire leaf to follow discriminates them: a wire key fed from the wrong
        stored key moves twice for one edit and not at all for the other.
        """
        assert len(self.PROJECTION) >= 20, "the projection table is not the bulk one"
        baseline = self._leaves(self._client(self._stored()).get("/api/settings/bulk").json())
        assert len(baseline) >= 23, f"{len(baseline)} wire leaves — the route built a shell"

        for wire_path, stored_path in self.PROJECTION.items():
            stored = self._stored()
            before = self._read(stored, stored_path)
            self._write(stored, stored_path, self._nudge(stored_path, before))
            assert self._read(stored, stored_path) != before, f"{stored_path} nudge did nothing"

            after = self._leaves(self._client(stored).get("/api/settings/bulk").json())
            moved = {p for p, v in after.items() if baseline[p] != v}
            assert moved == {wire_path}, f"{'.'.join(stored_path)} moved {sorted(moved)}"

    def test_bulk_derives_the_timeout_switch_from_the_stored_seconds(self):
        """`screen_timeout_enabled` is the one field with no stored twin: the
        route computes it from the seconds, 0 meaning never. Storing a switch of
        its own is what would let the two disagree."""
        stored = self._stored()
        stored["screen"]["timeout_seconds"] = 0
        assert self._client(stored).get("/api/settings/bulk").json()["screen_timeout"] == {
            "screen_timeout_enabled": False, "screen_timeout_seconds": 0,
        }

        stored["screen"]["timeout_seconds"] = 30
        assert self._client(stored).get("/api/settings/bulk").json()["screen_timeout"] == {
            "screen_timeout_enabled": True, "screen_timeout_seconds": 30,
        }

    def test_bulk_reads_the_applied_crossfade_off_the_spotify_source(self):
        """`crossfade_applied_duration` has no stored twin either: it is what
        the running go-librespot read, which only the source knows. Read from
        the stored crossfade, it would hide "restart to apply" on every reopen
        of the settings page."""
        stored = self._stored()
        stored["spotify"]["crossfade_duration"] = 6000

        assert self._client(stored).get("/api/settings/bulk").json()["spotify_settings"][
            "crossfade_applied_duration"
        ] is None
        spotify = Mock(crossfade_applied_duration=0, normalization_applied=True)
        assert self._client(stored, spotify).get("/api/settings/bulk").json()["spotify_settings"][
            "crossfade_applied_duration"
        ] == spotify.crossfade_applied_duration

    def test_bulk_reads_the_applied_normalization_off_the_spotify_source(self):
        """`spotify_applied` is the crossfade's twin: the switch the running
        go-librespot read, which only the source knows. Read from the stored
        switch, it would hide "restart to apply" on every reopen of the page."""
        stored = self._stored()
        stored["audio"]["normalization"]["spotify"] = False

        assert self._client(stored).get("/api/settings/bulk").json()["audio_normalization"][
            "spotify_applied"
        ] is None
        spotify = Mock(crossfade_applied_duration=0, normalization_applied=True)
        served = self._client(stored, spotify).get("/api/settings/bulk").json()["audio_normalization"]
        assert served["spotify_applied"] == spotify.normalization_applied
        assert served["spotify"] == stored["audio"]["normalization"]["spotify"]

    def test_bulk_fails_loud_on_a_section_the_validator_stopped_emitting(self):
        """The designed behaviour, and the reason no fallback may be added here:
        a missing section must reach the operator as an error, not as a default
        rendered like a stored value. `test_bulk_route_restates_no_default` keeps
        the fallbacks out; this keeps the consequence honest."""
        stored = self._stored()
        del stored["mac"]

        with pytest.raises(KeyError):
            self._client(stored).get("/api/settings/bulk")


class TestMacLink:
    """The Mac panel's two reads beside PUT /mac-roc: what it may offer, and
    the analysis that proposes both halves of the link."""

    def _client(self, calibration=None):
        calibration = calibration or Mock()
        settings = Mock()
        settings.set_setting = AsyncMock(return_value=True)
        settings.get_setting = AsyncMock(return_value=dict(MAC_ROC_BODY))
        app = FastAPI()
        app.include_router(
            create_settings_router(
                volume_service=Mock(),
                state_machine=Mock(broadcast=AsyncMock(), restart_source_if_active=AsyncMock(return_value=None)),
                screen_controller=Mock(),
                systemd_manager=Mock(probe_active=AsyncMock(return_value=False)),
                routing_service=Mock(), hardware_service=Mock(), settings_service=settings,
                multiroom_equalizer_service=Mock(), mac_link_calibration=calibration,
            ),
            prefix="/api/settings",
        )
        return TestClient(app)

    def test_every_capability_bound_is_the_one_the_put_enforces(self):
        """The panel draws its sliders from these; a bound wider than the PUT's
        is a value the user can pick and never apply."""
        client = self._client()
        caps = client.get("/api/settings/mac-roc/capabilities").json()
        assert caps["status"] == "success"

        with patch("backend.api.settings.MacEnv.regenerate", new=AsyncMock()):
            for key, caps_key in (("target_latency_ms", "target_latency_ms"),
                                  ("fec_block_source", "fec_block_source"),
                                  ("fec_block_repair", "fec_block_repair")):
                bounds = caps[caps_key]
                for inside in (bounds["min"], bounds["max"]):
                    assert client.put("/api/settings/mac-roc", json={**MAC_ROC_BODY, key: inside}).status_code == 200
                for outside in (bounds["min"] - 1, bounds["max"] + 1):
                    assert client.put("/api/settings/mac-roc", json={**MAC_ROC_BODY, key: outside}).status_code == 422
            for key, caps_key in (("latency_profile", "latency_profiles"),
                                  ("frame_length_ms", "frame_lengths"),
                                  ("packet_length_ms", "packet_lengths")):
                assert len(caps[caps_key]) >= 3, caps_key
                for value in caps[caps_key]:
                    assert client.put("/api/settings/mac-roc", json={**MAC_ROC_BODY, key: value}).status_code == 200

    def test_the_defaults_reset_stages_are_a_link_the_put_accepts(self):
        """The Mac panel's Reset stages these whole and Apply sends them as they
        are: a default the PUT refuses is a Reset that ends on a 422."""
        client = self._client()
        defaults = client.get("/api/settings/mac-roc/capabilities").json()["defaults"]
        assert set(defaults) == set(MAC_ROC_BODY)

        with patch("backend.api.settings.MacEnv.regenerate", new=AsyncMock()):
            assert client.put("/api/settings/mac-roc", json=defaults).status_code == 200

    def test_a_put_without_the_senders_half_is_refused_not_defaulted(self):
        """Defaulted, the four missing keys would reset the Mac's roc-vad device
        to factory values behind the back of whoever sent the other three."""
        pi_half = {k: MAC_ROC_BODY[k] for k in ("target_latency_ms", "latency_profile", "frame_length_ms")}
        assert self._client().put("/api/settings/mac-roc", json=pi_half).status_code == 422

    def test_the_analysis_answers_409_while_running(self):
        busy = Mock(start=Mock(return_value=False))
        assert self._client(busy).post("/api/settings/mac-roc/calibration").status_code == 409

        idle = Mock(start=Mock(return_value=True))
        response = self._client(idle).post("/api/settings/mac-roc/calibration")
        assert response.json()["status"] == "success"
        idle.start.assert_called_once_with()

    def test_the_refetch_carries_the_run_the_proposal_and_the_progress(self):
        """Progress and result are WS deltas, never replayed: a tab backgrounded
        across the minute of measuring reads them back from here."""
        result = {"config": dict(MAC_ROC_BODY)}
        calibration = Mock(running=True, last_result=result,
                           progress={"expected_seconds": 62, "elapsed_seconds": 10.0})
        body = self._client(calibration).get("/api/settings/mac-roc/calibration").json()
        assert body == {"status": "success", "running": True, "result": result,
                        "expected_seconds": 62, "elapsed_seconds": 10.0}

    def test_forgetting_reaches_the_service(self):
        calibration = Mock()
        assert self._client(calibration).delete("/api/settings/mac-roc/calibration").json() == {"status": "success"}
        calibration.forget.assert_called_once_with()


class TestEventsCarryTheStoredValue:
    """Every `settings/*_changed` event is what settings.json holds once the write
    has landed, never what the request asked for.

    settingsStore applies the deltas it receives and refetches only on a WS
    reconnect, so an event that disagrees with the file leaves every screen on a
    value the unit does not hold. The validator rewrites across keys (it clamps
    the startup volume into the limits, forces a source tile into the dock), and
    two PUTs on one section can overlap; both were measured to leave the last
    event off the stored value. The service is the real one on a temporary file,
    so the validator runs; each assertion compares against a fresh read of it.
    """

    @pytest.fixture
    async def world(self, tmp_path):
        settings = SettingsService()
        settings.settings_file = str(tmp_path / "settings.json")
        await settings.initialize()

        state_machine = Mock()
        state_machine.broadcast = AsyncMock()
        state_machine.get_source = Mock(return_value=None)

        volume = Mock()
        volume.reload_volume_limits = AsyncMock(return_value=True)
        volume.reload_config = AsyncMock(return_value=True)

        app = FastAPI()
        app.include_router(
            create_settings_router(
                volume_service=volume,
                state_machine=state_machine,
                screen_controller=Mock(reload_timeout_config=AsyncMock(return_value=True)),
                systemd_manager=Mock(),
                routing_service=Mock(),
                hardware_service=Mock(),
                settings_service=settings,
                multiroom_equalizer_service=Mock(),
                mac_link_calibration=Mock(),
            ),
            prefix="/api/settings",
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://milo") as http:
            yield SimpleNamespace(http=http, settings=settings, state_machine=state_machine)

    @staticmethod
    def _sent(world, event_type):
        return [
            c.args[0] for c in world.state_machine.broadcast.await_args_list
            if c.args[0].TYPE == event_type
        ]

    async def test_narrowing_the_limits_below_the_startup_volume_broadcasts_the_clamped_startup(self, world):
        """The validator moves the startup volume into the new limits; announced
        only as `volume_limits_changed`, every screen kept showing the old
        startup level while the unit would boot 25 dB louder."""
        assert await world.settings.set_setting("volume.startup_volume_db", -45.0)

        response = await world.http.put(
            "/api/settings/volume-limits", json={"min_db": -20.0, "max_db": 0.0}
        )

        assert response.status_code == 200
        stored = await world.settings.get_setting("volume")
        assert stored["startup_volume_db"] != -45.0, "the validator did not clamp; the case is moot"
        startups = self._sent(world, "volume_startup_changed")
        assert [e.config.model_dump() for e in startups] == [{
            "startup_volume_db": stored["startup_volume_db"],
            "restore_last_volume": stored["restore_last_volume"],
        }]
        limits = self._sent(world, "volume_limits_changed")[-1].limits
        assert (limits.min_db, limits.max_db) == (stored["limit_min_db"], stored["limit_max_db"])

    async def test_limits_that_leave_the_startup_volume_alone_announce_only_the_limits(self, world):
        """The companion event goes out only when the stored startup moved, so a
        screen editing it is not handed back a value for nothing."""
        response = await world.http.put(
            "/api/settings/volume-limits", json={"min_db": -79.0, "max_db": -20.0}
        )

        assert response.status_code == 200
        assert self._sent(world, "volume_startup_changed") == []
        assert len(self._sent(world, "volume_limits_changed")) == 1

    async def test_a_startup_write_outside_the_limits_broadcasts_the_stored_value(self, world):
        """The request model cannot know the limits, so the validator clamps the
        startup volume; the event must carry where it landed."""
        assert await world.settings.set_settings(
            {"volume.limit_min_db": -80.0, "volume.limit_max_db": -40.0}
        )

        response = await world.http.put(
            "/api/settings/volume-startup",
            json={"startup_volume_db": -30.0, "restore_last_volume": False},
        )

        assert response.status_code == 200
        stored = await world.settings.get_setting("volume")
        assert stored["startup_volume_db"] != -30.0, "the validator did not clamp; the case is moot"
        event = self._sent(world, "volume_startup_changed")[-1]
        assert event.config.startup_volume_db == stored["startup_volume_db"]
        assert response.json()["config"]["startup_volume_db"] == stored["startup_volume_db"]

    async def test_color_filter_event_carries_the_stored_value_of_the_other_field(self, world):
        """Each partial PUT used to fill the half it did not carry from the cache
        read before its own write: two of them in flight together each announced
        the other's half as it was before, and the last screen update named a
        filter settings.json does not hold."""
        await asyncio.gather(
            world.http.put("/api/settings/screen-color-filter", json={"enabled": True}),
            world.http.put("/api/settings/screen-color-filter", json={"warmth": 70}),
        )

        screen = await world.settings.get_setting("screen")
        assert (screen["color_filter_enabled"], screen["color_filter_warmth"]) == (True, 70)
        last = self._sent(world, "screen_color_filter_changed")[-1]
        assert last.config.model_dump() == {"enabled": True, "warmth": 70}

    async def test_the_screen_timeout_switch_is_derived_from_the_stored_seconds(self, world):
        """/bulk computes the switch from the seconds (0 means never); the event
        took it from the request, so the two could name different states."""
        response = await world.http.put(
            "/api/settings/screen-timeout",
            json={"screen_timeout_enabled": False, "screen_timeout_seconds": 30},
        )

        assert response.status_code == 200
        seconds = await world.settings.get_setting("screen.timeout_seconds")
        event = self._sent(world, "screen_timeout_changed")[-1]
        assert event.config.model_dump() == {
            "screen_timeout_enabled": True, "screen_timeout_seconds": seconds,
        }

    async def test_overlapping_spotify_settings_puts_broadcast_the_stored_value_last(self, world):
        """The first PUT restarts go-librespot (seconds), and its event went out
        after a second PUT had written and announced the opposite value: every
        screen ended on the first request's value, the file on the second's."""
        reloading, release = asyncio.Event(), asyncio.Event()

        async def on_changed(_apply_now):
            if not reloading.is_set():
                reloading.set()
                await release.wait()
            return True

        source = Mock(on_spotify_settings_changed=AsyncMock(side_effect=on_changed),
                      crossfade_applied_duration=0)
        world.state_machine.get_source = Mock(return_value=source)

        first = asyncio.create_task(world.http.put("/api/settings/spotify-settings", json={
            "crossfade_duration": 0, "allow_app_volume": True, "apply_now": True,
        }))
        await reloading.wait()
        second = asyncio.create_task(world.http.put("/api/settings/spotify-settings", json={
            "crossfade_duration": 0, "allow_app_volume": False,
        }))
        # Unserialized, the second request runs to its broadcast while the first
        # is held; serialized, it waits on the section and this times out.
        await asyncio.wait({second}, timeout=0.5)
        release.set()
        first, second = await asyncio.gather(first, second)

        assert (first.status_code, second.status_code) == (200, 200)
        stored = await world.settings.get_setting("spotify")
        last = self._sent(world, "spotify_settings_changed")[-1]
        assert last.config.model_dump() == SpotifySettingsConfig(
            **stored, crossfade_applied_duration=source.crossfade_applied_duration,
        ).model_dump()
        assert stored["allow_app_volume"] is False
