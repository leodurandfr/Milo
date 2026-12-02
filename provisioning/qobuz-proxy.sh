#!/bin/bash
# Milo - qobuz-proxy Installation (Qobuz Connect)
#
# Installs qobuz-proxy, a virtual Qobuz Connect device (reverse-engineered),
# as a sidecar under /var/lib/milo/qobuz — the exact model as go-librespot for
# Spotify. Family B source (passive receiver): the Qobuz app controls playback,
# Milō only renders audio + metadata. See docs/architecture.md.
#
# qobuz-proxy is an unofficial client of a streaming service, so the image does
# not carry it: a unit installs it itself once its link is up
# (backend/core/installs/, UpdateService.install_validated) — its tag's source
# archive, once it matches the digest dependencies.env declares, into a venv,
# over the dependencies qobuz-proxy.lock pins and hashes. The image prepares
# only what is Milō's: the private directory, the launcher, the config.
# The one-time Qobuz account login is done by the operator via the settings
# screen (or http://milo.local:8689) and cached in credentials.json; it is
# user-specific and intentionally NOT baked into the image.
#
# Sourced by pi-gen/stage-milo during the image build.

set -e

MILO_USER="${MILO_USER:-milo}"
MILO_DATA_DIR="${MILO_DATA_DIR:-/var/lib/milo}"
MILO_APP_DIR="${MILO_APP_DIR:-/home/$MILO_USER/milo}"

prepare_qobuz_proxy() {
    log_info "Preparing qobuz-proxy's directory (the unit installs the sidecar itself)..."

    # The PortAudio runtime its 'local' backend needs (sounddevice) is a package
    # of the system manifest, installed by 00-install-deps and by every update.
    mkdir -p "$MILO_DATA_DIR/qobuz"

    install_qobuz_adapter
    configure_qobuz_proxy

    # Own the whole tree (config + the venv the unit installs + the future
    # credentials.json) as milo:audio so the backend can build the venv and
    # milo-qobuz.service (User=milo) can read config + write the token, and
    # close the directory: the token is a bearer for the account.
    chown -R "$MILO_USER:audio" "$MILO_DATA_DIR/qobuz"
    chmod 0700 "$MILO_DATA_DIR/qobuz"

    log_success "qobuz-proxy's directory prepared"
}

# Milō runs qobuz-proxy through its own launcher, which applies five adaptations
# upstream offers no configuration for: unity-gain volume policy (flag-gated on
# the "allow app volume" setting — CamillaDSP owns volume), position/duration
# in /api/status, the player's state and the app's selection beside them, the
# app told its slider is inert while the flag is off, the web UI on :8689
# behind the backend's request origin gate. They bind to method names rather than to source text, and
# `--check` refuses a release that moved any of them — the gate the unit's
# first install and every in-app update run before the sidecar runs on a
# version (the image has no venv to run it in).
install_qobuz_adapter() {
    cp "$MILO_APP_DIR/rootfs/usr/local/bin/milo-qobuz" /usr/local/bin/milo-qobuz
    chmod 0755 /usr/local/bin/milo-qobuz
}

# Write /var/lib/milo/qobuz/config.yaml. Speakers-list form → qobuz-proxy builds
# one "local" backend speaker targeting the milo_qobuz ALSA PCM. This is the form
# qobuz-proxy itself normalizes to (it rewrites the file on any web-UI edit), and
# unlike the flat 'device:' form it derives a STABLE, deterministic device uuid
# from hostname+name (generate_speaker_uuid) — no manual uuid pin needed. (The
# flat form leaves uuid empty → a random uuid4 every boot → the Qobuz app's cached
# speaker dies on every source switch, since the sidecar restarts each switch.)
# Auth credentials are NOT written here — the OAuth token is cached separately in
# credentials.json (managed by the login flow), so this file is user-agnostic
# and safe to bake into the image.
configure_qobuz_proxy() {
    tee "$MILO_DATA_DIR/qobuz/config.yaml" > /dev/null << 'EOF'
# qobuz-proxy config for Milō (Qobuz Connect sidecar, Family B).
server:
  http_port: 8689
  bind_address: 0.0.0.0    # phone must reach :8689/:8690 over the LAN via mDNS
logging:
  level: info
speakers:
  # The name the Qobuz app's picker shows. qobuz-proxy derives the speaker's id
  # from it ("Milō" -> "mil"), so the backend finds the speaker by audio_device.
  # It was "Milo" until 2026-11-26: on 2026-07-17 the Qobuz iOS app spun and
  # reverted on "Milō" and never POSTed /streamcore/connect-to-qconnect;
  # retested on 1.7.8, it connects and plays.
  - name: Milō
    backend: local
    max_quality: 27        # 5=MP3 6=CD 7=HiRes96 27=HiRes192 (capped to device support)
    device_type: streamer  # the icon the Qobuz app draws for this output (upstream's default: speaker)
    audio_device: milo_qobuz   # named ALSA PCM → CamillaDSP (direct) / LoopbackDLNA (multiroom)
    audio_buffer_size: 2048
EOF
}

