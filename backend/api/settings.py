# backend/api/settings.py
"""
Settings Routes – Version with app deactivation and process stopping
"""
from collections import defaultdict
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from typing import Any, Callable, Dict, Optional, TYPE_CHECKING, get_args
from backend.core.models.audio_state import AudioSource
from backend.api.middleware import client_address
from backend.api.programs import refuse_while_milo_updates
from backend.api.route_helpers import CONTRACTED, api_error_handler
from backend.api.responses import BulkSettingsResponse
from backend.config.constants import (
    AUDIO_SOURCE_APPS,
    DEFAULT_ROC_CONFIG,
    ROC_FEC_REPAIR_RANGE,
    ROC_FEC_SOURCE_RANGE,
    ROC_FRAME_LENGTHS,
    ROC_LATENCY_PROFILES,
    ROC_PACKET_LENGTHS,
    ROC_RECEIVER_KEYS,
    ROC_TARGET_LATENCY_RANGE,
)
from backend.api.models import (
    LanguageRequest,
    LogRetentionRequest,
    VolumeLimitsRequest,
    VolumeStartupRequest,
    VolumeStepsRequest,
    RotaryStepsRequest,
    BtRemoteStepsRequest,
    IrRemoteStepsRequest,
    DockAppsRequest,
    DockVolumeRequest,
    AudioNormalizationRequest,
    AudioResumeRequest,
    AudioStopRequest,
    ScreenTimeoutRequest,
    ScreenBrightnessRequest,
    ScreenAutoPlayerRequest,
    ScreenUiScaleRequest,
    ScreenColorFilterRequest,
    ScreenEdgeInsetRequest,
    ScreenThemeRequest,
    MacRocConfigRequest,
    RadioSettingsRequest,
    MusicLibrarySettingsRequest,
    QobuzSettingsRequest,
    SpotifySettingsRequest,
    HardwareConfigRequest,
)
from backend.core.models.ws_events import (
    AudioNormalizationChanged,
    AudioNormalizationConfig,
    AudioResumeChanged,
    AudioResumeConfig,
    AudioStopChanged,
    AudioStopConfig,
    BtRemoteStepsChanged,
    BtRemoteStepsConfig,
    DockAppsChanged,
    DockAppsConfig,
    DockVolumeChanged,
    DockVolumeConfig,
    IrRemoteStepsChanged,
    IrRemoteStepsConfig,
    LanguageChanged,
    LogRetentionChanged,
    LogRetentionConfig,
    MacRocChanged,
    MacRocConfig,
    RadioSettingsChanged,
    RadioSettingsConfig,
    MusicLibrarySettingsChanged,
    MusicLibrarySettingsConfig,
    QobuzSettingsChanged,
    QobuzSettingsConfig,
    SpotifySettingsChanged,
    SpotifySettingsConfig,
    RotaryStepsChanged,
    RotaryStepsConfig,
    ScreenBrightnessChanged,
    ScreenBrightnessConfig,
    ScreenColorFilterChanged,
    ScreenColorFilterConfig,
    ScreenEdgeInsetChanged,
    ScreenEdgeInsetConfig,
    ScreenAutoPlayerChanged,
    ScreenAutoPlayerConfig,
    ScreenThemeChanged,
    ScreenThemeConfig,
    ScreenTimeoutChanged,
    ScreenTimeoutConfig,
    ScreenUiScaleChanged,
    ScreenUiScaleConfig,
    SettingsEvent,
    VolumeLimitsChanged,
    VolumeLimitsConfig,
    VolumeStartupChanged,
    VolumeStartupConfig,
    VolumeStepsChanged,
    VolumeStepsConfig,
)
from backend.core.multiroom.routing import MacEnv
from backend.core.system.journal_retention import JournalRetentionError
import logging
import asyncio

if TYPE_CHECKING:
    from backend.core.installs import InstallService
    from backend.core.mac_link.calibration_service import MacLinkCalibrationService
    from backend.core.equalizer.multiroom_service import MultiroomEqualizerService
    from backend.core.multiroom.routing import AudioRoutingService
    from backend.core.settings import SettingsService
    from backend.core.state import AudioStateMachine
    from backend.core.system.journal_retention import JournalRetentionService
    from backend.core.systemd import SystemdServiceManager
    from backend.core.updates.update import UpdateService
    from backend.core.volume.service import VolumeService
    from backend.hardware.screen import ScreenController
    from backend.hardware.service import HardwareService


logger = logging.getLogger(__name__)

