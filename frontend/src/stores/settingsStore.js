// frontend/src/stores/settingsStore.js
import { defineStore } from 'pinia';
import { computed, ref } from 'vue';
import { logger } from '@/services/logger';
import { apiCall } from '@/services/apiCall';
import { ALL_AUDIO_SOURCES } from '@/constants/audioSources';
import { isKiosk } from '@/utils/kiosk';

// Non-source dock apps, in their default dock order; the full dock roster is
// sources + utilities. Held equal to the backend's UTILITY_DOCK_APPS by
// tests/architecture/dockUtilities.test.js.
const DOCK_UTILITY_APPS = ['equalizer', 'multiroom', 'lyrics', 'volume', 'settings'];

function buildDockAppsMap(enabledApps) {
  return Object.fromEntries(
    [...ALL_AUDIO_SOURCES, ...DOCK_UTILITY_APPS].map(app => [app, enabledApps.includes(app)])
  );
}

export const useSettingsStore = defineStore('settings', () => {
  // === SETUP WIZARD ===
  const setupCompleted = ref(null); // null = unknown, false = show wizard, true = normal UI
  const hotspotActive = ref(false); // true when first-boot hotspot is running
  // The unit lost its network: its recovery AP rose for want of a link and no
  // link came back since (the backend's `NetworkStatus.link_lost`), whether
  // the AP is up or down for a home-network try (`_retry_station`, backend
  // core/network/service.py). A link that drops without the AP rising (a boot
  // before its lease, a speaker adoption) is not lost.
  const linkLost = ref(false);
  // The "WiFi lost" banner. Before setup the wizard says what to do itself.
  const networkLost = computed(() => setupCompleted.value === true && linkLost.value === true);

  // === A WRITE REFUSED AFTER ITS SCREEN LEFT ===
  // The server's detail for a write a settings screen sent as it left — a
  // debounced one useSettingsAPI flushes on unmount, or one still in flight —
  // and the server refused. The screen that would have said it is gone, so
  // SettingsModal says it under whichever view it shows, until the next
  // navigation or the modal closes; a refusal landing after the modal closed
  // is said at its next opening (useLeftScreenRefusal).
  const leftScreenRefusal = ref(null);

  // === LOADING STATE ===
  const isLoading = ref(false);
  // Whether any bulk read has landed: until then every ref holds its default.
  const isLoaded = ref(false);

  // === LANGUAGE ===
  const language = ref('english');

  // === VOLUME (all values in dB) ===
  const volumeLimits = ref({
    min_db: -80.0,
    max_db: -20.0
  });

  const volumeStartup = ref({
    startup_volume_db: -45.0,
    restore_last_volume: true
  });

  const volumeSteps = ref({
    step_interface_db: 2.0,
    step_rotary_db: 2.0,
    step_bt_remote_db: 2.0,
    step_ir_remote_db: 2.0
  });

  // === DOCK APPS ===
  const dockApps = ref(
    Object.fromEntries([...ALL_AUDIO_SOURCES, ...DOCK_UTILITY_APPS].map(app => [app, true]))
  );

  // Where the dock offers the volume control, one switch per screen
  const dockVolume = ref({
    milo_screen: true,
    desktop_browser: true,
    phone_browser: true,
    ios_app: false
  });

  // Ordered lists of all audio sources and all features (enabled and disabled):
  // the server stores only the enabled ones, so a disabled app keeps its place here
  const sourceOrder = ref([...ALL_AUDIO_SOURCES]);
  const featureOrder = ref([...DOCK_UTILITY_APPS]);

  // === AUDIO PLAYBACK ===
  // Global behavior applied to every eligible audio source:
  // - auto_stop_delay: stop a paused (or silent) source after N seconds (0 = disabled)
  // - resume_window: how long a source left with something to resume keeps it,
  //   in seconds (0 = nothing kept past the departure)
  // Two categories on the wire (audio_stop, audio_resume), one panel here.
  const audioPlayback = ref({
    auto_stop_delay: 120.0,
    resume_window: 600.0
  });

  // Whether the loudness is evened out from one item to the next: {source:
  // bool}, one key per source that plays through mpv, plus spotify (written
  // into go-librespot's config). The settings page lists the keys /bulk sends
  // that name a source. go-librespot reads its switch once at start:
  // `spotify_applied` is the one the running daemon read (null while none
  // runs), and the page offers "restart to apply" while it differs.
  const audioNormalization = ref({
    radio: true,
    podcast: true,
    cd: false,
    music_library: false,
    spotify: true,
    spotify_applied: null
  });

  // === RADIO ===
  const radioSettings = ref({
    shazam_enabled: true
  });

  // === MUSIC LIBRARY ===
  // separate_storages=true → one tab per storage space in the library view;
  // false → every space merged into a single catalog.
  const musicLibrarySettings = ref({
    separate_storages: true
  });

  // === QOBUZ ===
  // allow_app_volume=false → qobuz-proxy stays at unity (CamillaDSP owns volume),
  // the Qobuz app slider is inert; true → the app slider controls qobuz volume.
  const qobuzSettings = ref({
    allow_app_volume: false
  });

  // === SPOTIFY ===
  // Crossfade between tracks in ms (0 = disabled), and whether the Spotify app's
  // slider scales the samples (false → unity, CamillaDSP owns volume).
  // go-librespot reads the crossfade once at start: `crossfade_applied_duration`
  // is the one the running daemon read (null while none runs), and the settings
  // view offers "restart to apply" while it differs from the stored one.
  const spotifySettings = ref({
    crossfade_duration: 0,
    allow_app_volume: false,
    crossfade_applied_duration: null
  });

  // === MAC ROC ===
  // Both halves of the link: roc-recv's three, then the four Milo-Mac applies
  // to its roc-vad sender.
  const macRocSettings = ref({
    target_latency_ms: 50,
    latency_profile: 'gradual',
    frame_length_ms: 4,
    packet_length_ms: 3,
    fec_block_source: 10,
    fec_block_repair: 5,
    packet_interleaving: false
  });

  // === BT REMOTE ===
  const btRemote = ref({
    enabled: false,
    connected: false,
    // Durable BlueZ bond — stays true while the remote sleeps/disconnects.
    // Drives the "Unpair" action (connected is too transient for that).
    paired: false,
    discovering: false,
    device_name: '',
    battery_percentage: null
  });

  // === IR REMOTE ===
  const irRemote = ref({
    available: true,
    enabled: false,
    paired: false,
    device_id: null,
    paired_at: null,
    listening: false,
    pairing_in_progress: false
  });

  // === SCREEN ===
  const isScreenSleeping = ref(false);
  // How long the panel takes to go dark (or to light up) from the last state
  // announced — the veil fades in (or out) over it. 0 for a snapshot, and for
  // a wake the kiosk decided itself: the panel is there already.
  const screenSleepFadeMs = ref(0);

  const screenTimeout = ref({
    screen_timeout_enabled: true,
    screen_timeout_seconds: 120
  });

  const screenBrightness = ref({
    brightness_on: 5
  });

  const screenAutoPlayer = ref({
    auto_player_enabled: true,
    auto_player_delay_seconds: 120
  });

  const screenUiScale = ref({
    ui_scale: 1.0
  });

  const screenColorFilter = ref({
    enabled: false,
    warmth: 50
  });

  // The strip of the panel the kiosk's enclosure hides (App.vue: --screen-inset).
  const screenEdgeInset = ref({
    edge_inset_mm: 0
  });

  // How long the server keeps its journal, in days (7, 15 or 30): Settings ›
  // System › Advanced, Troubleshooting. 15 until /bulk says otherwise (the
  // server's default).
  const logRetention = ref({
    log_retention_days: 15
  });

  // light | dark | auto — the theme of every browser showing Milō (useTheme).
  const screenTheme = ref({
    theme: 'auto'
  });

  // The tz database's point for the unit's timezone, which `auto` reads its
  // sunset from. Null coordinates (a zone with no city, e.g. UTC) = always day.
  const daylightLocation = ref({
    latitude: null,
    longitude: null
  });

  // === ACTIONS ===

  /**
   * Factory: creates a partial-merge updater for an object ref.
   * Usage: const updateFoo = makeUpdater(fooRef)
   */
  function makeUpdater(target) {
    return (config) => { target.value = { ...target.value, ...config }; };
  }

  /**
   * Assign a config ref only when its content actually changed. loadAllSettings
   * re-runs on every reconnect/tab-visible resync; a fresh object with identical
   * values would retrigger watchers (e.g. DockSettings watches sourceOrder and a
   * same-content reassign would reset an in-progress dock reorder).
   */
  function setIfChanged(target, value) {
    if (JSON.stringify(target.value) !== JSON.stringify(value)) {
      target.value = value;
    }
  }

  /**
   * Load all settings in parallel. Single-flight: concurrent callers share
   * the in-flight request and all await its completion.
   */
  let loadAllPromise = null;

  function loadAllSettings() {
    if (loadAllPromise) return loadAllPromise;
    loadAllPromise = doLoadAllSettings();
    return loadAllPromise;
  }

  async function doLoadAllSettings() {
    isLoading.value = true;
    try {
      const bulkResult = await apiCall.get('/api/settings/bulk', {
        category: 'settings',
        message: 'Error loading settings',
      });

      // BulkSettingsResponse declares every category as a required field, so a
      // 200 carries them all: no key needs a fallback, and restating one here
      // would be a second declaration of a default the backend owns.
      const d = bulkResult.ok ? bulkResult.data : null;
      if (d) {
        language.value = d.language;

        setIfChanged(volumeLimits, d.volume_limits);
        setIfChanged(volumeStartup, d.volume_startup);

        // The four step sizes are separate categories on the wire and one ref here.
        volumeSteps.value.step_interface_db = d.volume_steps.step_interface_db;
        volumeSteps.value.step_rotary_db = d.rotary_steps.step_rotary_db;
        volumeSteps.value.step_bt_remote_db = d.bt_remote_steps.step_bt_remote_db;
        volumeSteps.value.step_ir_remote_db = d.ir_remote_steps.step_ir_remote_db;

        const enabledApps = d.dock_apps.enabled_apps;
        setIfChanged(dockApps, buildDockAppsMap(enabledApps));
        syncDockOrders(enabledApps);
        setIfChanged(dockVolume, d.dock_volume);

        setIfChanged(audioPlayback, { ...d.audio_stop, ...d.audio_resume });
        setIfChanged(audioNormalization, d.audio_normalization);
        setIfChanged(screenTimeout, d.screen_timeout);
        setIfChanged(screenBrightness, d.screen_brightness);
        setIfChanged(screenAutoPlayer, d.screen_auto_player);

        setIfChanged(screenUiScale, d.screen_ui_scale);

        setIfChanged(screenColorFilter, d.screen_color_filter);
        setIfChanged(screenEdgeInset, d.screen_edge_inset);
        setIfChanged(screenTheme, d.screen_theme);
        setIfChanged(radioSettings, d.radio_settings);
        setIfChanged(musicLibrarySettings, d.music_library_settings);
        setIfChanged(qobuzSettings, d.qobuz_settings);
        setIfChanged(spotifySettings, d.spotify_settings);
        setIfChanged(macRocSettings, d.mac_roc);
        setIfChanged(logRetention, d.log_retention);
        isLoaded.value = true;
        logger.info('settings', 'All settings loaded successfully');
      }
      return d !== null;
    } finally {
      isLoading.value = false;
      loadAllPromise = null;
    }
  }

  /**
   * Update language
   */
  function updateLanguage(newLanguage) {
    language.value = newLanguage;
  }

  const updateVolumeLimits = makeUpdater(volumeLimits);
  const updateVolumeStartup = makeUpdater(volumeStartup);
  const updateVolumeSteps = makeUpdater(volumeSteps);

  /**
   * Update dock apps (from WebSocket or API response)
   */
  function updateDockApps(enabledApps) {
    dockApps.value = buildDockAppsMap(enabledApps);
    syncDockOrders(enabledApps);
  }

  /**
   * Take the server's order of the enabled apps into one ordered roster: the
   * enabled ones fill their own slots in the server's order, the disabled ones
   * stay where they were.
   */
  function syncOrder(order, enabledApps) {
    const fromServer = enabledApps.filter(a => order.value.includes(a));
    const enabledSet = new Set(fromServer);
    let i = 0;
    // setIfChanged: a same-content reassign would reset an in-progress dock
    // reorder (DockSettings watches both orders) on every resync
    setIfChanged(order, order.value.map(a => enabledSet.has(a) ? fromServer[i++] : a));
  }

  function syncDockOrders(enabledApps) {
    syncOrder(sourceOrder, enabledApps);
    syncOrder(featureOrder, enabledApps);
  }

  const updateDockVolume = makeUpdater(dockVolume);

  function updateSourceOrder(newOrder) {
    sourceOrder.value = [...newOrder];
  }

  function updateFeatureOrder(newOrder) {
    featureOrder.value = [...newOrder];
  }

  /**
   * Build the full enabled_apps array: the enabled audio sources in their
   * order, then the enabled features in theirs.
   */
  function buildEnabledAppsArray() {
    const orderedAudio = sourceOrder.value.filter(s => dockApps.value[s]);
    const orderedFeatures = featureOrder.value.filter(f => dockApps.value[f]);
    return [...orderedAudio, ...orderedFeatures];
  }

  const updateAudioPlayback = makeUpdater(audioPlayback);
  const updateAudioNormalization = makeUpdater(audioNormalization);

  // === BT REMOTE ACTIONS ===

  function updateBtRemoteConfig(config) {
    if (config.enabled !== undefined) btRemote.value.enabled = config.enabled;
  }

  function updateBtRemoteStatus(data) {
    const devices = data.connected_devices || [];
    const wasConnected = btRemote.value.connected;
    btRemote.value.connected = devices.length > 0;
    btRemote.value.device_name = devices[0]?.name || '';
    if (devices.length === 0) btRemote.value.battery_percentage = null;
    if (data.discovering !== undefined) btRemote.value.discovering = data.discovering;
    if (data.paired !== undefined) btRemote.value.paired = data.paired;
    // Fetch battery immediately when a device just connected
    if (!wasConnected && devices.length > 0) {
      fetchBtRemoteBattery();
    }
  }

  async function loadBtRemoteStatus() {
    const result = await apiCall.get('/api/bt-remote/status', {
      category: 'settings',
      message: 'Error loading BT remote status',
    });
    if (result.ok) {
      btRemote.value.enabled = result.data.enabled ?? false;
      updateBtRemoteStatus(result.data);
    }
    return result.ok;
  }

  async function toggleBtRemote(enabled, { errorRef } = {}) {
    const prev = { ...btRemote.value };
    btRemote.value.enabled = enabled;
    // Disabling keeps the BlueZ bond (only the explicit "unpair" removes it), so
    // `paired` persists across a toggle and is driven solely by the backend
    // status broadcast / unpairBtRemote().
    if (enabled) {
      btRemote.value.connected = false;
      btRemote.value.device_name = '';
      btRemote.value.discovering = true;
    }
    const result = await apiCall.patch('/api/bt-remote/config', { enabled }, {
      category: 'settings',
      message: 'Error toggling BT remote',
      errorRef,
    });
    if (!result.ok) {
      Object.assign(btRemote.value, prev);
    }
  }

  async function fetchBtRemoteBattery() {
    const result = await apiCall.get('/api/bt-remote/battery', {
      category: 'settings',
      message: 'Error fetching BT remote battery',
    });
    if (result.ok) {
      const devices = result.data.devices || [];
      btRemote.value.battery_percentage = devices[0]?.battery_percentage ?? null;
    }
  }

  async function discoverBtRemote({ errorRef } = {}) {
    btRemote.value.discovering = true;
    const result = await apiCall.post('/api/bt-remote/discover', null, {
      category: 'settings',
      message: 'Error discovering BT remote',
      errorRef,
    });
    if (!result.ok) {
      btRemote.value.discovering = false;
      return false;
    }
    return result.data.status;
  }

  async function unpairBtRemote({ errorRef } = {}) {
    const result = await apiCall.delete('/api/bt-remote/pairing', {
      category: 'settings',
      message: 'Error unpairing BT remote',
      errorRef,
    });
    if (result.ok) {
      // Backend also broadcasts the new status via WS, but clear optimistically
      // so the "Unpair" button hides immediately.
      btRemote.value.paired = false;
      btRemote.value.connected = false;
      btRemote.value.device_name = '';
      btRemote.value.battery_percentage = null;
    }
    return result.ok;
  }

  // === IR REMOTE ACTIONS ===

  function applyIrRemoteStatus(data) {
    if (data.available !== undefined) irRemote.value.available = data.available;
    if (data.enabled !== undefined) irRemote.value.enabled = data.enabled;
    if (data.paired !== undefined) irRemote.value.paired = data.paired;
    if (data.device_id !== undefined) irRemote.value.device_id = data.device_id;
    if (data.paired_at !== undefined) irRemote.value.paired_at = data.paired_at;
    if (data.listening !== undefined) irRemote.value.listening = data.listening;
    if (data.pairing_in_progress !== undefined) {
      irRemote.value.pairing_in_progress = data.pairing_in_progress;
    }
  }

  async function loadIrRemoteStatus() {
    const result = await apiCall.get('/api/ir-remote/status', {
      category: 'settings',
      message: 'Error loading IR remote status',
    });
    if (result.ok) {
      applyIrRemoteStatus(result.data);
    }
    return result.ok;
  }

  async function toggleIrRemote(enabled, { errorRef } = {}) {
    const prev = { ...irRemote.value };
    irRemote.value.enabled = enabled;
    irRemote.value.listening = enabled && irRemote.value.paired;
    const result = await apiCall.patch('/api/ir-remote/config', { enabled }, {
      category: 'settings',
      message: 'Error toggling IR remote',
      errorRef,
    });
    if (result.ok) {
      applyIrRemoteStatus(result.data);
    } else {
      Object.assign(irRemote.value, prev);
    }
  }

  /**
   * Start the pairing capture. Resolves with the backend's pairing result:
   *   { status: 'success' | 'timeout' | 'cancelled' | 'unsupported' | 'error',
   *     device_id?: number, message?: string }
   */
  async function startIrRemotePairing({ errorRef } = {}) {
    const result = await apiCall.post('/api/ir-remote/pair', null, {
      category: 'settings',
      message: 'Error starting IR pairing',
      errorRef,
    });
    return result.ok ? result.data : false;
  }

  async function cancelIrRemotePairing({ errorRef } = {}) {
    const result = await apiCall.post('/api/ir-remote/pair/cancel', null, {
      category: 'settings',
      message: 'Error cancelling IR pairing',
      errorRef,
    });
    return result.ok ? result.data : false;
  }

  async function unpairIrRemote({ errorRef } = {}) {
    const result = await apiCall.delete('/api/ir-remote/pair', {
      category: 'settings',
      message: 'Error unpairing IR remote',
      errorRef,
    });
    if (result.ok) {
      applyIrRemoteStatus(result.data);
    }
    return result.ok;
  }

  /**
   * The one writer of the wake shield's state. Only the kiosk sits in front of
   * the panel, so only the kiosk raises it; lowering it is always accepted.
   */
  function updateScreenSleeping(sleeping, fadeMs = 0) {
    screenSleepFadeMs.value = fadeMs;
    isScreenSleeping.value = Boolean(sleeping) && isKiosk();
  }

  // The snapshot of screen_sleep_changed. A remote browser has no panel in
  // front of it, so there is nothing to read: the shield is simply down.
  async function loadScreenSleeping() {
    if (!isKiosk()) {
      updateScreenSleeping(false);
      return true;
    }
    const result = await apiCall.get('/api/settings/screen-sleep', {
      category: 'screen',
      message: 'Error loading the screen sleep state',
    });
    if (result.ok) {
      updateScreenSleeping(result.data.sleeping);
    }
    return result.ok;
  }

  const updateScreenTimeout = makeUpdater(screenTimeout);
  const updateScreenBrightness = makeUpdater(screenBrightness);
  const updateScreenAutoPlayer = makeUpdater(screenAutoPlayer);
  const updateScreenColorFilter = makeUpdater(screenColorFilter);
  const updateScreenEdgeInset = makeUpdater(screenEdgeInset);
  const updateScreenTheme = makeUpdater(screenTheme);

  // What `auto` reads its sunset from (useTheme). Kept current by
  // system/timezone_changed, re-read on resync.
  async function loadDaylightLocation() {
    const result = await apiCall.get('/api/system/daylight-location', {
      category: 'settings',
      message: 'Error loading the daylight location',
    });
    if (result.ok) {
      setIfChanged(daylightLocation, {
        latitude: result.data.latitude,
        longitude: result.data.longitude
      });
    }
    return result.ok;
  }

  function handleTimezoneEvent(event) {
    setIfChanged(daylightLocation, {
      latitude: event.data.latitude,
      longitude: event.data.longitude
    });
  }

  const updateScreenUiScale = makeUpdater(screenUiScale);
  const updateRadioSettings = makeUpdater(radioSettings);
  const updateMusicLibrarySettings = makeUpdater(musicLibrarySettings);
  const updateQobuzSettings = makeUpdater(qobuzSettings);
  const updateSpotifySettings = makeUpdater(spotifySettings);
  const updateMacRocSettings = makeUpdater(macRocSettings);
  const updateLogRetention = makeUpdater(logRetention);

  /**
   * Update setup_completed state (from WebSocket initial_state)
   */
  function updateSetupCompleted(value) {
    setupCompleted.value = value;
  }

  function updateHotspotActive(value) {
    hotspotActive.value = value;
  }

  function updateLeftScreenRefusal(detail) {
    leftScreenRefusal.value = detail;
  }

  function updateLinkLost(value) {
    linkLost.value = value;
  }

  /**
   * Ask the backend again whether setup is complete. A unit set up over its
   * recovery AP counts as set up at its first link (backend/api/setup.py), and
   * a page already on the wizard — the kiosk after the reboot — is told of it
   * by no event.
   */
  async function refreshSetupCompleted() {
    const result = await apiCall.get('/api/initial-state', {
      category: 'setup',
      message: 'Could not read whether setup is complete',
      logLevel: 'warn',
    });
    if (result.ok && typeof result.data?.setup_completed === 'boolean') {
      setupCompleted.value = result.data.setup_completed;
    }
    return result.ok;
  }

  // Also re-applies language: the locale watcher reacts to settingsStore.language.
  // btRemote, irRemote and the screen's sleep sit outside the settings/bulk payload
  // and are delta-fed (bt_remote_*/ir_remote_status_changed/screen_sleep_changed),
  // so refetch them explicitly here.
  async function resync() {
    const outcomes = await Promise.all([
      loadAllSettings(),
      loadBtRemoteStatus(),
      loadIrRemoteStatus(),
      loadDaylightLocation(),
      loadScreenSleeping(),
    ]);
    return outcomes.every(Boolean);
  }

  return {
    resync,
    // State
    setupCompleted,
    hotspotActive,
    linkLost,
    leftScreenRefusal,
    networkLost,
    isLoading,
    isLoaded,
    language,
    volumeLimits,
    volumeStartup,
    volumeSteps,
    dockApps,
    sourceOrder,
    featureOrder,
    dockVolume,
    audioPlayback,
    audioNormalization,
    radioSettings,
    musicLibrarySettings,
    qobuzSettings,
    spotifySettings,
    macRocSettings,
    logRetention,
    btRemote,
    irRemote,
    isScreenSleeping,
    screenSleepFadeMs,
    screenTimeout,
    screenBrightness,
    screenAutoPlayer,
    screenUiScale,
    screenColorFilter,
    screenEdgeInset,
    screenTheme,
    daylightLocation,

    // Actions
    loadAllSettings,
    updateSetupCompleted,
    refreshSetupCompleted,
    updateHotspotActive,
    updateLinkLost,
    updateLeftScreenRefusal,
    updateLanguage,
    updateVolumeLimits,
    updateVolumeStartup,
    updateVolumeSteps,
    updateDockApps,
    updateDockVolume,
    updateSourceOrder,
    updateFeatureOrder,
    buildEnabledAppsArray,
    updateAudioPlayback,
    updateAudioNormalization,
    updateRadioSettings,
    updateMusicLibrarySettings,
    updateQobuzSettings,
    updateSpotifySettings,
    updateMacRocSettings,
    updateLogRetention,
    updateBtRemoteConfig,
    updateBtRemoteStatus,
    loadBtRemoteStatus,
    toggleBtRemote,
    fetchBtRemoteBattery,
    discoverBtRemote,
    unpairBtRemote,
    applyIrRemoteStatus,
    loadIrRemoteStatus,
    toggleIrRemote,
    startIrRemotePairing,
    cancelIrRemotePairing,
    unpairIrRemote,
    updateScreenSleeping,
    updateScreenTimeout,
    updateScreenBrightness,
    updateScreenColorFilter,
    updateScreenEdgeInset,
    updateScreenTheme,
    loadDaylightLocation,
    handleTimezoneEvent,
    updateScreenAutoPlayer,
    updateScreenUiScale
  };
});
