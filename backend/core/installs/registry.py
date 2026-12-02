# backend/core/installs/registry.py
"""What a unit installs for itself, because the image does not carry it.

The public image distributes no unofficial client of a streaming service: a
unit downloads each one from its upstream, at the version and digest
`dependencies.env` declares, as soon as it has internet — for every source the
Dock enables, which on a fresh unit is all of them.

One entry per component. The order of `COMPONENTS` is the order of the queue
when nothing asks for one first: the quickest first, so the most sources are
ready soonest. Measured on a Pi 5 (8 GB, 2026-12-02, a fibre link, Spotify
playing, every step at nice 19 / idle I/O), download included:

  go-librespot   6.2 MB    < 1 s     (0.6 s download, 0.2 s unpack)
  qobuz-proxy    23.5 MB   ~25 s     (25 aarch64 wheels, the archive, a venv)
  Tidal Connect  264 MB    30 s      (20 image layers, the bullseye overlay)
"""
from dataclasses import dataclass
from enum import Enum
from typing import Optional, Tuple

from backend.core.models.audio_state import AudioSource
from backend.core.updates.catalog import PROGRAMS


class Installer(Enum):
    """How a component is installed. Each names one path that already exists
    for its kind, so a first install and an in-app update share it."""
    # One binary in a release archive: downloaded and checked by the backend,
    # unpacked as root by `milo-deploy-update install-release-binary`
    # (UpdateService.install_validated).
    RELEASE_BINARY = "release_binary"
    # A venv under /var/lib/milo built by the backend itself, unprivileged, as
    # its update upgrades it (UpdateService.install_validated too).
    PYTHON_VENV = "python_venv"
    # A tree built and verified as root by one `milo-deploy-update` subcommand,
    # renamed into place only once whole: the component's `subcommand`.
    ROOT_BUILDER = "root_builder"


@dataclass(frozen=True)
class Component:
    """One thing a unit installs for itself.

    `key` names it in the logs; for a release binary it is also its catalog
    entry (`core/updates/catalog.py`), where its version, its digest and its
    download are declared. `source` is the source that cannot start without
    it, and its Dock app. `marker` is the file whose presence is the
    component's: the one its daemon cannot start without. `subcommand` is the
    root helper's verb, for a ROOT_BUILDER.
    """
    key: str
    source: AudioSource
    installer: Installer
    marker: str
    subcommand: Optional[str] = None


# The Tidal Connect runtime: Tidal's proprietary SDK with iFi's device
# certificate, built by `milo-deploy-update install-tidal-runtime` from
# `provisioning/tidal_connect_runtime.py`, every byte checked against a digest.
# Its loader is the file the launcher (`rootfs/usr/local/bin/milo-tidal-connect`)
# runs the daemon through and refuses to start without; the spellings of the
# tree, the loader and the verb on each side are held equal by
# `tests/architecture/test_daemon_rendezvous.py`.
TIDAL_RUNTIME_ROOT = "/opt/milo/tidal-connect"
TIDAL_RUNTIME_LOADER = "lib/ld-linux-armhf.so.3"
TIDAL_INSTALL_SUBCOMMAND = "install-tidal-runtime"


COMPONENTS: Tuple[Component, ...] = (
    Component(
        key="go-librespot",
        source=AudioSource.SPOTIFY,
        installer=Installer.RELEASE_BINARY,
        marker=PROGRAMS["go-librespot"]["binary_path"],
    ),
    Component(
        key="qobuz-proxy",
        source=AudioSource.QOBUZ,
        installer=Installer.PYTHON_VENV,
        # The package's console script: pip writes it with the package, the
        # venv's last install; a venv whose install did not finish is removed.
        marker=f"{PROGRAMS['qobuz-proxy']['venv_path']}/bin/qobuz-proxy",
    ),
    Component(
        key="tidal-connect",
        source=AudioSource.TIDAL,
        installer=Installer.ROOT_BUILDER,
        marker=f"{TIDAL_RUNTIME_ROOT}/{TIDAL_RUNTIME_LOADER}",
        subcommand=TIDAL_INSTALL_SUBCOMMAND,
    ),
)