def create_settings_router(
    volume_service: "VolumeService",
    state_machine: "AudioStateMachine",
    screen_controller: "ScreenController",
    systemd_manager: "SystemdServiceManager",
    routing_service: "AudioRoutingService",
    hardware_service: "HardwareService",
    settings_service: "SettingsService",
    multiroom_equalizer_service: "MultiroomEqualizerService",
    mac_link_calibration: "MacLinkCalibrationService",
    update_service: Optional["UpdateService"] = None,
    journal_retention_service: Optional["JournalRetentionService"] = None,
    install_service: Optional["InstallService"] = None,
):
    """Settings router with proper app deactivation"""
    router = APIRouter()
    settings = settings_service
    # One lock per settings.json section: read, effects, write and broadcast run under it.
    section_locks: Dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    def _from_kiosk(request: Request) -> bool:
        """Whether a request comes from the Pi's own kiosk.

        The same frontend runs on the Pi's touchscreen and on remote browsers
        (milo.local from a Mac/iPhone). The kiosk loads http://localhost, so
        nginx names it as a loopback client. The address is
        `middleware.client_address`: uvicorn, trusting loopback alone
        (`backend/main.py`), has already resolved nginx's X-Forwarded-For into
        the peer, and X-Real-IP is believed from loopback only. uvicorn listens
        on 0.0.0.0, so a LAN device reaching :8000 directly is judged on its own
        address, whatever header it sends.
        """
        return client_address(request.scope) in ("127.0.0.1", "::1")

    async def _handle_setting_update(
        setter: Callable,
        section: str,
        build_event: Callable[[Any], SettingsEvent],
        reload_callback: Optional[Callable] = None,
        also_moved: Optional[Callable[[Any], Optional[SettingsEvent]]] = None,
    ) -> Dict[str, Any]:
        """Unified pattern for all settings routes – supports async setters.

        No payload validation happens here: the request models in
        `api/models.py` carry every bound and every cross-field rule, so a
        request that reaches a handler is already valid.

        The event is built by `build_event` from `section` as settings.json
        holds it once the write and the reload are done, never from the
        request: the validator rewrites across keys (it clamps the startup
        volume into the limits), and settingsStore applies the deltas it is
        sent. `also_moved` announces another event the same write moved, when
        it did. The section's lock holds write, reload and broadcast together,
        so two overlapping requests announce in the order they stored.
        """
        async with api_error_handler(f"Error updating setting ({section})", logger):
            async with section_locks[section]:
                setter_result = setter()
                if asyncio.iscoroutine(setter_result):
                    success = await setter_result
                else:
                    success = setter_result

                if not success:
                    raise HTTPException(status_code=500, detail="Failed to save")

                reload_success = True
                if reload_callback:
                    try:
                        reload_success = await reload_callback()
                    except Exception as e:
                        logger.error(f"reload_callback failed for {section}: {e}")
                        reload_success = False

                stored = await settings.get_setting(section)
                event = build_event(stored)
                # reload_success stays in the HTTP response only (useSettingsAPI reads
                # it there); the broadcast carries just the new config.
                await state_machine.broadcast(event)
                if also_moved and (moved := also_moved(stored)) is not None:
                    await state_machine.broadcast(moved)

                return {
                    "status": "success",
                    **event.model_dump(exclude={"source"}),
                    "reload_success": reload_success,
                }

    def _volume_startup_event(vol: Dict[str, Any]) -> VolumeStartupChanged:
        return VolumeStartupChanged(config=VolumeStartupConfig(
            startup_volume_db=vol['startup_volume_db'],
            restore_last_volume=vol['restore_last_volume'],
        ))

    def _spotify_crossfade_applied() -> Optional[int]:
        """The crossfade the running go-librespot read — the daemon's, never
        stored, so it is asked of the source (None with no source)."""
        source = state_machine.get_source(AudioSource.SPOTIFY)
        return source.crossfade_applied_duration if source else None

    def _spotify_normalization_applied() -> Optional[bool]:
        """The normalization switch the running go-librespot read — like the
        crossfade, the daemon's, asked of the source (None with no source)."""
        source = state_machine.get_source(AudioSource.SPOTIFY)
        return source.normalization_applied if source else None

    # Bulk settings (all categories in one response)
    @router.get("/bulk", response_model=BulkSettingsResponse, openapi_extra=CONTRACTED)
    async def get_bulk_settings():
        """Return all settings categories in a single response.

        A pure projection of the stored settings: every key below is guaranteed
        by `SettingsService._validate_and_merge`, which emits each declared
        section unconditionally, so there is no fallback here. There must never
        be one — a default restated at this layer can only ever disagree with
        the one `SettingsService.defaults` declares, and it would do so silently,
        in the direction of showing a stale default as if it were the stored
        value. `tests/architecture/test_settings_defaults.py` holds that.
        """
        all_settings = await settings.get_all_settings()

        vol = all_settings['volume']
        screen = all_settings['screen']
        mac = all_settings['mac']

        timeout_seconds = screen['timeout_seconds']

        return {
            "status": "success",
            "language": all_settings['language'],
            "volume_limits": {
                "min_db": vol['limit_min_db'],
                "max_db": vol['limit_max_db']
            },
            "volume_startup": {
                "startup_volume_db": vol['startup_volume_db'],
                "restore_last_volume": vol['restore_last_volume']
            },
            "volume_steps": {"step_interface_db": vol['step_interface_db']},
            "rotary_steps": {"step_rotary_db": vol['step_rotary_db']},
            "bt_remote_steps": {"step_bt_remote_db": vol['step_bt_remote_db']},
            "ir_remote_steps": {"step_ir_remote_db": vol['step_ir_remote_db']},
            "dock_apps": {"enabled_apps": all_settings['dock']['enabled_apps']},
            "dock_volume": all_settings['dock']['volume'],
            "audio_stop": {"auto_stop_delay": all_settings['audio']['auto_stop_delay']},
            "audio_resume": {"resume_window": all_settings['audio']['resume_window']},
            "audio_normalization": {
                **all_settings['audio']['normalization'],
                "spotify_applied": _spotify_normalization_applied(),
            },
            "screen_timeout": {
                "screen_timeout_enabled": timeout_seconds != 0,
                "screen_timeout_seconds": timeout_seconds
            },
            "screen_brightness": {"brightness_on": screen['brightness_on']},
            "screen_ui_scale": {"ui_scale": screen['ui_scale']},
            "screen_auto_player": {
                "auto_player_enabled": screen['auto_player_enabled'],
                "auto_player_delay_seconds": screen['auto_player_delay_seconds']
            },
            "screen_color_filter": {
                "enabled": screen['color_filter_enabled'],
                "warmth": screen['color_filter_warmth']
            },
            "screen_edge_inset": {"edge_inset_mm": screen['edge_inset_mm']},
            "screen_theme": {"theme": screen['theme']},
            "radio_settings": {"shazam_enabled": all_settings['radio']['shazam_enabled']},
            "music_library_settings": {
                "separate_storages": all_settings['music_library']['separate_storages']
            },
            "qobuz_settings": {"allow_app_volume": all_settings['qobuz']['allow_app_volume']},
            "spotify_settings": {
                "crossfade_duration": all_settings['spotify']['crossfade_duration'],
                "allow_app_volume": all_settings['spotify']['allow_app_volume'],
                "crossfade_applied_duration": _spotify_crossfade_applied(),
            },
            "log_retention": {"log_retention_days": all_settings['system']['log_retention_days']},
            "mac_roc": {
                "target_latency_ms": mac['target_latency_ms'],
                "latency_profile": mac['latency_profile'],
                "frame_length_ms": mac['frame_length_ms'],
                "packet_length_ms": mac['packet_length_ms'],
                "fec_block_source": mac['fec_block_source'],
                "fec_block_repair": mac['fec_block_repair'],
                "packet_interleaving": mac['packet_interleaving']
            }
        }

    # Language
    @router.get("/language")
    async def get_language():
        # No fallback: `_validate_and_merge` guarantees the key, exactly as
        # GET /bulk relies on for its 29 others.
        return {"status": "success", "language": await settings.get_setting('language')}

    @router.put("/language")
    async def set_language(payload: LanguageRequest):
        # Into kiosk.env too: a kiosk started while the backend never comes up
        # shows the rescue page, which has only Chromium's languages to go by.
        return await _handle_setting_update(
            setter=lambda: settings.set_setting('language', payload.language),
            section='language',
            build_event=lambda language: LanguageChanged(language=language),
            reload_callback=lambda: screen_controller.write_kiosk_env(language=payload.language),
        )

    # Volume limits (in dB)
    @router.put("/volume-limits")
    async def set_volume_limits(payload: VolumeLimitsRequest):
        # The validator clamps the startup volume into the new limits, so a
        # narrowing can move it: announced then, or every screen keeps the old one.
        startup_before: Dict[str, float] = {}

        async def setter():
            startup_before['db'] = await settings.get_setting('volume.startup_volume_db')
            return await settings.set_settings({
                'volume.limit_min_db': payload.min_db,
                'volume.limit_max_db': payload.max_db,
            })

        def startup_if_moved(vol):
            if vol['startup_volume_db'] == startup_before['db']:
                return None
            return _volume_startup_event(vol)

        return await _handle_setting_update(
            setter=setter,
            section='volume',
            build_event=lambda vol: VolumeLimitsChanged(limits=VolumeLimitsConfig(
                min_db=vol['limit_min_db'], max_db=vol['limit_max_db'],
            )),
            reload_callback=volume_service.reload_volume_limits,
            also_moved=startup_if_moved,
        )

    # Volume startup (in dB)
    @router.put("/volume-startup")
    async def set_volume_startup(payload: VolumeStartupRequest):
        return await _handle_setting_update(
            setter=lambda: settings.set_settings({
                'volume.startup_volume_db': payload.startup_volume_db,
                'volume.restore_last_volume': payload.restore_last_volume,
            }),
            section='volume',
            build_event=_volume_startup_event,
            reload_callback=volume_service.reload_config
        )

    # Volume steps (mobile, in dB)
    @router.put("/volume-steps")
    async def set_volume_steps(payload: VolumeStepsRequest):
        return await _handle_setting_update(
            setter=lambda: settings.set_setting('volume.step_interface_db', payload.step_interface_db),
            section='volume',
            build_event=lambda vol: VolumeStepsChanged(
                config=VolumeStepsConfig(step_interface_db=vol['step_interface_db'])
            ),
        )

    # Rotary steps (in dB)
    @router.put("/rotary-steps")
    async def set_rotary_steps(payload: RotaryStepsRequest):
        return await _handle_setting_update(
            setter=lambda: settings.set_setting('volume.step_rotary_db', payload.step_rotary_db),
            section='volume',
            build_event=lambda vol: RotaryStepsChanged(
                config=RotaryStepsConfig(step_rotary_db=vol['step_rotary_db'])
            ),
            reload_callback=volume_service.reload_config
        )

    # BT remote steps (in dB)
    @router.put("/bt-remote-steps")
    async def set_bt_remote_steps(payload: BtRemoteStepsRequest):
        return await _handle_setting_update(
            setter=lambda: settings.set_setting('volume.step_bt_remote_db', payload.step_bt_remote_db),
            section='volume',
            build_event=lambda vol: BtRemoteStepsChanged(
                config=BtRemoteStepsConfig(step_bt_remote_db=vol['step_bt_remote_db'])
            ),
            reload_callback=volume_service.reload_config
        )

    # IR remote steps (in dB)
    @router.put("/ir-remote-steps")
    async def set_ir_remote_steps(payload: IrRemoteStepsRequest):
        return await _handle_setting_update(
            setter=lambda: settings.set_setting('volume.step_ir_remote_db', payload.step_ir_remote_db),
            section='volume',
            build_event=lambda vol: IrRemoteStepsChanged(
                config=IrRemoteStepsConfig(step_ir_remote_db=vol['step_ir_remote_db'])
            ),
            reload_callback=volume_service.reload_config
        )

    # Dock apps – VERSION WITH PROCESS DEACTIVATION
    @router.put("/dock-apps")
    async def set_dock_apps(payload: DockAppsRequest):
        """
        Update the enabled apps in the dock.
        If an app is disabled, stop the associated processes.
        If an app is enabled, start the associated processes (multiroom/equalizer).

        Fail-fast, and the tile list follows step by step: each operation that
        succeeds persists dock.enabled_apps as it stands at that point, so an
        error mid-batch leaves the list describing exactly the effects that were
        applied. Not a transaction — nothing is compensated, because a rollback
        would mean re-entering the audio path from an error handler — but no
        longer a dock showing a tile for a function that was just switched off.

        Serialized: a request that overlaps a switch still in flight waits for
        it to commit, then computes its diff against the stored list.
        """
        async with api_error_handler("Unexpected error in dock-apps update", logger):
            async with section_locks["dock"]:
                enabled_apps = payload.enabled_apps
                # Validation done by Pydantic

                old_settings = await settings.load_settings()
                old_enabled_apps = old_settings["dock"]["enabled_apps"]

                # Volume is never switched off here: the validator keeps it
                # placed, so a list without it is no request to remove it.
                disabled_apps = set(old_enabled_apps) - set(enabled_apps) - {'volume'}
                enabled_apps_new = set(enabled_apps) - set(old_enabled_apps)

                if not disabled_apps and not enabled_apps_new:
                    # No change, just save
                    success = await settings.set_setting("dock.enabled_apps", enabled_apps)
                    if success:
                        stored = await settings.get_setting("dock.enabled_apps")
                        await state_machine.broadcast(DockAppsChanged(
                            config=DockAppsConfig(enabled_apps=stored)
                        ))
                        return {"status": "success", "config": {"enabled_apps": stored}}
                    else:
                        raise HTTPException(status_code=500, detail="Failed to save settings")

                # Operations log for debugging
                operations_log = []

                # `applied` is the tile list as it stands after each effect that
                # succeeded; `persisted` is what settings.json actually holds, which
                # only commit_applied() may advance — read back, because the
                # validator completes a list left with no audio source.
                applied = list(old_enabled_apps)
                persisted = list(old_enabled_apps)

                async def commit_applied():
                    if not await settings.set_setting("dock.enabled_apps", list(applied)):
                        raise ValueError("Failed to save settings")
                    persisted[:] = await settings.get_setting("dock.enabled_apps")

                try:
                    # === HANDLE DISABLES ===
                    for app in disabled_apps:
                        logger.info(f"Processing disable for app: {app}")

                        # === AUDIO SOURCES ===
                        if app in AUDIO_SOURCE_APPS:
                            # Left for none when it is the active one, its unit
                            # stopped otherwise — which of the two decided under
                            # the transition lock (`retire_source`), so a
                            # selection in flight is never stopped under it.
                            # Bluetooth's writer, bluealsa-aplay, is BindsTo=
                            # its unit and stops with it.
                            operations_log.append(f"Taking {app} out of play")
                            if not await state_machine.retire_source(AudioSource(app), systemd_manager):
                                raise ValueError(f"Failed to take {app} out of play")

                            # The catalog outlives the player, so stopping the source
                            # left it running. Not awaited: see set_catalog_running.
                            if app == AudioSource.MUSIC_LIBRARY.value:
                                operations_log.append("Stopping the music library catalog")
                                state_machine.get_source(AudioSource.MUSIC_LIBRARY).set_catalog_running(False)

                        # === MULTIROOM ===
                        elif app == 'multiroom':
                            # set_multiroom_enabled owns the full transition: source restart
                            # (the source active once it holds the lock), snapcast stop,
                            # settings + routing.env writes, and broadcast.
                            operations_log.append("Disabling multiroom routing and switching to direct mode")
                            logger.info("Disabling multiroom routing")
                            success = await routing_service.set_multiroom_enabled(False)
                            if not success:
                                raise ValueError("Failed to disable multiroom routing")

                        # === EQUALIZER ===
                        elif app == 'equalizer':
                            # Get the active source for logging
                            active_source = state_machine.system_state.active_source

                            operations_log.append("Disabling equalizer effects")
                            logger.info(f"Disabling equalizer effects for active source: {active_source.value}")
                            success = await multiroom_equalizer_service.set_local_equalizer_effects_enabled(False)
                            if not success:
                                raise ValueError("Failed to disable equalizer effects")

                        applied.remove(app)
                        await commit_applied()

                    # === HANDLE ENABLES ===
                    for app in enabled_apps_new:
                        logger.info(f"Processing enable for app: {app}")

                        # === AUDIO SOURCES: DO NOTHING ===
                        # Except the music library's catalog, which is not a player:
                        # it serves the settings screen and indexes USB keys.
                        if app == AudioSource.MUSIC_LIBRARY.value:
                            operations_log.append("Starting the music library catalog")
                            state_machine.get_source(AudioSource.MUSIC_LIBRARY).set_catalog_running(True)
                        # And Tidal's runtime, which the image does not carry:
                        # fetched now if missing, so the first selection finds it.
                        elif app == AudioSource.TIDAL.value:
                            operations_log.append("Preparing the Tidal Connect runtime")
                            state_machine.get_source(AudioSource.TIDAL).runtime.prepare()
                        elif app in AUDIO_SOURCE_APPS:
                            operations_log.append(f"App {app} enabled (no service start needed)")
                            logger.info(f"App {app} enabled in dock (services will start on source change)")
                        # A component the image does not carry is queued now,
                        # so the first selection finds it (core/installs/).
                        # Not awaited: the Dock's answer waits for no download.
                        if app in AUDIO_SOURCE_APPS and install_service is not None:
                            install_service.want([app])

                        # === MULTIROOM ===
                        elif app == 'multiroom':
                            # set_multiroom_enabled owns the full transition: source restart
                            # (the source active once it holds the lock), snapcast start,
                            # settings + routing.env writes, and broadcast.
                            operations_log.append("Enabling multiroom routing and switching to multiroom mode")
                            logger.info("Enabling multiroom routing")
                            success = await routing_service.set_multiroom_enabled(True)
                            if not success:
                                raise ValueError("Failed to enable multiroom routing")

                        # === EQUALIZER ===
                        elif app == 'equalizer':
                            # Get the active source for logging
                            active_source = state_machine.system_state.active_source

                            operations_log.append("Enabling equalizer effects")
                            logger.info(f"Enabling equalizer effects for active source: {active_source.value}")
                            success = await multiroom_equalizer_service.set_local_equalizer_effects_enabled(True)
                            if not success:
                                raise ValueError("Failed to enable equalizer effects")

                        # Placed where the payload wants it, so the intermediate
                        # list is already in the requested order.
                        applied.insert(min(enabled_apps.index(app), len(applied)), app)
                        await commit_applied()

                    # The step-by-step writes carry the membership; this last one
                    # also carries the order, which the payload may have changed.
                    operations_log.append("Saving new settings")
                    logger.info("All operations successful, saving settings")
                    success = await settings.set_setting("dock.enabled_apps", enabled_apps)
                    if not success:
                        raise ValueError("Failed to save settings")

                    stored = await settings.get_setting("dock.enabled_apps")
                    await state_machine.broadcast(DockAppsChanged(
                        config=DockAppsConfig(enabled_apps=stored)
                    ))

                    return {
                        "status": "success",
                        "config": {"enabled_apps": stored},
                        "operations": operations_log
                    }

                except Exception as e:
                    # Stop here: nothing is compensated and operations_log is
                    # diagnostic text, never replayed. The effects that ran are
                    # already persisted — including the tile list — so all that is
                    # left is to tell the consumers which dock they are looking at —
                    # even when nothing landed: the sender already moved its tile.
                    logger.error(f"Error during dock-apps update: {e}")
                    logger.error(f"Operations completed before error: {operations_log}")

                    await state_machine.broadcast(DockAppsChanged(
                        config=DockAppsConfig(enabled_apps=list(persisted))
                    ))

                    raise HTTPException(
                        status_code=500,
                        detail={
                            "message": f"Failed to update apps: {str(e)}",
                            "operations_log": operations_log
                        }
                    )

    # Where the dock offers the volume control
    @router.put("/dock-volume")
    async def set_dock_volume(payload: DockVolumeRequest):
        return await _handle_setting_update(
            setter=lambda: settings.set_setting('dock.volume', payload.model_dump()),
            section='dock',
            build_event=lambda dock: DockVolumeChanged(config=DockVolumeConfig(**dock['volume'])),
        )

    # Global audio auto-stop (applies to every eligible source)
    @router.put("/audio-stop")
    async def set_audio_stop(payload: AudioStopRequest):
        delay = payload.auto_stop_delay

        return await _handle_setting_update(
            setter=lambda: settings.set_setting('audio.auto_stop_delay', delay),
            section='audio',
            build_event=lambda audio: AudioStopChanged(
                config=AudioStopConfig(auto_stop_delay=audio['auto_stop_delay'])
            ),
            reload_callback=state_machine.reload_auto_stop_for_all_sources
        )

    # How long a source left with something to resume keeps it. Read by each
    # source when it is selected again, so nothing live needs reloading.
    @router.put("/audio-resume")
    async def set_audio_resume(payload: AudioResumeRequest):
        window = payload.resume_window

        return await _handle_setting_update(
            setter=lambda: settings.set_setting('audio.resume_window', window),
            section='audio',
            build_event=lambda audio: AudioResumeChanged(
                config=AudioResumeConfig(resume_window=audio['resume_window'])
            ),
        )

    # Which sources have their loudness evened out. An mpv source's switch is
    # applied to the mpv it runs now, and read again by every load after;
    # Spotify's is written into go-librespot's config.yml, which the daemon
    # reads at its next start — or now, through the same path as the
    # crossfade, when the page's "restart to apply" sends `apply_now`.
    @router.put("/audio-normalization")
    async def set_audio_normalization(payload: AudioNormalizationRequest):
        async def reapply() -> bool:
            # Every source the setting names, started or not: an mpv source
            # that is not has no mpv and applies it at its next load.
            applied = True
            for source_id in await settings.get_setting('audio.normalization'):
                source = state_machine.get_source(AudioSource(source_id))
                if source is None:
                    continue
                if source_id == AudioSource.SPOTIFY.value:
                    took = await source.on_spotify_settings_changed(payload.apply_now)
                else:
                    took = await source.reload_normalization()
                if not took:
                    applied = False
            return applied

        # Built after the reload, so an apply_now carries the switch the
        # restarted daemon read.
        return await _handle_setting_update(
            setter=lambda: settings.set_setting(
                'audio.normalization', payload.model_dump(exclude={"apply_now"}),
            ),
            section='audio',
            build_event=lambda audio: AudioNormalizationChanged(
                config=AudioNormalizationConfig(
                    **audio['normalization'], spotify_applied=_spotify_normalization_applied(),
                )
            ),
            reload_callback=reapply,
        )

    # Screen timeout
    @router.put("/screen-timeout")
    async def set_screen_timeout(payload: ScreenTimeoutRequest):
        return await _handle_setting_update(
            setter=lambda: settings.set_setting('screen.timeout_seconds', payload.screen_timeout_seconds),
            section='screen',
            # Derived as /bulk derives it: 0 seconds is the switch off.
            build_event=lambda screen: ScreenTimeoutChanged(config=ScreenTimeoutConfig(
                screen_timeout_enabled=screen['timeout_seconds'] != 0,
                screen_timeout_seconds=screen['timeout_seconds'],
            )),
            reload_callback=screen_controller.reload_timeout_config
        )

    # Screen brightness
    @router.put("/screen-brightness")
    async def set_screen_brightness(payload: ScreenBrightnessRequest):
        return await _handle_setting_update(
            setter=lambda: settings.set_setting('screen.brightness_on', payload.brightness_on),
            section='screen',
            build_event=lambda screen: ScreenBrightnessChanged(
                config=ScreenBrightnessConfig(brightness_on=screen['brightness_on'])
            ),
            reload_callback=screen_controller.reload_timeout_config
        )

    @router.post("/screen-brightness/apply")
    async def apply_brightness_instantly(payload: ScreenBrightnessRequest):
        """Instant brightness application + restart timeout"""
        async with api_error_handler("Error applying brightness", logger):
            if not await screen_controller.apply_screen_config(payload.brightness_on):
                logger.error(f"Screen did not take brightness {payload.brightness_on}")
                raise HTTPException(status_code=502, detail="Screen did not apply the brightness")
            return {
                "status": "success",
                "brightness_applied": payload.brightness_on,
                "screen_type": screen_controller.screen_type,
                "timeout_restarted": True,
            }

    # Screen auto player
    @router.put("/screen-auto-player")
    async def set_screen_auto_player(payload: ScreenAutoPlayerRequest):
        def setter():
            updates = {}
            if payload.auto_player_enabled is not None:
                updates['screen.auto_player_enabled'] = payload.auto_player_enabled
            if payload.auto_player_delay_seconds is not None:
                updates['screen.auto_player_delay_seconds'] = payload.auto_player_delay_seconds
            return settings.set_settings(updates)

        return await _handle_setting_update(
            setter=setter,
            section='screen',
            build_event=lambda screen: ScreenAutoPlayerChanged(config=ScreenAutoPlayerConfig(
                auto_player_enabled=screen['auto_player_enabled'],
                auto_player_delay_seconds=screen['auto_player_delay_seconds'],
            )),
        )

    # Screen UI scale
    @router.put("/screen-ui-scale")
    async def set_screen_ui_scale(
        payload: ScreenUiScaleRequest, request: Request, background_tasks: BackgroundTasks
    ):
        # Chromium reads its default page zoom at launch only: the kiosk restarts,
        # after the response so the kiosk asking is answered first — and, when
        # it asked, comes back on the Screen settings it asked from.
        response = await _handle_setting_update(
            setter=lambda: settings.set_setting('screen.ui_scale', payload.ui_scale),
            section='screen',
            build_event=lambda screen: ScreenUiScaleChanged(
                config=ScreenUiScaleConfig(ui_scale=screen['ui_scale'])
            ),
            reload_callback=lambda: screen_controller.write_kiosk_env(payload.ui_scale)
        )
        if response["reload_success"]:
            background_tasks.add_task(
                screen_controller.restart_kiosk, reopen_screen_settings=_from_kiosk(request)
            )
        return response

    @router.post("/kiosk-resume")
    async def resume_kiosk(request: Request):
        """What a freshly started kiosk returns to: the Screen settings, once,
        after a scale change made on it. A remote browser takes nothing, so it
        cannot consume the kiosk's answer."""
        reopen = _from_kiosk(request) and screen_controller.take_reopen_screen_settings()
        return {"status": "success", "reopen_screen_settings": reopen}

    # Screen warm color filter
    @router.put("/screen-color-filter")
    async def set_screen_color_filter(payload: ScreenColorFilterRequest):
        def setter():
            updates = {}
            if payload.enabled is not None:
                updates['screen.color_filter_enabled'] = payload.enabled
            if payload.warmth is not None:
                updates['screen.color_filter_warmth'] = payload.warmth
            return settings.set_settings(updates)

        return await _handle_setting_update(
            setter=setter,
            section='screen',
            build_event=lambda screen: ScreenColorFilterChanged(config=ScreenColorFilterConfig(
                enabled=screen['color_filter_enabled'],
                warmth=screen['color_filter_warmth'],
            )),
        )

    # The strip of the panel the kiosk's enclosure hides: applied by the page
    # live, so no kiosk restart
    @router.put("/screen-edge-inset")
    async def set_screen_edge_inset(payload: ScreenEdgeInsetRequest):
        return await _handle_setting_update(
            setter=lambda: settings.set_setting('screen.edge_inset_mm', payload.edge_inset_mm),
            section='screen',
            build_event=lambda screen: ScreenEdgeInsetChanged(
                config=ScreenEdgeInsetConfig(edge_inset_mm=screen['edge_inset_mm'])
            ),
        )

    # Kiosk theme
    @router.put("/screen-theme")
    async def set_screen_theme(payload: ScreenThemeRequest):
        return await _handle_setting_update(
            setter=lambda: settings.set_setting('screen.theme', payload.theme),
            section='screen',
            build_event=lambda screen: ScreenThemeChanged(config=ScreenThemeConfig(theme=screen['theme'])),
        )

    @router.post("/screen-activity")
    async def notify_screen_activity(request: Request):
        """Wake the physical screen on activity from the *local* Pi kiosk only.

        A remote interaction must not wake the Pi (see `_from_kiosk`), so
        non-kiosk requests are acknowledged but ignored.
        """
        async with api_error_handler("Error notifying screen activity", logger):
            if not _from_kiosk(request):
                return {"status": "success", "activity_time_reset": False}
            await screen_controller.on_touch_detected()
            return {"status": "success", "activity_time_reset": True}

    @router.get("/screen-sleep")
    async def get_screen_sleep():
        """Whether the panel is dark — the snapshot of `settings/screen_sleep_changed`,
        re-read on resync so a kiosk that missed the delta raises the right shield."""
        return {"status": "success", "sleeping": screen_controller.sleeping}

    # Hardware info
    @router.get("/hardware-info")
    async def get_hardware_info():
        """Retrieve hardware information (screen type, resolution, etc.)"""
        try:
            screen_info = hardware_service.get_screen_info()

            return {
                "status": "success",
                "hardware": {
                    "screen_type": screen_info["type"],
                    "screen_resolution": screen_info["resolution"],
                    "screen_color_correction": screen_info["color_correction"],
                    "screen_pixels_per_mm": screen_info["pixels_per_mm"]
                }
            }
        except Exception as e:
            logger.error(f"Error getting hardware info: {e}")
            return {
                "status": "error",
                "message": str(e),
                "hardware": {
                    "screen_type": "none",
                    "screen_resolution": {"width": None, "height": None},
                    "screen_color_correction": None,
                    "screen_pixels_per_mm": None
                }
            }

    # Hardware configuration (full config + registry options for dropdowns)
    @router.get("/hardware-config")
    async def get_hardware_config():
        """Retrieve full hardware config and available options for the Hardware settings page."""
        from backend.hardware.registry import AUDIO_CARDS, SCREENS, reserved_pins
        from backend.config.constants import SELECTABLE_GPIO_PINS
        async with api_error_handler("Error getting hardware config", logger):
            current = hardware_service.get_full_config()

            # Build dropdown options from registry. Each card carries the GPIOs
            # its overlay holds, which the page drops from gpio_pins for that
            # card and the PUT validator refuses. `none` is no choice: both
            # write routes refuse it.
            audio_options = [
                {
                    "value": card_id,
                    "label": card["label"],
                    "category": card["category"],
                    "reserved_pins": sorted(reserved_pins(card_id)),
                }
                for card_id, card in AUDIO_CARDS.items()
                if card_id != "none"
            ]
            screen_options = [
                {"value": screen_id, "label": screen["label"]}
                for screen_id, screen in SCREENS.items()
            ]
            # Selectable BCM GPIO pins — single source of truth shared with the
            # rotary/IR validators' bounds; the page filters it per card.
            gpio_pin_options = [
                {"value": pin, "label": f"GPIO {pin}"}
                for pin in SELECTABLE_GPIO_PINS
            ]

            return {
                "status": "success",
                "current": current,
                "options": {
                    "audio_cards": audio_options,
                    "screens": screen_options,
                    "gpio_pins": gpio_pin_options,
                    "power_button_supported": hardware_service.power_button_supported(),
                }
            }

    @router.put("/hardware-config")
    async def set_hardware_config(payload: HardwareConfigRequest, background_tasks: BackgroundTasks):
        """
        Save hardware config, apply to config.txt and the bootloader EEPROM, and reboot.

        Resolves full audio card properties from registry before saving,
        then runs the privileged milo-apply-hardware script within the request.
        A refused apply restores the previous hardware.json and answers 500 —
        config.txt is then the old one too, unless the helper failed after it
        staged the EEPROM or began rewriting config.txt. Only a successful
        apply reboots.
        """
        from backend.hardware.registry import SCREENS, audio_config

        # Before anything is written: config.txt and the EEPROM are staged for
        # the reboot this would trigger.
        refuse_while_milo_updates(update_service, "hardware change")
        async with api_error_handler("Error setting hardware config", logger):
            screen = SCREENS[payload.screen.type]

            config = {
                "audio": audio_config(payload.audio.id, payload.audio.volume_control),
                "screen": {
                    "type": payload.screen.type,
                    "resolution": screen["resolution"],
                },
                "rotary_encoder": {
                    "enabled": payload.rotary_encoder.enabled,
                    "clk_pin": payload.rotary_encoder.clk_pin,
                    "dt_pin": payload.rotary_encoder.dt_pin,
                    "sw_pin": payload.rotary_encoder.sw_pin,
                },
                "ir_remote": {
                    "enabled": payload.ir_remote.enabled,
                    "gpio_pin": payload.ir_remote.gpio_pin,
                },
                "power_button": {
                    "enabled": payload.power_button.enabled,
                    "led_gpio_pin": payload.power_button.led_gpio_pin,
                },
            }

            # The wizard's transaction too (`api/setup.py`): written, applied,
            # or the previous config put back and the refusal answered 500 by
            # the handler around this route.
            await hardware_service.replace_config(config)
            logger.info(f"Hardware config applied: audio={payload.audio.id}, screen={payload.screen.type}")

            # Only the reboot is deferred, so the response reaches the browser first.
            background_tasks.add_task(systemd_manager.power, "reboot", 1.0)

            return {"status": "rebooting"}

    # What the Mac panel may offer. Read here so the page never restates a bound
    # the validator enforces.
    @router.get("/mac-roc/capabilities")
    async def get_mac_roc_capabilities():
        return {
            "status": "success",
            "target_latency_ms": {"min": ROC_TARGET_LATENCY_RANGE[0], "max": ROC_TARGET_LATENCY_RANGE[1]},
            "latency_profiles": list(get_args(ROC_LATENCY_PROFILES)),
            "frame_lengths": list(get_args(ROC_FRAME_LENGTHS)),
            "packet_lengths": list(get_args(ROC_PACKET_LENGTHS)),
            "fec_block_source": {"min": ROC_FEC_SOURCE_RANGE[0], "max": ROC_FEC_SOURCE_RANGE[1]},
            "fec_block_repair": {"min": ROC_FEC_REPAIR_RANGE[0], "max": ROC_FEC_REPAIR_RANGE[1]},
            # What the panel's Reset stages, both halves of the link.
            "defaults": dict(DEFAULT_ROC_CONFIG),
        }

    # Mac ROC Streaming configuration
    @router.put("/mac-roc")
    async def set_mac_roc_config(payload: MacRocConfigRequest):
        """
        Update both halves of the Mac ROC link.

        This endpoint:
        1. Saves settings to settings.json
        2. Regenerates mac.env from the saved settings (does NOT touch routing.env)
        3. Restarts roc-recv through the Mac source, ONLY if Mac is the active source
        4. Broadcasts the whole link: Milo-Mac applies the sender half to its
           roc-vad device when it receives it

        `service_restarted` is False both for a receiver that was not playing and
        for one that refused to come back; no consumer distinguishes them, and the
        journal does.
        """
        async with api_error_handler("Error updating Mac ROC config", logger):
            mac_config = payload.model_dump()
            previous = await settings.get_setting('mac')
            success = await settings.set_setting('mac', mac_config)
            if not success:
                raise HTTPException(status_code=500, detail="Failed to save Mac ROC settings")

            async def write_env() -> None:
                await MacEnv.regenerate(mac_config)

            # roc-recv reads mac.env when it starts, so a Mac playing now is
            # carried across a restart by its source — RELEASE, the new env,
            # ACQUIRE, as a multiroom toggle does. The session then ends as a
            # reroute each Mac reattaches from; restarted behind the source's
            # back, the exit read as the daemon dying and raised an error banner
            # on every Apply. Only when Mac is the active source: `restart` on a
            # stopped unit starts it, and a receiver started while another
            # source played put a second stream into CamillaDSP with nothing in
            # the UI saying one was up. A receiver left stopped reads the new
            # values at its next start.
            # A change to the Mac's half alone leaves roc-recv's arguments as
            # they were: restarting it would cut the sound for nothing.
            if any(previous.get(key) != mac_config[key] for key in ROC_RECEIVER_KEYS):
                carried = await state_machine.restart_source_if_active(AudioSource.MAC, write_env)
            else:
                await write_env()
                carried = None
            if carried is None:
                logger.info("ROC settings stored; they apply when the receiver next starts")
            elif not carried:
                logger.warning("roc-recv did not come back on the new ROC settings")
            restart_success = bool(carried)

            # service_restarted stays in the HTTP response only.
            await state_machine.broadcast(MacRocChanged(config=MacRocConfig(**mac_config)))

            return {
                "status": "success",
                "config": mac_config,
                "service_restarted": restart_success
            }

    # === Mac link analysis ===

    @router.post("/mac-roc/calibration")
    async def start_mac_calibration():
        """Measure the Mac's link and propose both halves of its configuration.

        Answers as soon as the run starts; the proposal arrives over WS a minute
        later. The analysis never writes: the panel applies what it proposes
        through PUT /mac-roc, the one writer of this resource.
        """
        async with api_error_handler("Error starting the Mac link analysis", logger):
            if not mac_link_calibration.start():
                logger.warning("Mac link analysis requested while one is running")
                raise HTTPException(status_code=409, detail="An analysis is already running")
            return {"status": "success", "message": "Analysis started"}

    @router.get("/mac-roc/calibration")
    async def get_mac_calibration():
        """Whether an analysis is running, and the last proposal — the refetch
        for a tab that missed the WS deltas."""
        async with api_error_handler("Error reading the Mac link analysis", logger):
            return {
                "status": "success",
                "running": mac_link_calibration.running,
                "result": mac_link_calibration.last_result,
                **mac_link_calibration.progress,
            }

    @router.delete("/mac-roc/calibration")
    async def forget_mac_calibration():
        """Forget the last proposal, left unapplied. Idempotent; never stops a run."""
        async with api_error_handler("Error clearing the Mac link analysis", logger):
            mac_link_calibration.forget()
            return {"status": "success"}

    # How long the journal is kept on the SD card. Applied before it is stored:
    # a setting the helper did not take would name a retention journald does
    # not have.
    @router.put("/log-retention")
    async def set_log_retention(payload: LogRetentionRequest):
        days = payload.log_retention_days

        async def setter():
            if journal_retention_service is None:
                logger.error("Journal retention not applied: no service to apply it")
                raise HTTPException(status_code=503, detail="Journal retention service unavailable")
            try:
                await journal_retention_service.apply(days)
            except (OSError, JournalRetentionError) as e:
                logger.error("Journal retention of %d days not applied: %s", days, e)
                raise HTTPException(
                    status_code=500, detail=f"Failed to apply the journal retention: {e}"
                ) from e
            return await settings.set_setting('system.log_retention_days', days)

        return await _handle_setting_update(
            setter=setter,
            section='system',
            build_event=lambda system: LogRetentionChanged(config=LogRetentionConfig(**system)),
        )

    # Radio settings (Shazam recognition)
    @router.put("/radio-settings")
    async def set_radio_settings(payload: RadioSettingsRequest):
        radio_config = {
            'shazam_enabled': payload.shazam_enabled
        }

        async def apply_to_radio():
            try:
                source = state_machine.get_source(AudioSource.RADIO)
                if source:
                    return await source.on_shazam_setting_changed(payload.shazam_enabled)
                return True
            except Exception as e:
                logger.error(f"Error applying radio settings: {e}")
                return False

        return await _handle_setting_update(
            setter=lambda: settings.set_setting('radio', radio_config),
            section='radio',
            build_event=lambda radio: RadioSettingsChanged(config=RadioSettingsConfig(**radio)),
            reload_callback=apply_to_radio
        )

    # Music Library settings (one tab per storage space, or all merged)
    @router.put("/music-library-settings")
    async def set_music_library_settings(payload: MusicLibrarySettingsRequest):
        ml_config = {'separate_storages': payload.separate_storages}
        return await _handle_setting_update(
            setter=lambda: settings.set_setting('music_library', ml_config),
            section='music_library',
            build_event=lambda ml: MusicLibrarySettingsChanged(
                config=MusicLibrarySettingsConfig(**ml)
            ),
        )

    # Qobuz settings (allow the mobile app to control volume)
    @router.put("/qobuz-settings")
    async def set_qobuz_settings(payload: QobuzSettingsRequest):
        qobuz_config = {
            'allow_app_volume': payload.allow_app_volume
        }

        async def apply_to_qobuz():
            try:
                source = state_machine.get_source(AudioSource.QOBUZ)
                if source:
                    return await source.on_allow_app_volume_changed(payload.allow_app_volume)
                return True
            except Exception as e:
                logger.error(f"Error applying qobuz settings: {e}")
                return False

        return await _handle_setting_update(
            setter=lambda: settings.set_setting('qobuz', qobuz_config),
            section='qobuz',
            build_event=lambda qobuz: QobuzSettingsChanged(config=QobuzSettingsConfig(**qobuz)),
            reload_callback=apply_to_qobuz
        )

    # Spotify settings (crossfade + app volume, written into go-librespot's config)
    @router.put("/spotify-settings")
    async def set_spotify_settings(payload: SpotifySettingsRequest):
        spotify_config = {
            'crossfade_duration': payload.crossfade_duration,
            'allow_app_volume': payload.allow_app_volume
        }

        async def apply_to_spotify():
            source = state_machine.get_source(AudioSource.SPOTIFY)
            if not source:
                return False
            return await source.on_spotify_settings_changed(payload.apply_now)

        # Built after the reload, so an apply_now carries the crossfade the
        # restarted daemon read.
        return await _handle_setting_update(
            setter=lambda: settings.set_setting('spotify', spotify_config),
            section='spotify',
            build_event=lambda spotify: SpotifySettingsChanged(config=SpotifySettingsConfig(
                **spotify, crossfade_applied_duration=_spotify_crossfade_applied(),
            )),
            reload_callback=apply_to_spotify
        )

    return router
