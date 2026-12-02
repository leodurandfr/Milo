#!/bin/bash
# Milo - go-librespot configuration (Spotify Connect)
#
# Writes go-librespot's config.yml. The binary is not in the image: a unit
# installs it itself once its link is up (backend/core/installs/).
#
# Sourced by pi-gen/stage-milo during the image build.

set -e

MILO_USER="${MILO_USER:-milo}"
MILO_DATA_DIR="${MILO_DATA_DIR:-/var/lib/milo}"

# Write /var/lib/milo/go-librespot/config.yml. Kept separate from the binary
# download so the pi-gen image build can reuse it as the single source of truth
# (the unit installs the binary itself, at its first start online). Inline-copying this block
# is exactly how the pi-gen image drifted and shipped without zeroconf_backend.
configure_go_librespot() {
    mkdir -p "$MILO_DATA_DIR/go-librespot"

    # zeroconf_backend=avahi: delegate Spotify Connect mDNS registration to
    # the system Avahi daemon over D-Bus. Without it, go-librespot ships its
    # own embedded mDNS responder that ignores Avahi's allow-interfaces and
    # broadcasts on every interface — racing Avahi and causing the milo.local
    # → milo-2.local rename whenever wlan0's DHCP lease rolls over.
    #
    # crossfade_duration, normalisation_disabled, external_volume, credentials,
    # metadata and search are absent on purpose: SpotifySource writes them
    # before every daemon start (the first two are settings, external_volume
    # keeps the samples at unity, the next two keep the cast account stored
    # and the listing cache on, the last turns the catalog search on).
    tee "$MILO_DATA_DIR/go-librespot/config.yml" > /dev/null << 'EOF'
device_name: "Milō"
device_type: "speaker"
bitrate: 320

audio_backend: "alsa"
audio_device: "milo_spotify"

zeroconf_backend: avahi

server:
  enabled: true
  address: localhost
  port: 3678
  allow_origin: "*"
  image_size: 'xlarge'
EOF

    chown -R "$MILO_USER:audio" "$MILO_DATA_DIR/go-librespot"
}

