"""Structural guardrail: the unit's own AAC build of BlueALSA stays the image's build plus AAC.

The image builds BlueALSA without AAC, because fdk-aac is not Milō's to
redistribute (b8177b3d). `milo-bluealsa-aac`, run once as root by
`milo-bluealsa-aac.service`, builds it again on the unit with AAC and replaces
`/usr/bin/bluealsa`. That second build lives in a file nothing else reads, so it
drifts in silence: a flag the pi-gen stage gains (a codec, the storage path
17cca736 fixed) and the AAC build lacks is lost on every unit the moment the
AAC binary lands, with no error, because the image's binary is the one that
was tested. And the unit's gate is a marker path spelled twice — in the unit's
`ConditionPathExists=!` and in the script that writes it — so a rename on one
side alone either builds at every BlueALSA start or never at all.

So this holds: the AAC build's configure flags are the stage's plus
`--enable-aac` and nothing else; the marker is one path; BlueALSA pulls the
build in without waiting for it (`Wants=`, no `After=`), so a phone links over
SBC while it compiles; the build unit has no `[Install]`, so the only thing that
starts it is BlueALSA, which runs on a server only; and the image carries no
fdk-aac.

Doctrine note: every extractor asserts its own output is non-trivial first.
"""
import configparser
import re
import shlex
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "rootfs/usr/local/bin/milo-bluealsa-aac"
BUILD_UNIT = REPO_ROOT / "system/milo-bluealsa-aac.service"
BLUEALSA_UNIT = REPO_ROOT / "system/milo-bluealsa.service"
STAGE = REPO_ROOT / "pi-gen/stage-milo/01-install-audio/01-run.sh"
INSPECT = REPO_ROOT / "pi-gen/inspect-image.sh"


def _stage_configure_flags() -> list[str]:
    """The flags of the stage's `../configure` line for bluez-alsa, continuations joined."""
    text = STAGE.read_text()
    start = text.index("cd bluez-alsa")
    block = text[start:text.index("make install", start)]
    joined = re.sub(r"\\\n", " ", block)
    line = next(line for line in joined.splitlines() if line.strip().startswith("../configure"))
    flags = shlex.split(line)[1:]
    assert "--localstatedir=/var" in flags and "--enable-aptx" in flags, flags
    return flags


def _script_configure_flags() -> list[str]:
    """The script's CONFIGURE_FLAGS array."""
    text = SCRIPT.read_text()
    match = re.search(r"^CONFIGURE_FLAGS=\((.*?)^\)", text, re.S | re.M)
    assert match, "CONFIGURE_FLAGS=( … ) not found in milo-bluealsa-aac"
    flags = shlex.split(match.group(1), comments=True)
    assert "--enable-aac" in flags and "--prefix=/usr" in flags, flags
    return flags


def _unit(path: Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.optionxform = str
    parser.read_string(path.read_text())
    assert parser.has_section("Unit") and parser.has_section("Service"), path
    return parser


def _unit_values(path: Path, section: str, key: str) -> list[str]:
    """Every value of a repeated systemd key, each split on whitespace."""
    values = []
    in_section = False
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if line.startswith("["):
            in_section = line == f"[{section}]"
        elif in_section and line.startswith(f"{key}="):
            values += line.split("=", 1)[1].split()
    return values


def test_the_aac_build_is_the_image_build_plus_aac():
    """A flag the image's BlueALSA gains must reach the AAC build too, or the
    binary that replaces it on every unit silently lacks it."""
    stage = _stage_configure_flags()
    script = _script_configure_flags()
    assert sorted(script) == sorted(stage + ["--enable-aac"])
    assert "--enable-aac" not in stage, "the image must not build AAC: fdk-aac is not redistributable"


def test_the_marker_is_one_path():
    """The unit skips once the script's marker exists: the two spellings must agree."""
    conditions = _unit_values(BUILD_UNIT, "Unit", "ConditionPathExists")
    assert len(conditions) == 1 and conditions[0].startswith("!"), conditions
    match = re.search(r'^MARKER="([^"]+)"', SCRIPT.read_text(), re.M)
    assert match, "MARKER= not found in milo-bluealsa-aac"
    assert conditions[0][1:] == match.group(1)


def test_bluealsa_pulls_the_build_in_without_waiting_for_it():
    """Wants= starts the build with BlueALSA; an After= would hold Bluetooth
    back for the whole compile."""
    assert "milo-bluealsa-aac.service" in _unit_values(BLUEALSA_UNIT, "Unit", "Wants")
    assert "milo-bluealsa-aac.service" not in _unit_values(BLUEALSA_UNIT, "Unit", "After")


def test_the_build_runs_the_script_and_only_bluealsa_starts_it():
    """No [Install]: enabled, it would run on a satellite too, where no BlueALSA runs."""
    unit = _unit(BUILD_UNIT)
    assert not unit.has_section("Install")
    assert unit["Service"]["Type"] == "oneshot"
    exec_start = unit["Service"]["ExecStart"]
    assert exec_start == "/usr/local/bin/milo-bluealsa-aac"
    assert (REPO_ROOT / "rootfs" / exec_start.lstrip("/")).is_file()


def test_the_image_carries_no_fdk_aac_and_no_marker():
    """An image holding fdk-aac redistributes it; one holding the marker never builds AAC."""
    text = INSPECT.read_text()
    assert "libfdk-aac.so" in text
    marker = re.search(r'^MARKER="([^"]+)"', SCRIPT.read_text(), re.M).group(1)
    assert marker in text, "inspect-image.sh must refuse an image that carries the AAC marker"
