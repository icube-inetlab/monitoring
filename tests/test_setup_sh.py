"""Checks for setup.sh, the install wizard (ADR 0019).

Two ways in, neither changing this host nor reading its hardware:
- setup.sh sourced (its main does not run then) and its functions called, the
  probes pointed at fake device-tree, sysfs and /dev trees;
- setup.sh run on a pseudo-terminal, its whiptail a stub that answers from a
  queue and logs every screen, and every host command it probes (systemctl,
  pgrep, docker, curl, ss, ldconfig, uname, getent, id) a stub on PATH; apt-get
  and usermod are stubs that log, so a change would show. These runs use a copy
  of setup.sh beside two stub installers that record how they were run: a
  wizard that ran an installer when it should not cannot reach the real one.
  A real (not dry) run also stubs the root check, and first checks that its
  command names the stubs.
A command the wizard printed may also be given to the real install-docker.sh,
sourced and run up to its first change (install_docker_checks), the host's
stubs on PATH.

Every run is bounded (TIMEOUT); the wizard runs in its own session so that a
screen the queue did not expect kills it at once.
"""

import functools
import itertools
import json
import os
import platform
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from ci_support import skip_unless_ci
from docker_stub_support import write_docker_stub
from shellcheck_support import shellcheck_at_error_level

REPO_ROOT = Path(__file__).resolve().parent.parent
SETUP_SH = REPO_ROOT / "setup.sh"
INSTALL_SH = f"{REPO_ROOT}/install.sh"
INSTALL_DOCKER_SH = f"{REPO_ROOT}/install-docker.sh"
TIMEOUT = 30

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")

CM4 = "Raspberry Pi Compute Module 4 Rev 1.1"
CM5 = "Raspberry Pi Compute Module 5 Rev 1.0"
PI4B = "Raspberry Pi 4 Model B Rev 1.4"
PI5 = "Raspberry Pi 5 Model B Rev 1.0"
HOST_UNITS = ["pps-enable.service", "ptp4l-client.service", "phc2sys-client.service"]
# Docker with the Adecwatts MV2 alone, a new install (no unit in use, no foreign
# stack, no .env, bare metal possible): ptp_default's rule (4) prefers
# container, which is not offered there; its fallback takes the first stack
# offered that is neither ptp-container nor host (maintainer,
# ADR 0019 amendment 2): none, as before amendment 2, although host is offered.
# host only through the .env's record or the units in use.
MV2_ALONE_NEW_DEFAULT = "none"
CM5_USB_NOTE = (
    "Direct USB loses PPK2 samples on CM5. Connect the PPK2 through an "
    "external USB 2.0 or USB 3 hub (powered or bus-powered)."
)
# What the CM5 note must say (maintainer), checked apart from its
# exact text: direct USB loses samples on every CM5 (not only "the tested
# CM5"), and the PPK2 goes through an external hub of either USB generation
# and either power source (validated with an externally powered hub, a
# bus-powered USB 2.0 hub and a bus-powered USB 3.0 hub).
CM5_CLAIMS = ("Direct USB loses PPK2 samples on CM5", "Connect the PPK2 through an external",
              "USB 2.0 or USB 3 hub", "(powered or bus-powered)")
# The retired CM5 wording, on no board: "high-speed" (USB 2.0 at 480 Mbit/s in
# the USB spec) was read as USB 3, and the claim no longer names one tested CM5.
RETIRED_CM5_WORDING = ("high-speed", "high speed", "480 Mbit/s", "resolved", "tested CM5",
                       "such a hub")
# The CM5 instruction's words, on no other board.
CM5_ONLY_WORDING = ("Connect the PPK2 through", "bus-powered", "USB 2.0", "USB 3", "Direct USB",
                    "loses PPK2 samples")
PI5_USB_NOTE = (
    "PPK2 USB sample loss is reported on Pi 5. "
    "The CM5 hub workaround has not been validated on Pi 5."
)
# The Pi 5 note: the reported loss, and the CM5 workaround NOT validated there.
PI5_CLAIMS = ("PPK2 USB sample loss is reported on Pi 5", "has not been validated on Pi 5")
PI5_ONLY_WORDING = ("reported on Pi 5", "not been validated", "on Pi 5")
USB_BOARD_NOTES = [
    (CM5, CM5_USB_NOTE),
    ("Raspberry Pi Compute Module 5 Lite Rev 1.0", CM5_USB_NOTE),
    (PI5, PI5_USB_NOTE),
    ("Raspberry Pi 500 Rev 1.0", PI5_USB_NOTE),
    (CM4, ""), (PI4B, ""), ("Raspberry Pi 400 Rev 1.0", ""),
    ("Raspberry Pi 3 Model B Plus Rev 1.3", ""),
    ("Raspberry Pi Compute Module 3 Plus Rev 1.0", ""),
    ("Radxa ROCK 5B", ""), (None, ""),
]
USB_BOARD_IDS = ["cm5", "cm5-lite", "pi5", "pi500", "cm4", "pi4b", "pi400", "pi3",
                 "cm3", "other", "pc"]
# USB advice outside a board's Note lines: its topic's words, in any spelling a
# rewording would use (plural hubs; lose, loses, lost, loss; plugged in
# directly; bus-, self- or externally powered; high-, Hi- or SuperSpeed;
# 480 Mbit/s or Mbps; a workaround said validated).
STRAY_USB_ADVICE = re.compile(
    r"\b(?:hubs?|sample loss|los(?:e|es|ing|s|t)|CDC[ -]ACM|480 ?(?:Mbit/s|Mbps|Mb/s)"
    r"|hi(?:gh)?[ -]?speed|super[ -]?speed|bus[ -]powered|powered|USB ?[23](?:\.\d)?"
    r"|direct USB|direct(?:ly)?|workaround|validated)\b", re.IGNORECASE)


def assert_no_foreign_usb_advice(shown: str, expected: str) -> None:
    """No retired CM5 wording and no other board's USB advice in ``shown``, Note
    lines included; on a board without a note (``expected`` empty), no USB
    advice at all."""
    lowered = shown.lower()
    banned = [*RETIRED_CM5_WORDING,
              *(CM5_ONLY_WORDING if expected != CM5_USB_NOTE else ()),
              *(PI5_ONLY_WORDING if expected != PI5_USB_NOTE else ())]
    assert [phrase for phrase in banned if phrase.lower() in lowered] == [], shown
    if not expected:
        assert STRAY_USB_ADVICE.search(shown) is None, shown


def screen_words(screen: dict) -> str:
    """All a logged screen shows: its text, a menu's descriptions, a checklist's labels."""
    return "\n".join([screen["text"], *screen.get("descriptions", []), *screen.get("labels", [])])


def assert_usb_board_note(shown: str, expected: str) -> None:
    """Pin the board's complete claim, including its scope and recommendation."""
    notes = [line.split(":", 1)[1].strip() for line in shown.splitlines()
             if line.startswith("Note:")]
    note = " ".join(notes)
    assert note == expected, shown
    claims = {CM5_USB_NOTE: CM5_CLAIMS, PI5_USB_NOTE: PI5_CLAIMS}.get(expected, ())
    assert [claim for claim in claims if claim not in note] == [], shown
    # Anywhere on the screen, Note lines included: the retired CM5 wording on
    # no board, each board's own advice on no other board.
    assert_no_foreign_usb_advice(shown, expected)
    # A second claim outside Note lines must not evade the board-specific oracle.
    other_text = " ".join(line for line in shown.splitlines() if not line.startswith("Note:"))
    assert STRAY_USB_ADVICE.search(other_text) is None, shown
    assert "kernel driver is fixed" not in shown, shown
    assert "behave as a CM4" not in shown, shown


def test_setup_sh_is_executable_and_parses():
    # Its usage is `sudo ./setup.sh`, from a checkout or an unpacked archive.
    assert os.access(SETUP_SH, os.X_OK), "setup.sh is not executable"
    result = subprocess.run(["bash", "-n", str(SETUP_SH)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_setup_sh_shellcheck_clean_at_error_level():
    # Without shellcheck: fails in CI (ADR 0019, amendment 1, item 4), skips elsewhere.
    result = shellcheck_at_error_level(SETUP_SH)
    assert result.returncode == 0, result.stdout + result.stderr


def source(statements: str, env: dict | None = None, cwd: Path | None = None,
           stdin=subprocess.DEVNULL) -> subprocess.CompletedProcess:
    """Source setup.sh, then run ``statements``; only PATH and ``env`` reach it."""
    script = f"source {shlex.quote(str(SETUP_SH))}\n{statements}"
    return subprocess.run(["bash", "-c", script], env={"PATH": os.environ["PATH"], **(env or {})},
                          cwd=cwd, stdin=stdin, capture_output=True, text=True, check=False,
                          timeout=TIMEOUT, start_new_session=True)


def test_the_display_and_the_answer_are_two_streams(tmp_path):
    # As whiptail: the screen on stdout, the answer on stderr. The stub of the
    # wizard's runs draws nothing.
    whiptail = tmp_path / "whiptail"
    whiptail.write_text("#!/bin/sh\necho drawn\nprintf docker >&2\n")
    whiptail.chmod(0o755)
    result = source('answer="$(ui_menu "Where?" docker docker "In a container")"; echo "<${answer}>"',
                    {"WHIPTAIL": str(whiptail)})
    assert (result.returncode, result.stdout, result.stderr) == (0, "<docker>\n", "drawn\n")


def test_sourcing_it_does_not_run_the_wizard(tmp_path):
    screens = tmp_path / "screens"
    whiptail = tmp_path / "whiptail"
    whiptail.write_text(f'#!/bin/sh\necho "$*" >> {shlex.quote(str(screens))}\n')
    whiptail.chmod(0o755)
    result = source('echo "sourced"', {"WHIPTAIL": str(whiptail)})
    assert (result.returncode, result.stdout) == (0, "sourced\n"), result.stderr
    assert not screens.exists()


class TestBoardClass:
    """board_class: the board's class from its device-tree model (ADR 0019 s3)."""

    @pytest.mark.parametrize(("model", "expected"), [
        (CM4, "cm4"), ("Raspberry Pi Compute Module 4 Rev 1.0", "cm4"),
        (CM5, "cm5"), ("Raspberry Pi Compute Module 5 Lite Rev 1.0", "cm5"),
        (PI4B, "pi4"), ("Raspberry Pi 400 Rev 1.0", "pi4"),
        (PI5, "pi5"), ("Raspberry Pi 500 Rev 1.0", "pi5"),
        ("Raspberry Pi 3 Model B Plus Rev 1.3", "pi_other"),
        ("Raspberry Pi Zero 2 W Rev 1.0", "pi_other"),
        ("Raspberry Pi Compute Module 3 Plus Rev 1.0", "pi_other"),
        ("", "other"), ("Radxa ROCK 5B", "other"), ("LattePanda Sigma", "other"),
    ])
    def test_the_class_of_each_model(self, model, expected):
        result = source(f"board_class {shlex.quote(model)}")
        assert (result.returncode, result.stdout) == (0, f"{expected}\n"), result.stderr


def fake_board(tmp_path: Path, model: str | None, *, ptp0: bool = True,
               outputs: str | None = "1\n", eth0: bool = True) -> dict[str, str]:
    """A device-tree model (NUL-terminated, as the kernel's) and the PHC's trees.

    ``model`` None: no device-tree model at all (not a Raspberry Pi).
    ``outputs`` None: no n_periodic_outputs file.
    """
    model_file = tmp_path / "device-tree-model"
    if model is not None:
        model_file.write_bytes(model.encode() + b"\0")
    sys_root, dev_root = tmp_path / "sys", tmp_path / "dev"
    sys_root.mkdir(exist_ok=True)
    dev_root.mkdir(exist_ok=True)
    if ptp0:
        (dev_root / "ptp0").touch()
    if outputs is not None:
        phc = sys_root / "class" / "ptp" / "ptp0"
        phc.mkdir(parents=True, exist_ok=True)
        (phc / "n_periodic_outputs").write_text(outputs)
    if eth0:
        (sys_root / "class" / "net" / "eth0").mkdir(parents=True, exist_ok=True)
    return {"DEVICE_TREE_MODEL": str(model_file), "SYS_ROOT": str(sys_root),
            "DEV_ROOT": str(dev_root)}


class TestProbes:
    """The probes read only the overridable inputs (ADR 0019 s3, s8)."""

    def test_the_board_model_is_read_without_its_nul(self, tmp_path):
        result = source('probe_board; printf "%s|%s|%s\\n" "$BOARD_MODEL" "$BOARD" "$ARCH"',
                        fake_board(tmp_path, CM4))
        assert result.returncode == 0, result.stderr
        assert result.stdout == f"{CM4}|cm4|{platform.machine()}\n"
        # bash warns "ignored null byte in input" when the NUL is left in.
        assert result.stderr == ""

    def test_no_device_tree_is_another_board(self, tmp_path):
        result = source('probe_board; printf "%s|%s\\n" "$BOARD_MODEL" "$BOARD"',
                        fake_board(tmp_path, None))
        assert (result.returncode, result.stdout) == (0, "|other\n"), result.stderr

    def _pps(self, env):
        result = source('probe_board; probe_pps; printf "%s\\n%s\\n" "$PPS_OK" "$PPS_REASON"', env)
        assert result.returncode == 0, result.stderr
        ok, reason = result.stdout.split("\n")[:2]
        return ok, reason

    @pytest.mark.parametrize(("model", "outputs"), [(CM4, "1\n"), (CM5, "1\n"), (CM4, "2\n")],
                             ids=["cm4", "cm5", "cm4-two-outputs"])
    def test_a_compute_module_with_its_phc_output_and_eth0_has_pps(self, tmp_path, model, outputs):
        ok, _ = self._pps(fake_board(tmp_path, model, outputs=outputs))
        assert ok == "1"

    # The PHC checks of ADR 0019 s3: /dev/ptp0, its periodic output, eth0.
    PHC_CHECKS = ("ptp0", "periodic output", "eth0")

    # The reason names the check that failed, and not another one.
    @pytest.mark.parametrize(("kwargs", "named", "not_named"), [
        ({"outputs": "0\n"}, "periodic output", ["eth0"]),
        ({"outputs": None}, "periodic output", ["eth0"]),
        ({"ptp0": False}, "ptp0", ["periodic output", "eth0"]),
        ({"eth0": False}, "eth0", ["ptp0", "periodic output"]),
    ], ids=["no-periodic-output", "no-outputs-file", "no-ptp0", "no-eth0"])
    @pytest.mark.parametrize("model", [CM4, CM5], ids=["cm4", "cm5"])
    def test_a_compute_module_without_the_whole_phc_setup_has_none(self, tmp_path, model, kwargs,
                                                                     named, not_named):
        ok, reason = self._pps(fake_board(tmp_path, model, **kwargs))
        assert ok == "0"
        assert reason != ""
        assert named in reason, reason
        assert not [other for other in not_named if other in reason], reason

    @pytest.mark.parametrize(("model", "named"), [
        (PI4B, "sync_out"), ("Raspberry Pi 400 Rev 1.0", "sync_out"), (PI5, "sync_out"),
        ("Raspberry Pi 500 Rev 1.0", "sync_out"), ("Raspberry Pi 3 Model B Plus Rev 1.3", "sync_out"),
        ("Radxa ROCK 5B", "GPIO"), ("", "GPIO"), (None, "GPIO"),
    ], ids=["pi4b", "pi400", "pi5", "pi500", "pi3", "not-a-pi", "empty-model", "no-model"])
    def test_other_boards_have_none_even_with_a_phc_output(self, tmp_path, model, named):
        # A Pi 4B or 5 has no sync_out pin, a PC no GPIO for the Unix time: the
        # PHC's periodic output alone does not make a PPS there. The reason is
        # the board's, as ADR 0019 s3's table gives it, not a PHC check's.
        ok, reason = self._pps(fake_board(tmp_path, model))
        assert ok == "0"
        assert reason != ""
        assert named in reason, reason
        assert not any(check in reason for check in self.PHC_CHECKS), reason

    @pytest.mark.parametrize(("devices", "expected"), [
        ({"1-1": ("1915", "c00a")}, "1 0"),
        ({"1-1.2": ("0ce9", "1007")}, "0 1"),
        ({"1-1.4": ("0ce9", "1200")}, "0 1"),
        ({"1-1": ("1915", "c00a"), "1-2": ("0ce9", "1200")}, "1 1"),
        ({"1-1": ("1915", "520f")}, "0 0"),
        ({"1-1": ("1d6b", "c00a")}, "0 0"),
        ({"1-1": ("1d6b", "0002")}, "0 0"),
        ({}, "0 0"),
    ], ids=["ppk2", "pico-a", "pico-b", "both", "other-nordic", "c00a-other-vendor",
            "a-hub", "none"])
    def test_usb_devices(self, tmp_path, devices, expected):
        root = tmp_path / "sys" / "bus" / "usb" / "devices"
        # An interface entry, which has no idVendor, is not a device.
        (root / "1-0:1.0").mkdir(parents=True)
        for name, (vendor, product) in devices.items():
            (root / name).mkdir()
            (root / name / "idVendor").write_text(f"{vendor}\n")
            (root / name / "idProduct").write_text(f"{product}\n")
        result = source('probe_usb; echo "$USB_PPK2 $USB_PICO"', {"SYS_ROOT": str(tmp_path / "sys")})
        assert (result.returncode, result.stdout) == (0, f"{expected}\n"), result.stderr

    def test_no_usb_devices_directory(self, tmp_path):
        result = source('probe_usb; echo "$USB_PPK2 $USB_PICO"', {"SYS_ROOT": str(tmp_path)})
        assert (result.returncode, result.stdout) == (0, "0 0\n"), result.stderr


class TestArchiveVersion:
    """archive_version: the short sha of an ARCHIVE_VERSION's monitoring line."""

    SHA = "0123456789abcdef0123456789abcdef01234567"

    @pytest.mark.parametrize(("content", "expected"), [
        (f"monitoring {SHA}\nppk2 {'f' * 40}\n", "0123456"),
        (f"monitoring {SHA}\n", "0123456"),
        (f"ppk2 {SHA}\nmonitoring {SHA}\n", ""),
        ("", ""),
    ], ids=["with-driver", "alone", "another-first-word", "empty"])
    def test_the_version(self, tmp_path, content, expected):
        path = tmp_path / "ARCHIVE_VERSION"
        path.write_text(content)
        result = source(f'echo "[$(archive_version {shlex.quote(str(path))})]"')
        assert (result.returncode, result.stdout) == (0, f"[{expected}]\n"), result.stderr

    def test_a_missing_file_gives_nothing(self, tmp_path):
        result = source(f'echo "[$(archive_version {tmp_path / "missing"})]"')
        assert (result.returncode, result.stdout) == (0, "[]\n"), result.stderr


def lines(result: subprocess.CompletedProcess) -> list[str]:
    assert result.returncode == 0, result.stderr
    return result.stdout.splitlines()


# The .git of a linked worktree: a file naming the main checkout's directory for it.
GITFILE = "gitdir: /srv/monitoring/.git/worktrees/bench\n"


class TestTargetChoices:
    """Bare metal unless an archive would overwrite a git checkout, or an archive's tree is
    there and none is given; Docker on arm64/x86_64."""

    @pytest.mark.parametrize(("installed", "archive", "arch", "expected"), [
        (None, "", "aarch64", ["bare-metal", "docker"]),
        (None, "/srv/m.tar.gz", "x86_64", ["bare-metal", "docker"]),
        ("git", "", "aarch64", ["bare-metal", "docker"]),
        ("git", "/srv/m.tar.gz", "aarch64", ["docker"]),
        ("git", "/srv/m.tar.gz", "x86_64", ["docker"]),
        ("worktree", "", "aarch64", ["bare-metal", "docker"]),
        ("worktree", "/srv/m.tar.gz", "aarch64", ["docker"]),
        ("tree", "/srv/m.tar.gz", "aarch64", ["bare-metal", "docker"]),
        ("tree", "", "aarch64", ["docker"]),
        ("tree", "", "armv7l", []),
        (None, "", "armv7l", ["bare-metal"]),
        (None, "", "i686", ["bare-metal"]),
        ("git", "/srv/m.tar.gz", "armv7l", []),
    ], ids=["fresh-arm64", "fresh-x86_64", "git-clone", "git-archive", "git-archive-x86_64",
            "worktree", "worktree-archive", "tree-archive", "tree-no-archive",
            "tree-no-archive-armv7l", "armv7l", "i686", "nothing"])
    def test_the_targets(self, tmp_path, installed, archive, arch, expected):
        # The install in place is probed from INSTALL_DIR: a git checkout, or
        # the tree an archive left.
        install_dir = tmp_path / "opt" / "monitoring"
        if installed == "git":
            (install_dir / ".git").mkdir(parents=True)
        elif installed:
            install_dir.mkdir(parents=True)
            (install_dir / "monitor.py").write_text("# monitor\n")
            if installed == "worktree":
                (install_dir / ".git").write_text(GITFILE)
        result = source(f"probe_versions; ARCH={arch}; ARCHIVE={shlex.quote(archive)}; "
                        "target_choices",
                        {"INSTALL_DIR": str(install_dir),
                         "MONITORING_DOCKER_DIR": str(tmp_path / "docker")})
        assert sorted(lines(result)) == expected


def _arrays(**arrays: list[str]) -> str:
    return "; ".join(f"{name}=({' '.join(shlex.quote(v) for v in values)})"
                     for name, values in arrays.items())


class TestPtpChoices:
    """The stacks offered follow ADR 0016's rules; none always, last (ADR 0019 s4).

    ADR 0022 s6: in the order container, ptp-container, host, none;
    ptp-container offered on Docker always (with PPS_OK), on bare metal only
    when the PTP container runs (TestPtpContainerProbe: these runs set no
    probe, so it does not). The DOCKER_DIR of these runs holds no deployment
    (its .env would preselect).
    """

    @pytest.mark.parametrize(("target", "pps", "foreign", "active", "expected"), [
        ("bare-metal", 0, [], 3, ["none"]),
        ("docker", 0, [], 3, ["none"]),
        ("bare-metal", 0, ["ptp4l[4242]"], 0, ["none"]),
        ("bare-metal", 1, [], 0, ["host", "none"]),
        ("bare-metal", 1, [], 3, ["host", "none"]),
        ("bare-metal", 1, ["ptp4l[4242]"], 0, ["container", "none"]),
        ("bare-metal", 1, ["ptp4l[4242]", "phc2sys[4243]"], 3, ["container", "none"]),
        ("docker", 1, [], 3, ["container", "ptp-container", "host", "none"]),
        # ADR 0019 amendment 2: host also when install.sh can install the
        # units (no foreign stack; these runs: no git checkout, no archive).
        ("docker", 1, [], 2, ["container", "ptp-container", "host", "none"]),
        ("docker", 1, [], 0, ["container", "ptp-container", "host", "none"]),
        ("docker", 1, ["ptp4l[4242]"], 0, ["container", "ptp-container", "none"]),
    ], ids=["bare-no-pps", "docker-no-pps", "bare-no-pps-foreign", "bare", "bare-units",
            "bare-foreign", "bare-foreign-and-units", "docker-units-active", "docker-two-active",
            "docker", "docker-foreign"])
    def test_the_choices(self, tmp_path, target, pps, foreign, active, expected):
        out = lines(source(f"TARGET={target}; PPS_OK={pps}; HOST_UNITS_ACTIVE={active}; "
                           f"{_arrays(FOREIGN_PTP=foreign)}; ptp_choices",
                           {"MONITORING_DOCKER_DIR": str(tmp_path / "docker")}))
        assert out[-1] == "none"
        assert len(out) == len(set(out))
        assert sorted(out[:-1]) == sorted(expected[:-1])
        assert out == expected

    @pytest.mark.parametrize(("target", "pps", "in_use", "foreign", "active", "expected"), [
        ("bare-metal", 1, [], [], 0, "host"),
        ("docker", 1, [], [], 0, "container"),
        ("bare-metal", 1, ["ptp4l-client.service"], [], 1, "host"),
        ("docker", 1, HOST_UNITS, [], 3, "host"),
        # Units enabled but not all active: host is offered to Docker (install.sh
        # installs them first, ADR 0019 amendment 2), so preselected (s4).
        ("docker", 1, ["pps-enable.service"], [], 0, "host"),
        ("bare-metal", 1, [], ["ptp4l[4242]"], 0, "container"),
        ("docker", 1, [], ["ptp4l[4242]"], 0, "container"),
        # In use and a foreign stack: host not offered, the first choice.
        ("bare-metal", 1, ["ptp4l-client.service"], ["phc2sys[4243]"], 1, "container"),
        ("bare-metal", 0, [], [], 0, "none"),
        ("docker", 0, HOST_UNITS, [], 3, "none"),
    ], ids=["bare", "docker", "bare-units-in-use", "docker-units-active",
            "docker-units-enabled-only", "bare-foreign", "docker-foreign", "bare-both",
            "bare-no-pps", "docker-no-pps"])
    def test_the_default(self, tmp_path, target, pps, in_use, foreign, active, expected):
        out = lines(source(f"TARGET={target}; PPS_OK={pps}; HOST_UNITS_ACTIVE={active}; "
                           f"{_arrays(FOREIGN_PTP=foreign, HOST_UNITS_IN_USE=in_use)}; ptp_default",
                           {"MONITORING_DOCKER_DIR": str(tmp_path / "docker")}))
        assert out == [expected]

    # ADR 0021 s7: install-docker.sh runs the MV2 alone (DRIVERS of adecwatts
    # entries only) unprivileged and refuses the container's stack there; beside
    # another driver, or on bare metal, the stacks are those offered before.
    # ADR 0022 s6: ptp-container with the MV2 alone too (the point of it).
    @pytest.mark.parametrize(("target", "drivers", "foreign", "active", "expected"), [
        ("docker", "adecwatts", [], 3, ["ptp-container", "host", "none"]),
        # ADR 0019 amendment 2: host without the units active too, no foreign
        # stack and bare metal possible.
        ("docker", "adecwatts", [], 2, ["ptp-container", "host", "none"]),
        ("docker", "adecwatts", [], 0, ["ptp-container", "host", "none"]),
        ("docker", "adecwatts", ["ptp4l[4242]"], 0, ["ptp-container", "none"]),
        ("docker", "adecwatts,adecwatts", [], 3, ["ptp-container", "host", "none"]),
        ("docker", "ppk2,adecwatts", [], 3, ["container", "ptp-container", "host", "none"]),
        ("docker", "adecwatts,picoscope", [], 0, ["container", "ptp-container", "host", "none"]),
        ("docker", "ppk2,picoscope,adecwatts", [], 2,
         ["container", "ptp-container", "host", "none"]),
        ("bare-metal", "adecwatts", [], 0, ["host", "none"]),
        ("bare-metal", "adecwatts", ["ptp4l[4242]"], 0, ["container", "none"]),
    ], ids=["docker-alone-units-active", "docker-alone-two-active", "docker-alone",
            "docker-alone-foreign", "docker-adecwatts-twice", "docker-beside-ppk2",
            "docker-before-picoscope", "docker-all-three", "bare-alone", "bare-alone-foreign"])
    def test_the_choices_with_the_mv2(self, tmp_path, target, drivers, foreign, active, expected):
        out = lines(source(f"TARGET={target}; PPS_OK=1; DRIVERS={drivers}; "
                           f"HOST_UNITS_ACTIVE={active}; {_arrays(FOREIGN_PTP=foreign)}; "
                           "ptp_choices", {"MONITORING_DOCKER_DIR": str(tmp_path / "docker")}))
        assert out[-1] == "none"
        assert sorted(out) == sorted(expected)
        assert out == expected

    @pytest.mark.parametrize(("target", "drivers", "in_use", "foreign", "active", "expected"), [
        # The MV2 alone: host when the units are in use (offered: active, or
        # installable by install.sh, ADR 0019 amendment 2), else none: the
        # fallback never takes host (maintainer), even offered on
        # three active units no probe would leave out of HOST_UNITS_IN_USE.
        ("docker", "adecwatts", HOST_UNITS, [], 3, "host"),
        ("docker", "adecwatts", [], [], 3, "none"),
        ("docker", "adecwatts", [], [], 0, MV2_ALONE_NEW_DEFAULT),
        ("docker", "adecwatts", ["pps-enable.service"], [], 0, "host"),
        ("docker", "adecwatts", HOST_UNITS[:2], [], 2, "host"),
        ("docker", "adecwatts", [], ["ptp4l[4242]"], 0, "none"),
        ("docker", "adecwatts,adecwatts", HOST_UNITS, [], 3, "host"),
        # Beside another driver, or on bare metal: as before.
        ("docker", "ppk2,adecwatts", [], [], 0, "container"),
        ("docker", "ppk2,adecwatts", [], [], 3, "container"),
        ("docker", "adecwatts,picoscope", HOST_UNITS, [], 3, "host"),
        ("bare-metal", "adecwatts", [], [], 0, "host"),
        ("bare-metal", "adecwatts", [], ["ptp4l[4242]"], 0, "container"),
    ], ids=["alone-units-in-use", "alone-units-active", "alone", "alone-enabled-only",
            "alone-two-active", "alone-foreign", "adecwatts-twice", "beside-ppk2",
            "beside-ppk2-units-active", "before-picoscope-units-in-use", "bare-alone",
            "bare-alone-foreign"])
    def test_the_default_with_the_mv2(self, tmp_path, target, drivers, in_use, foreign, active,
                                      expected):
        # The MV2 alone without units: ptp-container is offered first, and
        # still not preselected (ADR 0022 s6, s8: never for a new install).
        out = lines(source(f"TARGET={target}; PPS_OK=1; DRIVERS={drivers}; "
                           f"HOST_UNITS_ACTIVE={active}; "
                           f"{_arrays(FOREIGN_PTP=foreign, HOST_UNITS_IN_USE=in_use)}; ptp_default",
                           {"MONITORING_DOCKER_DIR": str(tmp_path / "docker")}))
        assert out == [expected]


def _valid(function: str, value: str, env: dict | None = None) -> bool:
    result = source(f"if {function} {shlex.quote(value)}; then echo yes; else echo no; fi", env)
    assert result.returncode == 0, result.stderr
    # A check prints nothing (an oversized port included, amendment 4).
    assert result.stderr == "", result.stderr
    return result.stdout == "yes\n"


# The UTF-8 locales the locale cases run under; the CI pytest job provides both
# (C.UTF-8 built in, fr_FR.UTF-8 generated).
UTF8_LOCALES = ("C.UTF-8", "fr_FR.UTF-8")


def _locales() -> list[str]:
    """UTF-8 locales to run the checks under: C.UTF-8 and fr_FR.UTF-8. Each case
    calls ``_require_locale`` first: its locale missing, it fails in CI and
    skips elsewhere (``ci_support``'s rule)."""
    return list(UTF8_LOCALES)


def _locale_key(name: str) -> str:
    """A locale name as ``locale -a`` lists it, whatever the spelling: ``c.utf8``."""
    return name.lower().replace("-", "")


@functools.cache
def _installed_locales() -> frozenset[str]:
    """The locales ``locale -a`` lists (``_locale_key``'s form); none when it cannot
    run (a PATH without ``locale``). Read when a case first needs it, not at
    collection: a child pytest with a minimal PATH collects this file too."""
    try:
        listed = subprocess.run(["locale", "-a"], capture_output=True, text=True,
                                timeout=TIMEOUT).stdout
    except (OSError, subprocess.SubprocessError):
        return frozenset()
    return frozenset(_locale_key(name) for name in listed.split())


def _require_locale(name: str) -> None:
    """``ci_support``'s rule for a locale case: return when ``locale -a`` lists
    ``name``; otherwise fail in CI and skip elsewhere, naming it."""
    if _locale_key(name) not in _installed_locales():
        skip_unless_ci(f"no {name} locale")


E_ACUTE = chr(0xE9)
EM_SPACE = chr(0x2003)
TAG_128 = "t" * 128


class TestValidation:
    """Each Docker setting's own check (ADR 0019 amendment 4, commit 5), its
    boundaries from the spec's accept/refuse lists; ASCII only in every locale."""

    @pytest.mark.parametrize("value", ["0.0.0.0:9000", "127.0.0.1:65535", "localhost:1",
                                       "192.0.2.10:9101", "127.0.0.1:9100", "[::1]:9000",
                                       "node-1:9000", "a.b-c:1", "fe80::1:9000"])
    def test_an_endpoint_is_accepted(self, value):
        assert _valid("valid_addr", value)

    @pytest.mark.parametrize("value", ["9000", ":9000", "host:", "host:0", "host:65536",
                                       "host:abc", "host:-1", "host:9000x", "host:99999999999999999999",
                                       "node:99999999999999999999", "", "-x:9101", "a b:9000",
                                       "a;b:9000", "a_b:9000", "a/b:9000", "-:9000",
                                       "a:0", "a:65536", "a:9000 ", " a:9000",
                                       f"h{E_ACUTE}:9000",
                                       # HOST is all before the last ':', checked whole.
                                       "a:b c:9000", "a:b;c:9000", "[::1]:x/y:9000"])
    def test_an_endpoint_is_refused(self, value):
        assert not _valid("valid_addr", value)

    @pytest.mark.parametrize("value", ["monitoring", "rec-project", "a", "0", "a_b-c", "9x",
                                       "mon-test", "a--b", "a__b"])
    def test_a_project_is_accepted(self, value):
        assert _valid("valid_project", value)

    @pytest.mark.parametrize("value", ["a.b", "A-b", "_ab", "-ab", "", "a b", "ab/c", "abC",
                                       "Monitoring", f"ab{E_ACUTE}"])
    def test_a_project_is_refused(self, value):
        assert not _valid("valid_project", value)

    @pytest.mark.parametrize("value", ["monitoring-service:test", "lab/monitoring:v1.2",
                                       "monitoring-service", "a", "a.b", "a__b", "a---b",
                                       "a/b/c", "a:_x", "a:X", f"a:{TAG_128}", "a:1.2-rc_3"])
    def test_an_image_is_accepted(self, value):
        assert _valid("valid_image", value)

    @pytest.mark.parametrize("value", ["a-", "a..b", "-a", "a:", "a:-x", "A", f"a:{TAG_128}t",
                                       "a___b", "a/", "/a", "a//b", "a:b:c", "a b", "a.", "",
                                       "a:.x", f"a{E_ACUTE}", "Rec-Image"])
    def test_an_image_is_refused(self, value):
        assert not _valid("valid_image", value)

    @pytest.mark.parametrize("value", ["ab", "a.b", "a_", "0-", "rec-container", "a.",
                                       "monitoring-service", "lab.test"])
    def test_a_container_is_accepted(self, value):
        assert _valid("valid_container", value)

    @pytest.mark.parametrize("value", ["a", "0", "", "_a", ".a", "-a", "Ab", "a b", "a/b",
                                       "a:b", f"a{E_ACUTE}"])
    def test_a_container_is_refused(self, value):
        assert not _valid("valid_container", value)

    @pytest.mark.parametrize("value", ["/opt/monitoring-docker", "/srv/mon_test.2/deploy",
                                       "/A/b-C", "/opt/.hidden", "/opt/x..y", "/opt/..x",
                                       "/opt/x.",
                                       # Trailing and doubled slashes in a valid path
                                       # (amendment 5, C6), one character directories.
                                       "/opt/site/", "/opt//site///", "//opt", "/a", "/_", "/-",
                                       "/..."])
    def test_a_directory_is_accepted(self, value):
        assert _valid("valid_dir", value)

    @pytest.mark.parametrize("value", ["opt/monitoring-docker", "./deploy", "", "/",
                                       "/srv/mon test", "/srv/mon;rm", "/srv/$HOME", "/srv/`id`",
                                       "~/deploy", "/opt/./x", "/opt/../x", "/opt/x/..", "/.",
                                       "/..", "/opt/x/.", f"/opt/{E_ACUTE}",
                                       # The root directory however spelled (amendment 5, C6).
                                       "//", "///", "////", "/./", "/x/../", "//./", "/../"])
    def test_a_directory_is_refused(self, value):
        assert not _valid("valid_dir", value)

    @pytest.mark.parametrize("locale", _locales())
    @pytest.mark.parametrize("value", ["//", "///"])
    def test_the_root_directory_is_refused_in_a_utf8_locale(self, value, locale):
        _require_locale(locale)
        environment = {"LC_ALL": locale, "LANG": locale}
        assert not _valid("valid_dir", value, environment)
        # The control: one more character makes it a directory.
        assert _valid("valid_dir", value + "x", environment)

    @pytest.mark.parametrize("locale", _locales())
    @pytest.mark.parametrize(("function", "value"), [
        ("valid_project", f"a{E_ACUTE}"), ("valid_image", f"a{E_ACUTE}"),
        ("valid_container", f"a{E_ACUTE}"), ("valid_addr", f"a{E_ACUTE}:9000"),
        ("valid_dir", f"/opt/a{E_ACUTE}"), ("valid_project", f"{E_ACUTE}a"),
        ("valid_container", f"{E_ACUTE}ab"), ("valid_image", f"lab/a{E_ACUTE}:v1"),
        # The tag's own sets: its first character, then the others.
        ("valid_image", f"a:{E_ACUTE}x"), ("valid_image", f"a:v{E_ACUTE}"),
        ("valid_addr", f"{E_ACUTE}a:9000"), ("valid_dir", f"/{E_ACUTE}")])
    def test_an_accented_letter_is_refused_in_a_utf8_locale(self, function, value, locale):
        _require_locale(locale)
        environment = {"LC_ALL": locale, "LANG": locale}
        assert not _valid(function, value, environment)
        # The control: the same check takes an ASCII value there.
        ascii_value = value.replace(E_ACUTE, "e")
        assert _valid(function, ascii_value, environment)


CI_LOCALE_FAILURE = ("no {} locale: required in CI (CI is set), the pytest job of "
                     ".github/workflows/ci.yml provides it")
# Every locale case of this file (each parametrized by _locales()), as a node id.
LOCALE_CASES = (
    "tests/test_setup_sh.py::TestValidation::test_an_accented_letter_is_refused_in_a_utf8_locale",
    "tests/test_setup_sh.py::TestEnvReadAsCompose::test_an_em_space_is_no_blank_in_a_utf8_locale",
    "tests/test_setup_sh.py::TestEnvReadAsCompose::test_an_em_space_in_a_name_refuses_the_file",
    "tests/test_setup_sh.py::TestTomlTheUnitWouldLose::test_an_em_space_at_the_end_is_no_blank",
    "tests/test_setup_sh.py::TestValidation::test_the_root_directory_is_refused_in_a_utf8_locale",
    "tests/test_setup_sh.py::TestEnvReadAsCompose::"
    "test_the_white_space_ending_a_value_is_dropped_in_every_locale",
    "tests/test_setup_sh.py::TestEnvStatementsAsCompose::test_statements_values_and_refusals",
    "tests/test_setup_sh.py::TestEnvStatementsAsCompose::"
    "test_a_name_s_value_is_its_last_whole_statement",
    "tests/test_setup_sh.py::TestRefusedEnvFile::test_the_refusal_holds_in_every_locale",
    "tests/test_setup_sh.py::TestRefusedEnvFile::test_keep_keeps_loopback_in_the_note_example",
    "tests/test_setup_sh.py::TestRefusedEnvFile::"
    "test_change_refuses_the_launch_directory_in_a_utf8_locale",
    "tests/test_setup_sh.py::TestRefusedEnvFile::"
    "test_a_value_is_cut_after_200_characters_in_a_utf8_locale",
)
LOCALE_CHILD_TIMEOUT_S = 300


def _locale_c_cases() -> dict[str, int]:
    """The C locale's cases of LOCALE_CASES, per function: those that need no UTF-8
    locale and run in the child (a function absent: none)."""
    return {
        "TestTomlTheUnitWouldLose::test_an_em_space_at_the_end_is_no_blank": len(TOML_DRIVERS),
        "TestEnvReadAsCompose::test_the_white_space_ending_a_value_is_dropped_in_every_locale": 7,
        "TestEnvStatementsAsCompose::test_statements_values_and_refusals":
            len(TestEnvStatementsAsCompose.CASES),
        "TestEnvStatementsAsCompose::test_a_name_s_value_is_its_last_whole_statement": 1,
        "TestRefusedEnvFile::test_the_refusal_holds_in_every_locale": 3,
        "TestRefusedEnvFile::test_keep_keeps_loopback_in_the_note_example": 2,
    }


def _set_ci(monkeypatch, ci: str | None) -> None:
    if ci is None:
        monkeypatch.delenv("CI", raising=False)
    else:
        monkeypatch.setenv("CI", ci)


def _locale_failure(name: str) -> str:
    """What ``_require_locale(name)`` fails with; a skip or an xfail there fails this
    test (pytest.xfail.Exception subclasses pytest.fail.Exception since pytest 9)."""
    try:
        _require_locale(name)
    except pytest.skip.Exception as skipped:
        pytest.fail(f"skipped instead of failing in CI: {skipped}")
    except pytest.xfail.Exception as xfailed:
        pytest.fail(f"xfailed instead of failing in CI: {xfailed}")
    except pytest.fail.Exception as failed:
        assert failed.pytrace is False
        return str(failed)
    pytest.fail("returned instead of failing in CI")


def _locale_skip(name: str) -> str:
    """What ``_require_locale(name)`` skips with outside CI; an xfail (else reported
    xfailed, not failed), a failure or a return there fails this test."""
    try:
        _require_locale(name)
    except pytest.skip.Exception as skipped:
        return str(skipped)
    except pytest.xfail.Exception as xfailed:
        pytest.fail(f"xfailed instead of skipping outside CI: {xfailed}")
    except pytest.fail.Exception as failed:
        pytest.fail(f"failed instead of skipping outside CI: {failed}")
    pytest.fail("returned instead of skipping outside CI")


def _locale_case_outcomes(tmp_path: Path, path: Path, ci: str | None) -> dict[str, tuple[str, str]]:
    """LOCALE_CASES run by a child pytest with PATH=``path``: each case's node id
    mapped to its outcome (passed, skipped, failed, error) and junit message."""
    report = tmp_path / "locale-report.xml"
    # Neither the outer run's CI nor its PYTEST_ADDOPTS (a -k would deselect them).
    env = {key: value for key, value in os.environ.items()
           if key not in ("CI", "PYTEST_ADDOPTS")}
    env["PATH"] = str(path)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if ci is not None:
        env["CI"] = ci
    child = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q",
         f"--junitxml={report}", *LOCALE_CASES],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=False,
        timeout=LOCALE_CHILD_TIMEOUT_S)
    assert report.exists(), child.stdout + child.stderr
    outcomes = {}
    for case in ET.parse(report).iter("testcase"):
        node = f"{case.get('classname').split('.')[-1]}::{case.get('name')}"
        result, message = "passed", ""
        for tag in ("skipped", "failure", "error"):
            element = case.find(tag)
            if element is not None:
                result = {"failure": "failed"}.get(tag, tag)
                # junit writes an xfail as <skipped type="pytest.xfail">: not a skip.
                if tag == "skipped" and element.get("type") != "pytest.skip":
                    result = f"skipped as {element.get('type')}"
                message = element.get("message", "")
        outcomes[node] = (result, message)
    return outcomes


def _case_locale(node: str) -> str | None:
    """The UTF-8 locale a case's id names; None for the C locale's cases."""
    return next((name for name in reversed(UTF8_LOCALES) if name in node.split("[", 1)[1]), None)


@pytest.fixture
def without_locale(tmp_path) -> Path:
    """A PATH directory linking every command of this PATH but ``locale``."""
    bin_dir = tmp_path / "no-locale-bin"
    bin_dir.mkdir()
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        if not directory or not os.path.isdir(directory):
            continue
        for entry in os.scandir(directory):
            target = bin_dir / entry.name
            if (entry.name == "locale" or os.path.lexists(target) or entry.is_dir()
                    or not os.access(entry.path, os.X_OK)):
                continue
            target.symlink_to(entry.path)
    assert shutil.which("locale", path=str(bin_dir)) is None
    assert shutil.which("bash", path=str(bin_dir)) is not None
    return bin_dir


class TestLocaleRule:
    """The locale cases follow ``ci_support``'s rule: a UTF-8 locale ``locale -a``
    does not list fails each of its cases in CI (``CI`` not empty), naming it,
    and skips them elsewhere, the reason ``no <locale> locale``; a listed one
    runs them. Checked on the helper, then on the cases themselves by a child
    pytest whose PATH holds no ``locale`` (so ``locale -a`` lists nothing)."""

    @pytest.mark.parametrize("ci", [None, "", "true"], ids=["unset", "empty", "ci"])
    @pytest.mark.parametrize("listed", ["C.utf8", "C.UTF-8", "c.utf-8"])
    def test_a_listed_locale_runs_its_cases(self, monkeypatch, tmp_path, ci, listed):
        # `locale -a` as glibc prints it (C.utf8), or in another spelling.
        _set_ci(monkeypatch, ci)
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "locale"
        fake.write_text(f"#!/bin/sh\nprintf '%s\\n' POSIX C {listed}\n")
        fake.chmod(0o755)
        monkeypatch.setenv("PATH", str(bin_dir))
        installed = _installed_locales.__wrapped__()
        assert installed == frozenset({"posix", "c", "c.utf8"})
        monkeypatch.setattr(sys.modules[__name__], "_installed_locales", lambda: installed)
        assert _require_locale("C.UTF-8") is None

    @pytest.mark.parametrize("ci", ["true", None], ids=["ci", "unset"])
    def test_a_look_alike_is_not_the_locale(self, monkeypatch, tmp_path, ci):
        # Another codeset, no codeset, a modifier, another language: neither
        # UTF-8 locale is listed, so both are missing.
        _set_ci(monkeypatch, ci)
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "locale"
        fake.write_text("#!/bin/sh\nprintf '%s\\n' POSIX C C.utf16 en_US.utf8 fr_FR "
                        "fr_FR.iso88591 fr_FR@euro fr_FR.utf8@euro xfr_FR.utf8\n")
        fake.chmod(0o755)
        monkeypatch.setenv("PATH", str(bin_dir))
        installed = _installed_locales.__wrapped__()
        assert installed == frozenset({"posix", "c", "c.utf16", "en_us.utf8", "fr_fr",
                                       "fr_fr.iso88591", "fr_fr@euro", "fr_fr.utf8@euro",
                                       "xfr_fr.utf8"})
        monkeypatch.setattr(sys.modules[__name__], "_installed_locales", lambda: installed)
        for name in UTF8_LOCALES:
            if ci:
                assert _locale_failure(name) == CI_LOCALE_FAILURE.format(name)
            else:
                assert _locale_skip(name) == f"no {name} locale"

    def test_without_locale_on_path_none_is_listed(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PATH", str(tmp_path))
        assert _installed_locales.__wrapped__() == frozenset()

    @pytest.mark.parametrize("ci", ["true", "false", "1"])
    @pytest.mark.parametrize("name", UTF8_LOCALES)
    def test_in_ci_a_missing_locale_fails_naming_it(self, monkeypatch, ci, name):
        _set_ci(monkeypatch, ci)
        monkeypatch.setattr(sys.modules[__name__], "_installed_locales", frozenset)
        assert _locale_failure(name) == CI_LOCALE_FAILURE.format(name)

    @pytest.mark.parametrize("ci", [None, ""], ids=["unset", "empty"])
    @pytest.mark.parametrize("name", UTF8_LOCALES)
    def test_elsewhere_a_missing_locale_skips_naming_it(self, monkeypatch, ci, name):
        _set_ci(monkeypatch, ci)
        monkeypatch.setattr(sys.modules[__name__], "_installed_locales", frozenset)
        assert _locale_skip(name) == f"no {name} locale"

    @pytest.mark.parametrize("ci", ["true", None], ids=["ci", "unset"])
    @pytest.mark.parametrize(("listed", "present", "missing"), [
        ("fr_fr.utf8", "fr_FR.UTF-8", "C.UTF-8"),
        ("c.utf8", "C.UTF-8", "fr_FR.UTF-8"),
    ], ids=["fr-listed", "c-listed"])
    def test_each_locale_on_its_own(self, monkeypatch, ci, listed, present, missing):
        # One UTF-8 locale listed, the other not: only the latter's cases miss it.
        _set_ci(monkeypatch, ci)
        monkeypatch.setattr(sys.modules[__name__], "_installed_locales",
                            lambda: frozenset({listed, "c", "posix"}))
        assert _require_locale(present) is None
        if ci:
            assert _locale_failure(missing) == CI_LOCALE_FAILURE.format(missing)
        else:
            assert _locale_skip(missing) == f"no {missing} locale"

    @pytest.mark.parametrize("ci", ["true", None], ids=["ci", "unset"])
    def test_a_name_this_host_lacks_follows_the_rule(self, monkeypatch, ci):
        # The real `locale -a`, a locale no host has.
        _set_ci(monkeypatch, ci)
        fake = "xx_XX.UTF-8"
        if ci:
            assert _locale_failure(fake) == CI_LOCALE_FAILURE.format(fake)
        else:
            assert _locale_skip(fake) == f"no {fake} locale"

    def test_every_case_runs_under_both_locales(self):
        assert _locales() == ["C.UTF-8", "fr_FR.UTF-8"]

    def test_without_locale_in_ci_every_utf8_case_fails_naming_its_locale(self, tmp_path,
                                                                          without_locale):
        outcomes = _locale_case_outcomes(tmp_path, without_locale, ci="true")
        self._assert_cases(outcomes)
        for node, (result, message) in outcomes.items():
            locale = _case_locale(node)
            if locale is None:
                # The C locale's cases need no UTF-8 locale: they run.
                assert (result, message) == ("passed", ""), node
            else:
                # junit's message: pytest's "Failed: " then the test's own text.
                assert (result, message) == (
                    "failed", f"Failed: {CI_LOCALE_FAILURE.format(locale)}"), node

    def test_without_locale_elsewhere_every_utf8_case_skips_naming_its_locale(self, tmp_path,
                                                                             without_locale):
        outcomes = _locale_case_outcomes(tmp_path, without_locale, ci=None)
        self._assert_cases(outcomes)
        for node, (result, message) in outcomes.items():
            locale = _case_locale(node)
            if locale is None:
                assert (result, message) == ("passed", ""), node
            else:
                assert (result, message) == ("skipped", f"no {locale} locale"), node

    @staticmethod
    def _assert_cases(outcomes: dict[str, tuple[str, str]]) -> None:
        """Every locale case ran in the child, under both UTF-8 locales alike."""
        functions = {node.split("[", 1)[0] for node in outcomes}
        assert functions == {case.split("::", 1)[1] for case in LOCALE_CASES}
        for function in functions:
            mine = [node for node in outcomes if node.split("[", 1)[0] == function]
            counts = {name: sum(_case_locale(node) == name for node in mine)
                      for name in UTF8_LOCALES}
            assert counts["C.UTF-8"] == counts["fr_FR.UTF-8"] > 0, (function, counts)
        # The C locale's cases, per function: one per driver of the em space at a
        # TOML's end, and amendment 5's reader cases (_locale_c_cases).
        c_cases: dict[str, int] = {}
        for node in outcomes:
            if _case_locale(node) is None:
                function = node.split("[", 1)[0]
                c_cases[function] = c_cases.get(function, 0) + 1
        assert c_cases == _locale_c_cases()


class TestParseArgs:
    @pytest.mark.parametrize("args", [["--archive", "m.tar.gz"], ["--archive=m.tar.gz"]])
    def test_a_relative_archive_is_made_absolute(self, tmp_path, args):
        # The installers change directory: a relative path would not resolve.
        result = source(f'parse_args {shlex.join(args)}; echo "$ARCHIVE"', cwd=tmp_path)
        assert lines(result) == [str(tmp_path.resolve() / "m.tar.gz")]

    @pytest.mark.parametrize("archive", ["/srv/m.tar.gz", "https://example.org/m.tar.gz",
                                         "http://example.org/m.zip"])
    def test_an_absolute_path_or_a_url_is_kept(self, tmp_path, archive):
        result = source(f'parse_args --archive {archive}; echo "$ARCHIVE"', cwd=tmp_path)
        assert lines(result) == [archive]

    def test_dry_run(self):
        assert lines(source('parse_args --dry-run; echo "$DRY_RUN $ARCHIVE"')) == ["1 "]

    @pytest.mark.parametrize("args", [["--archive"], ["--bogus"]])
    def test_a_bad_option_is_refused(self, args):
        result = source(f"parse_args {shlex.join(args)}; echo parsed")
        assert result.returncode == 1
        assert "parsed" not in result.stdout

    @pytest.mark.parametrize(("env", "expected"), [
        ({}, "/opt/monitoring-docker"), ({"MONITORING_DOCKER_DIR": "/srv/mon"}, "/srv/mon"),
    ], ids=["default", "environment"])
    def test_the_docker_directory_default(self, env, expected):
        assert lines(source('echo "$DOCKER_DIR"', env)) == [expected]


ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
# ADR 0019 amendment 4, 4.2: the names an installer command unsets (`-u NAME`)
# when set (even empty) in the wizard's launch environment and not assigned by
# the command, in this order: the installers' settings and the variables their
# compose files interpolate (DRIVERS and DEBIAN_FRONTEND always assigned).
ISOLATED = ("ARCHIVE BUILD_TESTPTP FORCE_EXTRA INSTALL_DEV INSTALL_SERVICES PTP_STACK SKIP_CLONE "
            "STOP_HOST_PTP TCP_SERVICE TESTPTP_REF UV_PYTHON_INSTALL_DIR MONITORING_CONTROL_ADDR "
            "MONITORING_DATA_ADDR MONITORING_ADECWATTS_CONFIG MONITORING_MCP39F_CONFIG REPO_URL "
            "REPO_REF PTP_ONLY GPIO_EXTRA MONITORING_DOCKER_DIR MONITORING_IMAGE MONITORING_IMAGE_NAME "
            "MONITORING_CONTAINER MONITORING_PROJECT ADECWATTS_CONFIG ADECWATTS_PORT MCP39F_CONFIG "
            "MCP39F_PORT MONITORING_PTP_STACK MONITORING_GPIO_EXTRA").split()
# Every rendered installer command starts so (4.1).
ENV_PREFIX = "env"
FRONTEND = "DEBIAN_FRONTEND=noninteractive"


def shell_words(line: str) -> list[str]:
    """``line``'s words as bash reads them: shlex, but bash itself for a printf %q
    ``$'...'`` word (a newline in a value), which shlex does not know."""
    if "$'" not in line:
        return shlex.split(line)
    result = subprocess.run(["bash", "-c", 'eval "set -- $1"; printf "%s\\0" "$@"', "words", line],
                            capture_output=True, text=True, check=True, timeout=TIMEOUT)
    return result.stdout.split("\0")[:-1]


def split_full(line: str) -> tuple[list[str], list[str], list[str]]:
    """An installer command as the wizard renders it (ADR 0019 amendment 4, 4.1):
    ``env [-u NAME]... DEBIAN_FRONTEND=noninteractive NAME=value... bash ...``, read
    back as a shell would. Its unset names (in order), its assignments after
    DEBIAN_FRONTEND (in order), then the command's words; the form is checked."""
    words = shell_words(line)
    assert words[:1] == [ENV_PREFIX], line
    i, unset = 1, []
    while words[i] == "-u":
        unset.append(words[i + 1])
        i += 2
    assert words[i] == FRONTEND, line
    count = next(j for j in range(i + 1, len(words)) if not ASSIGNMENT.match(words[j]))
    assigns = words[i + 1:count]
    assert words[count] == "bash", line
    # The list's order, each once, none of them assigned too.
    assert unset == [name for name in ISOLATED if name in unset], line
    assert not {word.split("=", 1)[0] for word in assigns} & {*unset, "DEBIAN_FRONTEND"}, line
    return unset, assigns, words[count:]


def split_command(line: str) -> tuple[list[str], list[str]]:
    """An installer command's assignments (sorted, DEBIAN_FRONTEND apart), then the
    command's words (:func:`split_full`)."""
    _, assigns, command = split_full(line)
    return sorted(assigns), command


UNSET_WORDS = re.compile(r" -u (?:" + "|".join(ISOLATED) + r")(?= )")


def no_unset(text: str) -> str:
    """``text`` without its commands' ``-u NAME`` words: what a run shows apart from
    the launch environment's cleanup (4.2), which run_setup checks on every command."""
    return UNSET_WORDS.sub("", text)


def unset_free(screens: list[dict]) -> list[dict]:
    """Each screen with :func:`no_unset` applied to its text."""
    return [{**screen, "text": no_unset(screen.get("text", ""))} if "text" in screen else screen
            for screen in screens]


def expected_unset(environment: dict[str, str], assigns: list[str]) -> list[str]:
    """The ``-u`` names of a command assigning ``assigns`` from ``environment`` (4.2)."""
    assigned = {word.split("=", 1)[0] for word in assigns}
    return [name for name in ISOLATED if name in environment and name not in assigned]


def assert_isolated(line: str, environment: dict[str, str]) -> None:
    """The command ``line`` unsets exactly what ``environment`` sets and it does not assign."""
    unset, assigns, _ = split_full(line)
    assert unset == expected_unset(environment, assigns), line


def rendered(**answers: str) -> tuple[list[str], list[str]]:
    """render_command's line after build_command on ``answers``: variables, command."""
    assigns = "; ".join(f"{name}={shlex.quote(value)}" for name, value in answers.items())
    out = lines(source(f"{assigns}; build_command; render_command"))
    assert len(out) == 1, out
    assert_isolated(out[0], {"PATH": os.environ["PATH"]})
    return split_command(out[0])


class TestBuildCommand:
    """Every answer reaches the installer as a flag or a variable (ADR 0019 s1).

    Checked on render_command's line, read back as a shell would.
    """

    def test_bare_metal_host_from_an_archive(self):
        assert rendered(TARGET="bare-metal", DRIVERS="ppk2", PTP_STACK="host",
                        ARCHIVE="/srv/m.tar.gz") == (
            ["DRIVERS=ppk2"], ["bash", INSTALL_SH, "--archive", "/srv/m.tar.gz", "--ptp", "host"])

    def test_bare_metal_host_from_a_clone(self):
        assert rendered(TARGET="bare-metal", DRIVERS="ppk2", PTP_STACK="host", ARCHIVE="") == (
            ["DRIVERS=ppk2"], ["bash", INSTALL_SH, "--ptp", "host"])

    def test_bare_metal_without_a_stack_installs_no_service(self):
        assert rendered(TARGET="bare-metal", DRIVERS="ppk2,picoscope", PTP_STACK="none",
                        ARCHIVE="/srv/m.tar.gz") == (
            ["DRIVERS=ppk2,picoscope", "INSTALL_SERVICES=0"],
            ["bash", INSTALL_SH, "--archive", "/srv/m.tar.gz"])

    @pytest.mark.parametrize(("stop", "extra"), [("1", ["STOP_HOST_PTP=1"]), ("0", [])])
    def test_bare_metal_container(self, stop, extra):
        assert rendered(TARGET="bare-metal", DRIVERS="ppk2", PTP_STACK="container",
                        STOP_HOST_PTP=stop) == (
            sorted(["DRIVERS=ppk2", *extra]), ["bash", INSTALL_SH, "--ptp", "container"])

    def test_bare_metal_tcp_service(self):
        env, cmd = rendered(TARGET="bare-metal", DRIVERS="ppk2", PTP_STACK="host",
                            TCP_SERVICE="1", CONTROL_ADDR="127.0.0.1:9100",
                            DATA_ADDR="127.0.0.1:9101")
        assert env == ["DRIVERS=ppk2", "MONITORING_CONTROL_ADDR=127.0.0.1:9100",
                       "MONITORING_DATA_ADDR=127.0.0.1:9101"]
        assert cmd.count("--tcp-service") == 1
        assert [word for word in cmd if word != "--tcp-service"] == [
            "bash", INSTALL_SH, "--ptp", "host"]

    def test_bare_metal_tcp_service_without_a_stack(self):
        # A Pi 4B or a PC: no PPS/PTP units, but the TCP unit (install.sh
        # installs it whatever INSTALL_SERVICES).
        env, cmd = rendered(TARGET="bare-metal", DRIVERS="ppk2", PTP_STACK="none",
                            TCP_SERVICE="1", CONTROL_ADDR="0.0.0.0:9000",
                            DATA_ADDR="0.0.0.0:9001")
        assert env == ["DRIVERS=ppk2", "INSTALL_SERVICES=0", "MONITORING_CONTROL_ADDR=0.0.0.0:9000",
                       "MONITORING_DATA_ADDR=0.0.0.0:9001"]
        assert cmd == ["bash", INSTALL_SH, "--tcp-service"]

    def test_bare_metal_without_the_tcp_service_passes_no_endpoint(self):
        assert rendered(TARGET="bare-metal", DRIVERS="ppk2", PTP_STACK="host",
                        TCP_SERVICE="0", CONTROL_ADDR="127.0.0.1:9100",
                        DATA_ADDR="127.0.0.1:9101") == (
            ["DRIVERS=ppk2"], ["bash", INSTALL_SH, "--ptp", "host"])

    @pytest.mark.parametrize("target", ["docker", "bare-metal"])
    @pytest.mark.parametrize(("stop", "extra"), [("1", ["STOP_HOST_PTP=1"]), ("0", [])])
    def test_the_ptp_container(self, target, stop, extra):
        # ADR 0022 s6: --ptp ptp-container on either target, STOP_HOST_PTP=1
        # after the consent.
        installer = INSTALL_DOCKER_SH if target == "docker" else INSTALL_SH
        assert rendered(TARGET=target, DRIVERS="ppk2", PTP_STACK="ptp-container",
                        STOP_HOST_PTP=stop, ARCHIVE="/srv/m.tar.gz") == (
            sorted(["DRIVERS=ppk2", *extra]),
            ["bash", installer, "--archive", "/srv/m.tar.gz", "--ptp", "ptp-container"])

    # host with the three units active only: without them, install.sh runs
    # first (ADR 0019 amendment 2, TestHostUnitsCommand); the others whatever
    # the units.
    @pytest.mark.parametrize(("stack", "active"), [
        ("container", "0"), ("container", "3"), ("ptp-container", "0"), ("ptp-container", "3"),
        ("host", "3"), ("none", "0"), ("none", "3")])
    def test_docker(self, stack, active):
        assert rendered(TARGET="docker", DRIVERS="ppk2", PTP_STACK=stack, HOST_UNITS_ACTIVE=active,
                        ARCHIVE="/srv/m.tar.gz") == (
            ["DRIVERS=ppk2"],
            ["bash", INSTALL_DOCKER_SH, "--archive", "/srv/m.tar.gz", "--ptp", stack])

    def test_docker_from_a_clone(self):
        assert rendered(TARGET="docker", DRIVERS="ppk2", PTP_STACK="container", ARCHIVE="")[1] == [
            "bash", INSTALL_DOCKER_SH, "--ptp", "container"]

    def test_docker_retiring_the_host_units(self):
        assert rendered(TARGET="docker", DRIVERS="ppk2", PTP_STACK="container",
                        STOP_HOST_PTP="1")[0] == ["DRIVERS=ppk2", "STOP_HOST_PTP=1"]

    def test_docker_with_its_own_names_directory_and_endpoints(self):
        assert rendered(TARGET="docker", DRIVERS="ppk2", PTP_STACK="container",
                        CUSTOM_DOCKER="1", IMAGE_NAME="mon-image", CONTAINER_NAME="mon-test",
                        PROJECT_NAME="mon-project", DOCKER_DIR="/srv/mon-test",
                        CONTROL_ADDR="127.0.0.1:9100", DATA_ADDR="127.0.0.1:9101") == (
            sorted(["DRIVERS=ppk2", "MONITORING_IMAGE_NAME=mon-image",
                    "MONITORING_CONTAINER=mon-test", "MONITORING_PROJECT=mon-project",
                    "MONITORING_DOCKER_DIR=/srv/mon-test",
                    "MONITORING_CONTROL_ADDR=127.0.0.1:9100",
                    "MONITORING_DATA_ADDR=127.0.0.1:9101"]),
            ["bash", INSTALL_DOCKER_SH, "--ptp", "container"])

    def test_docker_keeping_the_names_passes_none_of_them(self):
        assert rendered(TARGET="docker", DRIVERS="ppk2", PTP_STACK="container",
                        CUSTOM_DOCKER="0", IMAGE_NAME="mon-image", DOCKER_DIR="/srv/mon-test",
                        CONTROL_ADDR="127.0.0.1:9100")[0] == ["DRIVERS=ppk2"]

    def test_docker_never_gets_the_bare_metal_service_flag(self):
        # An answer left from a visit to the bare-metal screens: install-docker.sh
        # refuses an unknown option.
        assert rendered(TARGET="docker", DRIVERS="ppk2", PTP_STACK="container",
                        TCP_SERVICE="1")[1] == ["bash", INSTALL_DOCKER_SH, "--ptp", "container"]

    def test_a_word_with_a_space_stays_one_word(self):
        assert rendered(TARGET="docker", DRIVERS="ppk2,picoscope", PTP_STACK="container",
                        ARCHIVE="/srv/my archives/m.tar.gz") == (
            ["DRIVERS=ppk2,picoscope"],
            ["bash", INSTALL_DOCKER_SH, "--archive", "/srv/my archives/m.tar.gz",
             "--ptp", "container"])


# The MV2's screens (ADR 0021 s7, maintainer): how each one's text
# starts.
TOML_TEXT = "Adecwatts MV2: configured TOML on this host"
NOT_READABLE = "Not a readable file:"
PORT_TEXT = "Adecwatts MV2: its serial port"
NO_PORT_TEXT = "Adecwatts MV2: no CP2102 serial port"
MV2_ACTION_TEXT = ("Adecwatts MV2 configuration: select a configured TOML or save the bundled "
                   "example.")
# The MCP39F511N's screens (ADR 0023, its wizard addendum; ADR 0021 A1's as
# the model): its action menu's whole text, how its TOML input, port menu and
# no-port question start, and how its own copy refusal ends.
MCP_ACTION_TEXT = "MCP39F511N configuration: select a configured TOML or save the bundled example."
MCP_TOML_PREFIX = "MCP39F511N: configured TOML on this host"
MCP_PORT_PREFIX = "MCP39F511N: its serial port"
MCP_NO_PORT_PREFIX = "MCP39F511N: no MCP2221 serial port"
MCP_COPY_END = "/mcp39f.toml), which the install replaces: give the original or a copy elsewhere."

# The MV2's answers, as its two screens give them.
MV2_ANSWERS = {"MV2_CONFIG": "/srv/my mv2/bench.toml",
               "MV2_PORT": "/dev/serial/by-id/usb-Silicon_Labs_CP2102-if00-port0"}
MV2_CONFIG, MV2_PORT = MV2_ANSWERS["MV2_CONFIG"], MV2_ANSWERS["MV2_PORT"]
# What setup.sh's environment may hold: no source of the command any more (the
# screens only), and never passed on to the installer but by its command.
DECOYS = {"ADECWATTS_CONFIG": "/srv/decoy/env.toml",
          "ADECWATTS_PORT": "/dev/serial/by-id/usb-decoy-if00-port0",
          "MONITORING_ADECWATTS_CONFIG": "/srv/decoy/service.toml"}
MV2_VARIABLES = tuple(DECOYS)
ADECWATTS_DRIVERS = ["adecwatts", "ppk2,adecwatts", "ppk2,picoscope,adecwatts", "adecwatts,picoscope"]


def rendered_in(environment: dict[str, str], **answers: str) -> tuple[list[str], list[str]]:
    """As rendered(), setup.sh's environment holding ``environment``."""
    assigns = "; ".join(f"{name}={shlex.quote(value)}" for name, value in answers.items())
    out = lines(source(f"{assigns}; build_command; render_command", environment))
    assert len(out) == 1, out
    assert_isolated(out[0], {"PATH": os.environ["PATH"], **environment})
    return split_command(out[0])


class TestBuildCommandAdecwatts:
    """The MV2's settings reach the command from the wizard's answers only (ADR 0021 s7).

    Docker with adecwatts: install-docker.sh's ADECWATTS_CONFIG and
    ADECWATTS_PORT, the TOML and port answered; bare metal with adecwatts and
    the TCP unit: install.sh's MONITORING_ADECWATTS_CONFIG, the TOML answered;
    none of the three otherwise, a stale answer (adecwatts unticked, the unit
    declined, the other target's) included. The environment setup.sh runs in
    is no source of them (the screens only, maintainer): this
    replaces the passing on of its ADECWATTS_CONFIG and ADECWATTS_PORT.
    """

    @pytest.mark.parametrize("environment", [{}, DECOYS], ids=["clean", "decoys"])
    @pytest.mark.parametrize("drivers", ADECWATTS_DRIVERS)
    def test_docker_with_adecwatts_passes_the_toml_and_the_port_answered(self, drivers,
                                                                         environment):
        # Before the command, as variables; a path with a space stays one word.
        assert rendered_in(environment, TARGET="docker", DRIVERS=drivers, PTP_STACK="none",
                           **MV2_ANSWERS) == (
            sorted([f"DRIVERS={drivers}", f"ADECWATTS_CONFIG={MV2_CONFIG}",
                    f"ADECWATTS_PORT={MV2_PORT}"]),
            ["bash", INSTALL_DOCKER_SH, "--ptp", "none"])

    def test_docker_with_adecwatts_and_its_own_names_passes_both(self):
        # The host's units active: install-docker.sh alone (without them,
        # TestHostUnitsCommand).
        env, cmd = rendered_in(DECOYS, TARGET="docker", DRIVERS="adecwatts", HOST_UNITS_ACTIVE="3",
                               PTP_STACK="host", CUSTOM_DOCKER="1", IMAGE_NAME="mon-image",
                               CONTAINER_NAME="mon-test", PROJECT_NAME="mon-project",
                               DOCKER_DIR="/srv/mon-test", CONTROL_ADDR="127.0.0.1:9100",
                               DATA_ADDR="127.0.0.1:9101", **MV2_ANSWERS)
        assert env == sorted([
            "DRIVERS=adecwatts", f"ADECWATTS_CONFIG={MV2_CONFIG}", f"ADECWATTS_PORT={MV2_PORT}",
            "MONITORING_IMAGE_NAME=mon-image", "MONITORING_CONTAINER=mon-test",
            "MONITORING_PROJECT=mon-project", "MONITORING_DOCKER_DIR=/srv/mon-test",
            "MONITORING_CONTROL_ADDR=127.0.0.1:9100", "MONITORING_DATA_ADDR=127.0.0.1:9101"])
        assert cmd == ["bash", INSTALL_DOCKER_SH, "--ptp", "host"]

    @pytest.mark.parametrize("environment", [{}, DECOYS], ids=["clean", "decoys"])
    def test_docker_never_passes_the_tcp_unit_s_variable(self, environment):
        # TCP_SERVICE=1 left from a visit to the bare-metal screens.
        assert rendered_in(environment, TARGET="docker", DRIVERS="ppk2,adecwatts",
                           PTP_STACK="container", TCP_SERVICE="1", **MV2_ANSWERS) == (
            sorted(["DRIVERS=ppk2,adecwatts", f"ADECWATTS_CONFIG={MV2_CONFIG}",
                    f"ADECWATTS_PORT={MV2_PORT}"]),
            ["bash", INSTALL_DOCKER_SH, "--ptp", "container"])

    @pytest.mark.parametrize("environment", [{}, DECOYS], ids=["clean", "decoys"])
    @pytest.mark.parametrize("drivers", ["adecwatts", "ppk2,adecwatts", "picoscope,adecwatts"])
    @pytest.mark.parametrize("stack", ["host", "none"])
    def test_bare_metal_with_adecwatts_and_the_tcp_unit_passes_the_toml_to_the_service(
            self, stack, drivers, environment):
        # MV2_PORT (an answer left from the Docker screens) is install-docker.sh's only.
        env, cmd = rendered_in(environment, TARGET="bare-metal", DRIVERS=drivers,
                               PTP_STACK=stack, TCP_SERVICE="1", CONTROL_ADDR="127.0.0.1:9100",
                               DATA_ADDR="127.0.0.1:9101", **MV2_ANSWERS)
        assert env == sorted([f"DRIVERS={drivers}",
                              *(["INSTALL_SERVICES=0"] if stack == "none" else []),
                              "MONITORING_CONTROL_ADDR=127.0.0.1:9100",
                              "MONITORING_DATA_ADDR=127.0.0.1:9101",
                              f"MONITORING_ADECWATTS_CONFIG={MV2_CONFIG}"])
        assert cmd == ["bash", INSTALL_SH, *(["--ptp", stack] if stack != "none" else []),
                       "--tcp-service"]

    NONE_CASES = [
        ({"TARGET": "bare-metal", "DRIVERS": "adecwatts", "PTP_STACK": "host", "TCP_SERVICE": "0"},
         ["DRIVERS=adecwatts"], ["bash", INSTALL_SH, "--ptp", "host"]),
        ({"TARGET": "bare-metal", "DRIVERS": "ppk2,adecwatts", "PTP_STACK": "none"},
         ["DRIVERS=ppk2,adecwatts", "INSTALL_SERVICES=0"], ["bash", INSTALL_SH]),
        ({"TARGET": "bare-metal", "DRIVERS": "ppk2", "PTP_STACK": "host", "TCP_SERVICE": "1",
          "CONTROL_ADDR": "0.0.0.0:9000", "DATA_ADDR": "0.0.0.0:9001"},
         ["DRIVERS=ppk2", "MONITORING_CONTROL_ADDR=0.0.0.0:9000",
          "MONITORING_DATA_ADDR=0.0.0.0:9001"],
         ["bash", INSTALL_SH, "--ptp", "host", "--tcp-service"]),
        ({"TARGET": "docker", "DRIVERS": "ppk2", "PTP_STACK": "container"},
         ["DRIVERS=ppk2"], ["bash", INSTALL_DOCKER_SH, "--ptp", "container"]),
        ({"TARGET": "docker", "DRIVERS": "ppk2,picoscope", "PTP_STACK": "none", "TCP_SERVICE": "1"},
         ["DRIVERS=ppk2,picoscope"], ["bash", INSTALL_DOCKER_SH, "--ptp", "none"]),
    ]
    NONE_IDS = ["bare-metal-without-the-unit", "bare-metal-no-stack-without-the-unit",
                "bare-metal-unit-without-adecwatts", "docker-without-adecwatts",
                "docker-without-adecwatts-unit-left"]

    @pytest.mark.parametrize("environment", [{}, DECOYS], ids=["clean", "decoys"])
    @pytest.mark.parametrize(("answers", "env", "cmd"), NONE_CASES, ids=NONE_IDS)
    def test_otherwise_none_of_the_three(self, answers, env, cmd, environment):
        # The MV2's answers given before (a TOML and a port left) change nothing.
        assert rendered_in(environment, **answers, **MV2_ANSWERS) == (sorted(env), cmd)


def next_steps(**answers: str) -> list[str]:
    """next_steps' lines after ``answers``."""
    assigns = "; ".join(f"{name}={shlex.quote(value)}" for name, value in answers.items())
    return lines(source(f"{assigns}; next_steps"))


def adecwatts_lines(steps: list[str]) -> list[str]:
    return [line for line in steps if line.startswith("Adecwatts:")]


class TestNextSteps:
    """The lines after an install: with adecwatts, where the MV2's TOML and port went, or how
    to give the MV2 its TOML (maintainer)."""

    # A CM4 with its host stack; a Docker deployment kept on its defaults, and
    # a test deployment with its own directory.
    BARE = {"TARGET": "bare-metal", "PTP_STACK": "host", "BOARD": "cm4"}
    DOCKER = {"TARGET": "docker", "PTP_STACK": "none", "BOARD": "pi4",
              "DOCKER_DIR": "/opt/monitoring-docker", "CONTAINER_NAME": "monitoring-service"}
    TEST_DOCKER = {**DOCKER, "DOCKER_DIR": "/srv/mon-test", "CONTAINER_NAME": "mon-test"}
    # Bare metal without the TCP unit: the line as it was.
    BARE_LINE = ("Adecwatts: write its TOML (adecwatts/examples/adecwatts.example.toml); run with "
                 "--driver adecwatts --driver-config <toml>, and for the TCP service set "
                 "MONITORING_ADECWATTS_CONFIG=<toml> in /etc/default/monitoring-service.")

    @pytest.mark.parametrize("drivers", ["adecwatts", "ppk2,adecwatts", "picoscope,adecwatts",
                                         "ppk2,picoscope,adecwatts"])
    def test_bare_metal_with_adecwatts_names_the_cli_option_and_the_service_variable(self,
                                                                                    drivers):
        steps = next_steps(DRIVERS=drivers, **self.BARE)
        (line,) = adecwatts_lines(steps)
        assert "--driver-config" in line
        assert "MONITORING_ADECWATTS_CONFIG" in line
        # The other lines, those of an install without it.
        assert [step for step in steps if step != line] == next_steps(
            DRIVERS=self.without_adecwatts(drivers), **self.BARE)

    @staticmethod
    def without_adecwatts(drivers: str) -> str:
        """A PPK2 or a PicoScope install to compare with: the "Check it:" line follows the PPK2."""
        return "ppk2" if "ppk2" in drivers.split(",") else "picoscope"

    @pytest.mark.parametrize(("drivers", "check"), [
        ("ppk2", "monitoring --list-drivers; monitoring --check"),
        ("picoscope,ppk2", "monitoring --list-drivers; monitoring --check"),
        ("picoscope,adecwatts,mcp39f", "monitoring --list-drivers"),
    ])
    def test_the_check_is_offered_with_the_ppk2_only(self, drivers, check):
        # monitoring --check opens the PPK2, the CLI's default driver.
        steps = next_steps(DRIVERS=drivers, **self.BARE)
        assert [line for line in steps if line.startswith("Check it:")] == [f"Check it:  {check}"]
        assert "--check" not in "\n".join(step for step in steps if not step.startswith("Check it:"))

    @pytest.mark.parametrize("answers", [{}, MV2_ANSWERS], ids=["no-answer", "answers-left"])
    @pytest.mark.parametrize("drivers", ["adecwatts", "ppk2,adecwatts", "picoscope,adecwatts"])
    def test_bare_metal_without_the_tcp_unit_keeps_its_line(self, drivers, answers):
        # A TOML and a port answered on the Docker screens, then bare metal
        # without the unit: the line as it was.
        steps = next_steps(DRIVERS=drivers, TCP_SERVICE="0", **self.BARE, **answers)
        assert adecwatts_lines(steps) == [self.BARE_LINE]

    @pytest.mark.parametrize("drivers", ["adecwatts", "ppk2,adecwatts", "picoscope,adecwatts",
                                         "ppk2,picoscope,adecwatts"])
    def test_bare_metal_with_the_tcp_unit_names_the_toml_the_service_reads(self, drivers):
        steps = next_steps(DRIVERS=drivers, TCP_SERVICE="1", **self.BARE, **MV2_ANSWERS)
        (line,) = adecwatts_lines(steps)
        for part in (MV2_CONFIG, "MONITORING_ADECWATTS_CONFIG", "/etc/default/monitoring-service",
                     "--driver adecwatts --driver-config"):
            assert part in line, line
        assert MV2_PORT not in line
        assert [step for step in steps if step != line] == next_steps(
            DRIVERS=self.without_adecwatts(drivers), TCP_SERVICE="1", **self.BARE)

    @pytest.mark.parametrize("deployment", ["default", "test"])
    @pytest.mark.parametrize("drivers", ["adecwatts", "ppk2,adecwatts", "picoscope,adecwatts",
                                         "ppk2,picoscope,adecwatts"])
    def test_docker_with_adecwatts_names_the_toml_its_deployed_copy_and_the_port(self, drivers,
                                                                                deployment):
        settings = self.DOCKER if deployment == "default" else self.TEST_DOCKER
        steps = next_steps(DRIVERS=drivers, **settings, **MV2_ANSWERS)
        (line,) = adecwatts_lines(steps)
        assert MV2_CONFIG in line, line
        assert f"{settings['DOCKER_DIR']}/adecwatts.toml" in line, line
        assert MV2_PORT in line, line
        # Each named as what it is, in the summary's words: the two answers
        # swapped (both paths) would still pass the checks above.
        assert f"TOML {MV2_CONFIG}" in line, line
        assert f"port {MV2_PORT}" in line, line
        # The wizard gave install-docker.sh both settings: nothing left to set.
        assert "install-docker.sh needs" not in line, line
        assert [step for step in steps if step != line] == next_steps(DRIVERS="ppk2", **settings)

    @pytest.mark.parametrize("answers", [{}, {**MV2_ANSWERS, "TCP_SERVICE": "1"}],
                             ids=["no-answer", "answers-left"])
    @pytest.mark.parametrize("drivers", ["ppk2", "picoscope", "ppk2,picoscope"])
    @pytest.mark.parametrize("target", ["bare-metal", "docker"])
    def test_without_adecwatts_nothing_about_it(self, drivers, target, answers):
        steps = next_steps(DRIVERS=drivers, **(self.BARE if target == "bare-metal" else self.DOCKER),
                           **answers)
        assert steps
        assert not [line for line in steps if "adecwatts" in line.lower()], steps
        assert not [line for line in steps if MV2_CONFIG in line or MV2_PORT in line], steps


def summary(**answers: str) -> list[str]:
    """summary_text's lines after build_command on ``answers``."""
    assigns = "; ".join(f"{name}={shlex.quote(value)}" for name, value in answers.items())
    return lines(source(f"{assigns}; build_command; summary_text"))


class TestSummaryAdecwatts:
    """The summary's Adecwatts line: the TOML and port the command passes to install-docker.sh,
    or the TOML the TCP unit reads; none otherwise (maintainer)."""

    @pytest.mark.parametrize("drivers", ADECWATTS_DRIVERS)
    def test_docker_with_adecwatts_shows_the_toml_and_the_port(self, drivers):
        out = summary(TARGET="docker", DRIVERS=drivers, PTP_STACK="none", **MV2_ANSWERS)
        assert adecwatts_lines(out) == [f"Adecwatts:    TOML {MV2_CONFIG}, port {MV2_PORT}"]

    @pytest.mark.parametrize("drivers", ["adecwatts", "ppk2,adecwatts", "picoscope,adecwatts"])
    def test_bare_metal_with_adecwatts_and_the_tcp_unit_shows_the_toml_it_reads(self, drivers):
        out = summary(TARGET="bare-metal", DRIVERS=drivers, PTP_STACK="host", TCP_SERVICE="1",
                      CONTROL_ADDR="0.0.0.0:9000", DATA_ADDR="0.0.0.0:9001", **MV2_ANSWERS)
        assert adecwatts_lines(out) == [f"Adecwatts:    TOML {MV2_CONFIG}, read by the TCP service"]

    @pytest.mark.parametrize("answers", [
        {"TARGET": "bare-metal", "DRIVERS": "adecwatts", "PTP_STACK": "host", "TCP_SERVICE": "0"},
        {"TARGET": "bare-metal", "DRIVERS": "ppk2", "PTP_STACK": "none", "TCP_SERVICE": "1"},
        {"TARGET": "docker", "DRIVERS": "ppk2", "PTP_STACK": "container"},
        {"TARGET": "docker", "DRIVERS": "picoscope", "PTP_STACK": "none", "TCP_SERVICE": "1"},
    ], ids=["bare-metal-without-the-unit", "bare-metal-unit-without-adecwatts",
            "docker-without-adecwatts", "docker-without-adecwatts-unit-left"])
    def test_otherwise_no_adecwatts_line(self, answers):
        # The MV2's answers left from earlier screens are not shown.
        out = summary(**answers, **MV2_ANSWERS)
        assert adecwatts_lines(out) == []
        assert not [line for line in out if MV2_CONFIG in line or MV2_PORT in line], out


def summary_block(out: list[str]) -> list[str]:
    """The summary's PPS/PTP line and the lines that continue it (14 spaces in)."""
    start = next(i for i, line in enumerate(out) if line.startswith("PPS/PTP:"))
    block = [out[start]]
    for line in out[start + 1:]:
        if not (line.startswith(" " * 14) and line.strip()):
            break
        block.append(line)
    return block


SLAVE_LINE = ("PPS/PTP:   wait for ptp4l to reach SLAVE (a minute or two) before a PPS/PTP "
              "acquisition.")
# The PTP container's name, <container>-ptp, for the names these tests give.
PTP_CONTAINER_NAME = re.compile(r"\b(monitoring-service|mon-test)-ptp\b")


class TestPtpContainerLines:
    """The PTP container in the summary and the next steps (ADR 0022 s6).

    On Docker with ptp-container, under the PPS/PTP line, the container the
    command deploys (<CONTAINER_NAME>-ptp, a changed name included), and in the
    next steps its log command; the SLAVE line as for any stack.
    """

    @pytest.mark.parametrize(("names", "container"), [
        ({}, "monitoring-service-ptp"),
        ({"CUSTOM_DOCKER": "1", "CONTAINER_NAME": "mon-test"}, "mon-test-ptp"),
    ], ids=["default-name", "changed-name"])
    def test_the_summary_names_the_ptp_container(self, names, container):
        out = summary(TARGET="docker", DRIVERS="ppk2", PTP_STACK="ptp-container", **names)
        assert summary_block(out) == ["PPS/PTP:      ptp-container",
                                      f"              container {container}"]
        # The service's container as before.
        deployment = [line for line in out if line.startswith("Deployment:")]
        assert deployment == [f"Deployment:   image monitoring-service, container "
                              f"{names.get('CONTAINER_NAME', 'monitoring-service')}, "
                              "project monitoring"]

    def test_the_summary_with_the_units_retired_too(self):
        out = lines(source("TARGET=docker; DRIVERS=ppk2; PTP_STACK=ptp-container; "
                           "STOP_HOST_PTP=1; HOST_UNITS_IN_USE=(pps-enable.service); "
                           "build_command; summary_text"))
        block = summary_block(out)
        assert block[0] == "PPS/PTP:      ptp-container"
        assert sorted(block[1:]) == sorted(["              stop and disable: pps-enable.service",
                                            "              container monitoring-service-ptp"])

    @pytest.mark.parametrize(("target", "stack"), [
        ("bare-metal", "ptp-container"), ("docker", "container"), ("docker", "host"),
        ("docker", "none"), ("bare-metal", "host"),
    ])
    def test_no_ptp_container_line_otherwise(self, target, stack):
        # Bare metal: install.sh deploys no container (install-docker.sh
        # --ptp-only does, run by hand). Docker's host on its three active
        # units: no other line (without them, TestHostUnitsSummary).
        out = summary(TARGET=target, DRIVERS="ppk2", PTP_STACK=stack, HOST_UNITS_ACTIVE="3")
        assert summary_block(out) == [f"PPS/PTP:      {stack}"]
        assert not [line for line in out if PTP_CONTAINER_NAME.search(line)], out

    @pytest.mark.parametrize(("names", "container"), [
        ({}, "monitoring-service"),
        ({"CONTAINER_NAME": "mon-test", "DOCKER_DIR": "/srv/mon-test"}, "mon-test"),
    ], ids=["default-name", "changed-name"])
    def test_the_next_steps_give_its_log(self, names, container):
        steps = next_steps(TARGET="docker", DRIVERS="ppk2", PTP_STACK="ptp-container",
                           BOARD="cm4", **{"CONTAINER_NAME": "monitoring-service",
                                           "DOCKER_DIR": "/opt/monitoring-docker", **names})
        assert [line for line in steps if line.startswith("PTP:")] == [
            f"PTP:       docker logs -f {container}-ptp"]
        assert f"Logs:      docker logs -f {container}" in steps
        assert SLAVE_LINE in steps

    @pytest.mark.parametrize(("target", "stack"), [
        ("docker", "container"), ("docker", "host"), ("docker", "none"), ("bare-metal", "host"),
        ("bare-metal", "ptp-container"),
    ])
    def test_no_ptp_log_line_otherwise(self, target, stack):
        # Bare metal with ptp-container too: install.sh deploys no container
        # (as the summary, test_no_ptp_container_line_otherwise).
        steps = next_steps(TARGET=target, DRIVERS="ppk2", PTP_STACK=stack, BOARD="cm4",
                           CONTAINER_NAME="monitoring-service")
        assert not [line for line in steps
                    if line.startswith("PTP:") or PTP_CONTAINER_NAME.search(line)], steps
        assert (SLAVE_LINE in steps) == (stack != "none")


# The MV2's USB-serial bridge (ADR 0021 s7), and the USB IDs of other chips.
CP2102_IDS = ("10c4", "ea60")
OTHER_CHIPS = {"ch340": ("1a86", "7523"), "cp2105": ("10c4", "ea70"), "ftdi": ("0403", "6001"),
               "ea60-of-another-vendor": ("1a86", "ea60"), "another-silicon-labs": ("10c4", "ea61")}


def cp2102_link(serial: str) -> str:
    """A CP2102's name in /dev/serial/by-id, as udev gives it (the bench MV2's: 0001)."""
    return f"usb-Silicon_Labs_CP2102_USB_to_UART_Bridge_Controller_{serial}-if00-port0"


LINK_1, LINK_2, LINK_3 = cp2102_link("0001"), cp2102_link("0002"), cp2102_link("0010")
PPK2_LINK = "usb-Nordic_Semiconductor_PPK2_E761E53F2A6B-if01"
# A CP2102 whose product string its maker rewrote (Silicon Labs' tools allow
# it): its by-id name says nothing of the chip, its IDs are a CP2102's.
MAKER_LINK = "usb-Adecwatts_MV2_6I_A1B2C3-if00-port0"


def serial_port(sys_root: Path, dev_root: Path, name: str, tty: str, usb=CP2102_IDS, *,
                acm: bool = False, node: bool = True, sysfs: bool = True,
                target: str | None = None) -> None:
    """A USB serial port as udev and the kernel show it (checked on a CP2102).

    ``dev_root/serial/by-id/<name>`` links to ``../../<tty>``, whose node is a
    regular file standing for the tty (``node`` False: missing, the link
    dangles), or to ``target`` (an absolute path, a real character device:
    install-docker.sh tests ``-c``). ``sys_root/class/tty/<the target's
    basename>`` links into ``sys_root/devices`` as the kernel's does: for a
    usb-serial tty (ttyUSB) its ``device`` is the port under the interface, so
    ``device/../..`` is the USB device holding ``idVendor`` and ``idProduct``
    (``usb``); for a cdc-acm tty (``acm``, the PPK2's ttyACM) ``device`` is
    the interface, so ``device/../..`` is the hub above the device. ``sysfs``
    False: no sysfs entry at all.
    """
    tty_name = Path(target).name if target else tty
    if sysfs:
        hub = sys_root / "devices" / "usb9"
        hub.mkdir(parents=True, exist_ok=True)
        (hub / "idVendor").write_text("1d6b\n")
        (hub / "idProduct").write_text("0002\n")
        device = hub / f"9-{tty_name}"
        device.mkdir()
        (device / "idVendor").write_text(f"{usb[0]}\n")
        (device / "idProduct").write_text(f"{usb[1]}\n")
        if acm:
            interface = device / f"{device.name}:1.1"
            entry = interface / "tty" / tty_name
            entry.mkdir(parents=True)
            (entry / "device").symlink_to(f"../../../{interface.name}")
        else:
            entry = device / f"{device.name}:1.0" / tty_name / "tty" / tty_name
            entry.mkdir(parents=True)
            (entry / "device").symlink_to(f"../../../{tty_name}")
        classes = sys_root / "class" / "tty"
        classes.mkdir(parents=True, exist_ok=True)
        (classes / tty_name).symlink_to(os.path.relpath(entry, classes))
    by_id = dev_root / "serial" / "by-id"
    by_id.mkdir(parents=True, exist_ok=True)
    if target:
        (by_id / name).symlink_to(target)
        return
    (by_id / name).symlink_to(f"../../{tty}")
    if node:
        (dev_root / tty).touch()


def cp2102_ports(tmp_path: Path) -> list[str]:
    """cp2102_ports' lines, SYS_ROOT and DEV_ROOT the fake trees under ``tmp_path``."""
    result = source("cp2102_ports", {"SYS_ROOT": str(tmp_path / "sys"),
                                     "DEV_ROOT": str(tmp_path / "dev")})
    # A probe of an absent directory prints no error under the screens.
    assert result.stderr == "", result.stderr
    return result.stdout.splitlines()


class TestCp2102Ports:
    """cp2102_ports: the /dev/serial/by-id links the MV2's port screen offers, by name.

    A link is offered when it resolves to a tty whose USB device is a CP2102
    (10c4:ea60), read as SYS_ROOT/class/tty/<the link target's
    basename>/device/../../idVendor and idProduct (maintainer).
    """

    def test_none_without_a_by_id_directory(self, tmp_path):
        (tmp_path / "sys").mkdir()
        (tmp_path / "dev").mkdir()
        assert cp2102_ports(tmp_path) == []

    def test_none_in_an_empty_by_id_directory(self, tmp_path):
        (tmp_path / "sys").mkdir()
        (tmp_path / "dev" / "serial" / "by-id").mkdir(parents=True)
        assert cp2102_ports(tmp_path) == []

    def test_each_cp2102_by_name(self, tmp_path):
        # Made out of name order.
        for name, tty in ((LINK_3, "ttyUSB2"), (LINK_1, "ttyUSB0"), (LINK_2, "ttyUSB1")):
            serial_port(tmp_path / "sys", tmp_path / "dev", name, tty)
        assert cp2102_ports(tmp_path) == [LINK_1, LINK_2, LINK_3]

    def test_a_link_to_a_character_device(self, tmp_path):
        # install-docker.sh's -c holds for it: the end-to-end tests' port.
        serial_port(tmp_path / "sys", tmp_path / "dev", LINK_1, "", target="/dev/null")
        assert cp2102_ports(tmp_path) == [LINK_1]

    def test_a_cp2102_is_told_by_its_ids_not_its_name(self, tmp_path):
        # Both ways: a CP2102 whose name does not say so is offered, a CH340
        # named as the CP2102s are is not; by name (A before S).
        serial_port(tmp_path / "sys", tmp_path / "dev", LINK_1, "ttyUSB0")
        serial_port(tmp_path / "sys", tmp_path / "dev", cp2102_link("0009"), "ttyUSB4",
                    OTHER_CHIPS["ch340"])
        serial_port(tmp_path / "sys", tmp_path / "dev", MAKER_LINK, "ttyUSB3")
        assert cp2102_ports(tmp_path) == [MAKER_LINK, LINK_1]

    @pytest.mark.parametrize("other", [
        *[pytest.param({"usb": ids}, id=name) for name, ids in OTHER_CHIPS.items()],
        pytest.param({"name": PPK2_LINK, "usb": ("1915", "c00a"), "acm": True, "tty": "ttyACM0"},
                     id="ppk2-acm"),
        # The CP2102's own IDs a level too close to the tty: a cdc-acm layout.
        pytest.param({"usb": CP2102_IDS, "acm": True, "tty": "ttyACM1"}, id="cp2102-ids-on-acm"),
        pytest.param({"node": False}, id="dangling"),
        pytest.param({"sysfs": False}, id="no-sysfs-entry"),
    ])
    def test_only_a_cp2102_link_that_resolves(self, tmp_path, other):
        serial_port(tmp_path / "sys", tmp_path / "dev", LINK_2, "ttyUSB1")
        options = {"name": LINK_1, "tty": "ttyUSB0", **other}
        serial_port(tmp_path / "sys", tmp_path / "dev", options.pop("name"), options.pop("tty"),
                    **options)
        assert cp2102_ports(tmp_path) == [LINK_2]


# ------------------------------------------------------------ the wizard ----

# whiptail's stand-in. It logs each screen as a JSON line; a question (yesno,
# menu, checklist, inputbox) takes the next answer of the queue, [kind, exit
# status, answer], and writes the answer on stderr as whiptail does; an infobox
# or a msgbox only informs and takes none. A msgbox exits STUB_MSGBOX_STATUS: 0
# (its OK) by default, 255 for Esc, which whiptail returns when Esc closes a
# msgbox as on any other box. A screen the queue does not expect,
# or an answer whiptail could not give (a menu tag or a checklist tag the screen
# does not offer), is logged as UNEXPECTED and the wizard's session is killed. A
# checklist without --separate-output answers as whiptail does then: the tags
# quoted, on one line. A menu answered None is Enter, as whiptail 0.52 takes it:
# the --default-item when the menu offers it, else its first item. A menu's
# tags and descriptions are both logged. An answer may carry a fourth element,
# a command (argv) run as that answer is given, before the wizard reads it: the
# host changing between two screens (a device plugged in or out); its failure
# is UNEXPECTED.
WHIPTAIL_PY = r'''
import json, os, signal, subprocess, sys

BOXES = ("--infobox", "--msgbox", "--yesno", "--menu", "--checklist", "--inputbox")
# Parsed as whiptail 0.52's popt does: an option's value is the next argument,
# whatever it starts with; "--" ends the options; before it, any other argument
# starting with '-' (a box's text or initial value included) is an option, and
# one whiptail does not know exits 1 at once, before any box, naming it.
WITH_VALUE = ("--title", "--yes-button", "--no-button", "--default-item")
FLAGS = (*BOXES, "--scrolltext", "--defaultno", "--separate-output")
argv = sys.argv[1:]
values, flags, positional = {}, [], []
i = 0
while i < len(argv):
    arg = argv[i]
    if arg == "--":
        positional += argv[i + 1:]
        break
    if arg.startswith("-") and arg != "-":
        if arg in WITH_VALUE:
            values[arg] = argv[i + 1]
            i += 1
        elif arg in FLAGS:
            flags.append(arg)
        else:
            sys.stderr.write(f"{arg}: unknown option\n")
            sys.exit(1)
    else:
        positional.append(arg)
    i += 1
(box_flag,) = [flag for flag in flags if flag in BOXES]


def option(name):
    return values.get(name)


def unexpected(expected, reason):
    with open(os.environ["STUB_SCREENS"], "a") as log:
        log.write(json.dumps({"kind": "UNEXPECTED", "expected": expected, "reason": reason}) + "\n")
    # Only ever the wizard's own session, never the test runner's group.
    if os.getpgrp() == os.getsid(0):
        os.killpg(os.getpgrp(), signal.SIGKILL)
    sys.exit(255)


screen = {"kind": box_flag[2:], "text": positional[0], "yes": option("--yes-button"),
          "no": option("--no-button"), "default": option("--default-item"),
          "defaultno": "--defaultno" in flags, "separate_output": "--separate-output" in flags}
if screen["kind"] == "menu":
    screen["items"] = positional[4::2]
    screen["descriptions"] = positional[5::2]
elif screen["kind"] == "checklist":
    rest = positional[4:]
    screen["items"] = [[tag, state] for tag, state in zip(rest[0::3], rest[2::3])]
    screen["labels"] = rest[1::3]
elif screen["kind"] == "inputbox":
    screen["init"] = positional[3] if len(positional) > 3 else ""

with open(os.environ["STUB_SCREENS"], "a") as log:
    log.write(json.dumps(screen) + "\n")
if screen["kind"] == "infobox":
    sys.exit(0)
if screen["kind"] == "msgbox":
    sys.exit(int(os.environ.get("STUB_MSGBOX_STATUS", "0")))

with open(os.environ["STUB_QUEUE"]) as queue:
    answers = json.load(queue)
with open(os.environ["STUB_INDEX"]) as index:
    position = int(index.read() or 0)
expected = answers[position] if position < len(answers) else None
if expected is None or expected[0] != screen["kind"]:
    unexpected(expected, "another screen")
kind, status, answer = expected[:3]
if status == 0 and kind == "menu" and answer is None:
    # Enter: the item highlighted, --default-item when offered, else the first.
    answer = screen["default"] if screen["default"] in screen["items"] else screen["items"][0]
if status == 0 and kind == "menu" and answer not in screen["items"]:
    unexpected(expected, f"not offered: {screen['items']}")
if status == 0 and kind == "checklist":
    tags = answer.split()
    offered = [tag for tag, _ in screen["items"]]
    if any(tag not in offered for tag in tags):
        unexpected(expected, f"not offered: {offered}")
    if not screen["separate_output"]:
        answer = " ".join(f'"{tag}"' for tag in tags)
if len(expected) > 3:
    try:
        # Its output kept off the answer (stderr) and the screen.
        failed = subprocess.run(expected[3], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=10).returncode != 0
    except (OSError, subprocess.TimeoutExpired):
        failed = True
    if failed:
        unexpected(expected, "its hook failed")
with open(os.environ["STUB_INDEX"], "w") as index:
    index.write(str(position + 1))
sys.stderr.write(answer)
sys.exit(status)
'''

# The host's commands the probes run, each logging to STUB_CALLS. systemctl and
# pgrep answer from STUB_ACTIVE, STUB_ENABLED, STUB_PTP4L and STUB_PHC2SYS;
# docker (docker_stub_support's, written by Host) has its daemon unreachable
# unless STUB_DOCKER_UP is set, then answers info, and ps and inspect from
# STUB_CONTAINERS ("name:state" words), as the real CLI does; every download
# host answers but STUB_NET_DOWN's; ss lists the sockets of STUB_LISTEN (one
# per line, nothing by default), only those on the local port of a
# "sport = :PORT" filter when it is given one, as the real ss does.
STUBS = {
    "systemctl": """\
echo "systemctl $*" >> "$STUB_CALLS"
case "$1" in
    is-active) case " ${STUB_ACTIVE:-} " in *" $2 "*) echo active ;; *) echo inactive; exit 3 ;; esac ;;
    is-enabled) case " ${STUB_ENABLED:-} " in *" $2 "*) echo enabled ;; *) echo disabled; exit 1 ;; esac ;;
    show) echo 0 ;;
esac
""",
    "pgrep": """\
echo "pgrep $*" >> "$STUB_CALLS"
case "$2" in
    ptp4l) pids="${STUB_PTP4L:-}" ;;
    phc2sys) pids="${STUB_PHC2SYS:-}" ;;
    *) pids="" ;;
esac
[ -n "$pids" ] || exit 1
for pid in $pids; do echo "$pid"; done
""",
    "curl": """\
echo "curl $*" >> "$STUB_CALLS"
if [ -n "${STUB_NET_DOWN:-}" ]; then
    case "$*" in *"$STUB_NET_DOWN"*) exit 7 ;; esac
fi
""",
    "apt-get": 'echo "apt-get $*" >> "$STUB_CALLS"\n',
    # Its argv one word per line in STUB_CALLS.usermod.argv; STUB_USERMOD_EXIT
    # set: it prints to stdout and stderr, then exits with it.
    "usermod": """\
echo "usermod $*" >> "$STUB_CALLS"
printf '%s\\n' "$@" > "$STUB_CALLS.usermod.argv"
if [ -n "${STUB_USERMOD_EXIT:-}" ]; then
    echo "usermod output"
    echo "usermod error output" >&2
    exit "$STUB_USERMOD_EXIT"
fi
""",
    "ss": """\
[ -n "${STUB_LISTEN:-}" ] || exit 0
port=""
for arg in "$@"; do
    found="$(printf '%s' "$arg" | sed -n 's/.*sport = :\\([0-9][0-9]*\\).*/\\1/p')"
    [ -z "$found" ] || port="$found"
done
printf '%s\\n' "$STUB_LISTEN" | while read -r state recv send local peer; do
    if [ -z "$port" ] || [ "${local##*:}" = "$port" ]; then
        echo "$state $recv $send $local $peer"
    fi
done
""",
    "clear": "",
    "ldconfig": 'printf "%s" "${STUB_LDCONFIG:-}"\n',
    "uname": 'if [ "$1" = -m ]; then echo "${STUB_ARCH}"; else echo Linux; fi\n',
    "getent": """\
[ "$1" = group ] || exit 2
case " ${STUB_GROUPS:-} " in *" $2 "*) echo "$2:x:100:" ;; *) exit 2 ;; esac
""",
}

# The installers beside the copy of setup.sh. Sourced, as the wizard reads the
# PTP state through install.sh's own functions: those of the real script, whose
# main does not run when sourced. Run: record how (INSTALLER_RECORD, the last
# installer run; INSTALLER_RECORD.<name> and .<name>.env, each one's own; its
# argv as printf %q gives it, one word per line, in .<name>.argv), append
# "start <name>" and, once it ends, "end <name> <status>" to
# INSTALLER_RECORD.events, print "output of <name>", wait
# INSTALLER_DELAY_<key> seconds if set, then exit INSTALLER_EXIT_<key>, else
# INSTALLER_EXIT (<key>: install_sh, install_docker_sh).
INSTALLER_STUB = """#!/usr/bin/env bash
if [ "${BASH_SOURCE[0]}" != "$0" ]; then
    . @REAL@
    return 0
fi
name="$(basename "$0")"
key="${name//[.-]/_}"
echo "start $name" >> "$INSTALLER_RECORD.events"
{
    if [ -t 0 ]; then echo "stdin=terminal"; else echo "stdin=other"; fi
    echo "fd0=$(readlink /proc/self/fd/0)"
    for arg in "$@"; do echo "arg=$arg"; done
} > "$INSTALLER_RECORD"
cp "$INSTALLER_RECORD" "$INSTALLER_RECORD.$name"
printf '%q\\n' "$@" > "$INSTALLER_RECORD.$name.argv"
env > "$INSTALLER_RECORD.env"
cp "$INSTALLER_RECORD.env" "$INSTALLER_RECORD.$name.env"
echo "installer $name" >> "$STUB_CALLS"
echo "installer output"
echo "installer error output" >&2
echo "output of $name"
delay="INSTALLER_DELAY_$key"
[ -z "${!delay:-}" ] || sleep "${!delay}"
status="INSTALLER_EXIT_$key"
status="${!status:-${INSTALLER_EXIT:-0}}"
echo "end $name $status" >> "$INSTALLER_RECORD.events"
exit "$status"
"""

LIBPS2000A = "\tlibps2000a.so.2 (libc6,x86-64) => /opt/picoscope/lib/libps2000a.so.2\n"


@dataclass
class Host:
    """A fake host: a CM4 with its PHC's PPS, on aarch64, nothing installed."""

    root: Path
    extra: dict[str, str] = field(default_factory=lambda: {"STUB_ARCH": "aarch64"})
    path: str = field(default_factory=lambda: os.environ["PATH"])

    def __post_init__(self):
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for name, body in STUBS.items():
            (self.bin / name).write_text(f"#!/bin/sh\n{body}")
        write_docker_stub(self.bin, self.root, calls_env="STUB_CALLS",
                          containers_env="STUB_CONTAINERS", daemon_env="STUB_DOCKER_UP",
                          other="fail")
        (self.bin / "id").write_text(
            '#!/bin/sh\nif [ "$1" = -nG ]; then echo "${STUB_USER_GROUPS:-}"; exit 0; fi\n'
            f'exec {shlex.quote(shutil.which("id"))} "$@"\n')
        stub = self.root / "whiptail.py"
        stub.write_text(WHIPTAIL_PY)
        self.whiptail = self.bin / "whiptail"
        self.whiptail.write_text(
            f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -I {shlex.quote(str(stub))} "$@"\n')
        for path in self.bin.iterdir():
            path.chmod(0o755)
        # The copy of setup.sh the runs use, beside the stub installers.
        wizard = self.root / "wizard"
        wizard.mkdir()
        self.setup_sh = wizard / "setup.sh"
        shutil.copy2(SETUP_SH, self.setup_sh)
        example = wizard / "adecwatts" / "examples"
        example.mkdir(parents=True)
        shutil.copy2(REPO_ROOT / "adecwatts/examples/adecwatts.example.toml",
                     example / "adecwatts.example.toml")
        # The MCP39F511N's example, bundled beside setup.sh as in the .run.
        (wizard / "mcp39f" / "examples").mkdir(parents=True)
        shutil.copy2(REPO_ROOT / "mcp39f/examples/mcp39f.example.toml",
                     wizard / "mcp39f" / "examples" / "mcp39f.example.toml")
        self.install_sh, self.install_docker_sh = wizard / "install.sh", wizard / "install-docker.sh"
        for installer, real in ((self.install_sh, INSTALL_SH),
                                (self.install_docker_sh, INSTALL_DOCKER_SH)):
            installer.write_text(INSTALLER_STUB.replace("@REAL@", shlex.quote(real)))
            installer.chmod(0o755)
        self.probes = fake_board(self.root, CM4)
        self.install_dir = self.root / "opt" / "monitoring"
        self.docker_dir = self.root / "opt" / "monitoring-docker"
        (self.root / "log").mkdir()
        self.log_file = self.root / "log" / "monitoring-install.log"
        self.screens_log = self.root / "screens.jsonl"
        self.calls_log = self.root / "calls.log"
        self.queue = self.root / "queue.json"
        self.index = self.root / "queue.index"
        self.record = self.root / "installer.record"
        # The TCP service's unit: not installed unless a test writes it.
        self.tcp_unit = self.root / "monitoring-service.service"

    def model(self, model: str | None) -> None:
        path = Path(self.probes["DEVICE_TREE_MODEL"])
        if model is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(model.encode() + b"\0")

    def usb(self, name: str, vendor: str, product: str) -> None:
        device = Path(self.probes["SYS_ROOT"]) / "bus" / "usb" / "devices" / name
        device.mkdir(parents=True)
        (device / "idVendor").write_text(f"{vendor}\n")
        (device / "idProduct").write_text(f"{product}\n")

    def serial(self, name: str, tty: str = "", usb=CP2102_IDS, **options) -> str:
        """A serial port on this host (:func:`serial_port`); its by-id path."""
        serial_port(Path(self.probes["SYS_ROOT"]), Path(self.probes["DEV_ROOT"]), name, tty, usb,
                    **options)
        return self.port(name)

    def port(self, name: str) -> str:
        """The by-id path of the link ``name``, as the wizard passes it."""
        return f"{self.probes['DEV_ROOT']}/serial/by-id/{name}"

    def plug(self, name: str, tty: str) -> list[str]:
        """A hook (the stub's fourth element) plugging a CP2102 in: ``name`` to ``tty``."""
        staging = self.root / f"plugged-{tty}"
        serial_port(staging / "sys", staging / "dev", name, tty)
        # The same tree merged into SYS_ROOT and DEV_ROOT, links kept.
        return ["cp", "-a", f"{staging}/.", f"{self.root}/"]

    def unplug(self, name: str) -> list[str]:
        """A hook removing the by-id link ``name``: its device unplugged."""
        return ["rm", f"{self.probes['DEV_ROOT']}/serial/by-id/{name}"]

    def toml(self, relative: str = "bench.toml") -> Path:
        """A readable TOML for the MV2 under this host's root."""
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('[device]\nport = "/dev/serial/by-id/usb-Silicon_Labs_CP2102"\n')
        return path

    def without_curl(self, tools: Path) -> None:
        """No curl on PATH: its stub removed, the rest of PATH through ``tools``."""
        (self.bin / "curl").unlink()
        self.path = str(tools)

    def env(self) -> dict[str, str]:
        return {
            "PATH": f"{self.bin}{os.pathsep}{self.path}",
            "WHIPTAIL": str(self.whiptail), **self.probes,
            "INSTALL_DIR": str(self.install_dir), "MONITORING_DOCKER_DIR": str(self.docker_dir),
            "TCP_SERVICE_UNIT": str(self.tcp_unit),
            "LOG_FILE": str(self.log_file), "STUB_SCREENS": str(self.screens_log),
            "STUB_CALLS": str(self.calls_log), "STUB_QUEUE": str(self.queue),
            "STUB_INDEX": str(self.index), "INSTALLER_RECORD": str(self.record), **self.extra,
        }

    def calls(self) -> list[str]:
        return self.calls_log.read_text().splitlines() if self.calls_log.exists() else []

    def installer_run(self) -> tuple[list[str], dict[str, str]]:
        """What the stub installer recorded: its lines, and its environment."""
        environment = {}
        for line in (self.root / "installer.record.env").read_text().splitlines():
            name, sep, value = line.partition("=")
            if sep:
                environment[name] = value
        return self.record.read_text().splitlines(), environment

    def installer_run_of(self, installer: str) -> tuple[list[str], dict[str, str]]:
        """As :meth:`installer_run`, for the stub ``installer`` (install.sh, install-docker.sh)."""
        environment = {}
        for line in (self.root / f"installer.record.{installer}.env").read_text().splitlines():
            name, sep, value = line.partition("=")
            if sep:
                environment[name] = value
        return (self.root / f"installer.record.{installer}").read_text().splitlines(), environment

    def argv_of(self, installer: str) -> list[str]:
        """The stub ``installer``'s argv, one ``printf %q`` word per line."""
        return (self.root / f"installer.record.{installer}.argv").read_text().splitlines()

    def events(self) -> list[str]:
        """The stub installers' "start <name>" and "end <name> <status>" lines, in order."""
        path = self.root / "installer.record.events"
        return path.read_text().splitlines() if path.exists() else []


@pytest.fixture
def host(tmp_path) -> Host:
    return Host(tmp_path)


@pytest.fixture(scope="session")
def tools_without_curl(tmp_path_factory) -> Path:
    """A directory linking every command on PATH but curl."""
    tools = tmp_path_factory.mktemp("tools-without-curl")
    for directory in os.environ["PATH"].split(os.pathsep):
        try:
            entries = list(Path(directory).iterdir())
        except OSError:
            continue
        for entry in entries:
            link = tools / entry.name
            if entry.name == "curl" or link.is_symlink():
                continue
            if entry.is_file() and os.access(entry, os.X_OK):
                link.symlink_to(entry)
    assert not (tools / "curl").exists()
    return tools


@dataclass
class Run:
    returncode: int
    stdout: str
    stderr: str
    screens: list[dict]

    @property
    def kinds(self) -> list[str]:
        return [screen["kind"] for screen in self.screens]

    @property
    def questions(self) -> list[str]:
        """The screens' kinds, but the msgboxes, which only inform."""
        return [kind for kind in self.kinds if kind != "msgbox"]


def _drain(leader: int, proc: subprocess.Popen) -> bytes:
    """Read the terminal until every process holding it is gone, at most TIMEOUT."""
    chunks = []
    deadline = time.monotonic() + TIMEOUT
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            pytest.fail(f"setup.sh did not finish within {TIMEOUT} s")
        ready, _, _ = select.select([leader], [], [], min(remaining, 1.0))
        if not ready:
            continue
        try:
            data = os.read(leader, 65536)
        except OSError:  # EIO: no process holds the terminal any more
            break
        if not data:
            break
        chunks.append(data)
    try:
        proc.wait(timeout=max(deadline - time.monotonic(), 1))
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        pytest.fail(f"setup.sh did not exit within {TIMEOUT} s")
    return b"".join(chunks)


def run_setup(host: Host, answers: list, *args: str, stdin_tty: bool = True,
              stdout_tty: bool = True, as_root: bool = False, cwd: Path | None = None,
              launch: tuple[str, ...] | None = None) -> Run:
    """Run the copy of setup.sh ``args`` on a terminal, whiptail answering ``answers``.

    ``args`` default to --dry-run. ``as_root``: sourced, with its root check
    stubbed, after checking that its commands name the stub installers. ``cwd``:
    the working directory it starts in (the host's root by default). ``launch``:
    the words that start it (its absolute path by default), not with ``as_root``.
    """
    assert not (as_root and launch), "launch is ignored as root"
    if not args and not as_root:
        args = ("--dry-run",)
    host.queue.write_text(json.dumps(answers))
    host.index.write_text("0")
    host.screens_log.unlink(missing_ok=True)
    if as_root:
        guard = "\n".join(
            f"TARGET={target}; build_command; "
            f'[[ "$(render_command)" == *{shlex.quote(str(installer))}* ]] || '
            f'{{ echo "the command does not name the stub {installer.name}" >&2; exit 99; }}'
            for target, installer in (("bare-metal", host.install_sh),
                                      ("docker", host.install_docker_sh)))
        # Docker's host stack without its active units (ADR 0019 amendment 2):
        # each line of the command, one or two, names a stub.
        stubs = " || ".join(f'"$line" == *{shlex.quote(str(installer))}*'
                            for installer in (host.install_sh, host.install_docker_sh))
        guard += ("\nTARGET=docker; PTP_STACK=host; HOST_UNITS_ACTIVE=0; build_command\n"
                  f"while IFS= read -r line; do [[ {stubs} ]] || "
                  '{ echo "a command line names no stub installer: $line" >&2; exit 99; }; '
                  "done < <(render_command)")
        # The guard in a subshell: main starts from the script's own state, no
        # command built (PRE_CMD, CMD) and no answer set, as when it is run.
        script = "\n".join([f"source {shlex.quote(str(host.setup_sh))}", f"(\n{guard}\n) || exit 99",
                            "is_root() { return 0; }", 'main "$@"'])
        argv = ["bash", "-c", script, "setup-test", *args]
    else:
        argv = [*(launch or (str(host.setup_sh),)), *args]
    out_file, err_file = host.root / "stdout.txt", host.root / "stderr.txt"
    leader, follower = os.openpty()
    try:
        with open(out_file, "wb") as out, open(err_file, "wb") as err:
            proc = subprocess.Popen(argv,
                                    stdin=follower if stdin_tty else subprocess.DEVNULL,
                                    stdout=follower if stdout_tty else out, stderr=err,
                                    env=host.env(), cwd=cwd or host.root,
                                    start_new_session=True)
        os.close(follower)
        follower = -1
        output = _drain(leader, proc)
    finally:
        if follower >= 0:
            os.close(follower)
        os.close(leader)
    stdout = output.decode().replace("\r\n", "\n") if stdout_tty else out_file.read_text()
    screens = ([json.loads(line) for line in host.screens_log.read_text().splitlines()]
               if host.screens_log.exists() else [])
    unexpected = [screen for screen in screens if screen["kind"] == "UNEXPECTED"]
    assert not unexpected, (f"a screen the answers did not expect: {screens}\n"
                            f"stderr: {err_file.read_text()}")
    assert proc.returncode != 99, err_file.read_text()
    # Every answer given was asked for: a question the wizard skipped shows.
    assert int(host.index.read_text() or 0) == len(answers), (
        f"answers left unasked: {answers[int(host.index.read_text() or 0):]}; screens: {screens}")
    # Every command printed (a dry run's) or shown (a summary's) unsets exactly
    # the listed names this launch environment sets and it does not assign
    # (ADR 0019 amendment 4, 4.2).
    shown = [*command_lines(stdout), *(line for screen in screens if screen["kind"] == "yesno"
                                       for line in command_lines(screen["text"]))]
    for line in shown:
        assert_isolated(line[line.index(ENV_PREFIX + " "):] if not line.startswith(ENV_PREFIX)
                        else line, host.env())
    return Run(proc.returncode, stdout, err_file.read_text(), screens)


def yes() -> list:
    return ["yesno", 0, ""]


def no() -> list:
    return ["yesno", 1, ""]


def menu(tag: str) -> list:
    return ["menu", 0, tag]


def enter_menu() -> list:
    """Enter on a menu: the item it highlights (the stub's None)."""
    return ["menu", 0, None]


def checklist(*tags: str) -> list:
    return ["checklist", 0, "".join(f"{tag}\n" for tag in tags)]


def text(value: str) -> list:
    return ["inputbox", 0, value]


def cancel(kind: str) -> list:
    return [kind, 1, ""]


def esc(kind: str) -> list:
    return [kind, 255, ""]


def hooked(answer: list, hook: list[str]) -> list:
    """``answer``, the host changed by ``hook`` as it is given (the stub's fourth element)."""
    return [*answer, hook]


def highlighted(screen: dict) -> str:
    """The item a menu highlights, as whiptail 0.52 does: --default-item if offered, else the first."""
    return screen["default"] if screen["default"] in screen["items"] else screen["items"][0]


def printed_command(stdout: str) -> tuple[list[str], list[str]]:
    """The installer's command the summary printed: its variables (sorted), then the command."""
    found = []
    for line in stdout.splitlines():
        try:
            words = shlex.split(line)
        except ValueError:
            continue
        if any(word == "bash" and following.endswith(("/install.sh", "/install-docker.sh"))
               for word, following in zip(words, words[1:])):
            found.append(line)
    assert len(found) == 1, stdout
    return split_command(found[0])


def command_lines(text: str) -> list[str]:
    """The installer command lines in ``text`` (a summary, a log, stdout), in order."""
    found = []
    for line in text.splitlines():
        try:
            words = shlex.split(line)
        except ValueError:
            continue
        if any(word == "bash" and following.endswith(("/install.sh", "/install-docker.sh"))
               for word, following in zip(words, words[1:])):
            found.append(line)
    return found


def printed_commands(stdout: str) -> list[tuple[list[str], list[str]]]:
    """Each installer command printed, in order: its variables (sorted), then the command."""
    return [split_command(line) for line in command_lines(stdout)]


def printf_q(words: list[str]) -> list[str]:
    """Each word as bash's printf %q gives it."""
    if not words:
        return []
    result = subprocess.run(["bash", "-c", 'printf "%q\\n" "$@"', "q", *words],
                            capture_output=True, text=True, check=True, timeout=TIMEOUT)
    quoted = result.stdout.splitlines()
    assert len(quoted) == len(words), quoted
    return quoted


def shell_line(env: list[str], cmd: list[str], unset: list[str] | tuple[str, ...] = ()) -> str:
    """A command as render_command gives it (ADR 0019 amendment 4, 4.1): ``env``, a
    ``-u NAME`` per ``unset``, DEBIAN_FRONTEND, the variables, the command; each word
    as bash's printf %q gives it, joined by single spaces."""
    words = [ENV_PREFIX, *(word for name in unset for word in ("-u", name)), FRONTEND, *env, *cmd]
    return " ".join(printf_q(words))


def tree_of(root: Path) -> dict[str, bytes | None]:
    """Every path under ``root``, relative: a file's bytes, None for a directory."""
    return {str(path.relative_to(root)): (None if path.is_dir() else path.read_bytes())
            for path in sorted(root.rglob("*"))}


def assert_nothing_changed(host: Host, deployment: dict[str, bytes] | None = None,
                           installed: dict[str, bytes | None] | None = None) -> None:
    """No change: ``deployment`` the Docker deployment in place (its files), None for none;
    ``installed`` the bare-metal install in place (:func:`tree_of`), None for none."""
    calls = host.calls()
    assert not [call for call in calls if call.split()[0] in ("apt-get", "usermod", "installer")]
    assert all(call.split()[1] in ("is-active", "is-enabled", "show")
               for call in calls if call.startswith("systemctl ")), calls
    assert all(call.split()[1] in ("info", "ps") for call in calls if call.startswith("docker ")), calls
    assert not host.record.exists()
    # Neither stub installer ran: none of their records or events.
    assert sorted(path.name for path in host.root.glob("installer.record*")) == []
    assert not host.log_file.exists()
    if installed is None:
        assert not host.install_dir.exists()
    else:
        assert tree_of(host.install_dir) == installed
    if deployment is None:
        assert not host.docker_dir.exists()
    else:
        assert {path.name: path.read_bytes() for path in host.docker_dir.iterdir()} == deployment


# The screens up to the drivers', from the infobox.
START = ["infobox", "yesno", "yesno", "menu", "checklist"]


class TestPreflight:
    @pytest.mark.parametrize(("stdin_tty", "stdout_tty"), [
        (False, False), (True, False), (False, True)], ids=["neither", "stdin-only", "stdout-only"])
    def test_without_a_terminal_it_exits_1(self, host, stdin_tty, stdout_tty):
        run = run_setup(host, [], stdin_tty=stdin_tty, stdout_tty=stdout_tty)
        assert run.returncode == 1
        assert run.screens == []
        assert_nothing_changed(host)

    @pytest.mark.skipif(os.geteuid() == 0, reason="needs a user other than root")
    def test_without_root_only_a_dry_run_is_allowed(self, host):
        run = run_setup(host, [], "--archive", "/srv/m.tar.gz")
        assert run.returncode == 1
        assert run.screens == []
        assert_nothing_changed(host)


WHIPTAIL_MISSING = "[ERROR] whiptail is missing: sudo apt-get install whiptail\n"
WHIPTAIL_QUESTION = ("[INFO] whiptail, which this wizard needs, is missing. Install it with "
                     "apt-get? [y/N] ")
NO_TERMINAL = ("[ERROR] No terminal: run install.sh or install-docker.sh with their flags instead "
               "(README).\n")
NO_APT_GET = "[ERROR] apt-get not found: the installers support Debian and Raspberry Pi OS.\n"


@pytest.fixture(scope="session")
def tools_without_apt_get(tmp_path_factory) -> Path:
    """A directory linking every command on PATH but apt-get."""
    tools = tmp_path_factory.mktemp("tools-without-apt-get")
    for directory in os.environ["PATH"].split(os.pathsep):
        try:
            entries = list(Path(directory).iterdir())
        except OSError:
            continue
        for entry in entries:
            link = tools / entry.name
            if entry.name == "apt-get" or link.is_symlink():
                continue
            if entry.is_file() and os.access(entry, os.X_OK):
                link.symlink_to(entry)
    assert not (tools / "apt-get").exists()
    return tools


@dataclass
class TypedRun:
    returncode: int
    stderr: str
    screens: list[dict]
    unread: bytes


def run_typed(host: Host, answers: list, typed: bytes, *args: str, as_root: bool = False
              ) -> TypedRun:
    """The copy of setup.sh ``args`` on a terminal whose input already holds ``typed``,
    whiptail answering ``answers``; also the typed input left unread once it ended.

    The test keeps the terminal's own side open, so what setup.sh did not read
    is still there to read. ``as_root``: sourced, its root check stubbed.
    """
    host.queue.write_text(json.dumps(answers))
    host.index.write_text("0")
    host.screens_log.unlink(missing_ok=True)
    if as_root:
        script = "\n".join([f"source {shlex.quote(str(host.setup_sh))}",
                            "is_root() { return 0; }", 'main "$@"'])
        argv = ["bash", "-c", script, "setup-test", *args]
    else:
        argv = [str(host.setup_sh), *args]
    err_file = host.root / "stderr.txt"
    leader, follower = os.openpty()
    try:
        os.write(leader, typed)
        with open(err_file, "wb") as err:
            proc = subprocess.Popen(argv, stdin=follower, stdout=follower, stderr=err,
                                    env=host.env(), cwd=host.root, start_new_session=True)
        deadline = time.monotonic() + TIMEOUT
        while proc.poll() is None:
            if time.monotonic() > deadline:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
                pytest.fail(f"setup.sh did not finish within {TIMEOUT} s")
            ready, _, _ = select.select([leader], [], [], 0.1)
            if ready:
                os.read(leader, 65536)
        os.set_blocking(follower, False)
        try:
            unread = os.read(follower, 65536)
        except BlockingIOError:
            unread = b""
    finally:
        os.close(follower)
        os.close(leader)
    screens = ([json.loads(line) for line in host.screens_log.read_text().splitlines()]
               if host.screens_log.exists() else [])
    assert not [screen for screen in screens if screen["kind"] == "UNEXPECTED"], screens
    assert int(host.index.read_text() or 0) == len(answers), screens
    return TypedRun(proc.returncode, err_file.read_text(), screens, unread)


def apt_calls(host: Host) -> list[str]:
    return [call for call in host.calls() if call.split()[0] == "apt-get"]


class TestWhiptailMissing:
    """A dry run never installs whiptail (ADR 0019, amendment 5, C5): missing, it ends
    in preflight with the diagnostic, root or not: no question, nothing read from the
    terminal, no apt-get, no screen, exit 1. A real run as root keeps asking first."""

    @staticmethod
    def _missing(host: Host) -> None:
        """WHIPTAIL a path where none is (the dev PC's own whiptail not taken); apt-get
        installs it there, as the real one would."""
        target = host.root / "later" / "whiptail"
        target.parent.mkdir()
        host.extra["WHIPTAIL"] = str(target)
        (host.bin / "apt-get").write_text(
            '#!/bin/sh\necho "apt-get $*" >> "$STUB_CALLS"\n'
            f'[ "$1" != install ] || cp {shlex.quote(str(host.whiptail))} {shlex.quote(str(target))}\n')

    @pytest.mark.parametrize("root", [
        True, pytest.param(False, marks=pytest.mark.skipif(os.geteuid() == 0,
                                                           reason="needs a user other than root"))],
        ids=["as-root", "not-root"])
    def test_a_dry_run_ends_with_the_diagnostic(self, host, root):
        self._missing(host)
        run = run_typed(host, [], b"y\n", "--dry-run", as_root=root)
        assert run.returncode == 1
        assert run.stderr == WHIPTAIL_MISSING
        assert run.screens == []
        assert apt_calls(host) == []
        # The y queued before the start is still there: nothing read it.
        assert run.unread == b"y\n"
        assert_nothing_changed(host)

    @pytest.mark.parametrize("answer", [b"n\n", b"\n", b"no\n", b"x\n"],
                             ids=["n", "enter", "no", "other"])
    def test_a_real_run_as_root_asks_and_any_other_answer_exits(self, host, answer):
        self._missing(host)
        run = run_typed(host, [], answer, as_root=True)
        assert run.returncode == 1
        assert run.stderr == WHIPTAIL_QUESTION
        assert run.screens == []
        assert apt_calls(host) == []
        # The control of the dry run's unread input: the question read it.
        assert run.unread == b""
        assert_nothing_changed(host)

    def test_a_real_run_as_root_installs_it_on_y(self, host):
        self._missing(host)
        run = run_typed(host, [cancel("yesno"), yes()], b"y\n", as_root=True)
        assert run.returncode == 1
        assert run.stderr == WHIPTAIL_QUESTION
        assert apt_calls(host) == ["apt-get update", "apt-get install -y whiptail"]
        assert names(Run(run.returncode, "", run.stderr, run.screens)) == [
            "infobox", "welcome", "abort"]
        assert run.unread == b""

    @pytest.mark.parametrize("root", [
        True, pytest.param(False, marks=pytest.mark.skipif(os.geteuid() == 0,
                                                           reason="needs a user other than root"))],
        ids=["as-root", "not-root"])
    def test_with_whiptail_a_dry_run_proceeds(self, host, root):
        run = run_typed(host, [cancel("yesno"), yes()], b"y\n", "--dry-run", as_root=root)
        assert run.returncode == 1
        assert run.stderr == ""
        assert names(Run(run.returncode, "", run.stderr, run.screens)) == [
            "infobox", "welcome", "abort"]
        assert apt_calls(host) == []
        assert run.unread == b"y\n"
        assert_nothing_changed(host)

    # The checks before whiptail's keep their order (C5): root for a real run, a
    # terminal, apt-get; a run failing one ends with that one's message alone.
    @staticmethod
    def _without_apt_get(host: Host, tools: Path) -> None:
        (host.bin / "apt-get").unlink()
        host.path = str(tools)

    @pytest.mark.parametrize("apt", ["with-apt-get", "without-apt-get"])
    @pytest.mark.parametrize("root", [
        True, pytest.param(False, marks=pytest.mark.skipif(os.geteuid() == 0,
                                                           reason="needs a user other than root"))],
        ids=["as-root", "not-root"])
    def test_a_dry_run_without_a_terminal_ends_with_its_message(self, host, tools_without_apt_get,
                                                                root, apt):
        self._missing(host)
        if apt == "without-apt-get":
            self._without_apt_get(host, tools_without_apt_get)
        run = run_setup(host, [], "--dry-run", stdin_tty=False, as_root=root)
        assert run.returncode == 1
        assert run.stderr == NO_TERMINAL
        assert run.screens == []
        assert apt_calls(host) == []
        assert_nothing_changed(host)

    # (A real run not as root ends at the root check: the next test.)
    @pytest.mark.parametrize(("root", "args"), [
        (True, ("--dry-run",)), (True, ()),
        pytest.param(False, ("--dry-run",), marks=pytest.mark.skipif(
            os.geteuid() == 0, reason="needs a user other than root"))],
        ids=["as-root-dry-run", "as-root-real-run", "not-root-dry-run"])
    def test_without_apt_get_a_run_ends_with_its_message(self, host, tools_without_apt_get, root,
                                                         args):
        self._missing(host)
        self._without_apt_get(host, tools_without_apt_get)
        run = run_typed(host, [], b"y\n", *args, as_root=root)
        assert run.returncode == 1
        assert run.stderr == NO_APT_GET
        assert run.screens == []
        # No question: the y queued before the start is still there.
        assert run.unread == b"y\n"
        assert_nothing_changed(host)

    @pytest.mark.skipif(os.geteuid() == 0, reason="needs a user other than root")
    def test_a_real_run_not_as_root_ends_at_the_root_check_first(self, host, tools_without_apt_get):
        self._missing(host)
        self._without_apt_get(host, tools_without_apt_get)
        run = run_setup(host, [], "--archive", "/srv/m.tar.gz", stdin_tty=False)
        assert run.returncode == 1
        assert run.stderr == f"[ERROR] Run it as root: sudo {host.setup_sh}\n"
        assert run.screens == []
        assert_nothing_changed(host)


class TestDryRun:
    """--dry-run: probe, ask, print the summary with the command, change nothing."""

    def test_bare_metal_on_a_cm4(self, host):
        run = run_setup(host, [yes(), yes(), menu("bare-metal"), checklist("ppk2"), menu("host"),
                               no(), yes()])
        assert run.returncode == 0, run.stderr
        assert run.kinds == [*START, "menu", "yesno", "yesno"]
        infobox, welcome, hardware, target, drivers, ptp, _, summary = run.screens
        assert (welcome["yes"], welcome["no"]) == ("Continue", "Abort")
        assert (hardware["yes"], hardware["no"]) == ("Continue", "Back")
        assert sorted(target["items"]) == ["bare-metal", "docker"]
        assert drivers["separate_output"]
        # ADR 0021 s7: adecwatts offered, after the two others; ADR 0023:
        # mcp39f after it.
        assert [tag for tag, _ in drivers["items"]] == ["ppk2", "picoscope", "adecwatts", "mcp39f"]
        assert (ptp["items"], ptp["default"]) == (["host", "none"], "host")
        assert (summary["yes"], summary["no"]) == ("Print", "Back")
        assert printed_command(run.stdout) == (
            ["DRIVERS=ppk2"], ["bash", str(host.install_sh), "--ptp", "host"])
        assert_nothing_changed(host)

    def test_the_archive_reaches_the_command(self, host):
        run = run_setup(host, [yes(), yes(), menu("bare-metal"), checklist("ppk2"), menu("host"),
                               no(), yes()], "--dry-run", "--archive", "m.tar.gz")
        assert run.returncode == 0, run.stderr
        # Relative to where the wizard was started, made absolute.
        assert printed_command(run.stdout)[1] == [
            "bash", str(host.install_sh), "--archive", str(host.root.resolve() / "m.tar.gz"),
            "--ptp", "host"]
        assert_nothing_changed(host)

    def test_bare_metal_with_the_tcp_service(self, host):
        run = run_setup(host, [yes(), yes(), menu("bare-metal"), checklist("ppk2"), menu("host"),
                               yes(), text("127.0.0.1:9100"), text("127.0.0.1:9101"), yes()])
        assert run.returncode == 0, run.stderr
        assert run.kinds == [*START, "menu", "yesno", "inputbox", "inputbox", "yesno"]
        env, cmd = printed_command(run.stdout)
        assert env == ["DRIVERS=ppk2", "MONITORING_CONTROL_ADDR=127.0.0.1:9100",
                       "MONITORING_DATA_ADDR=127.0.0.1:9101"]
        assert sorted(cmd) == sorted(["bash", str(host.install_sh), "--ptp", "host",
                                      "--tcp-service"])
        assert_nothing_changed(host)

    def test_docker_with_its_own_names_directory_and_endpoints(self, host):
        # Asked in this order: image, container, project, directory, endpoints;
        # each answer reaching its own variable shows it.
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2", "picoscope"),
                               menu("container"), yes(), text("mon-image"), text("mon-test"),
                               text("mon-project"), text("/srv/mon-test"), text("127.0.0.1:9100"),
                               text("127.0.0.1:9101"), yes()])
        assert run.returncode == 0, run.stderr
        assert run.kinds == [*START, "menu", "yesno", *["inputbox"] * 6, "yesno"]
        ptp, service = run.screens[5], run.screens[6]
        # host too, install.sh installing the units first (ADR 0019 amendment 2).
        assert (ptp["items"], ptp["default"]) == (["container", "ptp-container", "host", "none"],
                                                  "container")
        assert (service["yes"], service["no"]) == ("Change", "Keep")
        env, cmd = printed_command(run.stdout)
        assert env == sorted([
            "DRIVERS=ppk2,picoscope", "MONITORING_IMAGE_NAME=mon-image",
            "MONITORING_CONTAINER=mon-test", "MONITORING_PROJECT=mon-project",
            "MONITORING_DOCKER_DIR=/srv/mon-test", "MONITORING_CONTROL_ADDR=127.0.0.1:9100",
            "MONITORING_DATA_ADDR=127.0.0.1:9101"])
        assert cmd == ["bash", str(host.install_docker_sh), "--ptp", "container"]
        assert_nothing_changed(host)

    def test_docker_keeping_the_names(self, host):
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("container"),
                               no(), yes()])
        assert run.returncode == 0, run.stderr
        assert printed_command(run.stdout) == (
            docker_env(host, "DRIVERS=ppk2"), ["bash", str(host.install_docker_sh), "--ptp", "container"])
        # The deployment's directory, MONITORING_DOCKER_DIR's, is in the summary.
        assert str(host.docker_dir) in run.stdout
        assert_nothing_changed(host)

    def test_a_wrong_name_directory_or_endpoint_is_asked_again(self, host):
        entries = [
            "Mon-Image", "mon-image",                                 # image
            "mon-test",                                               # container
            "-mon", "mon-project",                                    # project
            "srv/mon-test", "", "/srv/mon test", "/srv/mon;x", "/srv/mon-test",  # directory
            "9100", "127.0.0.1:0", "127.0.0.1:9100",                  # control
            "127.0.0.1:65536", "127.0.0.1:9101",                      # data
        ]
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("container"),
                               yes(), *[text(value) for value in entries], yes()])
        assert run.returncode == 0, run.stderr
        assert run.questions == [*START, "menu", "yesno", *["inputbox"] * len(entries), "yesno"]
        env, _ = printed_command(run.stdout)
        assert env == sorted([
            "DRIVERS=ppk2", "MONITORING_IMAGE_NAME=mon-image", "MONITORING_CONTAINER=mon-test",
            "MONITORING_PROJECT=mon-project", "MONITORING_DOCKER_DIR=/srv/mon-test",
            "MONITORING_CONTROL_ADDR=127.0.0.1:9100", "MONITORING_DATA_ADDR=127.0.0.1:9101"])

    @pytest.mark.parametrize("model", [PI4B, PI5, None], ids=["pi4b", "pi5", "pc"])
    @pytest.mark.parametrize(("target", "command"), [
        ("bare-metal", (["DRIVERS=ppk2", "INSTALL_SERVICES=0"], ["install.sh"])),
        ("docker", (["DRIVERS=ppk2"], ["install-docker.sh", "--ptp", "none"])),
    ], ids=["bare-metal", "docker"])
    def test_without_pps_the_stack_is_not_asked(self, host, model, target, command):
        host.model(model)
        run = run_setup(host, [yes(), yes(), menu(target), checklist("ppk2"), no(), yes()])
        assert run.returncode == 0, run.stderr
        assert run.kinds == [*START, "yesno", "yesno"]
        env, (installer, *rest) = command
        if target == "docker":
            env = docker_env(host, *env)
        assert printed_command(run.stdout) == (
            env, ["bash", str(host.setup_sh.parent / installer), *rest])
        assert_nothing_changed(host)

    @pytest.mark.parametrize("arch", ["x86_64", "aarch64"])
    def test_a_pc_gets_docker_without_pps(self, host, arch):
        host.model(None)
        host.extra["STUB_ARCH"] = arch
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), no(), yes()])
        assert run.returncode == 0, run.stderr
        assert sorted(run.screens[3]["items"]) == ["bare-metal", "docker"]
        assert printed_command(run.stdout)[1] == [
            "bash", str(host.install_docker_sh), "--ptp", "none"]

    def test_docker_is_not_offered_on_another_architecture(self, host):
        host.extra["STUB_ARCH"] = "armv7l"
        run = run_setup(host, [yes(), yes(), menu("bare-metal"), checklist("ppk2"), menu("host"),
                               no(), yes()])
        assert run.returncode == 0, run.stderr
        assert run.screens[3]["items"] == ["bare-metal"]

    @pytest.mark.parametrize("target", ["bare-metal", "docker"])
    def test_a_dry_run_as_root_changes_nothing(self, host, target):
        # `sudo sh X.run --dry-run` (ADR 0019 s2): root, and every answer that
        # would change the host given: the TCP unit and a group on bare metal,
        # the host's units retired for the container's stack on Docker.
        host.extra.update({"SUDO_USER": "alice", "STUB_GROUPS": "dialout gpio",
                           "STUB_USER_GROUPS": "alice", "STUB_ENABLED": "pps-enable.service"})
        answers = {
            "bare-metal": [yes(), yes(), menu("bare-metal"), checklist("ppk2"), menu("host"),
                           yes(), text("127.0.0.1:9100"), text("127.0.0.1:9101"), yes(), yes()],
            "docker": [yes(), yes(), menu("docker"), checklist("ppk2"), menu("container"),
                       yes(), no(), yes()],
        }[target]
        run = run_setup(host, answers, "--dry-run", as_root=True)
        assert run.returncode == 0, run.stderr
        assert (run.screens[-1]["yes"], run.screens[-1]["no"]) == ("Print", "Back")
        env, cmd = printed_command(run.stdout)
        if target == "bare-metal":
            assert "--tcp-service" in cmd
        else:
            assert env == docker_env(host, "DRIVERS=ppk2", "STOP_HOST_PTP=1")
        assert_nothing_changed(host)

    def test_a_dry_run_without_curl_installs_nothing(self, host, tools_without_curl):
        # A real run installs curl first; a dry run, even as root, does not.
        host.without_curl(tools_without_curl)
        run = run_setup(host, [yes(), yes(), menu("bare-metal"), checklist("ppk2"), menu("host"),
                               no(), yes()], "--dry-run", as_root=True)
        assert run.returncode == 0, run.stderr
        assert printed_command(run.stdout) == (
            ["DRIVERS=ppk2"], ["bash", str(host.install_sh), "--ptp", "host"])
        assert_nothing_changed(host)

    # Values given on a Docker deployment's screens, then dropped on the way back.
    CUSTOM = ["mon-image", "mon-test", "mon-project", "/srv/mon-test", "127.0.0.1:9100",
              "127.0.0.1:9101"]

    @pytest.mark.parametrize("answers", [
        # Docker names changed, then Back from the summary and Keep.
        [yes(), yes(), menu("docker"), checklist("ppk2"), menu("container"),
         yes(), *[text(value) for value in CUSTOM],
         no(),                                   # summary: Back
         no(),                                   # names: Keep
         yes()],                                 # summary: Print
        # Bare-metal endpoints given, then back to the target and Docker, names kept.
        [yes(), yes(), menu("bare-metal"), checklist("ppk2"), menu("host"),
         yes(), text("127.0.0.1:9100"), text("127.0.0.1:9101"),
         no(),                                   # summary: Back
         yes(), cancel("inputbox"),              # service again, Cancel on its endpoint
         cancel("menu"), cancel("checklist"),    # back to the target
         menu("docker"), checklist("ppk2"), menu("container"),
         no(),                                   # names: Keep
         yes()],                                 # summary: Print
    ], ids=["names-changed-then-kept", "bare-metal-endpoints-then-docker"])
    def test_the_summary_shows_the_deployment_the_command_makes(self, host, answers):
        # The summary is what the user approves (ADR 0019 s1): a name, directory
        # or endpoint it shows is one the command passes, and one the command
        # does not pass is not shown, or a test deployment would replace
        # another one's container and files (ADR 0019 s8).
        run = run_setup(host, answers)
        assert run.returncode == 0, run.stderr
        summary = run.screens[-1]
        assert (summary["yes"], summary["no"]) == ("Print", "Back")
        description = summary["text"].split("\nCommand:\n")[0]
        shown = set(re.split(r"[\s,]+", description))
        env, _ = printed_command(run.stdout)
        passed = {word.split("=", 1)[1] for word in env}
        assert {value: value in shown for value in self.CUSTOM} == {
            value: value in passed for value in self.CUSTOM}


class TestCdpath:
    def test_a_relative_start_uses_its_own_directory(self, host):
        """Whatever CDPATH finds, and nothing more printed than without CDPATH."""
        answers = [yes(), yes(), menu("bare-metal"), checklist("ppk2"), menu("host"), no(), yes()]
        launch = ("bash", "wizard/setup.sh")
        plain = run_setup(host, answers, launch=launch)
        # CDPATH finds a complete copy of the wizard: a run using it would not fail.
        shutil.copytree(host.root / "wizard", host.root / "elsewhere" / "wizard")
        host.extra["CDPATH"] = str(host.root / "elsewhere")
        run = run_setup(host, answers, launch=launch)
        assert run.returncode == 0, run.stderr
        assert printed_command(run.stdout) == (
            ["DRIVERS=ppk2"], ["bash", str(host.install_sh), "--ptp", "host"])
        # The terminal, stderr and every screen.
        assert run == plain
        assert_nothing_changed(host)


class TestHardwareScreen:
    """The notes and warnings the probes give (ADR 0019 s3, s8)."""

    def _texts(self, host: Host) -> str:
        """Every screen's text up to an abort: welcome, hardware, Back, Abort."""
        run = run_setup(host, [yes(), no(), cancel("yesno"), yes()])
        assert run.returncode == 1
        assert run.kinds == ["infobox", "yesno", "yesno", "yesno", "yesno"]
        assert_nothing_changed(host)
        return "\n".join(screen["text"] for screen in run.screens)

    @pytest.mark.parametrize(("model", "expected"), USB_BOARD_NOTES, ids=USB_BOARD_IDS)
    def test_the_usb_note_of_the_cm5_and_the_pi_5(self, host, model, expected):
        host.model(model)
        run = run_setup(host, [yes(), no(), cancel("yesno"), yes()])
        assert run.returncode == 1, run.stderr
        assert names(run) == ["infobox", "welcome", "hardware", "welcome", "abort"]
        (hardware,) = screens_named(run, "hardware")
        assert_usb_board_note(hardware["text"], expected)
        # The other screens (welcome, abort) give no other board's advice either.
        for screen in run.screens:
            assert_no_foreign_usb_advice(screen_words(screen), expected)
        assert_nothing_changed(host)

    @pytest.mark.parametrize("ppk2", [False, True], ids=["no-ppk2", "ppk2"])
    @pytest.mark.parametrize(("model", "expected"), USB_BOARD_NOTES, ids=USB_BOARD_IDS)
    def test_the_hardware_report_scopes_the_usb_advice(self, host, model, expected, ppk2):
        # The board alone decides the note: a PPK2 plugged in, as on a bench,
        # changes nothing (the control: the report says it was found).
        host.model(model)
        if ppk2:
            host.usb("1-1", "1915", "c00a")
        result = subprocess.run(
            ["bash", "-c", f"source {shlex.quote(str(host.setup_sh))}\n"
             "probe_all\nhardware_report"],
            env=host.env(), cwd=host.root, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=TIMEOUT, start_new_session=True)
        assert result.returncode == 0, result.stderr
        assert ("PPK2 found" in result.stdout) == ppk2, result.stdout
        assert_usb_board_note(result.stdout, expected)
        assert_nothing_changed(host)

    # Both targets (next_steps gives each its own lines before the note), and a
    # PPK2 plugged in, which leaves the note as the board decides it.
    @pytest.mark.parametrize(("target", "stack", "asked", "installer", "ppk2"), [
        ("bare-metal", "host", "service", "install.sh", False),
        ("docker", "container", "names", "install-docker.sh", False),
        ("bare-metal", "host", "service", "install.sh", True),
    ], ids=["bare-metal", "docker", "bare-metal-ppk2"])
    @pytest.mark.parametrize(("model", "expected"), USB_BOARD_NOTES, ids=USB_BOARD_IDS)
    def test_the_success_screen_keeps_the_board_specific_usb_advice(
            self, host, model, expected, target, stack, asked, installer, ppk2):
        host.model(model)
        if ppk2:
            host.usb("1-1", "1915", "c00a")
        ptp = [menu(stack)] if model in (CM4, CM5, USB_BOARD_NOTES[1][0]) else []
        run = run_setup(host, [yes(), yes(), menu(target), checklist("ppk2"),
                               *ptp, no(), yes()], as_root=True)
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, *(["ptp"] if ptp else []), asked, "summary",
                              "msgbox"]
        assert ("PPK2 found" in screens_named(run, "hardware")[0]["text"]) == ppk2
        assert run.screens[-1]["text"].startswith("Installation complete.")
        assert_usb_board_note(run.screens[-1]["text"], expected)
        assert [call for call in host.calls() if call.startswith("installer ")] == [
            f"installer {installer}"]
        # Every screen of the run, the summary, the menus' descriptions and the
        # drivers' labels included: no other board's advice.
        for screen in run.screens:
            assert_no_foreign_usb_advice(screen_words(screen), expected)

    def test_a_cp2102_leaves_the_hardware_screen_as_it_was(self, host):
        # ADR 0021 s7: the CP2102 is reported on the drivers screen only. The
        # control: a PPK2 does change this screen.
        def hardware() -> str:
            run = run_setup(host, [yes(), no(), cancel("yesno"), yes()])
            assert run.returncode == 1
            return screens_named(run, "hardware")[0]["text"]
        before = hardware()
        host.usb("1-3", "10c4", "ea60")
        assert hardware() == before
        host.usb("1-1", "1915", "c00a")
        assert hardware() != before
        assert_nothing_changed(host)

    def test_a_download_host_that_does_not_answer_is_warned(self, host):
        assert "pypi.org" not in self._texts(host)
        host.extra["STUB_NET_DOWN"] = "pypi.org"
        assert "pypi.org" in self._texts(host)

    @pytest.mark.parametrize("listening", [False, True], ids=["free", "both-in-use"])
    def test_an_endpoint_port_in_use_is_warned(self, host, listening):
        if listening:
            host.extra["STUB_LISTEN"] = "\n".join(
                f"LISTEN 0 4096 {address} 0.0.0.0:*" for address in ("127.0.0.1:9100", "0.0.0.0:9101"))
        run = run_setup(host, [yes(), yes(), menu("bare-metal"), checklist("ppk2"), menu("host"),
                               yes(), text("127.0.0.1:9100"), text("127.0.0.1:9101"),
                               *([yes()] if listening else []), yes()])
        assert run.returncode == 0, run.stderr
        between = run.screens[run.kinds.index("inputbox") + 2:-1]
        if listening:
            # One question for both, No its default.
            (warning,) = between
            assert (warning["kind"], warning["yes"], warning["no"], warning["defaultno"]) == (
                "yesno", "Continue", "Back", True)
            assert "9100" in warning["text"] and "9101" in warning["text"]
        else:
            assert between == []
        assert_nothing_changed(host)

    @pytest.mark.parametrize(("listening", "busy", "free"), [
        ("127.0.0.1:9100", "9100", "9101"), ("0.0.0.0:9101", "9101", "9100"),
    ], ids=["control", "data"])
    def test_each_endpoint_port_is_checked(self, host, listening, busy, free):
        # Either endpoint's port taken is warned, naming that port only.
        host.extra["STUB_LISTEN"] = f"LISTEN 0 4096 {listening} 0.0.0.0:*"
        run = run_setup(host, [yes(), yes(), menu("bare-metal"), checklist("ppk2"), menu("host"),
                               yes(), text("127.0.0.1:9100"), text("127.0.0.1:9101"), yes(),
                               yes()])
        assert run.returncode == 0, run.stderr
        warning = run.screens[run.kinds.index("inputbox") + 2]
        assert (warning["kind"], warning["yes"], warning["no"]) == ("yesno", "Continue", "Back")
        assert busy in warning["text"]
        assert free not in warning["text"]
        assert_nothing_changed(host)


def screen_name(screen: dict) -> str:
    """Which wizard screen a logged one is, from its kind, its buttons and its question.

    The yes/no questions whose No is an answer (ADR 0019 s7, s8) are told apart
    by their question: the TCP service's, the groups', Docker's names. The
    MV2's screens (ADR 0021 s7) by their text: its TOML (an inputbox beside the
    endpoint and name ones), the TOML's refusal (a msgbox), its port (a menu),
    and no port (a yes/no Rescan/Back beside the other yes/no screens). The
    MCP39F511N's likewise (ADR 0023): its action menu (the same items as the
    MV2's, told apart by its whole text), TOML, port, no port, and the refusal
    of its deployment's copy; the unreadable-TOML refusal is the same box for
    both drivers.
    """
    kind, question = screen["kind"], screen.get("text", "")
    if kind == "menu":
        if set(screen["items"]) == {"existing", "save"}:
            return {MV2_ACTION_TEXT: "mv2_action", MCP_ACTION_TEXT: "mcp39f_action"}.get(
                question, "unknown action menu")
        if question.startswith(PORT_TEXT):
            return "mv2_port"
        if question.startswith(MCP_PORT_PREFIX):
            return "mcp39f_port"
        # (replace): a refused recorded stack's first item (amendment 5, C9).
        return "ptp" if set(screen["items"]) <= {"host", "container", "ptp-container",
                                                 "none", "(replace)"} else "target"
    if kind == "checklist":
        return "drivers"
    if kind == "inputbox":
        if question.startswith(TOML_TEXT):
            return "mv2_config"
        return "mcp39f_config" if question.startswith(MCP_TOML_PREFIX) else "input"
    if kind == "msgbox" and question.startswith(NOT_READABLE):
        return "not_readable"
    if kind == "msgbox" and question.endswith(MCP_COPY_END):
        return "mcp39f_copy"
    if kind != "yesno":
        return kind
    buttons = (screen["yes"], screen["no"])
    if buttons == ("Rescan", "Back") and question.startswith(NO_PORT_TEXT):
        return "no_port"
    if buttons == ("Rescan", "Back") and question.startswith(MCP_NO_PORT_PREFIX):
        return "mcp39f_no_port"
    named = {("Continue", "Abort"): "welcome", ("Abort", "Back"): "abort",
             ("Print", "Back"): "summary", ("Install", "Back"): "summary",
             ("Change", "Keep"): "names", ("Yes", "Back"): "consent"}
    if buttons in named:
        return named[buttons]
    if buttons == ("Continue", "Back"):
        return "hardware" if question.startswith("Detected") else "ports"
    if buttons in (("Yes", "No"), (None, None)):
        if "TCP service" in question and "monitoring-service" in question:
            return "service"
        if question.startswith("Add "):
            return "groups"
    return f"unknown {kind} {buttons}"


def names(run: Run) -> list[str]:
    return [screen_name(screen) for screen in run.screens]


def screens_named(run: Run, name: str) -> list[dict]:
    return [screen for screen in run.screens if screen_name(screen) == name]


# The screens up to the drivers', by name.
START_NAMES = ["infobox", "welcome", "hardware", "target", "drivers"]

# alice, the sudo user, lacks gpio: the groups question is asked on bare metal.
ALICE_LACKS_GPIO = {"SUDO_USER": "alice", "STUB_GROUPS": "dialout gpio",
                    "STUB_USER_GROUPS": "alice dialout"}


class TestNavigation:
    """Cancel or Esc goes back one step; a step with nothing to ask is skipped both ways.

    Esc (whiptail's 255) goes back on every screen, the three yes/no questions
    whose No is an answer included (the TCP service, the groups, Docker's
    names), and changes no answer; only their No (Keep) button answers no
    (ADR 0019 s1, amendment 1).
    """

    @pytest.mark.parametrize(("model", "before"), [(CM4, "ptp"), (PI4B, "drivers")],
                             ids=["cm4-ptp-menu", "pi4b-over-the-ptp-step"])
    def test_esc_on_the_tcp_service_question_goes_back(self, host, model, before):
        # Back to the screen seen before it: the PPS/PTP menu, or on a board
        # without PPS the drivers, over the step with nothing to ask. Before
        # the amendment, Esc answered No and the summary came next.
        host.model(model)
        again = menu("host") if before == "ptp" else checklist("ppk2")
        run = run_setup(host, [yes(), yes(), menu("bare-metal"), checklist("ppk2"),
                               *([menu("host")] if before == "ptp" else []),
                               esc("yesno"),        # service: Esc
                               again,               # the screen before it
                               no(),                # service again: No
                               yes()])              # summary: Print
        assert run.returncode == 0, run.stderr
        steps = [*START_NAMES, *(["ptp"] if before == "ptp" else [])]
        assert names(run) == [*steps, "service", before, "service", "summary"]
        first, again_asked = screens_named(run, "service")
        # The same question, its focus unchanged: Esc answered nothing.
        assert (again_asked["text"], again_asked["defaultno"]) == (first["text"], first["defaultno"])
        expected = {"ptp": (["DRIVERS=ppk2"], ["bash", str(host.install_sh), "--ptp", "host"]),
                    "drivers": (["DRIVERS=ppk2", "INSTALL_SERVICES=0"],
                                ["bash", str(host.install_sh)])}[before]
        assert printed_command(run.stdout) == expected
        assert_nothing_changed(host)

    def test_esc_on_the_tcp_service_question_keeps_an_earlier_yes(self, host):
        # Yes with its endpoints, Back from the summary, then Esc on the
        # question: the service stays on, its endpoints kept. Asked again, the
        # question focuses Yes, the earlier answer, and the endpoint screens
        # show the endpoints given.
        run = run_setup(host, [yes(), yes(), menu("bare-metal"), checklist("ppk2"), menu("host"),
                               yes(), text("127.0.0.1:9100"), text("127.0.0.1:9101"),
                               no(),                # summary: Back
                               esc("yesno"),        # service: Esc
                               menu("host"),        # PPS/PTP, the screen before it
                               yes(), text("127.0.0.1:9100"), text("127.0.0.1:9101"),
                               yes()])              # summary: Print
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "service", "input", "input", "summary",
                              "service", "ptp", "service", "input", "input", "summary"]
        first, escaped, again = screens_named(run, "service")
        assert first["text"] == escaped["text"] == again["text"]
        # The earlier Yes is still the answer: focused on the screen Esc left,
        # and still on the screen after it.
        assert escaped["defaultno"] is False
        assert again["defaultno"] is False
        endpoints = [screen["init"] for screen in screens_named(run, "input")]
        assert endpoints[2:] == ["127.0.0.1:9100", "127.0.0.1:9101"]
        env, cmd = printed_command(run.stdout)
        assert env == ["DRIVERS=ppk2", "MONITORING_CONTROL_ADDR=127.0.0.1:9100",
                       "MONITORING_DATA_ADDR=127.0.0.1:9101"]
        assert sorted(cmd) == sorted(["bash", str(host.install_sh), "--ptp", "host",
                                      "--tcp-service"])
        assert_nothing_changed(host)

    def test_no_on_the_tcp_service_question_after_an_earlier_yes_is_an_answer(self, host):
        # The No button answers: the summary comes next, the service is off,
        # and the endpoints given before are neither passed nor shown.
        run = run_setup(host, [yes(), yes(), menu("bare-metal"), checklist("ppk2"), menu("host"),
                               yes(), text("127.0.0.1:9100"), text("127.0.0.1:9101"),
                               no(),                # summary: Back
                               no(),                # service: No
                               yes()])              # summary: Print
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "service", "input", "input", "summary",
                              "service", "summary"]
        before, after = screens_named(run, "summary")
        assert "127.0.0.1:9100" in before["text"]
        assert "127.0.0.1:9100" not in after["text"]
        assert "127.0.0.1:9101" not in after["text"]
        assert printed_command(run.stdout) == (
            ["DRIVERS=ppk2"], ["bash", str(host.install_sh), "--ptp", "host"])
        assert_nothing_changed(host)

    def test_esc_on_the_groups_question_goes_back_to_the_service_question(self, host):
        # Before the amendment, Esc answered No and the summary came next.
        host.extra.update(ALICE_LACKS_GPIO)
        run = run_setup(host, [yes(), yes(), menu("bare-metal"), checklist("ppk2"), menu("host"),
                               no(),                # service: No
                               esc("yesno"),        # groups: Esc
                               no(),                # service again: No
                               no(),                # groups again: No
                               yes()])              # summary: Print
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "service", "groups", "service", "groups",
                              "summary"]
        first, again = screens_named(run, "groups")
        assert first["text"] == again["text"]
        assert "alice" in first["text"] and "gpio" in first["text"]
        # Only the group alice lacks: she is in dialout already.
        assert "dialout" not in first["text"]
        service, service_again = screens_named(run, "service")
        assert service_again["defaultno"] == service["defaultno"]
        assert "gpio" not in run.screens[-1]["text"]
        assert printed_command(run.stdout) == (
            ["DRIVERS=ppk2"], ["bash", str(host.install_sh), "--ptp", "host"])
        assert_nothing_changed(host)

    def test_esc_on_the_groups_question_after_an_earlier_yes_adds_no_group(self, host):
        # A real run: Yes to the groups, Back from the summary, Esc on the
        # groups, then No to them. The install runs and nobody joins a group.
        host.extra.update(ALICE_LACKS_GPIO)
        run = run_setup(host, [yes(), yes(), menu("bare-metal"), checklist("ppk2"), menu("host"),
                               no(),                # service: No
                               yes(),               # groups: Yes
                               no(),                # summary: Back
                               esc("yesno"),        # groups: Esc
                               no(),                # service again: No
                               no(),                # groups again: No
                               yes()],              # summary: Install
                        as_root=True)
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "service", "groups", "summary", "groups",
                              "service", "groups", "summary", "msgbox"]
        before, after = screens_named(run, "summary")
        assert (before["yes"], after["yes"]) == ("Install", "Install")
        assert "gpio" in before["text"]
        assert "gpio" not in after["text"]
        assert "gpio" not in run.screens[-1]["text"]
        assert [call for call in host.calls() if call.split()[0] in ("installer", "usermod")] == [
            "installer install.sh"]

    def test_esc_walks_back_one_step_at_a_time_and_keeps_the_answers(self, host):
        # From the summary back to the hardware screen, one Esc per screen, then
        # forward again: each question asked again, the TCP service still on
        # (focused Yes) until the user answers No.
        host.extra.update(ALICE_LACKS_GPIO)
        run = run_setup(host, [
            yes(), yes(), menu("bare-metal"), checklist("ppk2"), menu("host"),
            yes(), text("127.0.0.1:9100"), text("127.0.0.1:9101"),   # service: Yes
            yes(),                                                  # groups: Yes
            no(),                                                   # summary: Back
            esc("yesno"), esc("yesno"), esc("menu"), esc("checklist"), esc("menu"),
            yes(), menu("bare-metal"), checklist("ppk2"), menu("host"),
            no(),                                                   # service: No
            no(),                                                   # groups: No
            yes()])                                                 # summary: Print
        assert run.returncode == 0, run.stderr
        assert names(run) == [
            *START_NAMES, "ptp", "service", "input", "input", "groups", "summary",
            "groups", "service", "ptp", "drivers", "target",
            "hardware", "target", "drivers", "ptp", "service", "groups", "summary"]
        _, escaped, again = screens_named(run, "service")
        assert (escaped["defaultno"], again["defaultno"]) == (False, False)
        first, last = screens_named(run, "summary")
        assert "gpio" in first["text"] and "127.0.0.1:9100" in first["text"]
        assert "gpio" not in last["text"] and "127.0.0.1:9100" not in last["text"]
        assert printed_command(run.stdout) == (
            ["DRIVERS=ppk2"], ["bash", str(host.install_sh), "--ptp", "host"])
        assert_nothing_changed(host)

    @pytest.mark.parametrize(("model", "before"), [(CM4, "ptp"), (PI4B, "drivers")],
                             ids=["cm4-ptp-menu", "pi4b-over-the-ptp-step"])
    def test_esc_on_docker_names_goes_back(self, host, model, before):
        # Esc is not Keep: before the amendment, the summary came next.
        host.model(model)
        again = menu("container") if before == "ptp" else checklist("ppk2")
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"),
                               *([menu("container")] if before == "ptp" else []),
                               esc("yesno"),        # names: Esc
                               again,               # the screen before it
                               no(),                # names: Keep
                               yes()])              # summary: Print
        assert run.returncode == 0, run.stderr
        steps = [*START_NAMES, *(["ptp"] if before == "ptp" else [])]
        assert names(run) == [*steps, "names", before, "names", "summary"]
        first, again_asked = screens_named(run, "names")
        assert again_asked["text"] == first["text"]
        stack = "container" if before == "ptp" else "none"
        assert printed_command(run.stdout) == (
            docker_env(host, "DRIVERS=ppk2"), ["bash", str(host.install_docker_sh), "--ptp", stack])
        assert_nothing_changed(host)

    # A test deployment's names, directory and endpoints (ADR 0019 s8).
    CUSTOM = ["mon-image", "mon-test", "mon-project", "/srv/mon-test", "127.0.0.1:9100",
              "127.0.0.1:9101"]

    def test_esc_on_docker_names_after_a_change_keeps_the_values(self, host):
        # Change with a test deployment's values, Back from the summary, Esc on
        # the names: the values stay, shown again when the question comes back,
        # and Keep keeps them, passed since they are not install-docker.sh's
        # defaults.
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("container"),
                               yes(), *[text(value) for value in self.CUSTOM],
                               no(),                # summary: Back
                               esc("yesno"),        # names: Esc
                               menu("container"),   # PPS/PTP, the screen before it
                               no(),                # names: Keep
                               yes()])              # summary: Print
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", *["input"] * 6, "summary",
                              "names", "ptp", "names", "summary"]
        _, escaped, again = screens_named(run, "names")
        assert again["text"] == escaped["text"]
        assert all(value in escaped["text"] for value in self.CUSTOM), escaped["text"]
        env, cmd = printed_command(run.stdout)
        assert env == sorted([
            "DRIVERS=ppk2", "MONITORING_IMAGE_NAME=mon-image", "MONITORING_CONTAINER=mon-test",
            "MONITORING_PROJECT=mon-project", "MONITORING_DOCKER_DIR=/srv/mon-test",
            "MONITORING_CONTROL_ADDR=127.0.0.1:9100", "MONITORING_DATA_ADDR=127.0.0.1:9101"])
        assert cmd == ["bash", str(host.install_docker_sh), "--ptp", "container"]
        assert_nothing_changed(host)

    def test_esc_on_the_welcome_the_abort_question_or_the_hardware_goes_back(self, host):
        # Esc on the first screen asks to abort, as its Abort button does; Esc
        # on that question is its Back, never an abort; Esc on the hardware
        # screen goes back to the welcome (ADR 0019 amendment 1: every screen).
        run = run_setup(host, [esc("yesno"),        # welcome: Esc
                               esc("yesno"),        # abort the installation? Esc
                               yes(),               # welcome: Continue
                               esc("yesno"),        # hardware: Esc
                               yes(), yes(), menu("bare-metal"), checklist("ppk2"), menu("host"),
                               no(),                # service: No
                               yes()])              # summary: Print
        assert run.returncode == 0, run.stderr
        assert names(run) == ["infobox", "welcome", "abort", "welcome", "hardware", "welcome",
                              "hardware", "target", "drivers", "ptp", "service", "summary"]
        assert printed_command(run.stdout) == (
            ["DRIVERS=ppk2"], ["bash", str(host.install_sh), "--ptp", "host"])
        assert_nothing_changed(host)

    def test_esc_on_an_endpoint_the_port_warning_or_the_summary_goes_back(self, host):
        # Esc on either endpoint or on the port-in-use warning (Continue/Back)
        # leaves the service step for the screen before it, the PPS/PTP menu,
        # as Back does; Esc on the summary goes back to the service question.
        host.extra["STUB_LISTEN"] = "LISTEN 0 4096 127.0.0.1:9100 0.0.0.0:*"
        run = run_setup(host, [
            yes(), yes(), menu("bare-metal"), checklist("ppk2"), menu("host"),
            yes(), esc("inputbox"),                                         # control: Esc
            menu("host"), yes(), text("127.0.0.1:9100"), esc("inputbox"),   # data: Esc
            menu("host"), yes(), text("127.0.0.1:9100"), text("127.0.0.1:9101"),
            esc("yesno"),                                                   # port warning: Esc
            menu("host"), yes(), text("127.0.0.1:9100"), text("127.0.0.1:9101"),
            yes(),                                                          # port warning: Continue
            esc("yesno"),                                                   # summary: Esc
            no(),                                                           # service: No
            yes()])                                                         # summary: Print
        assert run.returncode == 0, run.stderr
        assert names(run) == [
            *START_NAMES, "ptp", "service", "input",
            "ptp", "service", "input", "input",
            "ptp", "service", "input", "input", "ports",
            "ptp", "service", "input", "input", "ports", "summary",
            "service", "summary"]
        assert all("9100" in screen["text"] for screen in screens_named(run, "ports"))
        assert printed_command(run.stdout) == (
            ["DRIVERS=ppk2"], ["bash", str(host.install_sh), "--ptp", "host"])
        assert_nothing_changed(host)

    def test_back_skips_what_has_nothing_to_ask(self, host):
        host.model(PI4B)   # no PPS: no PPS/PTP screen
        run = run_setup(host, [
            yes(), yes(), menu("bare-metal"), checklist("ppk2"),
            yes(), cancel("inputbox"),          # service, then Cancel on its endpoint
            checklist("ppk2"),                  # back over the PPS/PTP step, to the drivers
            no(),                               # service: no
            no(),                               # summary: Back, over the groups step
            no(),                               # service again: no
            yes()])                             # summary: Print
        assert run.returncode == 0, run.stderr
        assert run.kinds == [*START, "yesno", "inputbox", "checklist", "yesno", "yesno", "yesno",
                             "yesno"]
        service = run.screens[5]
        assert run.screens[8]["text"] == service["text"]
        assert run.screens[10]["text"] == service["text"]
        assert (run.screens[9]["yes"], run.screens[9]["no"]) == ("Print", "Back")
        assert printed_command(run.stdout) == (["DRIVERS=ppk2", "INSTALL_SERVICES=0"],
                                               ["bash", str(host.install_sh)])
        assert_nothing_changed(host)

    def test_cancel_on_welcome_then_abort_exits_1(self, host):
        run = run_setup(host, [cancel("yesno"), yes()])
        assert run.returncode == 1
        assert run.kinds == ["infobox", "yesno", "yesno"]
        assert "install.sh" not in run.stdout
        assert_nothing_changed(host)

    def test_back_from_the_abort_question_and_from_each_screen(self, host):
        run = run_setup(host, [
            cancel("yesno"),       # welcome: Abort
            no(),                  # abort the installation? Back
            yes(),                 # welcome
            no(),                  # hardware: Back
            yes(),                 # welcome
            yes(),                 # hardware
            esc("menu"),           # target: Esc
            yes(),                 # hardware
            menu("bare-metal"), checklist("ppk2"),
            cancel("menu"),        # PPS/PTP: Cancel
            checklist("ppk2"), menu("host"), no(), yes()])
        assert run.returncode == 0, run.stderr
        assert run.kinds == ["infobox", "yesno", "yesno", "yesno", "yesno", "yesno", "yesno",
                             "menu", "yesno", "menu", "checklist", "menu", "checklist", "menu",
                             "yesno", "yesno"]
        labels = [(s["yes"], s["no"]) for s in run.screens[1:9] if s["kind"] == "yesno"]
        assert labels[0] == labels[2] == labels[4] == ("Continue", "Abort")
        assert labels[3] == labels[5] == labels[6] == ("Continue", "Back")
        assert printed_command(run.stdout) == (
            ["DRIVERS=ppk2"], ["bash", str(host.install_sh), "--ptp", "host"])
        assert_nothing_changed(host)


class TestDrivers:
    """At least one driver; preselected from the USB devices, never excluded (ADR 0019 s8).

    ppk2, the installers' default, is preselected until the user chooses; the
    picoscope when a PicoScope is plugged in; adecwatts never: a CP2102, the
    MV2's generic USB-serial chip, is reported, not ticked (ADR 0021 s7).
    """

    def test_an_empty_choice_is_asked_again(self, host):
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist(), checklist("picoscope"),
                               menu("container"), no(), yes()])
        assert run.returncode == 0, run.stderr
        assert run.questions == [*START, "checklist", "menu", "yesno", "yesno"]
        assert printed_command(run.stdout)[0] == docker_env(host, "DRIVERS=picoscope")

    @pytest.mark.parametrize(("devices", "pico"), [
        ([("1-1", "1915", "c00a")], "OFF"),
        ([("1-1", "1915", "c00a"), ("1-2", "0ce9", "1007")], "ON"),
        ([("1-2", "0ce9", "1200")], "ON"),
        ([], "OFF"),
    ], ids=["ppk2", "both", "picoscope", "none"])
    def test_the_devices_present_are_preselected(self, host, devices, pico):
        for device in devices:
            host.usb(*device)
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("container"),
                               no(), yes()])
        assert run.returncode == 0, run.stderr
        assert dict(run.screens[4]["items"]) == {"ppk2": "ON", "picoscope": pico,
                                                 "adecwatts": "OFF", "mcp39f": "OFF"}

    def test_back_to_the_drivers_keeps_the_choice(self, host):
        host.usb("1-1", "1915", "c00a")
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("picoscope"),
                               cancel("menu"), checklist("picoscope"), menu("container"), no(),
                               yes()])
        assert run.returncode == 0, run.stderr
        first, again = (s for s in run.screens if s["kind"] == "checklist")
        assert dict(first["items"]) == {"ppk2": "ON", "picoscope": "OFF", "adecwatts": "OFF",
                                        "mcp39f": "OFF"}
        assert dict(again["items"]) == {"ppk2": "OFF", "picoscope": "ON", "adecwatts": "OFF",
                                        "mcp39f": "OFF"}
        assert printed_command(run.stdout)[0] == docker_env(host, "DRIVERS=picoscope")

    # USB devices: the PPK2, a PicoScope, a CP2102 (the MV2's bridge, a generic chip).
    PPK2 = ("1-1", "1915", "c00a")
    PICO = ("1-2", "0ce9", "1007")
    CP2102 = ("1-3", "10c4", "ea60")

    @staticmethod
    def labels(ppk2: bool, pico: bool, cp2102: bool, mcp2221: bool = False) -> list[str]:
        """The checklist's four labels, each device found or not (ADR 0021 s7, ADR 0023)."""
        def found(present: bool) -> str:
            return "found" if present else "not found"
        return [f"Nordic PPK2 (USB: {found(ppk2)})",
                f"PicoScope 2000 MSO (USB: {found(pico)})",
                f"Adecwatts MV2 / 6I (USB: CP2102 {found(cp2102)}, a generic chip)",
                f"Microchip MCP39F511N (USB: MCP2221 {found(mcp2221)}, a generic chip)"]

    @pytest.mark.parametrize(("devices", "items"), [
        (["CP2102"], [["ppk2", "ON"], ["picoscope", "OFF"], ["adecwatts", "OFF"], ["mcp39f", "OFF"]]),
        (["CP2102", "PPK2"],
         [["ppk2", "ON"], ["picoscope", "OFF"], ["adecwatts", "OFF"], ["mcp39f", "OFF"]]),
        (["CP2102", "PICO"],
         [["ppk2", "ON"], ["picoscope", "ON"], ["adecwatts", "OFF"], ["mcp39f", "OFF"]]),
        (["CP2102", "PPK2", "PICO"],
         [["ppk2", "ON"], ["picoscope", "ON"], ["adecwatts", "OFF"], ["mcp39f", "OFF"]]),
        ([], [["ppk2", "ON"], ["picoscope", "OFF"], ["adecwatts", "OFF"], ["mcp39f", "OFF"]]),
        (["PPK2", "PICO"],
         [["ppk2", "ON"], ["picoscope", "ON"], ["adecwatts", "OFF"], ["mcp39f", "OFF"]]),
    ], ids=["cp2102", "cp2102-ppk2", "cp2102-picoscope", "cp2102-both", "none", "ppk2-picoscope"])
    def test_a_cp2102_is_reported_found_and_never_ticked(self, host, devices, items):
        for device in devices:
            host.usb(*getattr(self, device))
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("container"),
                               no(), yes()])
        assert run.returncode == 0, run.stderr
        (drivers,) = screens_named(run, "drivers")
        assert drivers["items"] == items
        assert drivers["labels"] == self.labels("PPK2" in devices, "PICO" in devices,
                                                "CP2102" in devices)
        assert printed_command(run.stdout)[0] == docker_env(host, "DRIVERS=ppk2")

    @pytest.mark.parametrize("device", [
        ("1-3", "10c4", "ea70"), ("1-3", "10c4", "ea61"), ("1-3", "1a86", "ea60"),
        ("1-3", "0ce9", "ea60"), ("1-3", "1915", "ea60"),
    ], ids=["cp2105", "another-silicon-labs", "ea60-of-another-vendor", "ea60-of-pico",
            "ea60-of-nordic"])
    def test_another_device_is_no_cp2102(self, host, device):
        host.usb(*device)
        pico = device[1] == "0ce9"
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("container"),
                               no(), yes()])
        assert run.returncode == 0, run.stderr
        (drivers,) = screens_named(run, "drivers")
        assert drivers["labels"] == self.labels(False, pico, False)
        assert drivers["items"][2] == ["adecwatts", "OFF"]

    @pytest.mark.parametrize("ticked", [
        ["adecwatts"], ["ppk2", "adecwatts"], ["picoscope", "adecwatts"],
        ["ppk2", "picoscope", "adecwatts"],
    ], ids=["alone", "ppk2", "picoscope", "all-three"])
    @pytest.mark.parametrize("target", ["docker", "bare-metal"])
    def test_adecwatts_ticked_reaches_drivers_in_the_checklist_order(self, host, target, ticked):
        # A Pi 4B: no PPS/PTP screen. whiptail lists the ticked tags in the
        # checklist's order, as the stub's queue gives them here.
        # Docker: the MV2's TOML and port screens follow; bare metal without
        # the TCP unit: none.
        host.model(PI4B)
        host.usb(*self.CP2102)
        host.extra["STUB_LDCONFIG"] = LIBPS2000A
        mv2, settings = mv2_on(host)
        docker = target == "docker"
        run = run_setup(host, [yes(), yes(), menu(target), checklist(*ticked), no(),
                               *(mv2 if docker else []), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "names" if docker else "service",
                              *(["mv2_action", "mv2_config", "mv2_port"] if docker else []), "summary"]
        env, cmd = printed_command(run.stdout)
        if target == "docker":
            assert (env, cmd) == (docker_env(host, f"DRIVERS={','.join(ticked)}", *settings),
                                  ["bash", str(host.install_docker_sh), "--ptp", "none"])
        else:
            assert (env, cmd) == (sorted([f"DRIVERS={','.join(ticked)}", "INSTALL_SERVICES=0"]),
                                  ["bash", str(host.install_sh)])
        assert f"Drivers:      {','.join(ticked)}" in screens_named(run, "summary")[0]["text"]

    @pytest.mark.parametrize(("chosen", "again"), [
        (["adecwatts"], [["ppk2", "OFF"], ["picoscope", "OFF"], ["adecwatts", "ON"],
                         ["mcp39f", "OFF"]]),
        (["ppk2", "adecwatts"], [["ppk2", "ON"], ["picoscope", "OFF"], ["adecwatts", "ON"],
                                 ["mcp39f", "OFF"]]),
        (["ppk2"], [["ppk2", "ON"], ["picoscope", "OFF"], ["adecwatts", "OFF"], ["mcp39f", "OFF"]]),
    ], ids=["adecwatts", "ppk2-adecwatts", "ppk2-beside-a-cp2102"])
    def test_back_to_the_drivers_shows_adecwatts_as_chosen(self, host, chosen, again):
        # A CP2102 plugged in: only the user's choice ticks adecwatts. With
        # adecwatts, its TOML and port screens follow the names.
        host.model(PI4B)
        host.usb(*self.CP2102)
        mv2, settings = mv2_on(host)
        with_mv2 = "adecwatts" in chosen
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist(*chosen),
                               esc("yesno"),        # names: Esc, back to the drivers
                               checklist(*chosen),
                               no(), *(mv2 if with_mv2 else []), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "names", "drivers", "names",
                              *(["mv2_action", "mv2_config", "mv2_port"] if with_mv2 else []), "summary"]
        first, second = screens_named(run, "drivers")
        assert first["items"] == [["ppk2", "ON"], ["picoscope", "OFF"], ["adecwatts", "OFF"],
                                  ["mcp39f", "OFF"]]
        assert second["items"] == again
        assert printed_command(run.stdout)[0] == docker_env(
            host, f"DRIVERS={','.join(chosen)}", *(settings if with_mv2 else []))

    def test_unticking_adecwatts_on_the_way_back_drops_it(self, host):
        host.model(PI4B)
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2", "adecwatts"),
                               esc("yesno"), checklist("ppk2"), no(), yes()])
        assert run.returncode == 0, run.stderr
        assert printed_command(run.stdout)[0] == docker_env(host, "DRIVERS=ppk2")

    @pytest.mark.parametrize("back", [cancel("checklist"), esc("checklist")], ids=["back", "esc"])
    def test_back_or_esc_on_the_drivers_keeps_adecwatts_chosen(self, host, back):
        # Back or Esc on the drivers screen goes to the target and changes no
        # answer: adecwatts, chosen before, is ticked when the screen comes back.
        host.model(PI4B)
        host.usb(*self.CP2102)
        mv2, settings = mv2_on(host)
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("adecwatts"),
                               esc("yesno"),        # names: Esc
                               back,                # drivers: Back or Esc
                               menu("docker"),      # target again
                               checklist("adecwatts"),
                               no(), *mv2, yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "names", "drivers", "target", "drivers", "names",
                              "mv2_action", "mv2_config", "mv2_port", "summary"]
        _, backed, last = screens_named(run, "drivers")
        expected = [["ppk2", "OFF"], ["picoscope", "OFF"], ["adecwatts", "ON"], ["mcp39f", "OFF"]]
        assert (backed["items"], last["items"]) == (expected, expected)
        assert printed_command(run.stdout)[0] == docker_env(host, "DRIVERS=adecwatts", *settings)

    @pytest.mark.parametrize(("answer", "expected"), [
        ("ppk2\npicoscope\nadecwatts\n", "ppk2,picoscope,adecwatts"),
        ("adecwatts\n", "adecwatts"),
        ("ppk2\nadecwatts\n", "ppk2,adecwatts"),
        ('ppk2\n"adecwatts"\nadecwatts2\nmv2\n\nadecwatts\n', "ppk2,adecwatts"),
    ], ids=["all-three", "alone", "two", "with-strays"])
    def test_the_answer_keeps_only_the_three_known_tags(self, tmp_path, answer, expected):
        # step_drivers sourced, its whiptail answering ``answer`` once, then
        # Cancel: an answer without a known tag would ask again, then go back.
        log, mark = tmp_path / "whiptail.log", tmp_path / "answered"
        whiptail = tmp_path / "whiptail"
        whiptail.write_text("\n".join([
            "#!/bin/sh",
            'box=other',
            'for arg in "$@"; do [ "$arg" = --checklist ] && box=checklist; done',
            f'echo "$box" >> {shlex.quote(str(log))}',
            f'if [ "$box" = checklist ] && [ ! -e {shlex.quote(str(mark))} ]; then',
            f'    : > {shlex.quote(str(mark))}',
            f"    printf %s {shlex.quote(answer)} >&2",
            "    exit 0",
            "fi",
            "exit 1",
            ""]))
        whiptail.chmod(0o755)
        result = source('TARGET=docker; step_drivers && rc=0 || rc=$?; echo "$rc|$DRIVERS"',
                        {"WHIPTAIL": str(whiptail)})
        assert lines(result) == [f"0|{expected}"]
        assert log.read_text().splitlines() == ["checklist"]

    @pytest.mark.parametrize(("target", "stack", "drivers", "lib", "warned"), [
        ("bare-metal", "host", ["picoscope"], "", True),
        ("bare-metal", "host", ["ppk2", "picoscope"], "", True),
        ("bare-metal", "host", ["picoscope"], LIBPS2000A, False),
        ("bare-metal", "host", ["ppk2"], "", False),
        ("docker", "container", ["picoscope"], "", False),
    ], ids=["bare-metal-without-lib", "both-without-lib", "bare-metal-with-lib", "ppk2-only",
            "docker"])
    def test_the_picoscope_on_bare_metal_without_its_library_is_warned(self, host, target, stack,
                                                                        drivers, lib, warned):
        host.extra["STUB_LDCONFIG"] = lib
        run = run_setup(host, [yes(), yes(), menu(target), checklist(*drivers), menu(stack),
                               no(), yes()])
        assert run.returncode == 0, run.stderr
        notes = [s for s in run.screens if s["kind"] == "msgbox"]
        assert run.kinds == [*START, *(["msgbox"] if warned else []), "menu", "yesno", "yesno"]
        assert all("libps2000a" in note["text"] for note in notes)
        assert printed_command(run.stdout)[0][0] == f"DRIVERS={','.join(drivers)}"


def mv2_on(host: Host) -> tuple[list, list[str]]:
    """An MV2 on this host as install-docker.sh accepts it: a readable TOML, and a CP2102's
    by-id link to a character device (/dev/null: its ``-c``).

    Returns the answers of the TOML and port screens (that TOML, that link),
    and the Docker command's variables they give.
    """
    toml = host.toml()
    port = host.serial(LINK_1, target="/dev/null")
    return [menu("existing"), text(str(toml)), menu(LINK_1)], [f"ADECWATTS_CONFIG={toml}", f"ADECWATTS_PORT={port}"]


def install_docker_checks(host: Host, env: list[str], args: list[str]) -> subprocess.CompletedProcess:
    """The real install-docker.sh's main on the wizard's command, up to its first change.

    Only the command's variables ``env`` (and the host's systemctl stub) reach it,
    with the options ``args``; ensure_docker, the first step that changes the
    host, prints ``accepted --ptp <stack>`` and exits 0 instead; root is not checked.
    """
    script = "\n".join([f"source {shlex.quote(INSTALL_DOCKER_SH)}", "require_root() { :; }",
                        'ensure_docker() { echo "accepted --ptp ${PTP_STACK}"; exit 0; }',
                        'main "$@"'])
    return subprocess.run(
        ["bash", "-c", script, "install-docker.sh", *args],
        env={"PATH": host.env()["PATH"], "STUB_CALLS": str(host.calls_log),
             "MONITORING_DOCKER_DIR": str(host.docker_dir),
             "STUB_ACTIVE": host.extra.get("STUB_ACTIVE", ""),
             "STUB_ENABLED": host.extra.get("STUB_ENABLED", ""),
             **dict(word.split("=", 1) for word in env)},
        stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False, timeout=TIMEOUT)


def install_sh_checks(host: Host, env: list[str], args: list[str]) -> subprocess.CompletedProcess:
    """The real install.sh's main on the wizard's bare-metal command, up to its first change.

    As :func:`install_docker_checks`: only the command's variables ``env`` (and
    the host's systemctl and pgrep stubs) reach it, with the options ``args``,
    from the wizard's directory; the code's install (clone_repo or
    install_from_archive), the first step that changes the host, prints
    ``accepted`` and exits 0 instead; root is not checked.
    """
    script = "\n".join([f"source {shlex.quote(INSTALL_SH)}", "require_root() { :; }",
                        'clone_repo() { echo "accepted"; exit 0; }',
                        'install_from_archive() { echo "accepted"; exit 0; }', 'main "$@"'])
    return subprocess.run(
        ["bash", "-c", script, "install.sh", *args],
        env={"PATH": host.env()["PATH"], "STUB_CALLS": str(host.calls_log),
             **{name: host.extra.get(name, "") for name in (
                 "STUB_ACTIVE", "STUB_ENABLED", "STUB_PTP4L", "STUB_PHC2SYS")},
             **dict(word.split("=", 1) for word in env)},
        cwd=host.root, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
        timeout=TIMEOUT)


# Docker's host item (ADR 0019 amendment 2): on the three active units, or
# installed first by install.sh --ptp host.
HOST_ACTIVE_UNITS = "On the host: its active units"
HOST_INSTALLED_FIRST = "On this host: systemd units, installed first (install.sh --ptp host)"


def not_offered(screen: dict) -> list[str]:
    """Which stacks the PPS/PTP screen's text says are not offered, from its lines."""
    return [stack for stack in ("container", "host")
            if any(line.startswith(f"Not offered: {stack}") for line in screen["text"].splitlines())]


class TestPtpScreen:
    """The PPS/PTP screen offers what ADR 0016 allows, from the host's state."""

    def test_bare_metal_beside_a_running_stack_offers_the_container_one(self, host):
        host.extra["STUB_PTP4L"] = "4242"
        run = run_setup(host, [yes(), yes(), menu("bare-metal"), checklist("ppk2"),
                               menu("container"), no(), yes()])
        assert run.returncode == 0, run.stderr
        ptp = run.screens[5]
        assert (ptp["items"], ptp["default"]) == (["container", "none"], "container")
        assert run.kinds == [*START, "menu", "yesno", "yesno"]
        assert printed_command(run.stdout) == (
            ["DRIVERS=ppk2"], ["bash", str(host.install_sh), "--ptp", "container"])

    def test_docker_on_the_active_host_units_defaults_to_them(self, host):
        host.extra["STUB_ACTIVE"] = " ".join(HOST_UNITS)
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("host"),
                               no(), yes()])
        assert run.returncode == 0, run.stderr
        ptp = run.screens[5]
        assert ptp["items"][-1] == "none"
        assert sorted(ptp["items"][:-1]) == ["container", "host", "ptp-container"]
        assert ptp["items"] == ["container", "ptp-container", "host", "none"]
        assert ptp["default"] == "host"
        # The host's stack is kept: no consent screen.
        assert run.kinds == [*START, "menu", "yesno", "yesno"]
        assert printed_command(run.stdout) == (
            docker_env(host, "DRIVERS=ppk2"), ["bash", str(host.install_docker_sh), "--ptp", "host"])

    @pytest.mark.parametrize(("active", "enabled"), [
        ([], HOST_UNITS), (HOST_UNITS[:2], HOST_UNITS), (HOST_UNITS[1:], []),
    ], ids=["enabled-none-active", "two-active", "two-active-not-enabled"])
    def test_docker_is_offered_the_host_stack_its_units_not_all_active(self, host, active,
                                                                       enabled):
        # install-docker.sh --ptp host needs the three units active (ADR 0016):
        # units enabled, or not all active, are in use, not enough for it
        # alone; install.sh --ptp host installs them first (ADR 0019 amendment
        # 2), so host is offered, described so, and preselected (in use, s4).
        host.extra.update({"STUB_ACTIVE": " ".join(active), "STUB_ENABLED": " ".join(enabled)})
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("none"),
                               no(), yes()])
        assert run.returncode == 0, run.stderr
        ptp = run.screens[5]
        assert ptp["kind"] == "menu"
        assert (ptp["items"], ptp["default"]) == (["container", "ptp-container", "host", "none"],
                                                  "host")
        assert ptp["descriptions"][2] == HOST_INSTALLED_FIRST
        assert not_offered(ptp) == []
        assert printed_command(run.stdout) == (
            docker_env(host, "DRIVERS=ppk2"), ["bash", str(host.install_docker_sh), "--ptp", "none"])

    def test_the_container_stack_retires_the_units_in_use_after_consent(self, host):
        host.extra["STUB_ENABLED"] = "pps-enable.service"
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("container"),
                               yes(), no(), yes()])
        assert run.returncode == 0, run.stderr
        assert run.kinds == [*START, "menu", "yesno", "yesno", "yesno"]
        assert printed_command(run.stdout) == (
            docker_env(host, "DRIVERS=ppk2", "STOP_HOST_PTP=1"),
            ["bash", str(host.install_docker_sh), "--ptp", "container"])
        assert_nothing_changed(host)

    def test_bare_metal_keeps_a_running_container_stack_after_consent(self, host):
        # A container's ptp4l runs, and the host's units are enabled beside it.
        host.extra.update({"STUB_PTP4L": "4242", "STUB_ENABLED": "ptp4l-client.service"})
        run = run_setup(host, [yes(), yes(), menu("bare-metal"), checklist("ppk2"),
                               menu("container"), yes(), no(), yes()])
        assert run.returncode == 0, run.stderr
        assert run.kinds == [*START, "menu", "yesno", "yesno", "yesno"]
        assert printed_command(run.stdout) == (
            ["DRIVERS=ppk2", "STOP_HOST_PTP=1"],
            ["bash", str(host.install_sh), "--ptp", "container"])
        assert_nothing_changed(host)

    def test_declining_the_consent_shows_the_menu_again(self, host):
        host.extra["STUB_ENABLED"] = "pps-enable.service"
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("container"),
                               no(),                # consent: declined
                               menu("none"), no(), yes()])
        assert run.returncode == 0, run.stderr
        assert run.kinds == [*START, "menu", "yesno", "menu", "yesno", "yesno"]
        assert run.screens[7]["items"] == run.screens[5]["items"]
        assert printed_command(run.stdout) == (
            docker_env(host, "DRIVERS=ppk2"), ["bash", str(host.install_docker_sh), "--ptp", "none"])
        assert_nothing_changed(host)

    def test_the_consent_is_asked_again_after_a_refusal(self, host):
        host.extra["STUB_ENABLED"] = "pps-enable.service"
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("container"),
                               no(), menu("container"), yes(), no(), yes()])
        assert run.returncode == 0, run.stderr
        assert run.kinds == [*START, "menu", "yesno", "menu", "yesno", "yesno", "yesno"]
        assert run.screens[8]["text"] == run.screens[6]["text"]
        assert printed_command(run.stdout)[0] == docker_env(host, "DRIVERS=ppk2", "STOP_HOST_PTP=1")

    def test_a_consent_given_then_undone_on_the_way_back_is_not_kept(self, host):
        host.extra.update({"STUB_ACTIVE": " ".join(HOST_UNITS),
                           "STUB_ENABLED": " ".join(HOST_UNITS)})
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"),
                               menu("container"), yes(),        # consent given
                               yes(), cancel("inputbox"),       # names: Change, then Cancel
                               menu("host"),                    # back: the host's stack
                               no(), yes()])
        assert run.returncode == 0, run.stderr
        assert run.kinds == [*START, "menu", "yesno", "yesno", "inputbox", "menu", "yesno",
                             "yesno"]
        assert printed_command(run.stdout) == (
            docker_env(host, "DRIVERS=ppk2"), ["bash", str(host.install_docker_sh), "--ptp", "host"])

    # A host whose PPS/PTP units are in use, where the container's stack is
    # offered: Docker (always offered), or bare metal beside a container's
    # running stack.
    UNITS_IN_USE = {
        "docker": {"STUB_ENABLED": "pps-enable.service"},
        "bare-metal": {"STUB_PTP4L": "4242", "STUB_ENABLED": "ptp4l-client.service"},
    }

    def _consent_command(self, host: Host, target: str, stack: str, stop: bool):
        installer = host.install_docker_sh if target == "docker" else host.install_sh
        env = ["DRIVERS=ppk2", *(["STOP_HOST_PTP=1"] if stop else [])]
        if target == "bare-metal" and stack == "none":
            return sorted([*env, "INSTALL_SERVICES=0"]), ["bash", str(installer)]
        if target == "docker":
            env = with_six(host, env)
        return sorted(env), ["bash", str(installer), "--ptp", stack]

    @pytest.mark.parametrize("target", ["docker", "bare-metal"])
    def test_the_consent_focuses_back(self, host, target):
        # Enter alone never stops and disables the host's units: the consent's
        # default button is Back (--defaultno; ADR 0019 amendment 2). Yes is
        # the only answer that gives STOP_HOST_PTP=1.
        host.extra.update(self.UNITS_IN_USE[target])
        run = run_setup(host, [yes(), yes(), menu(target), checklist("ppk2"), menu("container"),
                               yes(),               # consent: Yes
                               no(),                # service: No / names: Keep
                               yes()])              # summary: Print
        assert run.returncode == 0, run.stderr
        after = "names" if target == "docker" else "service"
        assert names(run) == [*START_NAMES, "ptp", "consent", after, "summary"]
        consent = run.screens[6]
        assert (consent["yes"], consent["no"]) == ("Yes", "Back")
        assert consent["defaultno"] is True
        assert printed_command(run.stdout) == self._consent_command(host, target, "container",
                                                                    stop=True)
        assert_nothing_changed(host)

    @pytest.mark.parametrize("answer", [cancel("yesno"), esc("yesno")], ids=["back", "esc"])
    @pytest.mark.parametrize("target", ["docker", "bare-metal"])
    def test_back_or_esc_on_the_consent_returns_to_the_menu_without_stopping(self, host, target,
                                                                           answer):
        host.extra.update(self.UNITS_IN_USE[target])
        run = run_setup(host, [yes(), yes(), menu(target), checklist("ppk2"), menu("container"),
                               answer,              # consent: Back or Esc
                               menu("none"),        # the menu again
                               no(),                # service: No / names: Keep
                               yes()])              # summary: Print
        assert run.returncode == 0, run.stderr
        after = "names" if target == "docker" else "service"
        assert names(run) == [*START_NAMES, "ptp", "consent", "ptp", after, "summary"]
        first, again = screens_named(run, "ptp")
        assert again["items"] == first["items"]
        assert printed_command(run.stdout) == self._consent_command(host, target, "none",
                                                                    stop=False)
        assert_nothing_changed(host)

    @pytest.mark.parametrize("target", ["docker", "bare-metal"])
    def test_esc_on_the_consent_then_the_container_stack_asks_it_again(self, host, target):
        # Esc gave no consent: picking the container's stack again asks it
        # again, still focused on Back; STOP_HOST_PTP=1 only once Yes answers.
        host.extra.update(self.UNITS_IN_USE[target])
        run = run_setup(host, [yes(), yes(), menu(target), checklist("ppk2"), menu("container"),
                               esc("yesno"),        # consent: Esc
                               menu("container"),   # the menu again
                               yes(),               # consent: Yes
                               no(),                # service: No / names: Keep
                               yes()])              # summary: Print
        assert run.returncode == 0, run.stderr
        after = "names" if target == "docker" else "service"
        assert names(run) == [*START_NAMES, "ptp", "consent", "ptp", "consent", after, "summary"]
        first, again = screens_named(run, "consent")
        assert again["text"] == first["text"]
        assert (first["defaultno"], again["defaultno"]) == (True, True)
        assert printed_command(run.stdout) == self._consent_command(host, target, "container",
                                                                    stop=True)
        assert_nothing_changed(host)

    def test_esc_on_the_consent_then_back_on_it_never_stops(self, host):
        # Neither Esc nor Back, however often, gives the consent.
        host.extra.update(self.UNITS_IN_USE["docker"])
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("container"),
                               esc("yesno"), menu("container"), cancel("yesno"),
                               menu("container"), esc("yesno"), menu("none"), no(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "consent", "ptp", "consent", "ptp", "consent",
                              "ptp", "names", "summary"]
        assert printed_command(run.stdout) == self._consent_command(host, "docker", "none",
                                                                    stop=False)
        assert_nothing_changed(host)

    def test_the_host_stack_beside_its_units_asks_no_consent(self, host):
        host.extra["STUB_ENABLED"] = " ".join(HOST_UNITS)
        run = run_setup(host, [yes(), yes(), menu("bare-metal"), checklist("ppk2"), menu("host"),
                               no(), yes()])
        assert run.returncode == 0, run.stderr
        assert run.kinds == [*START, "menu", "yesno", "yesno"]
        assert run.screens[5]["default"] == "host"
        assert printed_command(run.stdout) == (
            ["DRIVERS=ppk2"], ["bash", str(host.install_sh), "--ptp", "host"])

    # ADR 0021 s7 on a CM4 (PPS): install-docker.sh runs the MV2 alone
    # unprivileged and refuses the container's stack there.
    @pytest.mark.parametrize(("units", "items", "default", "notes", "active"), [
        ({"STUB_ACTIVE": " ".join(HOST_UNITS), "STUB_ENABLED": " ".join(HOST_UNITS)},
         ["ptp-container", "host", "none"], "host", ["container"], True),
        # ADR 0019 amendment 2: host offered without the units active too
        # (install.sh installs them first), preselected when they are in use.
        ({"STUB_ENABLED": " ".join(HOST_UNITS)}, ["ptp-container", "host", "none"], "host",
         ["container"], False),
        ({"STUB_ACTIVE": " ".join(HOST_UNITS[:2])}, ["ptp-container", "host", "none"], "host",
         ["container"], False),
        ({}, ["ptp-container", "host", "none"], MV2_ALONE_NEW_DEFAULT, ["container"], False),
    ], ids=["units-active", "units-enabled-not-active", "two-active", "units-inactive"])
    def test_docker_with_the_mv2_alone_offers_no_container_stack(self, host, units, items,
                                                                 default, notes, active):
        # ptp-container offered (ADR 0022 s6), first and yet never the
        # preselection of a new install: Enter takes host or none.
        mv2, settings = mv2_on(host)
        host.extra.update(units)
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("adecwatts"),
                               enter_menu(),        # PPS/PTP: Enter on what it highlights
                               no(), *mv2, yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", "mv2_action", "mv2_config", "mv2_port", "summary"]
        (ptp,) = screens_named(run, "ptp")
        assert (ptp["items"], ptp["default"]) == (items, default)
        assert not_offered(ptp) == notes
        # The note says the PTP container runs the stack instead.
        note = [line for line in ptp["text"].splitlines()
                if line.startswith("Not offered: container")]
        assert len(note) == 1 and "ptp-container" in note[0], ptp["text"]
        docker = (docker_env(host, "DRIVERS=adecwatts", *settings),
                  ["bash", str(host.install_docker_sh), "--ptp", default])
        first = default == "host" and not active
        commands = printed_commands(run.stdout)
        assert commands == ([(["DRIVERS=adecwatts"], ["bash", str(host.install_sh), "--ptp", "host"]),
                             docker] if first else [docker])
        assert_nothing_changed(host)
        if first:
            # install.sh, run first, accepts its command; install-docker.sh
            # then finds the three units active.
            checks = install_sh_checks(host, commands[0][0], commands[0][1][2:])
            assert (checks.returncode, checks.stdout.splitlines()[-1]) == (0, "accepted"), checks.stderr
            host.extra["STUB_ACTIVE"] = ALL_UNITS
        # The command the Enter-through run printed is one install-docker.sh
        # accepts; the control: it refuses the container's stack there, even
        # with the consent to retire the host's units.
        env, cmd = docker
        checks = install_docker_checks(host, env, cmd[2:])
        assert checks.returncode == 0, checks.stderr
        assert checks.stdout.splitlines()[-1] == f"accepted --ptp {default}"
        refused = install_docker_checks(host, [*env, "STOP_HOST_PTP=1"], ["--ptp", "container"])
        assert refused.returncode == 1
        # The marker line, not the word: the test's directory name may hold it.
        assert not [line for line in refused.stdout.splitlines() if line.startswith("accepted")], (
            refused.stdout)
        assert not host.docker_dir.exists()

    @pytest.mark.parametrize(("target", "drivers", "items", "default", "after", "settings"), [
        # Docker: host too, install.sh installing the units (ADR 0019 amendment 2).
        ("docker", ["ppk2", "adecwatts"], ["container", "ptp-container", "host", "none"],
         "container", "names", True),
        ("docker", ["adecwatts", "picoscope"], ["container", "ptp-container", "host", "none"],
         "container", "names", True),
        ("bare-metal", ["adecwatts"], ["host", "none"], "host", "service", False),
    ], ids=["docker-beside-ppk2", "docker-before-picoscope", "bare-metal-alone"])
    def test_the_mv2_beside_another_driver_or_on_bare_metal_changes_no_stack(
            self, host, target, drivers, items, default, after, settings):
        # Bare metal: No to the TCP unit, so no TOML screen either.
        mv2, given = mv2_on(host)
        run = run_setup(host, [yes(), yes(), menu(target), checklist(*drivers), enter_menu(),
                               no(), *(mv2 if settings else []), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", after,
                              *(["mv2_action", "mv2_config", "mv2_port"] if settings else []), "summary"]
        (ptp,) = screens_named(run, "ptp")
        assert (ptp["items"], ptp["default"]) == (items, default)
        assert "container" not in not_offered(ptp)
        env, cmd = printed_command(run.stdout)
        installer = host.install_docker_sh if target == "docker" else host.install_sh
        mine = [f"DRIVERS={','.join(drivers)}", *(given if settings else [])]
        assert (env, cmd) == (docker_env(host, *mine) if target == "docker" else sorted(mine),
                              ["bash", str(installer), "--ptp", default])
        assert_nothing_changed(host)
        if target == "docker":
            checks = install_docker_checks(host, env, cmd[2:])
            assert checks.returncode == 0, checks.stderr
            assert checks.stdout.splitlines()[-1] == f"accepted --ptp {default}"

    @pytest.mark.parametrize("back", [cancel("menu"), esc("menu")], ids=["back", "esc"])
    @pytest.mark.parametrize(("first", "then", "again", "stacks", "stack"), [
        (["adecwatts"], ["ppk2", "adecwatts"],
         [["ppk2", "OFF"], ["picoscope", "OFF"], ["adecwatts", "ON"], ["mcp39f", "OFF"]],
         (["ptp-container", "host", "none"], ["container", "ptp-container", "host", "none"]),
         "container"),
        (["ppk2", "adecwatts"], ["adecwatts"],
         [["ppk2", "ON"], ["picoscope", "OFF"], ["adecwatts", "ON"], ["mcp39f", "OFF"]],
         (["container", "ptp-container", "host", "none"], ["ptp-container", "host", "none"]),
         MV2_ALONE_NEW_DEFAULT),
    ], ids=["alone-then-beside", "beside-then-alone"])
    def test_back_from_the_stack_to_the_drivers_offers_the_new_choice_s_stacks(
            self, host, back, first, then, again, stacks, stack):
        # The host's units inactive, host offered all the same (install.sh
        # installs them first, ADR 0019 amendment 2). Back or Esc on the
        # PPS/PTP screen goes back to the drivers, the MV2's tick kept; the
        # stacks follow the new choice.
        mv2, given = mv2_on(host)
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist(*first),
                               back,                # PPS/PTP: Back or Esc
                               checklist(*then),
                               enter_menu(),        # PPS/PTP: Enter
                               no(), *mv2, yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "drivers", "ptp", "names", "mv2_action", "mv2_config",
                              "mv2_port", "summary"]
        _, drivers = screens_named(run, "drivers")
        assert drivers["items"] == again
        before, after = screens_named(run, "ptp")
        assert (before["items"], after["items"]) == stacks
        assert after["default"] == stack
        assert ("container" in not_offered(after)) == (then == ["adecwatts"])
        # host without the units active: install.sh first, DRIVERS its only variable.
        first_run = ([([f"DRIVERS={','.join(then)}"], ["bash", str(host.install_sh), "--ptp", "host"])]
                     if stack == "host" else [])
        assert printed_commands(run.stdout) == [*first_run, (
            docker_env(host, f"DRIVERS={','.join(then)}", *given),
            ["bash", str(host.install_docker_sh), "--ptp", stack])]
        assert_nothing_changed(host)


# ------------------------------------------------- the PTP container ----

ALL_UNITS = " ".join(HOST_UNITS)
FOREIGN = {"STUB_PTP4L": "4242", "STUB_PHC2SYS": "4243"}
DAEMON = {"STUB_DOCKER_UP": "1"}
# The host's PPS/PTP state, as its stubs give it (ADR 0022 s6): the host's
# units; a stack outside them, the PTP container's (monitoring-service-ptp
# running, beside the service's) or the monitoring container's; states a name
# filter or the daemon could get wrong.
PTP_STATES = {
    "nothing": {},
    "units-active": {"STUB_ACTIVE": ALL_UNITS, "STUB_ENABLED": ALL_UNITS},
    "units-enabled": {"STUB_ENABLED": "pps-enable.service"},
    "units-two-active": {"STUB_ACTIVE": "ptp4l-client.service phc2sys-client.service"},
    "ptp-container": {**FOREIGN, **DAEMON,
                      "STUB_CONTAINERS": "monitoring-service:running monitoring-service-ptp:running"},
    "container-stack": {**FOREIGN, **DAEMON, "STUB_CONTAINERS": "monitoring-service:running"},
    "ptp-container-no-foreign": {**DAEMON, "STUB_CONTAINERS": "monitoring-service-ptp:running"},
    "ptp-container-and-units": {**FOREIGN, **DAEMON, "STUB_ENABLED": "pps-enable.service",
                                "STUB_CONTAINERS": "monitoring-service-ptp:running"},
    "daemon-unreachable": {**FOREIGN, "STUB_CONTAINERS": "monitoring-service-ptp:running"},
    "ptp-container-exited": {**FOREIGN, **DAEMON, "STUB_CONTAINERS":
                             "monitoring-service:running monitoring-service-ptp:exited"},
    "lookalikes": {**FOREIGN, **DAEMON, "STUB_CONTAINERS":
                   "monitoring-service:running monitoring-service-ptp-old:running "
                   "x-monitoring-service-ptp:running"},
}
C, P, H, N = "container", "ptp-container", "host", "none"
# Each state's stacks offered and preselected: bare metal (any drivers), Docker
# with the service's container able to run the stack, Docker with the MV2 alone.
BARE_STACKS = {
    "nothing": ([H, N], H), "units-active": ([H, N], H), "units-enabled": ([H, N], H),
    "units-two-active": ([H, N], H), "ptp-container": ([P, N], P),
    "container-stack": ([C, N], C), "ptp-container-no-foreign": ([H, N], H),
    "ptp-container-and-units": ([P, N], N), "daemon-unreachable": ([C, N], C),
    "ptp-container-exited": ([C, N], C), "lookalikes": ([C, N], C),
}
# Docker's host (ADR 0019 amendment 2): on the three active units, or wherever
# no ptp4l/phc2sys runs outside the host's units (install.sh installs them
# first; these hosts have no git checkout and no --archive); preselected when
# the units are in use.
DOCKER_STACKS = {
    "nothing": ([C, P, H, N], C), "units-active": ([C, P, H, N], H),
    "units-enabled": ([C, P, H, N], H), "units-two-active": ([C, P, H, N], H),
    "ptp-container": ([C, P, N], P), "container-stack": ([C, P, N], C),
    "ptp-container-no-foreign": ([C, P, H, N], C), "ptp-container-and-units": ([C, P, N], C),
    "daemon-unreachable": ([C, P, N], C), "ptp-container-exited": ([C, P, N], C),
    "lookalikes": ([C, P, N], C),
}
MV2_ALONE_STACKS = {
    "nothing": ([P, H, N], MV2_ALONE_NEW_DEFAULT), "units-active": ([P, H, N], H),
    "units-enabled": ([P, H, N], H), "units-two-active": ([P, H, N], H),
    "ptp-container": ([P, N], P), "container-stack": ([P, N], N),
    "ptp-container-no-foreign": ([P, H, N], MV2_ALONE_NEW_DEFAULT),
    "ptp-container-and-units": ([P, N], N), "daemon-unreachable": ([P, N], N),
    "ptp-container-exited": ([P, N], N), "lookalikes": ([P, N], N),
}
ENV_COMMENT = "# Written by install-docker.sh; docker compose reads it from this directory."


def deployed(host: Host, stack: str | None, directory: Path | None = None,
             extra: tuple[str, ...] = ()) -> dict[str, bytes]:
    """A Docker deployment in place, its .env as install-docker.sh writes it, recording
    ``stack`` (no MONITORING_PTP_STACK line when None), then the lines ``extra``;
    in ``directory`` (the host's DOCKER_DIR by default). Its files."""
    directory = directory or host.docker_dir
    directory.mkdir(parents=True)
    (directory / "docker-compose.yml").write_text("# the deployment manifest\n")
    (directory / ".env").write_text("\n".join([
        ENV_COMMENT, "COMPOSE_PROJECT_NAME=monitoring", "MONITORING_IMAGE_NAME=monitoring-service",
        "MONITORING_CONTAINER=monitoring-service",
        *([f"MONITORING_PTP_STACK={stack}"] if stack is not None else []), *extra, ""]))
    return {path.name: path.read_bytes() for path in directory.iterdir()}


def deployed_settings(host: Host) -> list[str]:
    """The six Docker settings Keep passes over a deployment :func:`deployed` wrote (its
    names install-docker.sh's defaults, no endpoint line: the defaults), in the launch
    directory: a .env read, all six go into the command (ADR 0019, amendment 3)."""
    return ["MONITORING_IMAGE_NAME=monitoring-service", "MONITORING_CONTAINER=monitoring-service",
            "MONITORING_PROJECT=monitoring", f"MONITORING_DOCKER_DIR={host.docker_dir}",
            "MONITORING_CONTROL_ADDR=0.0.0.0:9000", "MONITORING_DATA_ADDR=0.0.0.0:9001"]


def probed_stacks(host: Host, target: str, drivers: str) -> tuple[list[str], str]:
    """setup.sh sourced on ``host`` (its stubs and trees), probed, then ptp_choices and
    ptp_default for ``target`` and ``drivers``."""
    result = source(f"probe_all; TARGET={target}; DRIVERS={drivers}; ptp_choices; echo '|'; "
                    "ptp_default", host.env())
    out = lines(result)
    split = out.index("|")
    return out[:split], "\n".join(out[split + 1:])


class TestPtpContainerProbe:
    """Where the stack can go, from the probes (ADR 0022 s6), on a CM4.

    The PTP container (<CONTAINER_NAME>-ptp, monitoring-service-ptp before the
    names are asked) counts as running only as docker ps lists it running, the
    daemon answering. ptp_choices, in the order container, ptp-container, host,
    none: on Docker container unless the MV2 alone, ptp-container always, host
    on the three active units; on bare metal host without a foreign stack,
    ptp-container beside one when the PTP container runs, else container.
    ptp_default: (1) on Docker, the stack the deployment's .env records, if
    offered; (2) the host's units in use: host; (3) a foreign stack:
    ptp-container if the PTP container runs, else container; (4) host on bare
    metal, container on Docker; one not offered: the first offered that is not
    ptp-container.
    """

    @pytest.mark.parametrize("state", list(PTP_STATES))
    @pytest.mark.parametrize(("target", "drivers", "table"), [
        ("bare-metal", "ppk2", BARE_STACKS), ("bare-metal", "adecwatts", BARE_STACKS),
        ("docker", "ppk2", DOCKER_STACKS), ("docker", "ppk2,adecwatts", DOCKER_STACKS),
        ("docker", "adecwatts", MV2_ALONE_STACKS),
    ], ids=["bare-ppk2", "bare-mv2", "docker-ppk2", "docker-mv2-beside", "docker-mv2-alone"])
    def test_the_stacks_offered_and_preselected(self, host, target, drivers, table, state):
        host.extra.update(PTP_STATES[state])
        assert probed_stacks(host, target, drivers) == table[state]

    @pytest.mark.parametrize("model", [PI4B, PI5, None], ids=["pi4b", "pi5", "pc"])
    @pytest.mark.parametrize("target", ["bare-metal", "docker"])
    def test_without_pps_none_whatever_runs(self, host, model, target):
        host.model(model)
        host.extra.update(PTP_STATES["ptp-container"])
        deployed(host, "ptp-container")
        assert probed_stacks(host, target, "ppk2") == (["none"], "none")

    def test_a_cm5_is_offered_it(self, host):
        host.model(CM5)
        host.extra.update(PTP_STATES["ptp-container"])
        assert probed_stacks(host, "bare-metal", "ppk2") == (["ptp-container", "none"],
                                                              "ptp-container")
        assert probed_stacks(host, "docker", "adecwatts") == (["ptp-container", "none"],
                                                              "ptp-container")

    def test_docker_ps_only_when_the_daemon_answers(self, host):
        # Unreachable (not root, or stopped): the PTP container counts as not
        # running, and docker ps is not asked; the control: it is when the
        # daemon answers.
        host.extra.update(PTP_STATES["daemon-unreachable"])
        probed_stacks(host, "bare-metal", "ppk2")
        docker = [call.split()[1] for call in host.calls() if call.startswith("docker ")]
        assert "info" in docker and "ps" not in docker, docker
        host.calls_log.unlink()
        host.extra.update(DAEMON)
        assert probed_stacks(host, "bare-metal", "ppk2") == BARE_STACKS["ptp-container"]
        assert "ps" in [call.split()[1] for call in host.calls() if call.startswith("docker ")]

    # (target, drivers, state, the .env's stack (None: no such line), preselected)
    RECORDED = [
        ("docker", "ppk2", "nothing", P, P),
        ("docker", "ppk2", "units-active", P, P),
        ("docker", "ppk2", "container-stack", P, P),
        ("docker", "ppk2", "units-enabled", P, P),
        ("docker", "adecwatts", "nothing", P, P),
        ("docker", "ppk2", "units-active", C, C),
        ("docker", "ppk2", "ptp-container", C, C),
        ("docker", "ppk2,adecwatts", "units-active", C, C),
        # Not offered (the MV2 alone): ignored, the rules after it decide.
        ("docker", "adecwatts", "nothing", C, MV2_ALONE_NEW_DEFAULT),
        ("docker", "adecwatts", "units-active", C, H),
        ("docker", "adecwatts", "ptp-container", C, P),
        ("docker", "adecwatts", "units-active", H, H),
        # host recorded and offered without the units active (ADR 0019
        # amendment 2: install.sh installs them first)...
        ("docker", "ppk2", "units-enabled", H, H),
        ("docker", "ppk2", "nothing", H, H),
        ("docker", "adecwatts", "nothing", H, H),
        # ... but not beside a foreign stack, where it is not offered.
        ("docker", "ppk2", "container-stack", H, C),
        ("docker", "ppk2", "ptp-container", H, P),
        ("docker", "adecwatts", "container-stack", H, N),
        ("docker", "ppk2", "units-active", N, N),
        ("docker", "ppk2", "ptp-container", N, N),
        ("docker", "adecwatts", "units-active", N, N),
        ("docker", "ppk2", "units-active", "Ptp-container", H),
        ("docker", "ppk2", "nothing", "bogus", C),
        ("docker", "ppk2", "nothing", "", C),
        ("docker", "ppk2", "nothing", None, C),
        ("docker", "ppk2", "ptp-container", None, P),
        # Bare metal: the .env is no deployment of its own.
        ("bare-metal", "ppk2", "nothing", P, H),
        ("bare-metal", "ppk2", "nothing", N, H),
        ("bare-metal", "ppk2", "container-stack", P, C),
        ("bare-metal", "ppk2", "container-stack", N, C),
        ("bare-metal", "adecwatts", "ptp-container", C, P),
        ("bare-metal", "ppk2", "ptp-container-and-units", P, N),
    ]

    @pytest.mark.parametrize(("target", "drivers", "state", "recorded", "expected"), RECORDED)
    def test_the_deployment_in_place_is_preselected(self, host, target, drivers, state,
                                                    recorded, expected):
        host.extra.update(PTP_STATES[state])
        deployed(host, recorded)
        choices, default = probed_stacks(host, target, drivers)
        assert default == expected
        assert choices == (BARE_STACKS if target == "bare-metal" else
                           MV2_ALONE_STACKS if drivers == "adecwatts" else DOCKER_STACKS)[state][0]

    @pytest.mark.parametrize(("recorded", "extra", "expected"), [
        (C, ("#MONITORING_PTP_STACK=ptp-container", "# MONITORING_PTP_STACK=none"), C),
        (C, ("OLD_MONITORING_PTP_STACK=ptp-container",), C),
        (None, ("#MONITORING_PTP_STACK=ptp-container", "MONITORING_PTP_STACK_OLD=none"), H),
    ], ids=["commented-after", "another-name-after", "no-line-but-lookalikes"])
    def test_only_its_own_setting_records_the_stack(self, host, recorded, extra, expected):
        # A comment, or another variable whose name holds it, records nothing
        # (docker compose reads neither). The host's three units active: host
        # without a record.
        host.extra.update(PTP_STATES["units-active"])
        deployed(host, recorded, extra=extra)
        assert probed_stacks(host, "docker", "ppk2") == (DOCKER_STACKS["units-active"][0], expected)

    @pytest.mark.parametrize(("recorded", "last", "expected"), [
        (P, N, N), (N, P, P), (C, P, P), (P, C, C),
    ], ids=["ptp-container-then-none", "none-then-ptp-container", "container-then-ptp-container",
            "ptp-container-then-container"])
    def test_the_last_of_its_lines_records_the_stack(self, host, recorded, last, expected):
        # Two lines of its own (a .env edited by hand): docker compose reads
        # the last (checked on Compose v5.5), so does the
        # preselection. Neither is host, which the units would give.
        host.extra.update(PTP_STATES["units-active"])
        deployed(host, recorded, extra=("", f"MONITORING_PTP_STACK={last}"))
        assert probed_stacks(host, "docker", "ppk2") == (DOCKER_STACKS["units-active"][0], expected)

    def test_only_the_deployment_directory_s_env_counts(self, host):
        # A .env elsewhere (another deployment's) is not this one's.
        host.extra.update(PTP_STATES["units-active"])
        deployed(host, "none", host.root / "opt" / "another-docker")
        assert probed_stacks(host, "docker", "ppk2") == DOCKER_STACKS["units-active"]
        deployed(host, "none")
        assert probed_stacks(host, "docker", "ppk2") == (DOCKER_STACKS["units-active"][0], "none")


def ptp_answers(target: str, drivers: tuple[str, ...], stack_answer: list, *rest: list) -> list:
    """The answers up to the PPS/PTP menu, its answer, then ``rest``."""
    return [yes(), yes(), menu(target), checklist(*drivers), stack_answer, *rest]


def summary_block_of(screen: dict) -> list[str]:
    return summary_block(screen["text"].splitlines())


class TestPtpContainerScreen:
    """The PPS/PTP screen with ptp-container (ADR 0022 s6), on a CM4."""

    DOCKER_ITEM = "In a container of its own, beside the service's (monitoring-service-ptp)"
    BARE_ITEM = "In the PTP container that runs it now"

    @staticmethod
    def _described(ptp: dict, tag: str) -> str:
        return ptp["descriptions"][ptp["items"].index(tag)]

    @pytest.mark.parametrize("model", [CM4, CM5], ids=["cm4", "cm5"])
    def test_docker_offers_it_beside_the_service_s_container(self, host, model):
        host.model(model)
        run = run_setup(host, ptp_answers("docker", ("ppk2",), menu("ptp-container"),
                                          no(), yes()))
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", "summary"]
        (ptp,) = screens_named(run, "ptp")
        # host too (ADR 0019 amendment 2), not preselected for a new install.
        assert (ptp["items"], ptp["default"]) == (["container", "ptp-container", "host", "none"],
                                                  "container")
        assert self._described(ptp, "ptp-container") == self.DOCKER_ITEM
        (summary,) = screens_named(run, "summary")
        assert summary_block_of(summary) == ["PPS/PTP:      ptp-container",
                                             "              container monitoring-service-ptp"]
        env, cmd = printed_command(run.stdout)
        assert (env, cmd) == (docker_env(host, "DRIVERS=ppk2"),
                              ["bash", str(host.install_docker_sh), "--ptp", "ptp-container"])
        assert_nothing_changed(host)
        checks = install_docker_checks(host, env, cmd[2:])
        assert checks.returncode == 0, checks.stderr
        assert checks.stdout.splitlines()[-1] == "accepted --ptp ptp-container"

    def test_docker_with_the_mv2_alone_takes_it(self, host):
        # The point of it: the MV2 alone gets a stack without host units.
        mv2, settings = mv2_on(host)
        run = run_setup(host, ptp_answers("docker", ("adecwatts",), menu("ptp-container"),
                                          no(), *mv2, yes()))
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", "mv2_action", "mv2_config", "mv2_port", "summary"]
        (ptp,) = screens_named(run, "ptp")
        assert (ptp["items"], ptp["default"]) == (["ptp-container", "host", "none"],
                                                  MV2_ALONE_NEW_DEFAULT)
        assert self._described(ptp, "ptp-container") == self.DOCKER_ITEM
        env, cmd = printed_command(run.stdout)
        assert (env, cmd) == (docker_env(host, "DRIVERS=adecwatts", *settings),
                              ["bash", str(host.install_docker_sh), "--ptp", "ptp-container"])
        assert_nothing_changed(host)
        checks = install_docker_checks(host, env, cmd[2:])
        assert checks.returncode == 0, checks.stderr
        assert checks.stdout.splitlines()[-1] == "accepted --ptp ptp-container"
        # The control: the container's stack still refused there.
        refused = install_docker_checks(host, [*env, "STOP_HOST_PTP=1"], ["--ptp", "container"])
        assert refused.returncode == 1
        # The marker line, not the word: the test's directory name may hold it.
        assert not [line for line in refused.stdout.splitlines() if line.startswith("accepted")], (
            refused.stdout)

    @pytest.mark.parametrize("model", [CM4, CM5], ids=["cm4", "cm5"])
    def test_bare_metal_beside_the_running_ptp_container_keeps_it(self, host, model):
        host.model(model)
        host.extra.update(PTP_STATES["ptp-container"])
        run = run_setup(host, ptp_answers("bare-metal", ("ppk2",), enter_menu(), no(), yes()))
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "service", "summary"]
        (ptp,) = screens_named(run, "ptp")
        assert (ptp["items"], ptp["default"]) == (["ptp-container", "none"], "ptp-container")
        assert self._described(ptp, "ptp-container") == self.BARE_ITEM
        assert not_offered(ptp) == ["host"]
        (summary,) = screens_named(run, "summary")
        assert summary_block_of(summary) == ["PPS/PTP:      ptp-container"]
        env, cmd = printed_command(run.stdout)
        assert (env, cmd) == (["DRIVERS=ppk2"],
                              ["bash", str(host.install_sh), "--ptp", "ptp-container"])
        assert_nothing_changed(host)
        checks = install_sh_checks(host, env, cmd[2:])
        assert checks.returncode == 0, checks.stderr
        assert checks.stdout.splitlines()[-1] == "accepted"
        # The control: install.sh refuses the host's stack beside it.
        refused = install_sh_checks(host, env, ["--ptp", "host"])
        assert refused.returncode == 1
        # The marker line, not the word: the test's directory name may hold it.
        assert not [line for line in refused.stdout.splitlines() if line.startswith("accepted")], (
            refused.stdout)

    @pytest.mark.parametrize(("state", "stack"), [
        ("container-stack", "container"), ("ptp-container-exited", "container"),
        ("lookalikes", "container"), ("daemon-unreachable", "container"),
        # No stack outside the host's units: host, whatever the daemon lists.
        ("ptp-container-no-foreign", "host"),
    ])
    def test_bare_metal_beside_another_stack_as_before(self, host, state, stack):
        host.extra.update(PTP_STATES[state])
        run = run_setup(host, ptp_answers("bare-metal", ("ppk2",), enter_menu(), no(), yes()))
        assert run.returncode == 0, run.stderr
        (ptp,) = screens_named(run, "ptp")
        assert (ptp["items"], ptp["default"]) == ([stack, "none"], stack)
        assert printed_command(run.stdout) == (
            ["DRIVERS=ppk2"], ["bash", str(host.install_sh), "--ptp", stack])
        if state == "daemon-unreachable":
            # Its containers are not asked for.
            assert not [call for call in host.calls() if call.startswith("docker ps")]
        assert_nothing_changed(host)

    # The host's units in use where ptp-container is offered.
    UNITS_IN_USE = {"docker": {"STUB_ENABLED": "pps-enable.service"},
                    "bare-metal": PTP_STATES["ptp-container-and-units"]}

    @pytest.mark.parametrize("target", ["docker", "bare-metal"])
    def test_the_consent_comes_before_stop_host_ptp(self, host, target):
        host.extra.update(self.UNITS_IN_USE[target])
        run = run_setup(host, ptp_answers(target, ("ppk2",), menu("ptp-container"),
                                          yes(),    # consent: Yes
                                          no(),     # names: Keep / service: No
                                          yes()))   # summary: Print
        assert run.returncode == 0, run.stderr
        after = "names" if target == "docker" else "service"
        assert names(run) == [*START_NAMES, "ptp", "consent", after, "summary"]
        (consent,) = screens_named(run, "consent")
        assert (consent["yes"], consent["no"], consent["defaultno"]) == ("Yes", "Back", True)
        assert "pps-enable.service" in consent["text"]
        installer = host.install_docker_sh if target == "docker" else host.install_sh
        env, cmd = printed_command(run.stdout)
        stop = ["DRIVERS=ppk2", "STOP_HOST_PTP=1"]
        assert (env, cmd) == (docker_env(host, *stop) if target == "docker" else stop,
                              ["bash", str(installer), "--ptp", "ptp-container"])
        (summary,) = screens_named(run, "summary")
        block = summary_block_of(summary)
        assert block[0] == "PPS/PTP:      ptp-container"
        assert sorted(block[1:]) == sorted([
            "              stop and disable: pps-enable.service",
            *(["              container monitoring-service-ptp"] if target == "docker" else [])])
        assert_nothing_changed(host)
        checks = (install_docker_checks if target == "docker" else install_sh_checks)
        accepted = checks(host, env, cmd[2:])
        assert accepted.returncode == 0, accepted.stderr
        assert accepted.stdout.splitlines()[-1].startswith("accepted")
        # The control: without the consent's STOP_HOST_PTP=1, refused.
        refused = checks(host, ["DRIVERS=ppk2"], cmd[2:])
        assert refused.returncode == 1
        # The marker line, not the word: the test's directory name may hold it.
        assert not [line for line in refused.stdout.splitlines() if line.startswith("accepted")], (
            refused.stdout)

    @pytest.mark.parametrize("answer", [cancel("yesno"), esc("yesno")], ids=["back", "esc"])
    @pytest.mark.parametrize("target", ["docker", "bare-metal"])
    def test_back_or_esc_on_the_consent_returns_to_the_menu_without_stopping(self, host, target,
                                                                           answer):
        # The menu again, ptp-container still highlighted (not its first item
        # on Docker, not its preselection on bare metal: none there).
        host.extra.update(self.UNITS_IN_USE[target])
        run = run_setup(host, ptp_answers(target, ("ppk2",), menu("ptp-container"), answer,
                                          menu("none"), no(), yes()))
        assert run.returncode == 0, run.stderr
        after = "names" if target == "docker" else "service"
        assert names(run) == [*START_NAMES, "ptp", "consent", "ptp", after, "summary"]
        first, again = screens_named(run, "ptp")
        assert again["items"] == first["items"]
        # Docker: the units in use preselect host, offered since install.sh
        # can install them (ADR 0019 amendment 2 s4).
        assert first["default"] == ("host" if target == "docker" else "none")
        assert again["default"] == "ptp-container"
        expected = ((docker_env(host, "DRIVERS=ppk2"), ["bash", str(host.install_docker_sh), "--ptp", "none"])
                    if target == "docker" else
                    (["DRIVERS=ppk2", "INSTALL_SERVICES=0"], ["bash", str(host.install_sh)]))
        assert printed_command(run.stdout) == expected
        assert_nothing_changed(host)

    @pytest.mark.parametrize("target", ["docker", "bare-metal"])
    def test_esc_on_the_consent_then_ptp_container_asks_it_again(self, host, target):
        host.extra.update(self.UNITS_IN_USE[target])
        run = run_setup(host, ptp_answers(target, ("ppk2",), menu("ptp-container"), esc("yesno"),
                                          menu("ptp-container"), yes(), no(), yes()))
        assert run.returncode == 0, run.stderr
        after = "names" if target == "docker" else "service"
        assert names(run) == [*START_NAMES, "ptp", "consent", "ptp", "consent", after, "summary"]
        first, again = screens_named(run, "consent")
        assert again["text"] == first["text"]
        assert (first["defaultno"], again["defaultno"]) == (True, True)
        stop = ["DRIVERS=ppk2", "STOP_HOST_PTP=1"]
        assert printed_command(run.stdout)[0] == (docker_env(host, *stop) if target == "docker"
                                                  else stop)
        assert_nothing_changed(host)

    def test_the_consent_given_then_undone_on_the_way_back_is_not_kept(self, host):
        # Yes, then back from the names to the menu and none: no STOP_HOST_PTP.
        host.extra.update(self.UNITS_IN_USE["docker"])
        run = run_setup(host, ptp_answers("docker", ("ppk2",), menu("ptp-container"), yes(),
                                          esc("yesno"),        # names: Esc
                                          menu("none"), no(), yes()))
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "consent", "names", "ptp", "names", "summary"]
        assert screens_named(run, "ptp")[1]["default"] == "ptp-container"
        assert printed_command(run.stdout) == (
            docker_env(host, "DRIVERS=ppk2"), ["bash", str(host.install_docker_sh), "--ptp", "none"])

    @pytest.mark.parametrize("back", [cancel("menu"), esc("menu")], ids=["cancel", "esc"])
    def test_back_from_the_menu_keeps_the_other_answers(self, host, back):
        # A PPK2 plugged in (ppk2 ticked by default), the PicoScope chosen
        # alone; ptp-container answered, kept when Esc on the names comes back
        # to it; Cancel or Esc there goes to the drivers, unchanged.
        host.usb("1-1", "1915", "c00a")
        run = run_setup(host, ptp_answers(
            "docker", ("picoscope",), menu("ptp-container"),
            esc("yesno"),                 # names: Esc, back to the menu
            back,                         # the menu: Cancel or Esc, back to the drivers
            checklist("picoscope"), menu("ptp-container"), no(), yes()))
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", "ptp", "drivers", "ptp", "names",
                              "summary"]
        first, kept, last = screens_named(run, "ptp")
        assert first["default"] == "container"
        assert kept["default"] == "ptp-container"
        assert kept["items"] == last["items"] == first["items"]
        _, drivers = screens_named(run, "drivers")
        assert drivers["items"] == [["ppk2", "OFF"], ["picoscope", "ON"], ["adecwatts", "OFF"],
                                    ["mcp39f", "OFF"]]
        assert printed_command(run.stdout) == (
            docker_env(host, "DRIVERS=picoscope"),
            ["bash", str(host.install_docker_sh), "--ptp", "ptp-container"])
        assert_nothing_changed(host)

    def test_changed_names_name_the_ptp_container(self, host):
        # The summary shows the PTP container the command deploys, after the
        # container's name changed; back on the menu, so does its item.
        custom = ["mon-image", "mon-test", "mon-project", "/srv/mon-test", "127.0.0.1:9100",
                  "127.0.0.1:9101"]
        run = run_setup(host, ptp_answers(
            "docker", ("ppk2",), menu("ptp-container"),
            yes(), *[text(value) for value in custom],
            no(),                         # summary: Back
            esc("yesno"),                 # names: Esc, back to the menu
            enter_menu(),                 # the menu: Enter on ptp-container
            no(),                         # names: Keep
            yes()))                       # summary: Print
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", *["input"] * 6, "summary", "names",
                              "ptp", "names", "summary"]
        first, again = screens_named(run, "ptp")
        assert self._described(first, "ptp-container") == self.DOCKER_ITEM
        assert self._described(again, "ptp-container") == (
            "In a container of its own, beside the service's (mon-test-ptp)")
        assert again["default"] == "ptp-container"
        for summary in screens_named(run, "summary"):
            assert summary_block_of(summary) == ["PPS/PTP:      ptp-container",
                                                 "              container mon-test-ptp"]
        env, cmd = printed_command(run.stdout)
        assert "MONITORING_CONTAINER=mon-test" in env
        assert cmd == ["bash", str(host.install_docker_sh), "--ptp", "ptp-container"]

    @pytest.mark.parametrize(("target", "drivers", "recorded", "units", "default", "command"), [
        ("docker", ("ppk2",), "ptp-container", {}, "ptp-container",
         (["DRIVERS=ppk2"], ["install-docker.sh", "--ptp", "ptp-container"])),
        ("docker", ("ppk2",), "none", {}, "none",
         (["DRIVERS=ppk2"], ["install-docker.sh", "--ptp", "none"])),
        # Before the host's units: the deployment in place runs beside them.
        ("docker", ("ppk2",), "ptp-container", PTP_STATES["units-active"], "ptp-container",
         (["DRIVERS=ppk2", "STOP_HOST_PTP=1"], ["install-docker.sh", "--ptp", "ptp-container"])),
        ("bare-metal", ("ppk2",), "ptp-container", {}, "host",
         (["DRIVERS=ppk2"], ["install.sh", "--ptp", "host"])),
        ("bare-metal", ("ppk2",), "none", {}, "host",
         (["DRIVERS=ppk2"], ["install.sh", "--ptp", "host"])),
    ], ids=["docker-ptp-container", "docker-none", "docker-before-the-units",
            "bare-metal-ignores-ptp-container", "bare-metal-ignores-none"])
    def test_enter_takes_the_deployment_in_place(self, host, target, drivers, recorded, units,
                                                 default, command):
        host.extra.update(units)
        before = deployed(host, recorded)
        # Beside the host's units, the PTP container asks the consent first.
        consent = [yes()] if units else []
        run = run_setup(host, ptp_answers(target, drivers, enter_menu(), *consent, no(), yes()))
        assert run.returncode == 0, run.stderr
        assert names(run)[len(START_NAMES):] == [
            "ptp", *(["consent"] if units else []),
            "names" if target == "docker" else "service", "summary"]
        (ptp,) = screens_named(run, "ptp")
        assert ptp["default"] == default
        env, (installer, *rest) = command
        # Docker over a .env read: Keep passes the six settings (ADR 0019,
        # amendment 3); bare metal never.
        recorded_six = deployed_settings(host) if target == "docker" else []
        assert printed_command(run.stdout) == (
            sorted([*env, *recorded_six]), ["bash", str(host.setup_sh.parent / installer), *rest])
        assert_nothing_changed(host, before)

    def test_enter_never_takes_it_for_a_new_install_of_the_mv2_alone(self, host):
        # ADR 0022 s8: ptp-container, offered first there, is not preselected;
        # nor is a recorded container, which is not offered; nor host, offered
        # since ADR 0019 amendment 2, by the fallback (maintainer).
        mv2, settings = mv2_on(host)
        before = deployed(host, "container")
        run = run_setup(host, ptp_answers("docker", ("adecwatts",), enter_menu(), no(), *mv2,
                                          yes()))
        assert run.returncode == 0, run.stderr
        (ptp,) = screens_named(run, "ptp")
        assert (ptp["items"], ptp["default"]) == (["ptp-container", "host", "none"], "none")
        assert printed_commands(run.stdout) == [(
            sorted(["DRIVERS=adecwatts", *settings, *deployed_settings(host)]),
            ["bash", str(host.install_docker_sh), "--ptp", "none"])]
        assert_nothing_changed(host, before)

    @pytest.mark.parametrize(("drivers", "state", "recorded", "default"), [
        # The PTP container runs beside a stack outside the host's units: its
        # own, so ptp-container (rule 3)...
        (("ppk2",), "ptp-container", None, "ptp-container"),
        # ... but not without that stack: the target's own, container.
        (("ppk2",), "ptp-container-no-foreign", None, "container"),
        # The MV2 alone, its .env recording container (not offered there):
        # ignored, rule 3 decides.
        (("adecwatts",), "ptp-container", "container", "ptp-container"),
    ], ids=["ptp-container-runs", "ptp-container-without-its-processes",
            "mv2-alone-records-container"])
    def test_enter_on_docker_follows_the_ptp_container_that_runs(self, host, drivers, state,
                                                                 recorded, default):
        # The wizard's run of ptp_default's rules after the record (the
        # probe-level cases: TestPtpContainerProbe).
        host.extra.update(PTP_STATES[state])
        before = deployed(host, recorded)
        mv2, settings = mv2_on(host) if drivers == ("adecwatts",) else ([], [])
        run = run_setup(host, ptp_answers("docker", drivers, enter_menu(), no(), *mv2, yes()))
        assert run.returncode == 0, run.stderr
        assert names(run)[len(START_NAMES):] == [
            "ptp", "names", *(["mv2_action", "mv2_config", "mv2_port"] if mv2 else []), "summary"]
        (ptp,) = screens_named(run, "ptp")
        assert ptp["default"] == default
        # deployed() writes a .env even without a stack: the six settings
        # (ADR 0019, amendment 3).
        assert printed_command(run.stdout) == (
            sorted([f"DRIVERS={','.join(drivers)}", *settings, *deployed_settings(host)]),
            ["bash", str(host.install_docker_sh), "--ptp", default])
        assert_nothing_changed(host, before)

    @pytest.mark.parametrize("model", [PI4B, PI5, None], ids=["pi4b", "pi5", "pc"])
    @pytest.mark.parametrize(("target", "command"), [
        ("bare-metal", (["DRIVERS=ppk2", "INSTALL_SERVICES=0"], ["install.sh"])),
        ("docker", (["DRIVERS=ppk2"], ["install-docker.sh", "--ptp", "none"])),
    ], ids=["bare-metal", "docker"])
    def test_without_pps_no_screen_whatever_runs_or_is_recorded(self, host, model, target,
                                                                command):
        host.model(model)
        host.extra.update(PTP_STATES["ptp-container"])
        before = deployed(host, "ptp-container")
        run = run_setup(host, [yes(), yes(), menu(target), checklist("ppk2"), no(), yes()])
        assert run.returncode == 0, run.stderr
        assert "ptp" not in names(run)
        env, (installer, *rest) = command
        recorded_six = deployed_settings(host) if target == "docker" else []
        assert printed_command(run.stdout) == (
            sorted([*env, *recorded_six]), ["bash", str(host.setup_sh.parent / installer), *rest])
        assert_nothing_changed(host, before)

    @pytest.mark.parametrize("dry", ["as-root", "without-curl"])
    def test_a_dry_run_changes_nothing(self, host, dry, tools_without_curl):
        host.extra.update(self.UNITS_IN_USE["docker"])
        if dry == "without-curl":
            host.without_curl(tools_without_curl)
        run = run_setup(host, ptp_answers("docker", ("ppk2",), menu("ptp-container"), yes(),
                                          no(), yes()), "--dry-run", as_root=True)
        assert run.returncode == 0, run.stderr
        assert printed_command(run.stdout) == (
            docker_env(host, "DRIVERS=ppk2", "STOP_HOST_PTP=1"),
            ["bash", str(host.install_docker_sh), "--ptp", "ptp-container"])
        assert "container monitoring-service-ptp" in run.stdout
        assert_nothing_changed(host)

    @pytest.mark.parametrize("stack", ["ptp-container", "container", "none"])
    def test_a_docker_run_s_last_screen_gives_its_log(self, host, stack):
        run = run_setup(host, ptp_answers("docker", ("ppk2",), menu(stack), no(), yes()),
                        as_root=True)
        assert run.returncode == 0, run.stderr
        record, environment = host.installer_run()
        assert record == ["stdin=other", "fd0=/dev/null", "arg=--ptp", f"arg={stack}"]
        assert environment.get("STOP_HOST_PTP", "0") == "0"
        last = run.screens[-1]["text"].splitlines()
        assert [line for line in last if line.startswith("PTP:")] == (
            ["PTP:       docker logs -f monitoring-service-ptp"] if stack == "ptp-container"
            else [])
        assert (SLAVE_LINE in last) == (stack != "none")

    def test_a_bare_metal_run_passes_it(self, host):
        host.extra.update(PTP_STATES["ptp-container"])
        run = run_setup(host, ptp_answers("bare-metal", ("ppk2",), enter_menu(), no(), yes()),
                        as_root=True)
        assert run.returncode == 0, run.stderr
        record, _ = host.installer_run()
        assert record == ["stdin=other", "fd0=/dev/null", "arg=--ptp", "arg=ptp-container"]
        # Its last screen: no PTP container's log (install.sh deploys none),
        # the SLAVE line as for any stack; the control of the Docker run's.
        last = run.screens[-1]["text"].splitlines()
        assert "Check it:  monitoring --list-drivers; monitoring --check" in last, last
        assert not [line for line in last
                    if line.startswith("PTP:") or PTP_CONTAINER_NAME.search(line)], last
        assert SLAVE_LINE in last


# --------------------------------------- the host's units for Docker ----
#
# ADR 0019 amendment 2. With the PPS/PTP stack available, Docker is offered
# host when the host's three units are active (as before), or when install.sh
# can install them: no ptp4l/phc2sys outside the host's units, and bare metal
# possible (target_choices' rule: not the git checkout INSTALL_DIR with
# --archive). host chosen with the units not all active (a "host install"):
# the wizard runs DRIVERS=<drivers> bash <dir>/install.sh [--archive X] --ptp
# host first, then install-docker.sh's command as before; both printed, logged
# and shown, install.sh first.

HOST_FIRST_LINE = ("              install.sh --ptp host first: the host's units, {}, "
                   "the 'monitoring' command")
HOST_PTP_STEP = "Host PTP:  systemctl status ptp4l-client phc2sys-client pps-enable"
PTP_QUESTION = "Where should the PPS/PTP stack (pps-enable, ptp4l, phc2sys) run?"
FOREIGN_NAMES = "ptp4l[4242] phc2sys[4243]"
FOREIGN_HOST_NOTE = ("Not offered: host (a stack already runs outside the host's units: "
                     f"{FOREIGN_NAMES}; stop that container first, then run the wizard again).")
# Why install.sh cannot run (bare metal, or the host's units for Docker), {} INSTALL_DIR.
GIT_REFUSAL = "install.sh does not overwrite the git checkout {} with an archive"
TREE_REFUSAL = "{} was installed from an archive: update it with --archive or a .run file"
GIT_HOST_NOTE = f"Not offered: host ({GIT_REFUSAL})."
TREE_HOST_NOTE = f"Not offered: host ({TREE_REFUSAL})."
# The notes kept as they were (controls), and the one retired.
MV2_CONTAINER_NOTE = ("Not offered: container (with the Adecwatts MV2 alone the container runs "
                      "unprivileged, without the stack: ptp-container runs it in a container of "
                      "its own; MV2 runs use the host clock).")
STACK_RUNS_NOTE = (f"A stack already runs ({FOREIGN_NAMES}): with container, it must be this "
                   "deployment's container, which is replaced.")
BARE_FOREIGN_NOTE = f"Not offered: host (a stack already runs outside the host's units: {FOREIGN_NAMES})."
RETIRED_HOST_NOTE = ("Not offered: host (the host's units are not all active; install.sh --ptp "
                     "host installs them).")
PTP_NOTES = {"foreign": FOREIGN_HOST_NOTE, "git": GIT_HOST_NOTE, "tree": TREE_HOST_NOTE,
             "runs": STACK_RUNS_NOTE, "mv2": MV2_CONTAINER_NOTE}
ITEM_DESCRIPTIONS = {C: "In the container (its entrypoint)",
                     P: "In a container of its own, beside the service's (monitoring-service-ptp)",
                     N: "None: acquisitions use --no-pps-ptp"}
FAILED_TEXT = "The installation failed (exit {}).\n\nIts output is in {}."
CM5_NOTE_STEPS = ["Note:      Direct USB loses PPK2 samples on CM5. Connect the PPK2 through an",
                  "Note:      external USB 2.0 or USB 3 hub (powered or bus-powered)."]
CONTAINER_STACK = {**FOREIGN, **DAEMON, "STUB_CONTAINERS": "monitoring-service:running"}
# The host's PTP states: its stubs, then whether the three units are active, a
# stack runs outside them (the monitoring container's), the units are in use.
UNIT_STATES = {
    "nothing": ({}, False, False, False),
    "enabled": ({"STUB_ENABLED": "pps-enable.service"}, False, False, True),
    "one-active": ({"STUB_ACTIVE": "ptp4l-client.service"}, False, False, True),
    "two-active": ({"STUB_ACTIVE": "ptp4l-client.service phc2sys-client.service",
                    "STUB_ENABLED": ALL_UNITS}, False, False, True),
    "all-active": (PTP_STATES["units-active"], True, False, True),
    "foreign": (CONTAINER_STACK, False, True, False),
    "foreign-enabled": ({**CONTAINER_STACK, "STUB_ENABLED": "pps-enable.service"}, False, True,
                        True),
    "foreign-all-active": ({**CONTAINER_STACK, **PTP_STATES["units-active"]}, True, True, True),
    # The PTP container listed running, no ptp4l/phc2sys seen: the processes
    # decide (s1), as install.sh's refusal does.
    "ptp-container-no-foreign": (PTP_STATES["ptp-container-no-foreign"], False, False, False),
}
# INSTALL_DIR as an earlier install left it, and the wizard's --archive.
INSTALLS = {"fresh": (None, None), "tree-archive": ("tree", "m.tar.gz"),
            "tree-no-archive": ("tree", None), "git": ("git", None),
            "git-archive": ("git", "/srv/m.tar.gz")}


def install_in_place(host: Host, kind: str | None) -> dict[str, bytes | None] | None:
    """INSTALL_DIR as an earlier install left it: a git checkout, a linked worktree, an
    archive's tree, or none; its tree (:func:`tree_of`), None for none."""
    if kind == "git":
        (host.install_dir / ".git").mkdir(parents=True)
    elif kind in ("tree", "worktree"):
        host.install_dir.mkdir(parents=True)
        (host.install_dir / "monitor.py").write_text("# monitor\n")
        if kind == "worktree":
            (host.install_dir / ".git").write_text(GITFILE)
    else:
        return None
    return tree_of(host.install_dir)


def source_words(host: Host, archive: str | None) -> list[str]:
    """The installers' --archive, made absolute against the wizard's directory."""
    if not archive:
        return []
    return ["--archive", archive if archive.startswith("/") else str(host.root.resolve() / archive)]


def summary_commands(text: str) -> tuple[str, list[str]]:
    """The summary's one label before its commands (Command: or Commands:), and the lines
    under it, up to the next blank line."""
    shown = text.splitlines()
    labels = [i for i, line in enumerate(shown) if line in ("Command:", "Commands:")]
    assert len(labels) == 1, text
    end = shown.index("", labels[0])
    return shown[labels[0]], shown[labels[0] + 1:end]


def rendered_lines(environment: dict[str, str] | None = None, **answers: str) -> list[str]:
    """render_command's lines after build_command on ``answers``, setup.sh's environment
    holding ``environment``."""
    assigns = "; ".join(f"{name}={shlex.quote(value)}" for name, value in answers.items())
    return lines(source(f"{assigns}; build_command; render_command", environment))


def log_commands(host: Host) -> list[str]:
    """The lines after the log's last "=== <date> setup.sh" header, up to its first line that
    is no command line: the command(s) the run logged."""
    log = host.log_file.read_text().splitlines()
    header = max(i for i, line in enumerate(log) if re.fullmatch(r"=== \S+ setup\.sh", line))
    logged = []
    for line in log[header + 1:]:
        if not command_lines(line):
            break
        logged.append(line)
    return logged


class TestHostUnitsChoices:
    """ptp_choices and ptp_default with Docker's host stack (ADR 0019 amendment 2), sourced.

    Docker with PPS_OK: container (but with the MV2 alone), ptp-container,
    host on the three active units or with no foreign stack and bare metal
    possible (not a git checkout with an archive, nor an archive's tree
    without one), none; in that order. Bare metal's and the no-PPS choices
    unchanged; ptp_default's code unchanged.
    """

    @staticmethod
    def docker_choices(drivers: str, active: int, foreign: list[str], bare: str,
                       archive: str) -> list[str]:
        """Amendment 2 s1's rule, as written there; an archive's tree needs an archive."""
        alone = set(drivers.split(",")) == {"adecwatts"}
        possible = {"git": not archive, "tree": bool(archive)}.get(bare, True)
        offered = active == 3 or (not foreign and possible)
        return [*([] if alone else [C]), P, *([H] if offered else []), N]

    INSTALLED = [("none", ""), ("none", "/srv/m.tar.gz"), ("tree", "/srv/m.tar.gz"), ("tree", ""),
                 ("git", ""), ("git", "/srv/m.tar.gz"), ("git", "https://example.org/m.tar.gz")]
    INSTALLED_IDS = ["fresh-clone", "fresh-archive", "tree-archive", "tree-no-archive", "git-clone",
                     "git-archive", "git-url"]

    @staticmethod
    def _choices(tmp_path, target, drivers, active, foreign, bare, archive, pps=1) -> list[str]:
        return lines(source(f"TARGET={target}; PPS_OK={pps}; DRIVERS={drivers}; "
                            f"HOST_UNITS_ACTIVE={active}; EXISTING_BARE={bare}; "
                            f"ARCHIVE={shlex.quote(archive)}; {_arrays(FOREIGN_PTP=foreign)}; "
                            "ptp_choices", {"MONITORING_DOCKER_DIR": str(tmp_path / "docker")}))

    @pytest.mark.parametrize("drivers", ["ppk2", "adecwatts", "ppk2,adecwatts"])
    @pytest.mark.parametrize(("bare", "archive"), INSTALLED, ids=INSTALLED_IDS)
    @pytest.mark.parametrize("foreign", [[], ["ptp4l[4242]", "phc2sys[4243]"]],
                             ids=["no-foreign", "foreign"])
    @pytest.mark.parametrize("active", [0, 1, 2, 3])
    def test_docker_on_every_state(self, tmp_path, drivers, bare, archive, foreign, active):
        assert self._choices(tmp_path, "docker", drivers, active, foreign, bare, archive) == (
            self.docker_choices(drivers, active, foreign, bare, archive))

    @pytest.mark.parametrize(("drivers", "active", "foreign", "bare", "archive", "expected"), [
        ("ppk2", 0, [], "none", "", [C, P, H, N]),
        ("ppk2", 2, [], "git", "", [C, P, H, N]),
        ("ppk2", 0, [], "tree", "/srv/m.tar.gz", [C, P, H, N]),
        ("ppk2", 0, [], "tree", "", [C, P, N]),
        ("ppk2", 3, [], "tree", "", [C, P, H, N]),
        ("ppk2", 0, [], "git", "/srv/m.tar.gz", [C, P, N]),
        ("ppk2", 2, [], "git", "/srv/m.tar.gz", [C, P, N]),
        ("ppk2", 3, [], "git", "/srv/m.tar.gz", [C, P, H, N]),
        ("ppk2", 0, ["ptp4l[4242]"], "none", "", [C, P, N]),
        ("ppk2", 1, ["phc2sys[4243]"], "tree", "/srv/m.tar.gz", [C, P, N]),
        ("ppk2", 3, ["ptp4l[4242]"], "none", "", [C, P, H, N]),
        ("adecwatts", 0, [], "tree", "/srv/m.tar.gz", [P, H, N]),
        ("adecwatts", 0, [], "git", "/srv/m.tar.gz", [P, N]),
        ("adecwatts", 0, ["ptp4l[4242]"], "none", "", [P, N]),
        ("adecwatts", 3, ["ptp4l[4242]"], "git", "/srv/m.tar.gz", [P, H, N]),
        ("ppk2,adecwatts", 0, [], "none", "/srv/m.tar.gz", [C, P, H, N]),
    ], ids=["fresh", "git-clone-two-active", "tree-archive", "tree-no-archive",
            "tree-no-archive-units-active", "git-archive", "git-archive-two-active",
            "git-archive-units-active", "foreign", "foreign-tree-archive", "foreign-units-active",
            "mv2-alone-tree-archive", "mv2-alone-git-archive", "mv2-alone-foreign",
            "mv2-alone-everything-units-active", "mv2-beside-ppk2"])
    def test_docker_rows(self, tmp_path, drivers, active, foreign, bare, archive, expected):
        assert self._choices(tmp_path, "docker", drivers, active, foreign, bare, archive) == expected

    @pytest.mark.parametrize(("bare", "archive"), INSTALLED, ids=INSTALLED_IDS)
    @pytest.mark.parametrize(("foreign", "active", "expected"), [
        ([], 0, [H, N]), ([], 3, [H, N]), (["ptp4l[4242]"], 0, [C, N]), (["ptp4l[4242]"], 3, [C, N]),
    ], ids=["nothing", "units-active", "foreign", "foreign-units-active"])
    def test_bare_metal_unchanged(self, tmp_path, bare, archive, foreign, active, expected):
        assert self._choices(tmp_path, "bare-metal", "ppk2", active, foreign, bare, archive) == expected

    @pytest.mark.parametrize(("bare", "archive"), INSTALLED, ids=INSTALLED_IDS)
    @pytest.mark.parametrize("target", ["docker", "bare-metal"])
    @pytest.mark.parametrize("active", [0, 3])
    def test_without_pps_none_only(self, tmp_path, bare, archive, target, active):
        assert self._choices(tmp_path, target, "ppk2", active, [], bare, archive, pps=0) == [N]

    # (drivers, units in use, active, foreign, EXISTING_BARE, ARCHIVE, the .env's
    # stack (None: no .env), preselected)
    DEFAULTS = [
        ("ppk2", ["pps-enable.service"], 0, [], "none", "", None, H),
        ("ppk2", HOST_UNITS[:2], 2, [], "none", "", None, H),
        ("ppk2", ["ptp4l-client.service"], 1, [], "tree", "/srv/m.tar.gz", None, H),
        ("ppk2", ["pps-enable.service"], 0, [], "git", "", None, H),
        ("ppk2", [], 0, [], "none", "", None, C),
        ("ppk2", [], 0, [], "tree", "/srv/m.tar.gz", None, C),
        ("ppk2", [], 0, [], "git", "/srv/m.tar.gz", None, C),
        # In use, host not offered: the first offered that is not ptp-container.
        ("ppk2", ["pps-enable.service"], 0, [], "git", "/srv/m.tar.gz", None, C),
        ("ppk2", ["pps-enable.service"], 0, ["ptp4l[4242]"], "none", "", None, C),
        ("ppk2", HOST_UNITS, 3, ["ptp4l[4242]"], "git", "/srv/m.tar.gz", None, H),
        # Recorded: host when offered, else the rules after the record.
        ("ppk2", [], 0, [], "none", "", "host", H),
        ("ppk2", [], 0, ["ptp4l[4242]"], "none", "", "host", C),
        ("ppk2", [], 0, [], "git", "/srv/m.tar.gz", "host", C),
        ("ppk2", ["pps-enable.service"], 0, [], "none", "", "container", C),
        ("ppk2", ["pps-enable.service"], 0, [], "none", "", "ptp-container", P),
        ("adecwatts", ["pps-enable.service"], 0, [], "none", "", None, H),
        ("adecwatts", [], 0, [], "none", "", None, MV2_ALONE_NEW_DEFAULT),
        ("adecwatts", [], 0, [], "git", "/srv/m.tar.gz", None, N),
        ("adecwatts", ["pps-enable.service"], 0, ["ptp4l[4242]"], "none", "", None, N),
        ("ppk2,adecwatts", ["pps-enable.service"], 0, [], "none", "", None, H),
        ("ppk2,adecwatts", [], 0, [], "none", "", None, C),
        # The MV2 alone, host offered: the fallback never takes it
        # (maintainer); the units in use or the .env's record do.
        ("adecwatts", [], 0, [], "tree", "/srv/m.tar.gz", None, N),
        ("adecwatts", [], 2, [], "git", "", None, N),
        ("adecwatts", [], 3, [], "git", "/srv/m.tar.gz", None, N),
        ("adecwatts", [], 0, [], "none", "", "container", N),
        ("adecwatts", [], 0, [], "none", "", "bogus", N),
        ("adecwatts", ["ptp4l-client.service"], 1, [], "tree", "/srv/m.tar.gz", None, H),
        ("adecwatts", HOST_UNITS, 3, [], "git", "/srv/m.tar.gz", None, H),
        ("adecwatts", [], 0, [], "none", "", "host", H),
        ("adecwatts", [], 0, [], "none", "", "ptp-container", P),
    ]
    DEFAULT_IDS = ["enabled", "two-active", "one-active-tree-archive", "enabled-git-clone", "fresh",
                   "tree-archive", "git-archive", "enabled-git-archive", "enabled-foreign",
                   "active-foreign-git-archive", "recorded-host", "recorded-host-foreign",
                   "recorded-host-git-archive", "recorded-container-enabled",
                   "recorded-ptp-container-enabled", "mv2-alone-enabled", "mv2-alone-fresh",
                   "mv2-alone-git-archive", "mv2-alone-enabled-foreign", "mv2-beside-enabled",
                   "mv2-beside-fresh", "mv2-alone-tree-archive", "mv2-alone-two-active-not-in-use",
                   "mv2-alone-active-not-in-use-git-archive", "mv2-alone-recorded-container",
                   "mv2-alone-recorded-bogus", "mv2-alone-one-in-use-tree-archive",
                   "mv2-alone-units-active-git-archive", "mv2-alone-recorded-host",
                   "mv2-alone-recorded-ptp-container"]

    @pytest.mark.parametrize(("drivers", "in_use", "active", "foreign", "bare", "archive",
                              "recorded", "expected"), DEFAULTS, ids=DEFAULT_IDS)
    def test_the_default(self, tmp_path, drivers, in_use, active, foreign, bare, archive, recorded,
                         expected):
        docker_dir = tmp_path / "docker"
        if recorded is not None:
            docker_dir.mkdir()
            (docker_dir / ".env").write_text(f"{ENV_COMMENT}\nMONITORING_PTP_STACK={recorded}\n")
        # The .env is read once, before the first screen (ADR 0019, amendment 3).
        out = lines(source("probe_recorded_docker; "
                           f"TARGET=docker; PPS_OK=1; DRIVERS={drivers}; HOST_UNITS_ACTIVE={active}; "
                           f"EXISTING_BARE={bare}; ARCHIVE={shlex.quote(archive)}; "
                           f"{_arrays(FOREIGN_PTP=foreign, HOST_UNITS_IN_USE=in_use)}; ptp_default",
                           {"MONITORING_DOCKER_DIR": str(docker_dir)}))
        assert out == [expected]

    @pytest.mark.parametrize("install", list(INSTALLS))
    @pytest.mark.parametrize("state", list(UNIT_STATES))
    @pytest.mark.parametrize("drivers", ["ppk2", "adecwatts", "ppk2,adecwatts"])
    def test_probed_from_the_host(self, host, state, install, drivers):
        # The probes on a CM4 (its stubs and trees), INSTALL_DIR as an
        # earlier install left it, and the wizard's --archive.
        stubs, active, foreign, in_use = UNIT_STATES[state]
        host.extra.update(stubs)
        kind, archive = INSTALLS[install]
        install_in_place(host, kind)
        result = source(f"probe_all; ARCHIVE={shlex.quote(archive or '')}; TARGET=docker; "
                        f"DRIVERS={drivers}; ptp_choices; echo '|'; ptp_default", host.env())
        out = lines(result)
        choices, default = out[:out.index("|")], out[out.index("|") + 1:]
        expected = self.docker_choices(drivers, 3 if active else 0, ["x"] if foreign else [],
                                       kind or "none", archive or "")
        assert choices == expected
        # No .env, no PTP container running: in use host, else container;
        # one not offered: the first offered that is neither ptp-container
        # nor host (maintainer).
        preferred = H if in_use else C
        assert default == [preferred if preferred in expected else
                           next(stack for stack in expected if stack not in (P, H))]

    @pytest.mark.parametrize(("bare", "archive"), INSTALLED, ids=INSTALLED_IDS)
    @pytest.mark.parametrize("active", [0, 1, 2, 3])
    def test_the_fallback_never_takes_host(self, tmp_path, bare, archive, active):
        # The MV2 alone, no unit in use, no foreign stack, no .env: container,
        # preferred, is not offered; the fallback skips ptp-container and host,
        # offered or not (the control: whether host is offered follows s1).
        result = source(f"TARGET=docker; PPS_OK=1; DRIVERS=adecwatts; HOST_UNITS_ACTIVE={active}; "
                        f"EXISTING_BARE={bare}; ARCHIVE={shlex.quote(archive)}; FOREIGN_PTP=(); "
                        "HOST_UNITS_IN_USE=(); ptp_choices; echo '|'; ptp_default",
                        {"MONITORING_DOCKER_DIR": str(tmp_path / "docker")})
        out = lines(result)
        choices, default = out[:out.index("|")], out[out.index("|") + 1:]
        assert choices == self.docker_choices("adecwatts", active, [], bare, archive)
        assert default == [N]
        # The units in use (one of them is enough) preselect host wherever offered.
        result = source(f"TARGET=docker; PPS_OK=1; DRIVERS=adecwatts; HOST_UNITS_ACTIVE={active}; "
                        f"EXISTING_BARE={bare}; ARCHIVE={shlex.quote(archive)}; FOREIGN_PTP=(); "
                        "HOST_UNITS_IN_USE=(ptp4l-client.service); ptp_default",
                        {"MONITORING_DOCKER_DIR": str(tmp_path / "docker")})
        assert lines(result) == [H if H in choices else N]


class TestHostUnitsCommand:
    """build_command and render_command for a host install (ADR 0019 amendment 2), sourced.

    Docker, host, the three units not all active (HOST_UNITS_ACTIVE below 3):
    two lines, install.sh's first (DRIVERS only, the wizard's --archive,
    --ptp host), then install-docker.sh's as the wizard builds it with the
    units active; each word printf %q, joined by single spaces. Otherwise one
    line, as before.
    """

    @pytest.mark.parametrize("active", ["0", "1", "2"])
    @pytest.mark.parametrize("archive", ["", "/srv/m.tar.gz", "/srv/my archives/m.tar.gz",
                                         "https://example.org/m.tar.gz"],
                             ids=["clone", "archive", "archive-with-a-space", "url"])
    @pytest.mark.parametrize("drivers", ["ppk2", "ppk2,picoscope", "adecwatts", "ppk2,adecwatts"])
    def test_install_sh_first_then_install_docker_sh(self, drivers, archive, active):
        mv2 = "adecwatts" in drivers.split(",")
        given = ["--archive", archive] if archive else []
        out = rendered_lines(TARGET="docker", DRIVERS=drivers, PTP_STACK="host",
                             HOST_UNITS_ACTIVE=active, ARCHIVE=archive,
                             **(MV2_ANSWERS if mv2 else {}))
        assert out == [
            shell_line([f"DRIVERS={drivers}"], ["bash", INSTALL_SH, *given, "--ptp", "host"]),
            shell_line([f"DRIVERS={drivers}",
                        *([f"ADECWATTS_CONFIG={MV2_CONFIG}", f"ADECWATTS_PORT={MV2_PORT}"]
                          if mv2 else [])],
                       ["bash", INSTALL_DOCKER_SH, *given, "--ptp", "host"])]

    NAMES = {"CUSTOM_DOCKER": "1", "IMAGE_NAME": "mon-image", "CONTAINER_NAME": "mon-test",
             "PROJECT_NAME": "mon-project", "DOCKER_DIR": "/srv/mon-test",
             "CONTROL_ADDR": "127.0.0.1:9100", "DATA_ADDR": "127.0.0.1:9101"}

    @pytest.mark.parametrize("answers", [
        {"DRIVERS": "ppk2"},
        {"DRIVERS": "ppk2", **NAMES},
        {"DRIVERS": "adecwatts", **MV2_ANSWERS},
        {"DRIVERS": "ppk2,adecwatts", **MV2_ANSWERS, **NAMES, "ARCHIVE": "/srv/my archives/m.tar.gz"},
        # Answers left from the bare-metal screens.
        {"DRIVERS": "ppk2", "TCP_SERVICE": "1", "CONTROL_ADDR": "127.0.0.1:9100",
         "CUSTOM_DOCKER": "0"},
    ], ids=["defaults", "names", "mv2-alone", "everything", "bare-metal-answers-left"])
    def test_install_docker_sh_s_line_is_the_one_built_with_the_units_active(self, answers):
        two = rendered_lines(TARGET="docker", PTP_STACK="host", HOST_UNITS_ACTIVE="0", **answers)
        one = rendered_lines(TARGET="docker", PTP_STACK="host", HOST_UNITS_ACTIVE="3", **answers)
        assert len(one) == 1, one
        assert len(two) == 2, two
        assert two[1] == one[0]
        archive = answers.get("ARCHIVE", "")
        assert split_command(two[0]) == (
            [f"DRIVERS={answers['DRIVERS']}"],
            ["bash", INSTALL_SH, *(["--archive", archive] if archive else []), "--ptp", "host"])

    # setup.sh's own environment holding install.sh's and install-docker.sh's
    # settings (set, or set but empty): none of them a word of install.sh's
    # command (what the installers inherit is another question).
    INHERITED = {**DECOYS, "TCP_SERVICE": "1", "INSTALL_SERVICES": "0", "STOP_HOST_PTP": "1",
                 "MONITORING_CONTROL_ADDR": "127.0.0.9:9", "MONITORING_DATA_ADDR": "127.0.0.9:10",
                 "MONITORING_IMAGE_NAME": "env-image", "MONITORING_CONTAINER": "env-container",
                 "MONITORING_PROJECT": "env-project", "FORCE_EXTRA": "cm5", "GPIO_EXTRA": "cm5",
                 "REPO_URL": "https://example.org/x.git", "PTP_STACK": "container"}

    @pytest.mark.parametrize("environment", [{}, INHERITED, dict.fromkeys(INHERITED, "")],
                             ids=["clean", "set", "empty"])
    def test_install_sh_s_command_holds_its_drivers_and_source_only(self, environment):
        # Every Docker, MV2 and TCP answer given (a test deployment, the
        # MV2's TOML and port, the TCP unit left from bare metal).
        out = rendered_lines(environment, TARGET="docker", DRIVERS="ppk2,adecwatts", PTP_STACK="host",
                             HOST_UNITS_ACTIVE="2", ARCHIVE="/srv/m.tar.gz", TCP_SERVICE="1",
                             **self.NAMES, **MV2_ANSWERS)
        assert len(out) == 2, out
        expected = (["DRIVERS=ppk2,adecwatts"],
                    ["bash", INSTALL_SH, "--archive", "/srv/m.tar.gz", "--ptp", "host"])
        assert split_command(out[0]) == expected
        # The launch environment's listed names unset, none assigned (amendment 4, 4.2).
        assert out[0] == shell_line(*expected, expected_unset(environment, expected[0]))

    @pytest.mark.parametrize(("target", "stack", "active", "installer"), [
        ("docker", "host", "3", INSTALL_DOCKER_SH), ("docker", "container", "0", INSTALL_DOCKER_SH),
        ("docker", "ptp-container", "1", INSTALL_DOCKER_SH), ("docker", "none", "0", INSTALL_DOCKER_SH),
        ("bare-metal", "host", "0", INSTALL_SH), ("bare-metal", "host", "3", INSTALL_SH),
        ("bare-metal", "container", "0", INSTALL_SH), ("bare-metal", "ptp-container", "2", INSTALL_SH),
        ("bare-metal", "none", "0", INSTALL_SH),
    ])
    def test_one_command_otherwise(self, target, stack, active, installer):
        out = rendered_lines(TARGET=target, DRIVERS="ppk2", PTP_STACK=stack, HOST_UNITS_ACTIVE=active,
                             ARCHIVE="/srv/m.tar.gz")
        assert len(out) == 1, out
        assert split_command(out[0])[1][:2] == ["bash", installer]

    # build_command runs at each summary: Back from a host install to another
    # stack, the units then active, or bare metal builds that one command alone,
    # its summary under Command: (no install.sh line left from the first build).
    @pytest.mark.parametrize(("then", "expected"), [
        ({"TARGET": "bare-metal"}, (["DRIVERS=ppk2"], ["bash", INSTALL_SH, "--ptp", "host"])),
        ({"TARGET": "bare-metal", "PTP_STACK": "none"},
         (["DRIVERS=ppk2", "INSTALL_SERVICES=0"], ["bash", INSTALL_SH])),
        ({"PTP_STACK": "none"}, (["DRIVERS=ppk2"], ["bash", INSTALL_DOCKER_SH, "--ptp", "none"])),
        ({"PTP_STACK": "container"},
         (["DRIVERS=ppk2"], ["bash", INSTALL_DOCKER_SH, "--ptp", "container"])),
        ({"HOST_UNITS_ACTIVE": "3"}, (["DRIVERS=ppk2"], ["bash", INSTALL_DOCKER_SH, "--ptp", "host"])),
    ], ids=["bare-metal-host", "bare-metal-none", "docker-none", "docker-container",
            "docker-host-units-active"])
    def test_a_later_build_drops_install_sh(self, then, expected):
        assigns = "; ".join(f"{name}={shlex.quote(value)}" for name, value in then.items())
        out = lines(source("TARGET=docker; DRIVERS=ppk2; PTP_STACK=host; HOST_UNITS_ACTIVE=0; "
                           "build_command; render_command; echo '|'; "
                           f"{assigns}; build_command; render_command; echo '|'; summary_text"))
        first, rest = out[:out.index("|")], out[out.index("|") + 1:]
        commands, shown = rest[:rest.index("|")], rest[rest.index("|") + 1:]
        # The control: the first build, a host install, has two lines.
        assert [split_command(line)[1][1] for line in first] == [INSTALL_SH, INSTALL_DOCKER_SH]
        assert [split_command(line) for line in commands] == [expected]
        assert summary_commands("\n".join(shown)) == ("Command:", commands)
        assert summary_block(shown) == [f"PPS/PTP:      {then.get('PTP_STACK', 'host')}"]


class TestHostUnitsSummary:
    """The summary of a host install (ADR 0019 amendment 2), sourced: install.sh's line
    under PPS/PTP, Commands: and both lines; otherwise as before."""

    def test_the_summary_shows_install_sh_first_and_both_commands(self):
        out = summary(TARGET="docker", DRIVERS="ppk2", PTP_STACK="host", HOST_UNITS_ACTIVE="0",
                      ARCHIVE="/srv/m.tar.gz")
        assert out == [
            "Target:       docker", "Source:       archive /srv/m.tar.gz", "Drivers:      ppk2",
            "PPS/PTP:      host", HOST_FIRST_LINE.format("/opt/monitoring"),
            "Deployment:   image monitoring-service, container monitoring-service, project monitoring",
            "Directory:    /opt/monitoring-docker", "Endpoints:    0.0.0.0:9000, 0.0.0.0:9001", "",
            "Commands:",
            shell_line(["DRIVERS=ppk2"],
                       ["bash", INSTALL_SH, "--archive", "/srv/m.tar.gz", "--ptp", "host"]),
            shell_line(["DRIVERS=ppk2"],
                       ["bash", INSTALL_DOCKER_SH, "--archive", "/srv/m.tar.gz", "--ptp", "host"]),
            "", "Log: /var/log/monitoring-install.log"]

    @pytest.mark.parametrize("install_dir", ["/srv/mon-bare", "/opt/monitoring-test"])
    def test_its_line_names_install_dir(self, install_dir):
        out = lines(source("TARGET=docker; DRIVERS=ppk2; PTP_STACK=host; HOST_UNITS_ACTIVE=1; "
                           "build_command; summary_text", {"INSTALL_DIR": install_dir}))
        assert summary_block(out) == ["PPS/PTP:      host", HOST_FIRST_LINE.format(install_dir)]
        assert HOST_FIRST_LINE.format("/opt/monitoring") not in out

    def test_the_docker_lines_stay_with_adecwatts_and_changed_names(self):
        out = summary(TARGET="docker", DRIVERS="ppk2,adecwatts", PTP_STACK="host",
                      HOST_UNITS_ACTIVE="2", **TestHostUnitsCommand.NAMES, **MV2_ANSWERS)
        start = out.index("PPS/PTP:      host")
        assert out[start:out.index("", start)] == [
            "PPS/PTP:      host", HOST_FIRST_LINE.format("/opt/monitoring"),
            "Deployment:   image mon-image, container mon-test, project mon-project",
            "Directory:    /srv/mon-test", "Endpoints:    127.0.0.1:9100, 127.0.0.1:9101",
            f"Adecwatts:    TOML {MV2_CONFIG}, port {MV2_PORT}"]
        label, commands = summary_commands("\n".join(out))
        assert label == "Commands:"
        assert [split_command(line) for line in commands] == [
            (["DRIVERS=ppk2,adecwatts"], ["bash", INSTALL_SH, "--ptp", "host"]),
            (sorted(["DRIVERS=ppk2,adecwatts", f"ADECWATTS_CONFIG={MV2_CONFIG}",
                     f"ADECWATTS_PORT={MV2_PORT}", "MONITORING_IMAGE_NAME=mon-image",
                     "MONITORING_CONTAINER=mon-test", "MONITORING_PROJECT=mon-project",
                     "MONITORING_DOCKER_DIR=/srv/mon-test", "MONITORING_CONTROL_ADDR=127.0.0.1:9100",
                     "MONITORING_DATA_ADDR=127.0.0.1:9101"]),
             ["bash", INSTALL_DOCKER_SH, "--ptp", "host"])]
        assert not [line for line in out if "stop and disable" in line], out

    @pytest.mark.parametrize(("target", "stack", "active"), [
        ("docker", "host", "3"), ("docker", "container", "0"), ("docker", "ptp-container", "0"),
        ("docker", "none", "0"), ("bare-metal", "host", "0"), ("bare-metal", "none", "0"),
    ])
    def test_one_command_and_no_install_sh_line_otherwise(self, target, stack, active):
        out = summary(TARGET=target, DRIVERS="ppk2", PTP_STACK=stack, HOST_UNITS_ACTIVE=active)
        label, commands = summary_commands("\n".join(out))
        assert (label, len(commands)) == ("Command:", 1)
        assert "Commands:" not in out
        assert not [line for line in out if "install.sh --ptp host first" in line], out


class TestHostUnitsNextSteps:
    """The last screen's lines after a host install (ADR 0019 amendment 2), sourced: the
    host units' status command right after the Docker lines; not otherwise."""

    DOCKER = {"TARGET": "docker", "PTP_STACK": "host", "DRIVERS": "ppk2",
              "DOCKER_DIR": "/opt/monitoring-docker", "CONTAINER_NAME": "monitoring-service"}

    @pytest.mark.parametrize("active", ["0", "1", "2"])
    def test_a_host_install_gives_the_host_units_status(self, active):
        assert next_steps(**self.DOCKER, BOARD="cm4", HOST_UNITS_ACTIVE=active) == [
            "Check it:  docker compose -p monitoring ps",
            "Logs:      docker logs -f monitoring-service", HOST_PTP_STEP, SLAVE_LINE]

    def test_on_a_cm5_before_its_note(self):
        assert next_steps(**self.DOCKER, BOARD="cm5", HOST_UNITS_ACTIVE="0") == [
            "Check it:  docker compose -p monitoring ps",
            "Logs:      docker logs -f monitoring-service", HOST_PTP_STEP, SLAVE_LINE,
            *CM5_NOTE_STEPS]

    def test_right_after_the_docker_lines_with_adecwatts_and_names(self):
        steps = next_steps(**{**self.DOCKER, "DRIVERS": "ppk2,adecwatts", "DOCKER_DIR": "/srv/mon-test",
                              "CONTAINER_NAME": "mon-test"}, BOARD="cm4", HOST_UNITS_ACTIVE="0",
                           **MV2_ANSWERS)
        assert steps[:3] == ["Check it:  docker compose -p monitoring ps",
                             "Logs:      docker logs -f mon-test", HOST_PTP_STEP]
        assert steps.count(HOST_PTP_STEP) == 1
        assert steps[3].startswith("Adecwatts: TOML "), steps
        assert steps[4:] == [SLAVE_LINE]

    @pytest.mark.parametrize("answers", [
        {"TARGET": "docker", "PTP_STACK": "host", "HOST_UNITS_ACTIVE": "3"},
        {"TARGET": "docker", "PTP_STACK": "container", "HOST_UNITS_ACTIVE": "0"},
        {"TARGET": "docker", "PTP_STACK": "ptp-container", "HOST_UNITS_ACTIVE": "1"},
        {"TARGET": "docker", "PTP_STACK": "none", "HOST_UNITS_ACTIVE": "0"},
        {"TARGET": "bare-metal", "PTP_STACK": "host", "HOST_UNITS_ACTIVE": "0"},
    ], ids=["docker-units-active", "docker-container", "docker-ptp-container", "docker-none",
            "bare-metal-host"])
    def test_not_when_install_sh_does_not_run_first(self, answers):
        steps = next_steps(**{**self.DOCKER, **answers}, BOARD="cm4")
        assert steps
        assert not [line for line in steps
                    if line.startswith("Host PTP:") or "systemctl status ptp4l" in line], steps
        if answers["TARGET"] == "docker" and answers["PTP_STACK"] == "host":
            assert steps == [
                "Check it:  docker compose -p monitoring ps",
                "Logs:      docker logs -f monitoring-service", SLAVE_LINE]


def mv2_names(mv2: list) -> list[str]:
    return ["mv2_action", "mv2_config", "mv2_port"] if mv2 else []


class TestHostUnitsScreens:
    """The PPS/PTP screen and the run's screens with Docker's host stack (ADR 0019
    amendment 2), dry runs on a pty unless named."""

    # (state, INSTALL_DIR and --archive, drivers, board; the menu's items, its
    # highlight, the host item's description, its notes)
    MENU_ROWS = [
        ("nothing", "fresh", "ppk2", CM4, [C, P, H, N], C, HOST_INSTALLED_FIRST, []),
        ("enabled", "fresh", "ppk2", CM4, [C, P, H, N], H, HOST_INSTALLED_FIRST, []),
        ("one-active", "tree-archive", "ppk2", CM4, [C, P, H, N], H, HOST_INSTALLED_FIRST, []),
        ("two-active", "git", "ppk2", CM4, [C, P, H, N], H, HOST_INSTALLED_FIRST, []),
        ("all-active", "fresh", "ppk2", CM4, [C, P, H, N], H, HOST_ACTIVE_UNITS, []),
        ("all-active", "git-archive", "ppk2", CM4, [C, P, H, N], H, HOST_ACTIVE_UNITS, []),
        ("nothing", "git-archive", "ppk2", CM4, [C, P, N], C, None, ["git"]),
        ("enabled", "git-archive", "ppk2", CM4, [C, P, N], C, None, ["git"]),
        ("nothing", "tree-no-archive", "ppk2", CM4, [C, P, N], C, None, ["tree"]),
        ("all-active", "tree-no-archive", "ppk2", CM4, [C, P, H, N], H, HOST_ACTIVE_UNITS, []),
        ("foreign", "fresh", "ppk2", CM4, [C, P, N], C, None, ["foreign", "runs"]),
        ("foreign-enabled", "tree-archive", "ppk2", CM4, [C, P, N], C, None, ["foreign", "runs"]),
        ("foreign", "git-archive", "ppk2", CM4, [C, P, N], C, None, ["foreign", "git", "runs"]),
        ("foreign-all-active", "git-archive", "ppk2", CM4, [C, P, H, N], H, HOST_ACTIVE_UNITS,
         ["runs"]),
        ("nothing", "fresh", "adecwatts", CM4, [P, H, N], MV2_ALONE_NEW_DEFAULT,
         HOST_INSTALLED_FIRST, ["mv2"]),
        ("enabled", "git-archive", "adecwatts", CM4, [P, N], N, None, ["mv2", "git"]),
        # No "runs" note: container is not offered (amendment 4, commit 5).
        ("foreign", "fresh", "adecwatts", CM4, [P, N], N, None, ["mv2", "foreign"]),
        ("enabled", "fresh", "ppk2,adecwatts", CM4, [C, P, H, N], H, HOST_INSTALLED_FIRST, []),
        ("nothing", "fresh", "ppk2", CM5, [C, P, H, N], C, HOST_INSTALLED_FIRST, []),
        ("enabled", "fresh", "ppk2", CM5, [C, P, H, N], H, HOST_INSTALLED_FIRST, []),
        ("foreign", "fresh", "ppk2", CM5, [C, P, N], C, None, ["foreign", "runs"]),
        ("nothing", "git-archive", "ppk2", CM5, [C, P, N], C, None, ["git"]),
        ("ptp-container-no-foreign", "fresh", "ppk2", CM4, [C, P, H, N], C, HOST_INSTALLED_FIRST, []),
    ]
    MENU_IDS = ["cm4-nothing", "cm4-enabled", "cm4-one-active-tree-archive", "cm4-two-active-git",
                "cm4-all-active", "cm4-all-active-git-archive", "cm4-git-archive",
                "cm4-enabled-git-archive", "cm4-tree-no-archive", "cm4-all-active-tree-no-archive",
                "cm4-foreign", "cm4-foreign-enabled-tree-archive",
                "cm4-foreign-git-archive", "cm4-foreign-all-active-git-archive",
                "cm4-mv2-alone-nothing", "cm4-mv2-alone-enabled-git-archive", "cm4-mv2-alone-foreign",
                "cm4-mv2-beside-enabled", "cm5-nothing", "cm5-enabled", "cm5-foreign",
                "cm5-git-archive", "cm4-ptp-container-no-foreign"]

    @pytest.mark.parametrize(("state", "install", "drivers", "model", "items", "default",
                              "host_item", "notes"), MENU_ROWS, ids=MENU_IDS)
    def test_the_menu(self, host, state, install, drivers, model, items, default, host_item, notes):
        host.model(model)
        host.extra.update(UNIT_STATES[state][0])
        kind, archive = INSTALLS[install]
        before = install_in_place(host, kind)
        mv2, settings = mv2_on(host) if "adecwatts" in drivers.split(",") else ([], [])
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist(*drivers.split(",")),
                               menu("none"), no(), *mv2, yes()],
                        "--dry-run", *(["--archive", archive] if archive else []))
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", *mv2_names(mv2), "summary"]
        (ptp,) = screens_named(run, "ptp")
        assert (ptp["items"], ptp["default"], highlighted(ptp)) == (items, default, default)
        assert ptp["descriptions"] == [{**ITEM_DESCRIPTIONS, H: host_item}[item] for item in items]
        # The question, then each note its own paragraph; the foreign stack's
        # before the git checkout's.
        paragraphs = ptp["text"].split("\n\n")
        expected = [PTP_NOTES[note].format(host.install_dir) for note in notes]
        assert paragraphs[0] == PTP_QUESTION
        assert sorted(paragraphs[1:]) == sorted(expected), ptp["text"]
        if {"foreign", "git"} <= set(notes):
            assert paragraphs.index(expected[notes.index("foreign")]) < paragraphs.index(
                expected[notes.index("git")])
        assert ("host" in not_offered(ptp)) == (H not in items)
        assert RETIRED_HOST_NOTE not in ptp["text"]
        # none answered: install-docker.sh alone.
        assert printed_commands(run.stdout) == [(
            docker_env(host, f"DRIVERS={drivers}", *settings),
            ["bash", str(host.install_docker_sh), *source_words(host, archive), "--ptp", "none"])]
        assert_nothing_changed(host, installed=before)
        for screen in run.screens:
            assert_no_foreign_usb_advice(screen_words(screen), CM5_USB_NOTE if model == CM5 else "")

    @pytest.mark.parametrize(("state", "install", "items", "notes"), [
        ("foreign", "fresh", [C, N], [BARE_FOREIGN_NOTE]),
        ("enabled", "git", [H, N], []),
        ("nothing", "tree-archive", [H, N], []),
    ], ids=["foreign", "enabled-git-clone", "tree-archive"])
    def test_bare_metal_s_menu_is_unchanged(self, host, state, install, items, notes):
        host.extra.update(UNIT_STATES[state][0])
        kind, archive = INSTALLS[install]
        before = install_in_place(host, kind)
        run = run_setup(host, [yes(), yes(), menu("bare-metal"), checklist("ppk2"), menu("none"),
                               no(), yes()], "--dry-run", *(["--archive", archive] if archive else []))
        assert run.returncode == 0, run.stderr
        (ptp,) = screens_named(run, "ptp")
        assert ptp["items"] == items
        described = {H: "On this host: systemd units", C: "In the container that runs it now",
                     N: ITEM_DESCRIPTIONS[N]}
        assert ptp["descriptions"] == [described[item] for item in items]
        assert ptp["text"].split("\n\n") == [PTP_QUESTION, *notes]
        assert printed_commands(run.stdout) == [(
            ["DRIVERS=ppk2", "INSTALL_SERVICES=0"],
            ["bash", str(host.install_sh), *source_words(host, archive)])]
        assert_nothing_changed(host, installed=before)

    # Enter on the menu (ptp_default, ADR 0019 amendment 2 s4): (state,
    # install, drivers, board, the .env's stack, preselected, the consent
    # asked: the container's stack beside units in use)
    PRESELECT = [
        pytest.param("enabled", "fresh", "ppk2", CM4, None, H, False, id="cm4-units-enabled"),
        pytest.param("two-active", "fresh", "ppk2", CM4, None, H, False, id="cm4-two-active"),
        pytest.param("one-active", "tree-archive", "ppk2", CM4, None, H, False,
                     id="cm4-one-active-tree-archive"),
        pytest.param("enabled", "git", "ppk2", CM4, None, H, False, id="cm4-enabled-git-clone"),
        pytest.param("enabled", "git-archive", "ppk2", CM4, None, C, True,
                     id="cm4-enabled-git-archive"),
        pytest.param("nothing", "fresh", "ppk2", CM4, None, C, False, id="cm4-new-install"),
        pytest.param("nothing", "fresh", "ppk2", CM4, "host", H, False, id="cm4-recorded-host"),
        pytest.param("all-active", "fresh", "ppk2", CM4, "host", H, False,
                     id="cm4-recorded-host-units-active"),
        pytest.param("foreign", "fresh", "ppk2", CM4, "host", C, False,
                     id="cm4-recorded-host-foreign"),
        pytest.param("nothing", "git-archive", "ppk2", CM4, "host", C, False,
                     id="cm4-recorded-host-git-archive"),
        pytest.param("enabled", "fresh", "ppk2", CM5, None, H, False, id="cm5-units-enabled"),
        pytest.param("nothing", "fresh", "ppk2", CM5, None, C, False, id="cm5-new-install"),
        pytest.param("nothing", "fresh", "adecwatts", CM4, None, MV2_ALONE_NEW_DEFAULT, False,
                     id="cm4-mv2-alone-new-install"),
        pytest.param("enabled", "fresh", "ppk2,adecwatts", CM4, None, H, False,
                     id="cm4-mv2-beside-units-enabled"),
    ]

    @pytest.mark.parametrize(("state", "install", "drivers", "model", "recorded", "default",
                              "consent"), PRESELECT)
    def test_enter_takes_the_preselected_stack(self, host, state, install, drivers, model,
                                               recorded, default, consent):
        host.model(model)
        stubs, active, _, _ = UNIT_STATES[state]
        host.extra.update(stubs)
        kind, archive = INSTALLS[install]
        before = install_in_place(host, kind)
        deployment = deployed(host, recorded) if recorded else None
        mv2, settings = mv2_on(host) if "adecwatts" in drivers.split(",") else ([], [])
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist(*drivers.split(",")),
                               enter_menu(), *([yes()] if consent else []), no(), *mv2, yes()],
                        "--dry-run", *(["--archive", archive] if archive else []))
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", *(["consent"] if consent else []), "names",
                              *mv2_names(mv2), "summary"]
        (ptp,) = screens_named(run, "ptp")
        assert ptp["default"] == default
        words = source_words(host, archive)
        first = default == H and not active
        assert printed_commands(run.stdout) == [
            *([([f"DRIVERS={drivers}"], ["bash", str(host.install_sh), *words, "--ptp", "host"])]
              if first else []),
            (docker_env(host, f"DRIVERS={drivers}", *settings,
                        *(["STOP_HOST_PTP=1"] if consent else []),
                        # A .env read: the six settings (ADR 0019, amendment 3);
                        # none read, the launch ones (amendment 4, 4.3).
                        *(deployed_settings(host) if recorded else [])),
             ["bash", str(host.install_docker_sh), *words, "--ptp", default])]
        (shown,) = screens_named(run, "summary")
        label, commands = summary_commands(shown["text"])
        assert (label, len(commands)) == (("Commands:", 2) if first else ("Command:", 1))
        assert (HOST_FIRST_LINE.format(host.install_dir) in summary_block_of(shown)) == first
        assert_nothing_changed(host, deployment, before)

    @pytest.mark.parametrize(("state", "install", "model", "recorded", "default"), [
        pytest.param("nothing", "fresh", CM4, None, N, id="cm4-new-install"),
        pytest.param("nothing", "tree-archive", CM4, None, N, id="cm4-tree-archive"),
        pytest.param("nothing", "git", CM5, None, N, id="cm5-git-clone"),
        pytest.param("nothing", "fresh", CM4, "container", N, id="cm4-recorded-container"),
        # Controls: the units in use, or the .env's record, still take host.
        pytest.param("enabled", "fresh", CM4, None, H, id="cm4-units-enabled"),
        pytest.param("one-active", "git", CM5, None, H, id="cm5-one-active-git-clone"),
        pytest.param("nothing", "tree-archive", CM4, "host", H, id="cm4-recorded-host"),
    ])
    def test_the_fallback_never_takes_host_for_the_mv2_alone(self, host, state, install, model,
                                                             recorded, default):
        # Maintainer: container preferred and not offered, the
        # fallback is the first offered that is neither ptp-container nor
        # host: none, host offered all the same. Enter takes it.
        host.model(model)
        host.extra.update(UNIT_STATES[state][0])
        kind, archive = INSTALLS[install]
        before = install_in_place(host, kind)
        deployment = deployed(host, recorded) if recorded else None
        mv2, settings = mv2_on(host)
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("adecwatts"), enter_menu(),
                               no(), *mv2, yes()],
                        "--dry-run", *(["--archive", archive] if archive else []))
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", *mv2_names(mv2), "summary"]
        (ptp,) = screens_named(run, "ptp")
        assert (ptp["items"], ptp["default"], highlighted(ptp)) == ([P, H, N], default, default)
        assert ptp["descriptions"][1] == HOST_INSTALLED_FIRST
        words = source_words(host, archive)
        assert printed_commands(run.stdout) == [
            *([(["DRIVERS=adecwatts"], ["bash", str(host.install_sh), *words, "--ptp", "host"])]
              if default == H else []),
            (docker_env(host, "DRIVERS=adecwatts", *settings,
                        # A .env read: the six settings (ADR 0019, amendment 3);
                        # none read, the launch ones (amendment 4, 4.3).
                        *(deployed_settings(host) if recorded else [])),
             ["bash", str(host.install_docker_sh), *words, "--ptp", default])]
        (shown,) = screens_named(run, "summary")
        assert summary_commands(shown["text"])[0] == ("Commands:" if default == H else "Command:")
        assert_nothing_changed(host, deployment, before)

    def test_esc_on_the_names_keeps_host_highlighted(self, host):
        # host is neither the first item nor the preselection (container) here.
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("host"),
                               esc("yesno"),        # names: Esc, back to the menu
                               enter_menu(),        # the menu: Enter on what it highlights
                               no(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", "ptp", "names", "summary"]
        first, again = screens_named(run, "ptp")
        assert (first["default"], highlighted(again)) == ("container", "host")
        assert printed_commands(run.stdout) == [
            (["DRIVERS=ppk2"], ["bash", str(host.install_sh), "--ptp", "host"]),
            (docker_env(host, "DRIVERS=ppk2"), ["bash", str(host.install_docker_sh), "--ptp", "host"])]
        assert_nothing_changed(host)

    @pytest.mark.parametrize("back", [no(), esc("yesno")], ids=["back", "esc"])
    @pytest.mark.parametrize("other", ["none", "container", "ptp-container"])
    def test_another_stack_drops_install_sh_and_host_brings_it_back(self, host, other, back):
        # From the summary back to the menu (through the names), another stack,
        # then back again and host.
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"),
                               menu("host"), no(), back, esc("yesno"),
                               menu(other), no(), back, esc("yesno"),
                               menu("host"), no(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, *["ptp", "names", "summary", "names"] * 2, "ptp",
                              "names", "summary"]
        assert [highlighted(screen) for screen in screens_named(run, "ptp")] == [
            "container", "host", other]
        line1 = host_line(host, ["DRIVERS=ppk2"], ["bash", str(host.install_sh), "--ptp", "host"])
        for screen, stack in zip(screens_named(run, "summary"), ["host", other, "host"],
                                 strict=True):
            line2 = host_line(host, ["DRIVERS=ppk2"],
                              ["bash", str(host.install_docker_sh), "--ptp", stack])
            if stack == "host":
                assert summary_commands(screen["text"]) == ("Commands:", [line1, line2])
                assert summary_block_of(screen) == ["PPS/PTP:      host",
                                                    HOST_FIRST_LINE.format(host.install_dir)]
            else:
                assert summary_commands(screen["text"]) == ("Command:", [line2])
                assert summary_block_of(screen) == [
                    f"PPS/PTP:      {stack}",
                    *(["              container monitoring-service-ptp"] if stack == P else [])]
        assert command_lines(run.stdout) == [line1, host_line(
            host, ["DRIVERS=ppk2"], ["bash", str(host.install_docker_sh), "--ptp", "host"])]
        assert_nothing_changed(host)

    @pytest.mark.parametrize("back", [cancel("menu"), esc("menu")], ids=["cancel", "esc"])
    def test_back_from_the_menu_after_host_then_another_stack(self, host, back):
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("host"),
                               esc("yesno"),        # names: Esc, back to the menu
                               back,                # the menu: Cancel or Esc, to the drivers
                               checklist("ppk2"), menu("container"), no(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", "ptp", "drivers", "ptp", "names",
                              "summary"]
        assert printed_commands(run.stdout) == [
            (docker_env(host, "DRIVERS=ppk2"), ["bash", str(host.install_docker_sh), "--ptp", "container"])]
        (shown,) = screens_named(run, "summary")
        assert summary_block_of(shown) == ["PPS/PTP:      container"]
        assert summary_commands(shown["text"])[0] == "Command:"
        assert_nothing_changed(host)

    def test_earlier_answers_survive_esc_with_host(self, host):
        # A PPK2 plugged in (ppk2 ticked by default): the PicoScope alone, host
        # and a test deployment's names; Esc on the summary, then on the names,
        # Enter on the menu (host kept), Keep: every answer kept, install.sh's
        # command DRIVERS and its source only.
        host.usb("1-1", "1915", "c00a")
        custom = TestNavigation.CUSTOM
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("picoscope"), menu("host"),
                               yes(), *[text(value) for value in custom],
                               esc("yesno"),        # summary: Esc
                               esc("yesno"),        # names: Esc
                               enter_menu(),        # the menu: Enter
                               no(),                # names: Keep
                               yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", *["input"] * 6, "summary", "names",
                              "ptp", "names", "summary"]
        _, again = screens_named(run, "ptp")
        assert highlighted(again) == "host"
        docker_env = sorted(["DRIVERS=picoscope", "MONITORING_IMAGE_NAME=mon-image",
                             "MONITORING_CONTAINER=mon-test", "MONITORING_PROJECT=mon-project",
                             "MONITORING_DOCKER_DIR=/srv/mon-test",
                             "MONITORING_CONTROL_ADDR=127.0.0.1:9100",
                             "MONITORING_DATA_ADDR=127.0.0.1:9101"])
        assert printed_commands(run.stdout) == [
            (["DRIVERS=picoscope"], ["bash", str(host.install_sh), "--ptp", "host"]),
            (docker_env, ["bash", str(host.install_docker_sh), "--ptp", "host"])]
        for shown in screens_named(run, "summary"):
            assert "Deployment:   image mon-image, container mon-test, project mon-project" in (
                shown["text"].splitlines())
            assert summary_block_of(shown) == ["PPS/PTP:      host",
                                               HOST_FIRST_LINE.format(host.install_dir)]
        assert_nothing_changed(host)

    def test_a_consent_given_for_container_then_host_stops_nothing(self, host):
        host.extra.update(UNIT_STATES["enabled"][0])
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("container"),
                               yes(),               # consent: Yes
                               esc("yesno"),        # names: Esc, back to the menu
                               menu("host"), no(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "consent", "names", "ptp", "names", "summary"]
        assert printed_commands(run.stdout) == [
            (["DRIVERS=ppk2"], ["bash", str(host.install_sh), "--ptp", "host"]),
            (docker_env(host, "DRIVERS=ppk2"), ["bash", str(host.install_docker_sh), "--ptp", "host"])]
        (shown,) = screens_named(run, "summary")
        assert summary_block_of(shown) == ["PPS/PTP:      host",
                                           HOST_FIRST_LINE.format(host.install_dir)]
        assert "stop and disable" not in shown["text"]
        assert_nothing_changed(host)

    @pytest.mark.parametrize("drivers", ["picoscope", "ppk2,adecwatts"])
    def test_no_bare_metal_screen_and_no_consent(self, host, drivers):
        # A sudo user lacking gpio, the PicoScope without its library, the
        # host's units in use: on Docker with host still no TCP service, no
        # PicoScope warning, no groups, no consent; the names and the MV2's
        # screens as on any Docker install. A real run.
        host.extra.update({**ALICE_LACKS_GPIO, "STUB_LDCONFIG": "", **UNIT_STATES["enabled"][0]})
        mv2, _ = mv2_on(host) if "adecwatts" in drivers.split(",") else ([], [])
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist(*drivers.split(",")),
                               menu("host"), no(), *mv2, yes()], as_root=True)
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", *mv2_names(mv2), "summary", "msgbox"]
        assert run.screens[-1]["text"].startswith("Installation complete.\n")
        (shown,) = screens_named(run, "names")
        assert [line for line in shown["text"].splitlines() if line.startswith("- ")] == [
            "- Image: monitoring-service", "- Container: monitoring-service",
            "- Compose project: monitoring", f"- Deployment directory: {host.docker_dir}",
            "- Control endpoint: 0.0.0.0:9000", "- Data endpoint: 0.0.0.0:9001"]
        assert [call for call in host.calls() if call.split()[0] in ("installer", "usermod")] == [
            "installer install.sh", "installer install-docker.sh"]

    @pytest.mark.parametrize(("model", "drivers", "archive"), [
        (CM4, "ppk2", None), (CM4, "ppk2", "/srv/m.tar.gz"), (CM5, "ppk2,picoscope", "m.tar.gz"),
        (CM4, "adecwatts", None), (CM5, "ppk2,adecwatts", "/srv/m.tar.gz"),
    ], ids=["cm4", "cm4-archive", "cm5-relative-archive", "cm4-mv2-alone", "cm5-mv2-beside"])
    def test_the_commands_are_accepted_by_the_real_installers(self, host, model, drivers, archive):
        # install.sh's up to its first change; install-docker.sh's refused
        # while the units are not active (why install.sh runs first), then
        # accepted once install.sh has made them active.
        host.model(model)
        host.extra.update(UNIT_STATES["enabled"][0])
        mv2, settings = mv2_on(host) if "adecwatts" in drivers.split(",") else ([], [])
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist(*drivers.split(",")),
                               menu("host"), no(), *mv2, yes()],
                        "--dry-run", *(["--archive", archive] if archive else []))
        assert run.returncode == 0, run.stderr
        words = source_words(host, archive)
        (first_env, first_cmd), (env, cmd) = printed_commands(run.stdout)
        assert (first_env, first_cmd) == ([f"DRIVERS={drivers}"],
                                          ["bash", str(host.install_sh), *words, "--ptp", "host"])
        assert (env, cmd) == (docker_env(host, f"DRIVERS={drivers}", *settings),
                              ["bash", str(host.install_docker_sh), *words, "--ptp", "host"])
        accepted = install_sh_checks(host, first_env, first_cmd[2:])
        assert accepted.returncode == 0, accepted.stderr
        assert accepted.stdout.splitlines()[-1] == "accepted"
        refused = install_docker_checks(host, env, cmd[2:])
        assert refused.returncode == 1, refused.stdout
        # Its marker line (the test's directory name may hold the word).
        assert not [line for line in refused.stdout.splitlines() if line.startswith("accepted")]
        assert "install.sh --ptp host" in refused.stderr
        host.extra["STUB_ACTIVE"] = ALL_UNITS
        checks = install_docker_checks(host, env, cmd[2:])
        assert checks.returncode == 0, checks.stderr
        assert checks.stdout.splitlines()[-1] == "accepted --ptp host"
        assert not host.docker_dir.exists()

    @pytest.mark.parametrize("state", ["enabled", "all-active"])
    @pytest.mark.parametrize("model", [PI4B, PI5, None], ids=["pi4b", "pi5", "pc"])
    def test_without_pps_no_screen_and_no_install_sh(self, host, model, state):
        # The host's units in use or active on a board without PPS: no PPS/PTP
        # screen, none, install-docker.sh alone (amendment 2 s1: PPS_OK=0
        # unchanged).
        host.model(model)
        host.extra.update(UNIT_STATES[state][0])
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), no(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "names", "summary"]
        assert printed_commands(run.stdout) == [
            (docker_env(host, "DRIVERS=ppk2"), ["bash", str(host.install_docker_sh), "--ptp", "none"])]
        assert summary_commands(screens_named(run, "summary")[0]["text"])[0] == "Command:"
        assert_nothing_changed(host)

    def test_beside_a_container_s_stack_install_sh_refuses_the_host_stack(self, host):
        # Why host is not offered then (amendment 2 s3); the control: without
        # that stack, install.sh accepts it.
        host.extra.update(UNIT_STATES["foreign"][0])
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("none"), no(),
                               yes()])
        assert run.returncode == 0, run.stderr
        (ptp,) = screens_named(run, "ptp")
        assert H not in ptp["items"]
        refused = install_sh_checks(host, ["DRIVERS=ppk2"], ["--ptp", "host"])
        assert refused.returncode == 1, refused.stdout
        assert not [line for line in refused.stdout.splitlines() if line.startswith("accepted")]
        assert "already runs outside this host's units" in refused.stderr
        for name in FOREIGN:
            host.extra.pop(name)
        accepted = install_sh_checks(host, ["DRIVERS=ppk2"], ["--ptp", "host"])
        assert (accepted.returncode, accepted.stdout.splitlines()[-1]) == (0, "accepted")

    def test_over_a_git_checkout_install_sh_refuses_an_archive(self, host):
        # Why host is not offered with a git checkout and --archive (amendment
        # 2 s1): the real install.sh refuses to install an archive over it,
        # before any change; over the same checkout without --archive, host is
        # offered (install.sh updates a checkout).
        before = install_in_place(host, "git")
        script = "\n".join([f"source {shlex.quote(INSTALL_SH)}",
                            f"INSTALL_DIR={shlex.quote(str(host.install_dir))}",
                            "ARCHIVE=/srv/m.tar.gz", "install_from_archive", 'echo "installed"'])
        result = subprocess.run(["bash", "-c", script], env={"PATH": host.env()["PATH"]},
                                cwd=host.root, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, check=False, timeout=TIMEOUT)
        assert result.returncode == 1, result.stdout
        assert "installed" not in result.stdout.splitlines()
        assert f"{host.install_dir} is a git checkout" in result.stderr
        assert tree_of(host.install_dir) == before
        for archive, expected in (("", [C, P, H, N]), ("/srv/m.tar.gz", [C, P, N])):
            out = lines(source(f"probe_all; ARCHIVE={shlex.quote(archive)}; TARGET=docker; "
                               "DRIVERS=ppk2; ptp_choices", host.env()))
            assert out == expected


class TestHostUnitsDryRun:
    """A dry run of a host install (ADR 0019 amendment 2): both commands printed in the
    summary it shows and prints, nothing run or changed."""

    @pytest.mark.parametrize("curl", [True, False], ids=["curl", "without-curl"])
    @pytest.mark.parametrize("as_root", [
        True, pytest.param(False, marks=pytest.mark.skipif(os.geteuid() == 0,
                                                           reason="needs a user other than root"))],
        ids=["root", "user"])
    def test_both_commands_and_nothing_changed(self, host, as_root, curl, tools_without_curl):
        host.extra.update(UNIT_STATES["enabled"][0])
        if not curl:
            host.without_curl(tools_without_curl)
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), enter_menu(), no(),
                               yes()], "--dry-run", as_root=as_root)
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", "summary"]
        (shown,) = screens_named(run, "summary")
        assert (shown["yes"], shown["no"]) == ("Print", "Back")
        expected = [
            "Target:       docker", "Source:       clone of the repository (no --archive)",
            "Drivers:      ppk2", "PPS/PTP:      host", HOST_FIRST_LINE.format(host.install_dir),
            "Deployment:   image monitoring-service, container monitoring-service, project monitoring",
            f"Directory:    {host.docker_dir}", "Endpoints:    0.0.0.0:9000, 0.0.0.0:9001", "",
            "Commands:",
            host_line(host, ["DRIVERS=ppk2"], ["bash", str(host.install_sh), "--ptp", "host"]),
            host_line(host, ["DRIVERS=ppk2"], ["bash", str(host.install_docker_sh), "--ptp", "host"]),
            "", f"Log: {host.log_file}"]
        assert shown["text"].splitlines() == expected
        # The same summary printed.
        assert run.stdout.strip("\n").splitlines() == expected
        assert HOST_PTP_STEP not in run.stdout
        assert_nothing_changed(host)


class TestHostUnitsInstall:
    """A real run of a host install (ADR 0019 amendment 2), root check stubbed: install.sh
    to its end, then install-docker.sh, each without a terminal; a failure stops the run
    with its status; the log and the last screen."""

    ANSWERS = [yes(), yes(), menu("docker"), checklist("ppk2"), menu("host"), no(), yes()]
    # install.sh then install-docker.sh, each to its end.
    BOTH = ["start install.sh", "end install.sh 0", "start install-docker.sh",
            "end install-docker.sh 0"]

    @pytest.fixture
    def units_enabled(self, host) -> Host:
        host.extra.update(UNIT_STATES["enabled"][0])
        host.log_file.write_text("an earlier install\n")
        return host

    @staticmethod
    def lines_of(host: Host, words: list[str], drivers: str = "ppk2") -> list[str]:
        return [host_line(host, [f"DRIVERS={drivers}"],
                          ["bash", str(installer), *words, "--ptp", "host"])
                for installer in (host.install_sh, host.install_docker_sh)]

    @pytest.mark.parametrize(("model", "archive"), [(CM4, None), (CM4, "/srv/m.tar.gz"),
                                                    (CM4, "/srv/my archives/m.tar.gz"),
                                                    (CM5, "m.tar.gz")],
                             ids=["cm4", "cm4-archive", "cm4-archive-with-a-space",
                                  "cm5-relative-archive"])
    def test_install_sh_runs_to_its_end_then_install_docker_sh(self, units_enabled, model, archive):
        host = units_enabled
        host.model(model)
        # install.sh's stub takes a while: install-docker.sh run beside it
        # would start before its end.
        host.extra["INSTALLER_DELAY_install_sh"] = "0.5"
        run = run_setup(host, self.ANSWERS, *(["--archive", archive] if archive else []),
                        as_root=True)
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", "summary", "msgbox"]
        assert host.events() == self.BOTH
        assert [call for call in host.calls()
                if call.split()[0] in ("apt-get", "installer", "usermod")] == [
            "installer install.sh", "installer install-docker.sh"]
        words = [*source_words(host, archive), "--ptp", "host"]
        for installer in ("install.sh", "install-docker.sh"):
            record, environment = host.installer_run_of(installer)
            assert record == ["stdin=other", "fd0=/dev/null", *[f"arg={word}" for word in words]]
            assert host.argv_of(installer) == printf_q(words)
            assert (environment.get("DEBIAN_FRONTEND"), environment.get("DRIVERS")) == (
                "noninteractive", "ppk2")
        line1, line2 = self.lines_of(host, words[:-2])
        (shown,) = screens_named(run, "summary")
        assert (shown["yes"], shown["no"]) == ("Install", "Back")
        assert summary_commands(shown["text"]) == ("Commands:", [line1, line2])
        # The log: the header, both commands, install.sh first, then the
        # installers' output, install.sh's first.
        log = host.log_file.read_text().splitlines()
        assert log[0] == "an earlier install"
        assert re.fullmatch(r"=== \S+ setup\.sh", log[1]), log
        assert log[2:4] == [line1, line2]
        output = log[4:]
        assert (output.count("output of install.sh"), output.count("output of install-docker.sh")) == (
            1, 1)
        assert output.index("output of install.sh") < output.index("output of install-docker.sh")
        steps = ["Check it:  docker compose -p monitoring ps",
                 "Logs:      docker logs -f monitoring-service", HOST_PTP_STEP, SLAVE_LINE,
                 *(CM5_NOTE_STEPS if model == CM5 else [])]
        assert run.screens[-1]["text"] == (
            "Installation complete.\n\n" + "\n".join(steps) + f"\n\nLog: {host.log_file}")
        for screen in run.screens:
            assert_no_foreign_usb_advice(screen_words(screen), CM5_USB_NOTE if model == CM5 else "")

    def test_esc_on_the_last_screen_keeps_0(self, units_enabled):
        host = units_enabled
        host.extra["STUB_MSGBOX_STATUS"] = "255"
        run = run_setup(host, self.ANSWERS, as_root=True)
        assert run.returncode == 0, run.stderr
        assert host.events() == self.BOTH
        assert run.screens[-1]["text"].startswith("Installation complete.\n")

    def test_without_curl_it_is_installed_once_before_install_sh(self, host, tools_without_curl):
        host.extra.update(UNIT_STATES["enabled"][0])
        host.without_curl(tools_without_curl)
        run = run_setup(host, self.ANSWERS, as_root=True)
        assert run.returncode == 0, run.stderr
        calls = [call for call in host.calls() if call.split()[0] in ("apt-get", "installer")]
        installers = [i for i, call in enumerate(calls) if call.startswith("installer ")]
        assert [calls[i] for i in installers] == ["installer install.sh", "installer install-docker.sh"]
        apt = [i for i, call in enumerate(calls) if call.startswith("apt-get ")]
        assert apt and max(apt) < installers[0], calls
        installs = [call for call in calls if call.split()[1:2] == ["install"]]
        assert len(installs) == 1, calls
        assert {"curl", "ca-certificates"} <= set(installs[0].split())
        assert host.events() == self.BOTH

    @pytest.mark.parametrize("msgbox", ["ok", "esc"])
    @pytest.mark.parametrize("status", [7, 1])
    def test_a_failed_install_sh_stops_the_run(self, units_enabled, status, msgbox):
        host = units_enabled
        host.extra["INSTALLER_EXIT_install_sh"] = str(status)
        if msgbox == "esc":
            host.extra["STUB_MSGBOX_STATUS"] = "255"
        run = run_setup(host, self.ANSWERS, as_root=True)
        assert run.returncode == status, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", "summary", "msgbox"]
        assert run.screens[-1]["text"] == FAILED_TEXT.format(status, host.log_file)
        assert host.events() == ["start install.sh", f"end install.sh {status}"]
        assert [call for call in host.calls() if call.split()[0] in ("installer", "usermod")] == [
            "installer install.sh"]
        assert not (host.root / "installer.record.install-docker.sh").exists()
        log = host.log_file.read_text().splitlines()
        assert log[2:4] == self.lines_of(host, [])
        assert "output of install.sh" in log
        assert "output of install-docker.sh" not in log

    @pytest.mark.parametrize("msgbox", ["ok", "esc"])
    @pytest.mark.parametrize("status", [5, 1])
    def test_a_failed_install_docker_sh_after_install_sh(self, units_enabled, status, msgbox):
        host = units_enabled
        host.extra["INSTALLER_EXIT_install_docker_sh"] = str(status)
        if msgbox == "esc":
            host.extra["STUB_MSGBOX_STATUS"] = "255"
        run = run_setup(host, self.ANSWERS, as_root=True)
        assert run.returncode == status, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", "summary", "msgbox"]
        assert run.screens[-1]["text"] == FAILED_TEXT.format(status, host.log_file)
        assert host.events() == [*self.BOTH[:3], f"end install-docker.sh {status}"]
        log = host.log_file.read_text().splitlines()
        assert log[2:4] == self.lines_of(host, [])
        assert log.index("output of install.sh") < log.index("output of install-docker.sh")

    @pytest.mark.parametrize("decoys", ["clean", "decoys", "empty"])
    @pytest.mark.parametrize("drivers", ["adecwatts", "ppk2,adecwatts"])
    def test_the_installers_get_the_adecwatts_settings_of_their_commands_only(self, host, drivers,
                                                                              decoys):
        # setup.sh's own ADECWATTS_CONFIG, ADECWATTS_PORT and
        # MONITORING_ADECWATTS_CONFIG (set, or set but empty) reach neither
        # installer; install-docker.sh gets the answers its command names.
        host.extra.update(UNIT_STATES["enabled"][0])
        if decoys == "empty":
            host.extra.update(dict.fromkeys(DECOYS, ""))
        elif decoys == "decoys":
            host.extra.update(DECOYS)
        mv2, settings = mv2_on(host)
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist(*drivers.split(",")),
                               menu("host"), no(), *mv2, yes()], as_root=True)
        assert run.returncode == 0, run.stderr
        assert host.events() == self.BOTH
        _, first = host.installer_run_of("install.sh")
        _, second = host.installer_run_of("install-docker.sh")
        assert {name: first.get(name) for name in MV2_VARIABLES} == dict.fromkeys(MV2_VARIABLES)
        given = dict(word.split("=", 1) for word in settings)
        assert {name: second.get(name) for name in MV2_VARIABLES} == {
            "ADECWATTS_CONFIG": given["ADECWATTS_CONFIG"], "ADECWATTS_PORT": given["ADECWATTS_PORT"],
            "MONITORING_ADECWATTS_CONFIG": None}
        assert (first.get("DRIVERS"), second.get("DRIVERS")) == (drivers, drivers)
        assert first.get("DEBIAN_FRONTEND") == second.get("DEBIAN_FRONTEND") == "noninteractive"
        assert [split_command(line) for line in log_commands(host)] == [
            ([f"DRIVERS={drivers}"], ["bash", str(host.install_sh), "--ptp", "host"]),
            (docker_env(host, f"DRIVERS={drivers}", *settings),
             ["bash", str(host.install_docker_sh), "--ptp", "host"])]
        # The last screen: the host units' line right after the Docker lines,
        # before the MV2's.
        last = run.screens[-1]["text"].splitlines()
        assert last[2:5] == ["Check it:  docker compose -p monitoring ps",
                             "Logs:      docker logs -f monitoring-service", HOST_PTP_STEP]
        assert last[5].startswith("Adecwatts: TOML "), last
        assert last.count(HOST_PTP_STEP) == 1

    def test_changed_docker_settings_reach_install_docker_sh_only(self, host):
        host.extra.update(UNIT_STATES["enabled"][0])
        custom = TestNavigation.CUSTOM
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("host"),
                               yes(), *[text(value) for value in custom], yes()], as_root=True)
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", *["input"] * 6, "summary", "msgbox"]
        settings = {"MONITORING_IMAGE_NAME": "mon-image", "MONITORING_CONTAINER": "mon-test",
                    "MONITORING_PROJECT": "mon-project", "MONITORING_DOCKER_DIR": "/srv/mon-test",
                    "MONITORING_CONTROL_ADDR": "127.0.0.1:9100",
                    "MONITORING_DATA_ADDR": "127.0.0.1:9101"}
        assert [split_command(line) for line in log_commands(host)] == [
            (["DRIVERS=ppk2"], ["bash", str(host.install_sh), "--ptp", "host"]),
            (sorted(["DRIVERS=ppk2", *(f"{name}={value}" for name, value in settings.items())]),
             ["bash", str(host.install_docker_sh), "--ptp", "host"])]
        # No answered value reaches install.sh; install-docker.sh gets them all.
        _, first = host.installer_run_of("install.sh")
        assert [value for value in custom if value in first.values()] == []
        _, second = host.installer_run_of("install-docker.sh")
        assert {name: second.get(name) for name in settings} == settings
        steps = run.screens[-1]["text"].splitlines()
        assert steps[2:5] == ["Check it:  docker compose -p mon-project ps",
                              "Logs:      docker logs -f mon-test", HOST_PTP_STEP]

    @pytest.mark.parametrize(("state", "target", "stack", "installer"), [
        ("all-active", "docker", "host", "install-docker.sh"),
        ("nothing", "docker", "container", "install-docker.sh"),
        ("nothing", "docker", "ptp-container", "install-docker.sh"),
        ("nothing", "docker", "none", "install-docker.sh"),
        ("nothing", "bare-metal", "host", "install.sh"),
    ], ids=["docker-units-active", "docker-container", "docker-ptp-container", "docker-none",
            "bare-metal-host"])
    def test_one_installer_and_no_host_ptp_step_otherwise(self, host, state, target, stack,
                                                          installer):
        host.extra.update(UNIT_STATES[state][0])
        run = run_setup(host, [yes(), yes(), menu(target), checklist("ppk2"), menu(stack), no(),
                               yes()], as_root=True)
        assert run.returncode == 0, run.stderr
        assert host.events() == [f"start {installer}", f"end {installer} 0"]
        last = run.screens[-1]["text"]
        assert last.startswith("Installation complete.\n")
        assert HOST_PTP_STEP not in last and "systemctl status ptp4l" not in last
        (shown,) = screens_named(run, "summary")
        label, commands = summary_commands(shown["text"])
        assert (label, len(commands)) == ("Command:", 1)
        assert log_commands(host) == commands
        if state == "all-active":
            assert last.splitlines()[2:] == [
                "Check it:  docker compose -p monitoring ps",
                "Logs:      docker logs -f monitoring-service", SLAVE_LINE, "",
                f"Log: {host.log_file}"]

    def test_back_to_bare_metal_after_a_host_install_runs_install_sh_alone(self, host):
        # Docker with host (two commands), then back to the target and bare
        # metal with host: the bare-metal install.sh alone, once, as on any
        # bare-metal install; nothing of the first command is left.
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("host"),
                               no(),                # names: Keep
                               no(),                # summary: Back
                               esc("yesno"),        # names: Esc, back to the menu
                               cancel("menu"),      # the menu: back to the drivers
                               cancel("checklist"),  # the drivers: back to the target
                               menu("bare-metal"), checklist("ppk2"), menu("host"),
                               no(),                # TCP service: No
                               yes()], as_root=True)
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", "summary", "names", "ptp", "drivers",
                              "target", "drivers", "ptp", "service", "summary", "msgbox"]
        first, last = screens_named(run, "summary")
        line = host_line(host, ["DRIVERS=ppk2"], ["bash", str(host.install_sh), "--ptp", "host"])
        # The control: the Docker summary showed both commands.
        assert summary_commands(first["text"]) == ("Commands:", self.lines_of(host, []))
        assert summary_commands(last["text"]) == ("Command:", [line])
        assert summary_block_of(last) == ["PPS/PTP:      host"]
        assert host.events() == ["start install.sh", "end install.sh 0"]
        record, environment = host.installer_run_of("install.sh")
        assert record == ["stdin=other", "fd0=/dev/null", "arg=--ptp", "arg=host"]
        assert environment.get("DRIVERS") == "ppk2"
        assert [call for call in host.calls() if call.split()[0] in ("installer", "usermod")] == [
            "installer install.sh"]
        assert log_commands(host) == [line]
        shown = run.screens[-1]["text"]
        assert shown.startswith("Installation complete.\n\nCheck it:  monitoring --list-drivers"), shown
        assert HOST_PTP_STEP not in shown


class TestGroups:
    """The sudo user is offered the existing groups it lacks, on bare metal only."""

    @pytest.mark.parametrize(("target", "user", "groups", "member_of", "asked"), [
        ("bare-metal", "alice", "dialout gpio", "alice dialout", True),
        ("bare-metal", "alice", "dialout gpio", "alice", True),
        ("bare-metal", "alice", "dialout gpio", "alice dialout gpio", False),
        ("bare-metal", "alice", "dialout", "alice dialout", False),
        ("bare-metal", "root", "dialout gpio", "root", False),
        ("bare-metal", None, "dialout gpio", "", False),
        ("docker", "alice", "dialout gpio", "alice", False),
    ], ids=["missing-gpio", "missing-both", "member", "gpio-absent", "root", "no-sudo",
            "docker"])
    def test_the_groups_screen(self, host, target, user, groups, member_of, asked):
        host.model(PI4B)   # no PPS/PTP screen
        host.extra.update({"STUB_GROUPS": groups, "STUB_USER_GROUPS": member_of})
        if user is not None:
            host.extra["SUDO_USER"] = user
        run = run_setup(host, [yes(), yes(), menu(target), checklist("ppk2"), no(),
                               *([yes()] if asked else []), yes()])
        assert run.returncode == 0, run.stderr
        assert run.kinds == [*START, "yesno", *(["yesno"] if asked else []), "yesno"]
        assert (run.screens[-1]["yes"], run.screens[-1]["no"]) == ("Print", "Back")
        assert_nothing_changed(host)


def _group_change(call: str) -> tuple[set[str], str]:
    """The groups a ``usermod -a -G`` call adds, and its user."""
    words = call.split()
    assert words[0] == "usermod" and ("-aG" in words or ("-a" in words and "-G" in words)), call
    flag = "-aG" if "-aG" in words else "-G"
    return set(words[words.index(flag) + 1].split(",")), words[-1]


class TestInstall:
    """A real run (not dry): the installer asks nothing, its output goes to the log.

    Run as root, with the copy's stub installers.
    """

    # A CM4 on bare metal without the PPS/PTP stack, the TCP unit on its own
    # endpoints, alice added to gpio.
    ANSWERS = [yes(), yes(), menu("bare-metal"), checklist("ppk2"), menu("none"), yes(),
               text("127.0.0.1:9100"), text("127.0.0.1:9101"), yes(), yes()]

    @pytest.fixture
    def bare_metal(self, host) -> Host:
        host.extra.update({"SUDO_USER": "alice", "STUB_GROUPS": "dialout gpio",
                           "STUB_USER_GROUPS": "alice dialout"})
        host.log_file.write_text("an earlier install\n")
        return host

    def test_the_installer_runs_without_a_terminal_and_logs(self, bare_metal):
        host = bare_metal
        run = run_setup(host, self.ANSWERS, "--archive", "/srv/m.tar.gz", as_root=True)
        assert run.returncode == 0, run.stderr
        assert run.kinds[:11] == [*START, "menu", "yesno", "inputbox", "inputbox", "yesno",
                                  "yesno"]
        record, environment = host.installer_run()
        # No terminal: /dev/null, though the wizard has one.
        assert record[:2] == ["stdin=other", "fd0=/dev/null"]
        args = [line.removeprefix("arg=") for line in record[2:]]
        assert args.count("--tcp-service") == 1
        assert [arg for arg in args if arg != "--tcp-service"] == ["--archive", "/srv/m.tar.gz"]
        assert {name: environment.get(name) for name in (
            "DEBIAN_FRONTEND", "DRIVERS", "INSTALL_SERVICES", "MONITORING_CONTROL_ADDR",
            "MONITORING_DATA_ADDR")} == {
            "DEBIAN_FRONTEND": "noninteractive", "DRIVERS": "ppk2", "INSTALL_SERVICES": "0",
            "MONITORING_CONTROL_ADDR": "127.0.0.1:9100", "MONITORING_DATA_ADDR": "127.0.0.1:9101"}
        assert environment.get("STOP_HOST_PTP", "0") == "0"
        # curl is there: nothing installed first. alice joins gpio once installed.
        calls = [call for call in host.calls()
                 if call.split()[0] in ("apt-get", "installer", "usermod")]
        assert calls[0] == "installer install.sh"
        assert len(calls) == 2
        assert _group_change(calls[1]) == ({"gpio"}, "alice")
        log = host.log_file.read_text()
        assert log.startswith("an earlier install\n")
        assert "installer output\n" in log
        assert "installer error output\n" in log
        # Its last screen: done, and on a CM4 without the stack, how to run
        # acquisitions (ADR 0019 s5).
        assert run.kinds[-1] == "msgbox"
        assert "--no-pps-ptp" in run.screens[-1]["text"]
        assert "pps_ptp" in run.screens[-1]["text"]

    def test_a_failed_install_is_shown_and_its_status_returned(self, bare_metal):
        host = bare_metal
        host.extra["INSTALLER_EXIT"] = "5"
        run = run_setup(host, self.ANSWERS, "--archive", "/srv/m.tar.gz", as_root=True)
        assert run.returncode == 5
        assert run.kinds[:11] == [*START, "menu", "yesno", "inputbox", "inputbox", "yesno",
                                  "yesno"]
        assert run.kinds[11:] == ["msgbox"]
        # The failure screen says where its output is.
        assert str(host.log_file) in run.screens[-1]["text"]
        record, environment = host.installer_run()
        assert record[:2] == ["stdin=other", "fd0=/dev/null"]
        assert environment["DEBIAN_FRONTEND"] == "noninteractive"
        # Nobody added to a group by an install that failed.
        assert [call for call in host.calls() if call.split()[0] in ("installer", "usermod")] == [
            "installer install.sh"]
        log = host.log_file.read_text()
        assert log.startswith("an earlier install\n")
        assert "installer output\n" in log

    def test_esc_on_the_failure_screen_still_returns_the_installers_status(self, bare_metal):
        # Esc closes the failure screen as its OK does (whiptail exits 255):
        # the status returned is still the installer's, which the .run passes
        # on (ADR 0019 s2).
        host = bare_metal
        host.extra.update({"INSTALLER_EXIT": "5", "STUB_MSGBOX_STATUS": "255"})
        run = run_setup(host, self.ANSWERS, "--archive", "/srv/m.tar.gz", as_root=True)
        assert run.kinds[11:] == ["msgbox"]
        assert str(host.log_file) in run.screens[-1]["text"]
        assert [call for call in host.calls() if call.split()[0] in ("installer", "usermod")] == [
            "installer install.sh"]
        assert run.returncode == 5, run.stderr

    def test_esc_on_the_last_screen_keeps_a_successful_install_at_0(self, bare_metal):
        # The install is done when its last screen shows: closing it with Esc
        # (whiptail exits 255) does not turn it into a failure.
        host = bare_metal
        host.extra["STUB_MSGBOX_STATUS"] = "255"
        run = run_setup(host, self.ANSWERS, "--archive", "/srv/m.tar.gz", as_root=True)
        assert run.kinds[11:] == ["msgbox"]
        assert run.screens[-1]["text"].startswith("Installation complete.")
        calls = [call for call in host.calls() if call.split()[0] in ("installer", "usermod")]
        assert calls[0] == "installer install.sh"
        assert len(calls) == 2
        assert _group_change(calls[1]) == ({"gpio"}, "alice")
        assert run.returncode == 0, run.stderr

    def test_without_curl_it_is_installed_first(self, host, tools_without_curl):
        host.without_curl(tools_without_curl)
        run = run_setup(host, [yes(), yes(), menu("bare-metal"), checklist("ppk2"), menu("host"),
                               no(), yes()], as_root=True)
        assert run.returncode == 0, run.stderr
        calls = [call for call in host.calls() if call.split()[0] in ("apt-get", "installer")]
        installs = [i for i, call in enumerate(calls) if call.split()[1:2] == ["install"]]
        assert len(installs) == 1, calls
        words = calls[installs[0]].split()
        assert {"curl", "ca-certificates"} <= set(words)
        # Its standard input is /dev/null, so it must not ask.
        assert {"-y", "--yes", "--assume-yes"} & set(words)
        assert calls.index("installer install.sh") > installs[0]

    @pytest.mark.parametrize(("model", "stack", "told"), [
        (CM4, "none", True), (CM5, "none", True), (CM4, "host", False),
    ], ids=["cm4-none", "cm5-none", "cm4-host"])
    def test_the_last_screen_on_a_compute_module(self, host, model, stack, told):
        # gpiozero is installed on a CM4 or CM5: without the stack, each
        # acquisition must be given --no-pps-ptp (ADR 0019 s5).
        host.model(model)
        run = run_setup(host, [yes(), yes(), menu("bare-metal"), checklist("ppk2"), menu(stack),
                               no(), yes()], as_root=True)
        assert run.returncode == 0, run.stderr
        assert run.kinds[-1] == "msgbox"
        assert ("--no-pps-ptp" in run.screens[-1]["text"]) == told
        assert ("pps_ptp" in run.screens[-1]["text"]) == told

    def test_docker_after_consent(self, host):
        host.extra.update({"STUB_ENABLED": "pps-enable.service", "SUDO_USER": "alice",
                           "STUB_GROUPS": "dialout gpio", "STUB_USER_GROUPS": "alice"})
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2", "picoscope"),
                               menu("container"), yes(), no(), yes()], as_root=True)
        assert run.returncode == 0, run.stderr
        record, environment = host.installer_run()
        assert record == ["stdin=other", "fd0=/dev/null", "arg=--ptp", "arg=container"]
        assert {name: environment.get(name) for name in (
            "DEBIAN_FRONTEND", "DRIVERS", "STOP_HOST_PTP")} == {
            "DEBIAN_FRONTEND": "noninteractive", "DRIVERS": "ppk2,picoscope", "STOP_HOST_PTP": "1"}
        # No groups on Docker.
        assert [call for call in host.calls() if call.split()[0] in ("installer", "usermod")] == [
            "installer install-docker.sh"]


class TestAdecwattsRuns:
    """The wizard run with adecwatts (ADR 0021 s7, maintainer): the command it
    prints or runs carries the MV2's TOML and port from its screens only: on Docker
    ADECWATTS_CONFIG and ADECWATTS_PORT, on bare metal with the TCP unit
    MONITORING_ADECWATTS_CONFIG. The environment it runs in, holding other values
    (DECOYS), is never a source and never reaches the installer; its last screen says
    where the TOML went. A Pi 4B: no PPS/PTP screen. (Before: ADECWATTS_CONFIG and
    ADECWATTS_PORT passed on from that environment.)"""

    # (target, drivers ticked, the TCP unit asked): the settings passed follow.
    CASES = [("docker", "adecwatts", False), ("docker", "ppk2,adecwatts", False),
             ("bare-metal", "adecwatts", True), ("bare-metal", "adecwatts", False),
             ("bare-metal", "ppk2", True), ("docker", "ppk2", False)]
    CASE_IDS = ["docker-alone", "docker-beside-ppk2", "bare-metal-unit", "bare-metal-no-unit",
                "bare-metal-unit-without-adecwatts", "docker-without-adecwatts"]

    @staticmethod
    def answers(host: Host, target: str, drivers: str, tcp: bool) -> tuple[list, dict[str, str]]:
        """The run's answers, and the MV2's settings its command passes, by name.

        A TOML with a space in its path, a CP2102 on ttyUSB0; Docker keeps its
        names, bare metal's TCP unit (when asked for) its default endpoints.
        """
        toml = host.toml("my mv2/bench.toml")
        port = host.serial(LINK_1, "ttyUSB0")
        mv2 = "adecwatts" in drivers.split(",")
        queue = [yes(), yes(), menu(target), checklist(*drivers.split(","))]
        settings: dict[str, str] = {}
        if target == "docker":
            queue += [no(), *([menu("existing"), text(str(toml)), menu(LINK_1)] if mv2 else [])]
            if mv2:
                settings = {"ADECWATTS_CONFIG": str(toml), "ADECWATTS_PORT": port}
        elif tcp:
            queue += [yes(), text("0.0.0.0:9000"), text("0.0.0.0:9001"),
                      *([menu("existing"), text(str(toml))] if mv2 else [])]
            if mv2:
                settings = {"MONITORING_ADECWATTS_CONFIG": str(toml)}
        else:
            queue += [no()]
        return [*queue, yes()], settings

    @staticmethod
    def expected_env(host: Host, target: str, drivers: str, tcp: bool,
                     settings: dict[str, str]) -> list[str]:
        bare = target == "bare-metal"
        words = [f"DRIVERS={drivers}", *(f"{name}={value}" for name, value in settings.items()),
                 *(["INSTALL_SERVICES=0"] if bare else []),
                 *(["MONITORING_CONTROL_ADDR=0.0.0.0:9000", "MONITORING_DATA_ADDR=0.0.0.0:9001"]
                   if bare and tcp else [])]
        return sorted(words) if bare else docker_env(host, *words)

    @pytest.mark.parametrize("decoys", [False, True], ids=["clean", "decoys"])
    @pytest.mark.parametrize(("target", "drivers", "tcp"), CASES, ids=CASE_IDS)
    def test_the_dry_run_prints_the_settings_its_screens_gave(self, host, target, drivers, tcp,
                                                             decoys):
        host.model(PI4B)
        if decoys:
            host.extra.update(DECOYS)
        answers, settings = self.answers(host, target, drivers, tcp)
        run = run_setup(host, answers)
        assert run.returncode == 0, run.stderr
        env, cmd = printed_command(run.stdout)
        assert env == self.expected_env(host, target, drivers, tcp, settings)
        installer = host.install_docker_sh if target == "docker" else host.install_sh
        assert cmd == ["bash", str(installer), *(["--ptp", "none"] if target == "docker" else []),
                       *(["--tcp-service"] if target == "bare-metal" and tcp else [])]
        assert_nothing_changed(host)

    @pytest.mark.parametrize(("target", "tcp"), [("docker", False), ("bare-metal", True),
                                                 ("bare-metal", False)],
                             ids=["docker", "bare-metal-unit", "bare-metal-no-unit"])
    def test_the_dry_run_prints_the_summary_and_no_next_steps(self, host, target, tcp):
        # The next steps, their Adecwatts: line included, follow a real install
        # only (ADR 0019: the dry run prints the summary). The summary's own
        # Adecwatts line (new) shows where the TOML goes.
        host.model(PI4B)
        host.extra.update(DECOYS)
        answers, _ = self.answers(host, target, "adecwatts", tcp)
        run = run_setup(host, answers)
        assert run.returncode == 0, run.stderr
        out = run.stdout.splitlines()
        assert "Drivers:      adecwatts" in out
        assert not [line for line in out if line.startswith(("Check it:", "Logs:"))]
        toml = host.root / "my mv2" / "bench.toml"
        expected = {("docker", False): [f"Adecwatts:    TOML {toml}, port {host.port(LINK_1)}"],
                    ("bare-metal", True): [f"Adecwatts:    TOML {toml}, read by the TCP service"],
                    ("bare-metal", False): []}[(target, tcp)]
        assert adecwatts_lines(out) == expected
        assert_nothing_changed(host)

    @pytest.mark.parametrize("decoys", [False, True, "empty"], ids=["clean", "decoys", "empty"])
    @pytest.mark.parametrize(("target", "drivers", "tcp"), CASES, ids=CASE_IDS)
    def test_a_real_run_gives_the_installer_only_the_settings_its_command_names(
            self, host, target, drivers, tcp, decoys):
        # The installer runs without setup.sh's own ADECWATTS_CONFIG,
        # ADECWATTS_PORT and MONITORING_ADECWATTS_CONFIG, then gets the
        # command's (install-docker.sh refuses the first two without adecwatts,
        # install.sh the third without the TCP unit). Set but empty too: an
        # empty MONITORING_ADECWATTS_CONFIG reaching install.sh is a value
        # (refused without the unit, the line removed with it).
        host.model(PI4B)
        if decoys == "empty":
            host.extra.update(dict.fromkeys(DECOYS, ""))
        elif decoys:
            host.extra.update(DECOYS)
        answers, settings = self.answers(host, target, drivers, tcp)
        run = run_setup(host, answers, as_root=True)
        assert run.returncode == 0, run.stderr
        _, environment = host.installer_run()
        assert environment["DRIVERS"] == drivers
        assert {name: environment.get(name) for name in MV2_VARIABLES} == {
            name: settings.get(name) for name in MV2_VARIABLES}
        # The command run, as the log records it.
        log = host.log_file.read_text().splitlines()
        header = next(i for i, line in enumerate(log) if line.startswith("=== "))
        env, _ = split_command(log[header + 1])
        assert env == self.expected_env(host, target, drivers, tcp, settings)

    @pytest.mark.parametrize(("target", "drivers", "tcp"), CASES, ids=CASE_IDS)
    def test_a_real_run_s_last_screen_tells_where_the_toml_went(self, host, target, drivers, tcp):
        host.model(PI4B)
        host.extra.update(DECOYS)
        answers, _ = self.answers(host, target, drivers, tcp)
        run = run_setup(host, answers, as_root=True)
        assert run.returncode == 0, run.stderr
        last = run.screens[-1]
        assert (last["kind"], last["text"].split("\n")[0]) == ("msgbox", "Installation complete.")
        told = adecwatts_lines(last["text"].splitlines())
        toml = str(host.root / "my mv2" / "bench.toml")
        if "adecwatts" not in drivers.split(","):
            assert told == []
        elif target == "docker":
            (line,) = told
            for part in (toml, f"{host.docker_dir}/adecwatts.toml", host.port(LINK_1),
                         f"TOML {toml}", f"port {host.port(LINK_1)}"):
                assert part in line, line
            assert "install-docker.sh needs" not in line, line
        elif tcp:
            (line,) = told
            for part in (toml, "MONITORING_ADECWATTS_CONFIG", "/etc/default/monitoring-service",
                         "--driver adecwatts --driver-config"):
                assert part in line, line
        else:
            assert told == [TestNextSteps.BARE_LINE]
        assert not [value for value in DECOYS.values() if value in last["text"]], last["text"]


# The MCP39F511N's settings (ADR 0023): install-docker.sh's
# MCP39F_CONFIG and MCP39F_PORT, install.sh's MONITORING_MCP39F_CONFIG. The
# launch environment's values are never a source, as the MV2's (DECOYS): only
# the wizard's answers reach the installers and the command.
MCP39F_VARIABLES = ("MCP39F_CONFIG", "MCP39F_PORT", "MONITORING_MCP39F_CONFIG")
MCP39F_PORT_DECOY = "/dev/serial/by-id/usb-Microchip_Technology_Inc._MCP2221_USB-I2C_UART_Combo-if00"
# Valid-looking values without a host: absolute TOMLs, the meter's by-id link.
MCP39F_DECOYS = {"MCP39F_CONFIG": "/srv/decoy mcp39f/env.toml", "MCP39F_PORT": MCP39F_PORT_DECOY,
                 "MONITORING_MCP39F_CONFIG": "/srv/decoy mcp39f/service.toml"}
# Any of the three names, as a word of a line.
MCP39F_SETTING = re.compile(r"\b(?:MONITORING_)?MCP39F_(?:CONFIG|PORT)\b")


def mcp39f_environment(host: Host, kind: str) -> dict[str, str]:
    """setup.sh's own environment of a run: ``set``, the MV2's DECOYS and the MCP39F's
    three as valid values (two readable TOMLs on this host, the meter's by-id link);
    ``empty``, all six set but empty; ``mcp39f-alone``, the MCP39F's three set only."""
    if kind == "empty":
        return dict.fromkeys([*MV2_VARIABLES, *MCP39F_VARIABLES], "")
    mcp39f = {"MCP39F_CONFIG": str(host.toml("decoy mcp39f/env.toml")),
              "MCP39F_PORT": MCP39F_PORT_DECOY,
              "MONITORING_MCP39F_CONFIG": str(host.toml("decoy mcp39f/service.toml"))}
    return {**DECOYS, **mcp39f} if kind == "set" else mcp39f


def assert_no_mcp39f_setting(run: Run, host: Host, environment: dict[str, str]) -> None:
    """No screen, and neither stdout nor the log, names an MCP39F setting or shows a value
    of ``environment`` (setup.sh's own: the wizard's screens are its only source)."""
    # Every screen as logged: its text, items, descriptions, labels, an
    # inputbox's initial value.
    # The commands' -u words apart (amendment 4, 4.2: run_setup checks them).
    shown = no_unset("\n".join([run.stdout, *(json.dumps(screen) for screen in run.screens),
                                host.log_file.read_text() if host.log_file.exists() else ""]))
    assert MCP39F_SETTING.search(shown) is None, shown
    assert [value for value in environment.values() if value and value in shown] == [], shown


class TestMcp39fSettingsRuns:
    """setup.sh's own MCP39F settings reach no installer (ADR 0023).

    Runs without mcp39f ticked (the wizard offers it since ADR 0023's wizard
    addendum, never ticked by itself; its own runs: TestMcp39fRuns). Of the
    MCP39F's three names (MCP39F_CONFIG, MCP39F_PORT, MONITORING_MCP39F_CONFIG),
    its installers get none from the wizard's own environment, set or set but
    empty, as of the MV2's three (TestAdecwattsRuns, whose expectations hold
    beside them): install-docker.sh refuses the first two without the mcp39f
    driver, install.sh the third without the TCP unit, even empty. No command,
    summary, screen or log names them. Real runs with the root check stubbed
    (the stub installers record their environment), dry runs, and the command,
    summary and next steps sourced.
    """

    # (target, drivers ticked, the TCP unit asked), as TestAdecwattsRuns.answers
    # takes them, on a Pi 4B (no PPS/PTP screen).
    CASES = [("docker", "adecwatts", False), ("docker", "ppk2", False),
             ("docker", "ppk2,adecwatts", False), ("bare-metal", "adecwatts", True),
             ("bare-metal", "ppk2", True), ("bare-metal", "adecwatts", False),
             ("bare-metal", "ppk2", False)]
    CASE_IDS = ["docker-mv2-alone", "docker-ppk2", "docker-ppk2-mv2", "bare-metal-unit-mv2",
                "bare-metal-unit-ppk2", "bare-metal-no-unit-mv2", "bare-metal-no-unit-ppk2"]
    KINDS = ["set", "empty", "mcp39f-alone"]

    @staticmethod
    def assert_inherited(host: Host, environment: dict[str, str]) -> None:
        """The control: setup.sh's environment reaches the installer (the stub's own
        INSTALLER_RECORD, this host's STUB_ARCH), only the removed names do not."""
        assert (environment.get("INSTALLER_RECORD"), environment.get("STUB_ARCH")) == (
            str(host.record), "aarch64")

    @pytest.mark.parametrize("kind", KINDS)
    @pytest.mark.parametrize(("target", "drivers", "tcp"), CASES, ids=CASE_IDS)
    def test_a_real_run_s_installer_gets_none_of_them(self, host, target, drivers, tcp, kind):
        host.model(PI4B)
        mine = mcp39f_environment(host, kind)
        host.extra.update(mine)
        answers, settings = TestAdecwattsRuns.answers(host, target, drivers, tcp)
        run = run_setup(host, answers, as_root=True)
        assert run.returncode == 0, run.stderr
        installer = "install-docker.sh" if target == "docker" else "install.sh"
        assert host.events() == [f"start {installer}", f"end {installer} 0"]
        _, environment = host.installer_run_of(installer)
        self.assert_inherited(host, environment)
        assert {name: environment.get(name) for name in MCP39F_VARIABLES} == dict.fromkeys(
            MCP39F_VARIABLES)
        # The MV2's, as TestAdecwattsRuns has them: its command's only.
        assert environment["DRIVERS"] == drivers
        assert {name: environment.get(name) for name in MV2_VARIABLES} == {
            name: settings.get(name) for name in MV2_VARIABLES}
        assert [split_command(line)[0] for line in log_commands(host)] == [
            TestAdecwattsRuns.expected_env(host, target, drivers, tcp, settings)]
        assert_no_mcp39f_setting(run, host, mine)

    @pytest.mark.parametrize("kind", ["set", "empty"])
    @pytest.mark.parametrize(("target", "drivers", "tcp"), CASES, ids=CASE_IDS)
    def test_a_real_run_s_screens_are_those_without_them(self, host, target, drivers, tcp, kind):
        # The last screen (real runs only) included: the run shows what the
        # same run shows with the MCP39F's names left out of setup.sh's
        # environment (the MV2's, if any, kept). Each ran its installer once.
        host.model(PI4B)
        mine = mcp39f_environment(host, kind)
        answers, _ = TestAdecwattsRuns.answers(host, target, drivers, tcp)
        host.extra.update({name: value for name, value in mine.items()
                           if name not in MCP39F_VARIABLES})
        without = run_setup(host, answers, as_root=True)
        assert without.returncode == 0, without.stderr
        host.extra.update(mine)
        run = run_setup(host, answers, as_root=True)
        assert run.returncode == 0, run.stderr
        installer = "install-docker.sh" if target == "docker" else "install.sh"
        assert host.events() == [f"start {installer}", f"end {installer} 0"] * 2
        last = run.screens[-1]
        assert (last["kind"], last["text"].split("\n")[0]) == ("msgbox", "Installation complete.")
        # Apart from the commands' -u words (amendment 4, 4.2).
        assert unset_free(run.screens) == unset_free(without.screens)

    @pytest.mark.parametrize("kind", KINDS)
    @pytest.mark.parametrize("drivers", ["ppk2", "adecwatts", "ppk2,adecwatts"])
    def test_a_host_install_s_two_installers_get_none_of_them(self, host, drivers, kind):
        # Docker's host stack on a CM4 whose units are not all active:
        # install.sh --ptp host first, then install-docker.sh (ADR 0019
        # amendment 2); each installer's own environment.
        host.extra.update(UNIT_STATES["enabled"][0])
        mine = mcp39f_environment(host, kind)
        host.extra.update(mine)
        mv2, settings = mv2_on(host) if "adecwatts" in drivers.split(",") else ([], [])
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist(*drivers.split(",")),
                               menu("host"), no(), *mv2, yes()], as_root=True)
        assert run.returncode == 0, run.stderr
        assert host.events() == TestHostUnitsInstall.BOTH
        given = dict(word.split("=", 1) for word in settings)
        for installer, mv2_expected in (
                ("install.sh", dict.fromkeys(MV2_VARIABLES)),
                ("install-docker.sh", {"ADECWATTS_CONFIG": given.get("ADECWATTS_CONFIG"),
                                       "ADECWATTS_PORT": given.get("ADECWATTS_PORT"),
                                       "MONITORING_ADECWATTS_CONFIG": None})):
            _, environment = host.installer_run_of(installer)
            self.assert_inherited(host, environment)
            assert {name: environment.get(name) for name in MCP39F_VARIABLES} == dict.fromkeys(
                MCP39F_VARIABLES), installer
            assert {name: environment.get(name) for name in MV2_VARIABLES} == mv2_expected, installer
            assert environment.get("DRIVERS") == drivers
        assert [split_command(line) for line in log_commands(host)] == [
            ([f"DRIVERS={drivers}"], ["bash", str(host.install_sh), "--ptp", "host"]),
            (docker_env(host, f"DRIVERS={drivers}", *settings),
             ["bash", str(host.install_docker_sh), "--ptp", "host"])]
        assert_no_mcp39f_setting(run, host, mine)

    @pytest.mark.parametrize("kind", ["set", "empty"])
    @pytest.mark.parametrize(("target", "drivers", "tcp"), CASES, ids=CASE_IDS)
    def test_a_dry_run_names_none_of_them(self, host, target, drivers, tcp, kind):
        host.model(PI4B)
        mine = mcp39f_environment(host, kind)
        answers, settings = TestAdecwattsRuns.answers(host, target, drivers, tcp)
        # The control: the same run, the MCP39F's names left out of setup.sh's
        # environment (the MV2's, if any, kept).
        host.extra.update({name: value for name, value in mine.items()
                           if name not in MCP39F_VARIABLES})
        without = run_setup(host, answers)
        assert without.returncode == 0, without.stderr
        host.extra.update(mine)
        run = run_setup(host, answers)
        assert run.returncode == 0, run.stderr
        assert printed_command(run.stdout)[0] == TestAdecwattsRuns.expected_env(
            host, target, drivers, tcp, settings)
        (shown,) = screens_named(run, "summary")
        assert MCP39F_SETTING.search(no_unset(shown["text"])) is None, shown["text"]
        assert_no_mcp39f_setting(run, host, mine)
        # The driver is offered, not ticked (ADR 0023): the drivers screen's
        # tags and states, in order.
        (offered,) = screens_named(run, "drivers")
        assert offered["items"] == [["ppk2", "ON"], ["picoscope", "OFF"], ["adecwatts", "OFF"],
                                    ["mcp39f", "OFF"]]
        # Its environment is no source: every screen as logged (text, items,
        # their states, descriptions, buttons, initial values) and the output
        # are those of the run without the MCP39F's names, the commands' -u
        # words apart (amendment 4, 4.2: run_setup checks them).
        assert unset_free(run.screens) == unset_free(without.screens)
        assert no_unset(run.stdout) == no_unset(without.stdout)
        assert_nothing_changed(host)

    # Answers as the wizard holds them before its command: Docker (the MV2
    # alone, ppk2, the host's units installed first, its own names) and bare
    # metal (the TCP unit with the MV2 or ppk2, without it, no stack).
    BUILDS = [
        {"TARGET": "docker", "DRIVERS": "adecwatts", "PTP_STACK": "none", **MV2_ANSWERS},
        {"TARGET": "docker", "DRIVERS": "ppk2", "PTP_STACK": "container"},
        {"TARGET": "docker", "DRIVERS": "ppk2,adecwatts", "PTP_STACK": "host",
         "HOST_UNITS_ACTIVE": "0", **MV2_ANSWERS},
        {"TARGET": "docker", "DRIVERS": "ppk2", "PTP_STACK": "ptp-container",
         **TestHostUnitsCommand.NAMES},
        {"TARGET": "bare-metal", "DRIVERS": "adecwatts", "PTP_STACK": "host", "TCP_SERVICE": "1",
         "CONTROL_ADDR": "127.0.0.1:9100", "DATA_ADDR": "127.0.0.1:9101", **MV2_ANSWERS},
        {"TARGET": "bare-metal", "DRIVERS": "ppk2", "PTP_STACK": "host", "TCP_SERVICE": "1",
         "CONTROL_ADDR": "0.0.0.0:9000", "DATA_ADDR": "0.0.0.0:9001"},
        {"TARGET": "bare-metal", "DRIVERS": "ppk2,adecwatts", "PTP_STACK": "none", **MV2_ANSWERS},
    ]
    BUILD_IDS = ["docker-mv2-alone", "docker-ppk2", "docker-host-installed-first",
                 "docker-names-ptp-container", "bare-metal-unit-mv2", "bare-metal-unit-ppk2",
                 "bare-metal-no-unit-no-stack"]

    @pytest.mark.parametrize("kind", ["set", "empty"])
    @pytest.mark.parametrize("answers", BUILDS, ids=BUILD_IDS)
    def test_the_command_summary_and_next_steps_name_none_of_them(self, answers, kind):
        # The same lines as without them, none naming them.
        environment = MCP39F_DECOYS if kind == "set" else dict.fromkeys(MCP39F_VARIABLES, "")
        assigns = "; ".join(f"{name}={shlex.quote(value)}" for name, value in answers.items())
        script = (f"BOARD=cm4; {assigns}; build_command; render_command; echo '|'; "
                  "summary_text; echo '|'; next_steps")
        clean = lines(source(script))
        raw = lines(source(script, environment))
        # Apart from the commands' -u words, which unset them (amendment 4, 4.2).
        for line in command_lines("\n".join(raw)):
            assert_isolated(line, {"PATH": os.environ["PATH"], **environment})
        out = [no_unset(line) for line in raw]
        assert out == clean
        assert out.count("|") == 2 and command_lines("\n".join(out[:out.index("|")])), out
        assert [line for line in out if MCP39F_SETTING.search(line)] == [], out
        assert [value for value in environment.values()
                if value and any(value in line for line in out)] == [], out


# The answers up to the MV2's screens on a board without PPS (no PPS/PTP
# screen): Docker keeping its names, or bare metal with the TCP unit on its
# default endpoints; and those screens' names.
def to_mv2(target: str, *drivers: str) -> list:
    if target == "docker":
        return [yes(), yes(), menu("docker"), checklist(*drivers), no()]
    return [yes(), yes(), menu("bare-metal"), checklist(*drivers), yes(), text("0.0.0.0:9000"),
            text("0.0.0.0:9001")]


TO_MV2_NAMES = {"docker": [*START_NAMES, "names"],
                "bare-metal": [*START_NAMES, "service", "input", "input"]}


def launch_six(host: Host) -> list[str]:
    """The six Docker settings Keep passes on a fresh install (no .env), the launch
    MONITORING_DOCKER_DIR (the host's) differing from install-docker.sh's default
    /opt/monitoring-docker (ADR 0019 amendment 4, 4.3)."""
    return passed_settings(host.docker_dir, DEFAULT_SETTINGS)


def with_six(host: Host, words: list[str]) -> list[str]:
    """``words`` and, when they hold none of the six settings, the launch ones (4.3)."""
    if any(word.startswith("MONITORING_DOCKER_DIR=") for word in words):
        return list(words)
    return [*words, *launch_six(host)]


def host_line(host: Host, env: list[str], cmd: list[str]) -> str:
    """A command line of a run on ``host``, as :func:`shell_line` renders it: an
    install-docker.sh command without a deployment directory gets the launch six
    after ``env`` (4.3), in the Change screens' order; the ``-u`` names those of
    the host's launch environment the command does not assign (4.2)."""
    if cmd[1].endswith("/install-docker.sh") and not any(
            word.startswith("MONITORING_DOCKER_DIR=") for word in env):
        env = [*env, "MONITORING_IMAGE_NAME=monitoring-service",
               "MONITORING_CONTAINER=monitoring-service", "MONITORING_PROJECT=monitoring",
               f"MONITORING_DOCKER_DIR={host.docker_dir}", "MONITORING_CONTROL_ADDR=0.0.0.0:9000",
               "MONITORING_DATA_ADDR=0.0.0.0:9001"]
    return shell_line(env, cmd, expected_unset(host.env(), env))


def docker_env(host: Host, *words: str) -> list[str]:
    """A Docker command's assignments (sorted): ``words``, the launch six unless they
    hold a deployment directory (:func:`with_six`)."""
    return sorted(with_six(host, list(words)))


def docker_command(host: Host, drivers: str, toml, port: str,
                   stack: str = "none") -> tuple[list[str], list[str]]:
    return (sorted(with_six(host, [f"DRIVERS={drivers}", f"ADECWATTS_CONFIG={toml}",
                                   f"ADECWATTS_PORT={port}"])),
            ["bash", str(host.install_docker_sh), "--ptp", stack])


def bare_command(host: Host, drivers: str, toml, stack: str = "none") -> tuple[list[str], list[str]]:
    """Bare metal with the TCP unit on its default endpoints."""
    return (sorted([f"DRIVERS={drivers}", *(["INSTALL_SERVICES=0"] if stack == "none" else []),
                    "MONITORING_CONTROL_ADDR=0.0.0.0:9000", "MONITORING_DATA_ADDR=0.0.0.0:9001",
                    f"MONITORING_ADECWATTS_CONFIG={toml}"]),
            ["bash", str(host.install_sh), *(["--ptp", stack] if stack != "none" else []),
             "--tcp-service"])


def summary_adecwatts(run: Run, index: int = -1) -> list[str]:
    """The Adecwatts lines of a summary screen (the last by default)."""
    return adecwatts_lines(screens_named(run, "summary")[index]["text"].splitlines())


class TestMv2Screens:
    """The MV2's TOML and port screens (ADR 0021 s7, maintainer), dry runs.

    After the service step, before the groups. The TOML (an inputbox, made
    absolute against the wizard's directory, a readable regular file or
    refused: "Not a readable file:", then asked again): on Docker, or bare
    metal with the TCP unit, with adecwatts. The port (a menu of the CP2102
    by-id links; none: Rescan or Back): on Docker with adecwatts only. An
    answer changes on OK only; Cancel or Esc goes back one step: the TOML to
    the service step's first screen, the port (or no port) to the TOML. A Pi
    4B unless named: no PPS/PTP screen.
    """

    @pytest.mark.parametrize("drivers", ADECWATTS_DRIVERS)
    def test_docker_asks_the_toml_then_the_port(self, host, drivers):
        host.model(PI4B)
        toml = host.toml()
        port = host.serial(LINK_1, "ttyUSB0")
        run = run_setup(host, [*to_mv2("docker", *drivers.split(",")), menu("existing"), text(str(toml)),
                               menu(LINK_1), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["docker"], "mv2_action", "mv2_config", "mv2_port", "summary"]
        (config,) = screens_named(run, "mv2_config")
        assert config["init"] == ""
        (ports,) = screens_named(run, "mv2_port")
        # It says the TOML must name the port so.
        assert "TOML" in ports["text"], ports["text"]
        assert (ports["items"], ports["descriptions"], highlighted(ports)) == (
            [LINK_1], ["(ttyUSB0)"], LINK_1)
        assert printed_command(run.stdout) == docker_command(host, drivers, toml, port)
        assert summary_adecwatts(run) == [f"Adecwatts:    TOML {toml}, port {port}"]
        assert_nothing_changed(host)

    @pytest.mark.parametrize("drivers", ["adecwatts", "ppk2,adecwatts", "picoscope,adecwatts"])
    def test_bare_metal_with_the_tcp_unit_asks_the_toml_only(self, host, drivers):
        # A CP2102 is plugged in: still no port screen (install.sh takes none,
        # the TOML names it).
        host.model(PI4B)
        host.extra["STUB_LDCONFIG"] = LIBPS2000A
        toml = host.toml()
        host.serial(LINK_1, "ttyUSB0")
        run = run_setup(host, [*to_mv2("bare-metal", *drivers.split(",")), menu("existing"), text(str(toml)), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["bare-metal"], "mv2_action", "mv2_config", "summary"]
        (config,) = screens_named(run, "mv2_config")
        assert config["init"] == ""
        assert printed_command(run.stdout) == bare_command(host, drivers, toml)
        assert summary_adecwatts(run) == [f"Adecwatts:    TOML {toml}, read by the TCP service"]
        assert_nothing_changed(host)

    @pytest.mark.parametrize(("target", "drivers", "tcp"), [
        ("bare-metal", "adecwatts", False), ("bare-metal", "ppk2,adecwatts", False),
        ("bare-metal", "ppk2", True), ("bare-metal", "ppk2,picoscope", False),
        ("docker", "ppk2", False), ("docker", "picoscope", False), ("docker", "ppk2,picoscope", False),
    ], ids=["bare-metal-no-unit", "bare-metal-beside-ppk2-no-unit", "bare-metal-unit-ppk2",
            "bare-metal-ppk2-picoscope", "docker-ppk2", "docker-picoscope", "docker-ppk2-picoscope"])
    def test_no_mv2_screen_where_it_does_not_apply(self, host, target, drivers, tcp):
        # A TOML, a CP2102 and the MV2's variables around: none of it asked or passed.
        host.model(PI4B)
        host.extra.update({"STUB_LDCONFIG": LIBPS2000A, **DECOYS})
        host.toml()
        host.serial(LINK_1, "ttyUSB0")
        service = [yes(), text("0.0.0.0:9000"), text("0.0.0.0:9001")] if tcp else [no()]
        run = run_setup(host, [yes(), yes(), menu(target), checklist(*drivers.split(",")),
                               *service, yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "names" if target == "docker" else "service",
                              *(["input", "input"] if tcp else []), "summary"]
        env, _ = printed_command(run.stdout)
        assert not [word for word in env if word.split("=", 1)[0] in MV2_VARIABLES], env
        assert summary_adecwatts(run) == []
        assert_nothing_changed(host)

    def test_the_groups_follow_the_toml_and_esc_on_them_goes_back_to_it(self, host):
        # Back from the groups passes over the port step (bare metal) to the TOML.
        host.model(PI4B)
        host.extra.update(ALICE_LACKS_GPIO)
        toml = host.toml()
        run = run_setup(host, [*to_mv2("bare-metal", "adecwatts"), menu("existing"), text(str(toml)),
                               esc("yesno"),        # groups: Esc
                               menu("existing"), text(str(toml)),     # the TOML again: OK
                               no(),                # groups: No
                               yes()])              # summary: Print
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["bare-metal"], "mv2_action", "mv2_config", "groups", "mv2_action", "mv2_config",
                              "groups", "summary"]
        first, again = screens_named(run, "mv2_config")
        assert (first["init"], again["init"]) == ("", str(toml))
        assert printed_command(run.stdout) == bare_command(host, "adecwatts", toml)
        assert_nothing_changed(host)

    BAD_TOML = ["empty", "missing", "directory", "dangling-link", "leading-dash",
                pytest.param("unreadable", marks=pytest.mark.skipif(
                    os.geteuid() == 0, reason="root reads a file of mode 000"))]

    @staticmethod
    def _bad_toml(host: Host, kind: str) -> str:
        if kind == "empty":
            return ""
        if kind == "leading-dash":
            # Missing, and an option to whiptail unless it follows "--".
            return "-x"
        if kind == "missing":
            return str(host.root / "missing.toml")
        if kind == "directory":
            (host.root / "conf.d").mkdir()
            return str(host.root / "conf.d")
        if kind == "dangling-link":
            (host.root / "gone.toml").symlink_to(host.root / "missing.toml")
            return str(host.root / "gone.toml")
        path = host.toml("unreadable.toml")
        path.chmod(0)
        return str(path)

    @pytest.mark.parametrize("kind", BAD_TOML)
    @pytest.mark.parametrize(("target", "msgbox"), [("docker", "ok"), ("bare-metal", "esc")])
    def test_a_toml_that_is_not_a_readable_file_is_asked_again(self, host, target, kind, msgbox):
        # OK or Esc on the refusal: the inputbox again, holding the value typed.
        host.model(PI4B)
        if msgbox == "esc":
            host.extra["STUB_MSGBOX_STATUS"] = "255"
        bad = self._bad_toml(host, kind)
        toml = host.toml()
        port = host.serial(LINK_1, "ttyUSB0")
        docker = target == "docker"
        run = run_setup(host, [*to_mv2(target, "adecwatts"), menu("existing"), text(bad), text(str(toml)),
                               *([menu(LINK_1)] if docker else []), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES[target], "mv2_action", "mv2_config", "not_readable", "mv2_config",
                              *(["mv2_port"] if docker else []), "summary"]
        (refusal,) = screens_named(run, "not_readable")
        # Exactly "Not a readable file: <value>" (the empty value included).
        assert refusal["text"] == f"{NOT_READABLE} {bad}"
        _, again = screens_named(run, "mv2_config")
        assert again["init"] == bad
        assert printed_command(run.stdout) == (docker_command(host, "adecwatts", toml, port)
                                               if docker else bare_command(host, "adecwatts", toml))
        assert_nothing_changed(host)

    @pytest.mark.parametrize("target", ["docker", "bare-metal"])
    def test_a_relative_toml_is_taken_from_the_wizard_s_directory_not_its_own(self, host, target):
        # The wizard runs from host.root; a TOML beside setup.sh only is not the one meant.
        host.model(PI4B)
        (host.setup_sh.parent / "only-here.toml").write_text("[device]\n")
        toml = host.toml()
        port = host.serial(LINK_1, "ttyUSB0")
        docker = target == "docker"
        run = run_setup(host, [*to_mv2(target, "adecwatts"), menu("existing"), text("only-here.toml"),
                               text(str(toml)), *([menu(LINK_1)] if docker else []), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES[target], "mv2_action", "mv2_config", "not_readable", "mv2_config",
                              *(["mv2_port"] if docker else []), "summary"]
        # The refusal names the value typed, not the path it was looked for at.
        (refusal,) = screens_named(run, "not_readable")
        assert refusal["text"] == f"{NOT_READABLE} only-here.toml"
        _, again = screens_named(run, "mv2_config")
        assert again["init"] == "only-here.toml"
        assert printed_command(run.stdout) == (docker_command(host, "adecwatts", toml, port)
                                               if docker else bare_command(host, "adecwatts", toml))

    @pytest.mark.parametrize("target", ["docker", "bare-metal"])
    def test_a_toml_through_a_symlink_is_passed_as_typed(self, host, target):
        # Absolute: the path given, not where its links lead (the bare-metal
        # service reads that path, so re-pointing the link switches the TOML).
        # Relative through a linked directory: made absolute, links kept.
        host.model(PI4B)
        real = host.toml("benches/a.toml")
        (host.root / "mv2.toml").symlink_to(real)
        (host.root / "current").symlink_to(host.root / "benches")
        port = host.serial(LINK_1, "ttyUSB0")
        docker = target == "docker"
        port_answer = [menu(LINK_1)] if docker else []
        run = run_setup(host, [*to_mv2(target, "adecwatts"), menu("existing"), text(str(host.root / "mv2.toml")),
                               *port_answer,
                               no(),                                   # summary: Back
                               *([cancel("menu")] if docker else []),  # port: back to the TOML
                               menu("existing"), text("current/a.toml"), *port_answer, yes()])
        assert run.returncode == 0, run.stderr
        first, last = screens_named(run, "summary")
        for summary_screen, toml in ((first, host.root / "mv2.toml"),
                                     (last, host.root.resolve() / "current" / "a.toml")):
            expected = (f"TOML {toml}, port {port}" if docker
                        else f"TOML {toml}, read by the TCP service")
            assert adecwatts_lines(summary_screen["text"].splitlines()) == [
                f"Adecwatts:    {expected}"]
        assert printed_command(run.stdout) == (
            docker_command(host, "adecwatts", host.root.resolve() / "current" / "a.toml", port)
            if docker else bare_command(host, "adecwatts", host.root.resolve() / "current" / "a.toml"))

    @pytest.mark.parametrize("target", ["docker", "bare-metal"])
    def test_a_relative_toml_is_made_absolute_against_the_wizard_s_directory(self, host, target):
        # The installers change directory. Back from the summary, the TOML
        # screen holds the answer: that absolute path.
        host.model(PI4B)
        host.toml("mv2/bench.toml")
        absolute = str(host.root.resolve() / "mv2" / "bench.toml")
        port = host.serial(LINK_1, "ttyUSB0")
        docker = target == "docker"
        run = run_setup(host, [
            *to_mv2(target, "adecwatts"), menu("existing"), text("mv2/bench.toml"),
            *([menu(LINK_1)] if docker else []),
            no(),                                     # summary: Back
            *([cancel("menu")] if docker else []),    # Docker's port: back to the TOML
            menu("existing"), text(absolute), *([menu(LINK_1)] if docker else []), yes()])
        assert run.returncode == 0, run.stderr
        port_names = ["mv2_port"] if docker else []
        assert names(run) == [*TO_MV2_NAMES[target], "mv2_action", "mv2_config", *port_names, "summary",
                              *port_names, "mv2_action", "mv2_config", *port_names, "summary"]
        first_summary = screens_named(run, "summary")[0]
        command = (docker_command(host, "adecwatts", absolute, port) if docker
                   else bare_command(host, "adecwatts", absolute))
        assert printed_command(run.stdout) == command
        assert f"TOML {absolute}," in first_summary["text"]
        _, again = screens_named(run, "mv2_config")
        assert again["init"] == absolute

    @pytest.mark.parametrize("target", ["docker", "bare-metal"])
    def test_a_toml_path_with_spaces_stays_one_word(self, host, target):
        host.model(PI4B)
        toml = host.toml("my mv2/bench toml.toml")
        port = host.serial(LINK_1, "ttyUSB0")
        docker = target == "docker"
        run = run_setup(host, [*to_mv2(target, "adecwatts"), menu("existing"), text(str(toml)),
                               *([menu(LINK_1)] if docker else []), yes()])
        assert run.returncode == 0, run.stderr
        assert printed_command(run.stdout) == (docker_command(host, "adecwatts", toml, port)
                                               if docker else bare_command(host, "adecwatts", toml))

    @pytest.mark.parametrize("back", [cancel("inputbox"), esc("inputbox")], ids=["cancel", "esc"])
    @pytest.mark.parametrize("target", ["docker", "bare-metal"])
    def test_cancel_or_esc_on_the_toml_goes_back_to_the_service_step(self, host, target, back):
        # The service step's first screen: Docker's Change/Keep, or the TCP
        # unit's question; nothing answered on the TOML.
        host.model(PI4B)
        toml = host.toml()
        port = host.serial(LINK_1, "ttyUSB0")
        docker = target == "docker"
        service = TO_MV2_NAMES[target][len(START_NAMES):]
        run = run_setup(host, [*to_mv2(target, "adecwatts"), menu("existing"), back,
                               *to_mv2(target, "adecwatts")[len(START_NAMES) - 1:],
                               menu("existing"), text(str(toml)), *([menu(LINK_1)] if docker else []), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES[target], "mv2_action", "mv2_config", *service, "mv2_action", "mv2_config",
                              *(["mv2_port"] if docker else []), "summary"]
        first, again = screens_named(run, "mv2_config")
        assert (first["init"], again["init"]) == ("", "")
        step = "names" if docker else "service"
        before, after = screens_named(run, step)
        assert after["text"] == before["text"]
        assert printed_command(run.stdout) == (docker_command(host, "adecwatts", toml, port)
                                               if docker else bare_command(host, "adecwatts", toml))
        assert_nothing_changed(host)

    @pytest.mark.parametrize("back", [cancel("inputbox"), esc("inputbox")], ids=["cancel", "esc"])
    @pytest.mark.parametrize("target", ["docker", "bare-metal"])
    def test_cancel_or_esc_on_the_toml_keeps_the_earlier_one(self, host, target, back):
        # TOML answered, Back from the summary to it (Docker through its port
        # screen), then Cancel or Esc: back at the TOML it still holds that one.
        # Docker: the port answered (LINK_2, not the first) is kept too, the
        # port menu focusing it when it comes back.
        host.model(PI4B)
        toml = host.toml()
        host.serial(LINK_1, "ttyUSB0")
        port = host.serial(LINK_2, "ttyUSB1")
        docker = target == "docker"
        run = run_setup(host, [
            *to_mv2(target, "adecwatts"), menu("existing"), text(str(toml)), *([menu(LINK_2)] if docker else []),
            no(),                                       # summary: Back
            *([cancel("menu")] if docker else []),      # port: back to the TOML
            menu("existing"), back,                     # TOML: Cancel or Esc
            *to_mv2(target, "adecwatts")[len(START_NAMES) - 1:],   # the service step again
            menu("existing"), text(str(toml)), *([enter_menu()] if docker else []), yes()])
        assert run.returncode == 0, run.stderr
        _, backed, again = screens_named(run, "mv2_config")
        assert (backed["init"], again["init"]) == (str(toml), str(toml))
        if docker:
            *_, last = screens_named(run, "mv2_port")
            assert highlighted(last) == LINK_2
        assert printed_command(run.stdout) == (docker_command(host, "adecwatts", toml, port)
                                               if docker else bare_command(host, "adecwatts", toml))
        assert_nothing_changed(host)

    def test_the_port_menu_offers_the_cp2102_links_by_name(self, host):
        # Made out of name order, beside other chips, a PPK2 (cdc-acm), a
        # CP2102's IDs a level too close to a cdc-acm tty, a dangling CP2102
        # link and one without its sysfs entry: the three CP2102s that
        # resolve (one whose name does not say so), by name, the first
        # highlighted; the third chosen.
        host.model(PI4B)
        toml = host.toml()
        host.serial(LINK_2, "ttyUSB1")
        host.serial(LINK_1, "ttyUSB0")
        for i, (name, ids) in enumerate(OTHER_CHIPS.items()):
            host.serial(f"usb-{name}-if00-port0", f"ttyUSB{i + 2}", ids)
        host.serial(PPK2_LINK, "ttyACM0", ("1915", "c00a"), acm=True)
        host.serial(cp2102_link("0005"), "ttyACM1", CP2102_IDS, acm=True)
        host.serial(MAKER_LINK, "ttyUSB7")
        host.serial(LINK_3, "ttyUSB8", node=False)
        host.serial(cp2102_link("0004"), "ttyUSB9", sysfs=False)
        run = run_setup(host, [*to_mv2("docker", "adecwatts"), menu("existing"), text(str(toml)), menu(LINK_2),
                               yes()])
        assert run.returncode == 0, run.stderr
        (ports,) = screens_named(run, "mv2_port")
        assert (ports["items"], ports["descriptions"], highlighted(ports)) == (
            [MAKER_LINK, LINK_1, LINK_2], ["(ttyUSB7)", "(ttyUSB0)", "(ttyUSB1)"], MAKER_LINK)
        assert printed_command(run.stdout) == docker_command(host, "adecwatts", toml,
                                                             host.port(LINK_2))
        assert_nothing_changed(host)

    @pytest.mark.parametrize("back", [cancel("menu"), esc("menu")], ids=["cancel", "esc"])
    def test_cancel_or_esc_on_the_port_goes_back_to_the_toml_and_keeps_the_port(self, host, back):
        host.model(PI4B)
        toml = host.toml()
        host.serial(LINK_1, "ttyUSB0")
        host.serial(LINK_2, "ttyUSB1")
        run = run_setup(host, [*to_mv2("docker", "adecwatts"), menu("existing"), text(str(toml)), menu(LINK_2),
                               no(),                # summary: Back, to the port
                               back,                # port: Cancel or Esc, to the TOML
                               menu("existing"), text(str(toml)),     # TOML: OK
                               enter_menu(),        # port: Enter on what it highlights
                               yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["docker"], "mv2_action", "mv2_config", "mv2_port", "summary",
                              "mv2_port", "mv2_action", "mv2_config", "mv2_port", "summary"]
        first, backed, last = screens_named(run, "mv2_port")
        # The earlier answer focused, while it is still offered.
        assert [highlighted(screen) for screen in (first, backed, last)] == [LINK_1, LINK_2, LINK_2]
        _, again = screens_named(run, "mv2_config")
        assert again["init"] == str(toml)
        assert printed_command(run.stdout) == docker_command(host, "adecwatts", toml,
                                                             host.port(LINK_2))
        assert_nothing_changed(host)

    def test_a_port_unplugged_is_no_longer_offered_nor_focused(self, host):
        host.model(PI4B)
        toml = host.toml()
        host.serial(LINK_1, "ttyUSB0")
        host.serial(LINK_2, "ttyUSB1")
        run = run_setup(host, [*to_mv2("docker", "adecwatts"), menu("existing"), text(str(toml)), menu(LINK_2),
                               no(),                                        # summary: Back
                               hooked(cancel("menu"), host.unplug(LINK_2)),  # port: Cancel; unplugged
                               menu("existing"), text(str(toml)), enter_menu(), yes()])
        assert run.returncode == 0, run.stderr
        *_, last = screens_named(run, "mv2_port")
        assert (last["items"], highlighted(last)) == ([LINK_1], LINK_1)
        assert printed_command(run.stdout) == docker_command(host, "adecwatts", toml,
                                                             host.port(LINK_1))

    NO_CP2102 = {
        "no-by-id-directory": [],
        "empty-by-id-directory": None,
        "other-chips-only": [("usb-ch340-if00-port0", "ttyUSB3", OTHER_CHIPS["ch340"], {}),
                             (PPK2_LINK, "ttyACM0", ("1915", "c00a"), {"acm": True}),
                             (LINK_3, "ttyUSB9", CP2102_IDS, {"node": False})],
    }

    def _no_cp2102(self, host: Host, ports: str) -> None:
        if self.NO_CP2102[ports] is None:
            (Path(host.probes["DEV_ROOT"]) / "serial" / "by-id").mkdir(parents=True)
        for name, tty, ids, options in self.NO_CP2102[ports] or []:
            host.serial(name, tty, ids, **options)

    @pytest.mark.parametrize("answer", ["back", "esc"])
    @pytest.mark.parametrize("ports", list(NO_CP2102))
    def test_without_a_cp2102_back_or_esc_returns_to_the_toml(self, host, ports, answer):
        host.model(PI4B)
        self._no_cp2102(host, ports)
        toml = host.toml()
        run = run_setup(host, [*to_mv2("docker", "adecwatts"), menu("existing"), text(str(toml)),
                               no() if answer == "back" else esc("yesno"),   # no port: Back or Esc
                               menu("existing"), text(str(toml)),                              # the TOML again
                               hooked(yes(), host.plug(LINK_1, "ttyUSB0")),  # Rescan, one plugged in
                               menu(LINK_1), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["docker"], "mv2_action", "mv2_config", "no_port", "mv2_action", "mv2_config",
                              "no_port", "mv2_port", "summary"]
        first, _ = screens_named(run, "no_port")
        # Rescan focused.
        assert first["defaultno"] is False
        _, again = screens_named(run, "mv2_config")
        assert again["init"] == str(toml)
        (ports_screen,) = screens_named(run, "mv2_port")
        assert (ports_screen["items"], ports_screen["descriptions"]) == ([LINK_1], ["(ttyUSB0)"])
        assert printed_command(run.stdout) == docker_command(host, "adecwatts", toml,
                                                             host.port(LINK_1))
        assert_nothing_changed(host)

    def test_rescan_asks_again_until_a_cp2102_is_plugged_in(self, host):
        host.model(PI4B)
        toml = host.toml()
        run = run_setup(host, [*to_mv2("docker", "adecwatts"), menu("existing"), text(str(toml)),
                               yes(),                                        # Rescan: still none
                               hooked(yes(), host.plug(LINK_2, "ttyUSB1")),  # Rescan, one plugged in
                               menu(LINK_2), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["docker"], "mv2_action", "mv2_config", "no_port", "no_port",
                              "mv2_port", "summary"]
        assert printed_command(run.stdout) == docker_command(host, "adecwatts", toml,
                                                             host.port(LINK_2))

    @pytest.mark.parametrize("back", [no(), esc("yesno")], ids=["back", "esc"])
    def test_a_port_lost_then_found_again_stays_the_answer(self, host, back):
        # LINK_2 chosen; both unplugged on the way back; the no-port screen's
        # Back or Esc, and Rescan, change no answer: once both are back, LINK_2
        # is focused.
        host.model(PI4B)
        toml = host.toml()
        host.serial(LINK_1, "ttyUSB0")
        host.serial(LINK_2, "ttyUSB1")
        unplug = ["rm", host.port(LINK_1), host.port(LINK_2)]
        replug = ["sh", "-c", f"ln -s ../../ttyUSB0 {shlex.quote(host.port(LINK_1))} && "
                              f"ln -s ../../ttyUSB1 {shlex.quote(host.port(LINK_2))}"]
        run = run_setup(host, [*to_mv2("docker", "adecwatts"), menu("existing"), text(str(toml)), menu(LINK_2),
                               no(),                            # summary: Back
                               hooked(cancel("menu"), unplug),  # port: Cancel; both unplugged
                               menu("existing"), text(str(toml)),                 # TOML: OK
                               back,                            # no port: Back or Esc
                               menu("existing"), text(str(toml)),                 # TOML: OK
                               yes(),                           # no port: Rescan, still none
                               hooked(yes(), replug),           # Rescan, both back
                               enter_menu(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["docker"], "mv2_action", "mv2_config", "mv2_port", "summary",
                              "mv2_port", "mv2_action", "mv2_config", "no_port", "mv2_action", "mv2_config", "no_port",
                              "no_port", "mv2_port", "summary"]
        *_, last = screens_named(run, "mv2_port")
        assert (last["items"], highlighted(last)) == ([LINK_1, LINK_2], LINK_2)
        assert printed_command(run.stdout) == docker_command(host, "adecwatts", toml,
                                                             host.port(LINK_2))

    @pytest.mark.parametrize("first", [["adecwatts"], ["ppk2", "adecwatts"]],
                             ids=["alone", "beside-ppk2"])
    def test_unticking_adecwatts_drops_the_toml_and_the_port(self, host, first):
        host.model(PI4B)
        toml = host.toml()
        host.serial(LINK_1, "ttyUSB0")
        run = run_setup(host, [*to_mv2("docker", *first), menu("existing"), text(str(toml)), menu(LINK_1),
                               no(),                # summary: Back
                               esc("menu"),         # port: back to the TOML
                               menu("existing"), esc("inputbox"),  # TOML: back to the names
                               esc("yesno"),        # names: back to the drivers
                               checklist("ppk2"),   # adecwatts unticked
                               no(),                # names: Keep
                               yes()])              # summary: Print
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["docker"], "mv2_action", "mv2_config", "mv2_port", "summary",
                              "mv2_port", "mv2_action", "mv2_config", "names", "drivers", "names", "summary"]
        assert printed_command(run.stdout) == (
            docker_env(host, "DRIVERS=ppk2"), ["bash", str(host.install_docker_sh), "--ptp", "none"])
        assert summary_adecwatts(run) == []
        assert str(toml) not in screens_named(run, "summary")[-1]["text"]

    def test_no_to_the_tcp_unit_after_yes_drops_the_toml(self, host):
        host.model(PI4B)
        toml = host.toml()
        run = run_setup(host, [*to_mv2("bare-metal", "adecwatts"), menu("existing"), text(str(toml)),
                               no(),                # summary: Back, to the TOML
                               menu("existing"), esc("inputbox"),  # TOML: back to the service question
                               no(),                # TCP unit: No
                               yes()])              # summary: Print
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["bare-metal"], "mv2_action", "mv2_config", "summary", "mv2_action", "mv2_config",
                              "service", "summary"]
        assert printed_command(run.stdout) == (
            ["DRIVERS=adecwatts", "INSTALL_SERVICES=0"], ["bash", str(host.install_sh)])
        assert summary_adecwatts(run) == []
        assert str(toml) not in screens_named(run, "summary")[-1]["text"]

    def test_docker_then_bare_metal_passes_the_service_s_toml_only(self, host):
        # The port answered on Docker is not passed to install.sh; the TOML
        # screen holds the earlier answer.
        host.model(PI4B)
        toml = host.toml()
        port = host.serial(LINK_1, "ttyUSB0")
        run = run_setup(host, [*to_mv2("docker", "adecwatts"), menu("existing"), text(str(toml)), menu(LINK_1),
                               no(), esc("menu"), menu("existing"), esc("inputbox"), esc("yesno"),  # to the drivers
                               esc("checklist"),                                  # to the target
                               menu("bare-metal"), checklist("adecwatts"),
                               yes(), text("0.0.0.0:9000"), text("0.0.0.0:9001"),
                               menu("existing"), text(str(toml)), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["docker"], "mv2_action", "mv2_config", "mv2_port", "summary",
                              "mv2_port", "mv2_action", "mv2_config", "names", "drivers", "target", "drivers",
                              "service", "input", "input", "mv2_action", "mv2_config", "summary"]
        *_, last = screens_named(run, "mv2_config")
        assert last["init"] == str(toml)
        assert printed_command(run.stdout) == bare_command(host, "adecwatts", toml)
        assert summary_adecwatts(run) == [f"Adecwatts:    TOML {toml}, read by the TCP service"]
        assert port not in screens_named(run, "summary")[-1]["text"]

    def test_bare_metal_then_docker_passes_install_docker_sh_s_settings_only(self, host):
        # TCP_SERVICE=1 is left from the bare-metal screens (Esc changed no
        # answer): Docker's command still has no MONITORING_ADECWATTS_CONFIG.
        host.model(PI4B)
        toml = host.toml()
        port = host.serial(LINK_1, "ttyUSB0")
        run = run_setup(host, [*to_mv2("bare-metal", "adecwatts"), menu("existing"), text(str(toml)),
                               no(),                # summary: Back, to the TOML
                               menu("existing"), esc("inputbox"),  # TOML: back to the service question
                               esc("yesno"),        # service: back to the drivers
                               esc("checklist"),    # drivers: back to the target
                               menu("docker"), checklist("adecwatts"),
                               no(),                # names: Keep
                               menu("existing"), text(str(toml)), menu(LINK_1), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["bare-metal"], "mv2_action", "mv2_config", "summary", "mv2_action", "mv2_config",
                              "service", "drivers", "target", "drivers", "names", "mv2_action", "mv2_config",
                              "mv2_port", "summary"]
        *_, last = screens_named(run, "mv2_config")
        assert last["init"] == str(toml)
        assert printed_command(run.stdout) == docker_command(host, "adecwatts", toml, port)

    @pytest.mark.parametrize("target", ["docker", "bare-metal"])
    def test_the_environment_neither_prefills_nor_reaches_the_command(self, host, target):
        # Readable TOMLs and an offered port named by setup.sh's environment:
        # the TOML screen starts empty, the port menu on its first item.
        host.model(PI4B)
        decoy_toml, decoy_service = host.toml("decoy/env.toml"), host.toml("decoy/service.toml")
        toml = host.toml()
        port = host.serial(LINK_1, "ttyUSB0")
        decoy_port = host.serial(LINK_2, "ttyUSB1")
        host.extra.update({"ADECWATTS_CONFIG": str(decoy_toml), "ADECWATTS_PORT": decoy_port,
                           "MONITORING_ADECWATTS_CONFIG": str(decoy_service)})
        docker = target == "docker"
        run = run_setup(host, [*to_mv2(target, "adecwatts"), menu("existing"), text(str(toml)),
                               *([enter_menu()] if docker else []), yes()])
        assert run.returncode == 0, run.stderr
        (config,) = screens_named(run, "mv2_config")
        assert config["init"] == ""
        if docker:
            (ports,) = screens_named(run, "mv2_port")
            assert highlighted(ports) == LINK_1
        assert printed_command(run.stdout) == (docker_command(host, "adecwatts", toml, port)
                                               if docker else bare_command(host, "adecwatts", toml))
        shown = screens_named(run, "summary")[0]["text"]
        assert not [value for value in (str(decoy_toml), str(decoy_service), decoy_port)
                    if value in shown], shown

    @pytest.mark.parametrize("target", ["docker", "bare-metal"])
    def test_a_dry_run_as_root_asks_them_and_changes_nothing(self, host, target):
        host.model(PI4B)
        toml = host.toml()
        port = host.serial(LINK_1, "ttyUSB0")
        docker = target == "docker"
        run = run_setup(host, [*to_mv2(target, "adecwatts"), menu("existing"), text(str(toml)),
                               *([menu(LINK_1)] if docker else []), yes()],
                        "--dry-run", as_root=True)
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES[target], "mv2_action", "mv2_config",
                              *(["mv2_port"] if docker else []), "summary"]
        assert (run.screens[-1]["yes"], run.screens[-1]["no"]) == ("Print", "Back")
        assert printed_command(run.stdout) == (docker_command(host, "adecwatts", toml, port)
                                               if docker else bare_command(host, "adecwatts", toml))
        assert_nothing_changed(host)

    @pytest.mark.parametrize("target", ["docker", "bare-metal"])
    def test_a_dry_run_without_curl_asks_them_and_installs_nothing(self, host, target,
                                                                    tools_without_curl):
        host.model(PI4B)
        host.without_curl(tools_without_curl)
        toml = host.toml()
        port = host.serial(LINK_1, "ttyUSB0")
        docker = target == "docker"
        run = run_setup(host, [*to_mv2(target, "adecwatts"), menu("existing"), text(str(toml)),
                               *([menu(LINK_1)] if docker else []), yes()],
                        "--dry-run", as_root=True)
        assert run.returncode == 0, run.stderr
        assert printed_command(run.stdout) == (docker_command(host, "adecwatts", toml, port)
                                               if docker else bare_command(host, "adecwatts", toml))
        assert_nothing_changed(host)

    @pytest.mark.parametrize("drivers", ["adecwatts", "ppk2,adecwatts"])
    @pytest.mark.parametrize("model", [CM4, None], ids=["cm4", "pc"])
    def test_the_docker_command_is_accepted_by_install_docker_sh(self, host, model, drivers):
        # Up to its first change, the port a CP2102 link to a character device.
        # A CM4 (units inactive): Enter on the PPS/PTP menu (none for the MV2
        # alone, host offered but never the fallback, maintainer;
        # else container); a PC: no such screen, none.
        host.model(model)
        mv2, settings = mv2_on(host)
        ptp = [enter_menu()] if model == CM4 else []
        stack = "container" if model == CM4 and drivers != "adecwatts" else MV2_ALONE_NEW_DEFAULT
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist(*drivers.split(",")), *ptp,
                               no(), *mv2, yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, *(["ptp"] if ptp else []), "names", "mv2_action", "mv2_config",
                              "mv2_port", "summary"]
        env, cmd = docker_env(host, f"DRIVERS={drivers}", *settings), [
            "bash", str(host.install_docker_sh), "--ptp", stack]
        assert printed_commands(run.stdout) == [(env, cmd)]
        checks = install_docker_checks(host, env, cmd[2:])
        assert checks.returncode == 0, checks.stderr
        assert checks.stdout.splitlines()[-1] == f"accepted --ptp {stack}"
        # The control: without the port, refused.
        refused = install_docker_checks(
            host, [word for word in env if not word.startswith("ADECWATTS_PORT=")], cmd[2:])
        assert refused.returncode == 1
        # The marker line, not the word: the test's directory name may hold it.
        assert not [line for line in refused.stdout.splitlines() if line.startswith("accepted")], (
            refused.stdout)
        assert not host.docker_dir.exists()

    @pytest.mark.parametrize("drivers", ["adecwatts", "ppk2,adecwatts"])
    @pytest.mark.parametrize("model", [CM4, None], ids=["cm4", "pc"])
    def test_the_bare_metal_command_is_accepted_by_install_sh(self, host, model, drivers):
        # Up to its first change; a space in the TOML's path. A CM4: the host
        # stack; a PC: none.
        host.model(model)
        toml = host.toml("my mv2/bench.toml")
        ptp = [menu("host")] if model == CM4 else []
        stack = "host" if model == CM4 else "none"
        run = run_setup(host, [yes(), yes(), menu("bare-metal"), checklist(*drivers.split(",")),
                               *ptp, yes(), text("0.0.0.0:9000"), text("0.0.0.0:9001"),
                               menu("existing"), text(str(toml)), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, *(["ptp"] if ptp else []), "service", "input", "input",
                              "mv2_action", "mv2_config", "summary"]
        env, cmd = printed_command(run.stdout)
        assert (env, cmd) == bare_command(host, drivers, toml, stack)
        checks = install_sh_checks(host, env, cmd[2:])
        assert checks.returncode == 0, checks.stderr
        assert checks.stdout.splitlines()[-1] == "accepted"
        # The control: install.sh does check the TOML, refusing a missing one.
        missing = [f"MONITORING_ADECWATTS_CONFIG={host.root / 'missing.toml'}"
                   if word.startswith("MONITORING_ADECWATTS_CONFIG=") else word for word in env]
        refused = install_sh_checks(host, missing, cmd[2:])
        assert refused.returncode == 1, refused.stdout
        # The marker line, not the word: the test's directory name may hold it.
        assert not [line for line in refused.stdout.splitlines() if line.startswith("accepted")], (
            refused.stdout)
        assert "MONITORING_ADECWATTS_CONFIG" in refused.stderr

    @pytest.mark.parametrize("msgbox", ["ok", "esc"])
    def test_a_toml_install_sh_would_refuse_is_asked_again_on_bare_metal(self, host, msgbox):
        # install.sh refuses a backslash in MONITORING_ADECWATTS_CONFIG (the
        # EnvironmentFile syntax would alter it): the wizard must not offer a
        # command it refuses after the summary. Refused on the screen (a
        # msgbox naming the value), OK or Esc on it: the TOML asked again
        # holding it.
        host.model(PI4B)
        if msgbox == "esc":
            host.extra["STUB_MSGBOX_STATUS"] = "255"
        odd = host.toml("mv2\\bench.toml")
        toml = host.toml()
        run = run_setup(host, [*to_mv2("bare-metal", "adecwatts"), menu("existing"), text(str(odd)), text(str(toml)),
                               yes()])
        assert run.returncode == 0, run.stderr
        prefix = [*TO_MV2_NAMES["bare-metal"], "mv2_action", "mv2_config"]
        assert names(run)[:len(prefix)] == prefix
        assert run.screens[len(prefix)]["kind"] == "msgbox", names(run)
        assert str(odd) in run.screens[len(prefix)]["text"], run.screens[len(prefix)]["text"]
        # It names the file that would alter it: the environment file of
        # install.sh's TCP unit, the whole name.
        assert re.search(r"(?<![\w./-])/etc/default/monitoring-service(?![\w/-])",
                         run.screens[len(prefix)]["text"]), run.screens[len(prefix)]["text"]
        assert names(run)[len(prefix) + 1:] == ["mv2_config", "summary"]
        _, again = screens_named(run, "mv2_config")
        assert again["init"] == str(odd)
        env, cmd = printed_command(run.stdout)
        assert (env, cmd) == bare_command(host, "adecwatts", toml)
        checks = install_sh_checks(host, env, cmd[2:])
        assert checks.returncode == 0, checks.stderr
        # The control: install.sh does refuse that TOML.
        refused = install_sh_checks(host, [f"MONITORING_ADECWATTS_CONFIG={odd}"
                                           if word.startswith("MONITORING_ADECWATTS_CONFIG=")
                                           else word for word in env], cmd[2:])
        assert refused.returncode == 1, refused.stdout
        # The marker line, not the word: the test's directory name may hold it.
        assert not [line for line in refused.stdout.splitlines() if line.startswith("accepted")], (
            refused.stdout)
        assert "MONITORING_ADECWATTS_CONFIG" in refused.stderr

    @pytest.mark.parametrize("model", [CM4, None], ids=["cm4", "pc"])
    def test_docker_takes_a_toml_with_a_backslash(self, host, model):
        # Bare metal's refusal only: install-docker.sh copies the TOML, its
        # path goes into no environment file, and it accepts it.
        # A CM4: Enter on the PPS/PTP menu, none for the MV2 alone (host
        # offered, never the fallback: maintainer).
        host.model(model)
        odd = host.toml("mv2\\bench.toml")
        port = host.serial(LINK_1, target="/dev/null")
        ptp = [enter_menu()] if model == CM4 else []
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("adecwatts"), *ptp, no(),
                               menu("existing"), text(str(odd)), menu(LINK_1), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, *(["ptp"] if ptp else []), "names", "mv2_action", "mv2_config",
                              "mv2_port", "summary"]
        env, cmd = printed_command(run.stdout)
        assert (env, cmd) == docker_command(host, "adecwatts", odd, port, MV2_ALONE_NEW_DEFAULT)
        assert_nothing_changed(host)
        checks = install_docker_checks(host, env, cmd[2:])
        assert checks.returncode == 0, checks.stderr
        assert checks.stdout.splitlines()[-1] == "accepted --ptp none"
        assert not host.docker_dir.exists()


class TestInstallerFollowupScreens:
    """The wizard follow-ups F01-F05 (ADR 0019), entirely on isolated fake hosts."""

    def test_welcome_names_all_devices_and_scopes_pps_to_supported_hosts(self, host):
        run = run_setup(host, [yes(), yes(), menu("bare-metal"), checklist("ppk2"),
                               menu("host"), no(), yes()])
        assert run.returncode == 0, run.stderr
        welcome = screens_named(run, "welcome")[0]["text"]
        for device in ("PPK2", "PicoScope", "Adecwatts MV2", "MCP39F511N"):
            assert device in welcome
        assert "PPS/PTP timestamps are available on supported hosts." in welcome.splitlines()
        assert_nothing_changed(host)

    @pytest.mark.parametrize("model", [PI4B, PI5, None], ids=["pi4", "pi5", "pc"])
    def test_unavailable_pps_line_has_one_separator_and_reason(self, host, model):
        host.model(model)
        run = run_setup(host, [yes(), yes(), menu("bare-metal"), checklist("ppk2"), no(), yes()])
        assert run.returncode == 0, run.stderr
        report = screens_named(run, "hardware")[0]["text"]
        (line,) = [line for line in report.splitlines() if line.startswith("PPS/PTP:")]
        assert line.count(":") == 1, line
        assert re.fullmatch(r"PPS/PTP: +unavailable \(.+\)\.", line), line
        assert ("sync_out" if model else "GPIO") in line
        assert_nothing_changed(host)

    @staticmethod
    def service_answers(target, control, data):
        if target == "bare-metal":
            return [yes(), text(control), text(data)]
        return [yes(), text("test-image"), text("test-container"), text("test-project"),
                text("/srv/test-monitoring"), text(control), text(data)]

    @pytest.mark.parametrize("target", ["bare-metal", "docker"])
    @pytest.mark.parametrize("independent", [False, True], ids=["inherited", "independent"])
    def test_data_ip_inherits_control_and_independent_ip_survives_back(self, host, target,
                                                                      independent):
        first_data = "192.0.2.55:9201" if independent else "192.0.2.10:9201"
        last_data = first_data if independent else "192.0.2.20:9201"
        stack = "host" if target == "bare-metal" else "container"
        run = run_setup(host, [yes(), yes(), menu(target), checklist("ppk2"), menu(stack),
                               *self.service_answers(target, "192.0.2.10:9200", first_data),
                               no(),
                               *self.service_answers(target, "192.0.2.20:9200", last_data),
                               yes()])
        assert run.returncode == 0, run.stderr
        inputs = screens_named(run, "input")
        data_inputs = [screen for screen in inputs if "data" in screen["text"].lower()]
        assert [screen["init"] for screen in data_inputs] == ["192.0.2.10:9001", last_data]
        env, _ = printed_command(run.stdout)
        assert "MONITORING_CONTROL_ADDR=192.0.2.20:9200" in env
        assert f"MONITORING_DATA_ADDR={last_data}" in env
        summary_text = screens_named(run, "summary")[-1]["text"]
        assert "192.0.2.20:9200" in summary_text and last_data in summary_text
        assert_nothing_changed(host)

    @pytest.mark.parametrize("target", ["bare-metal", "docker"])
    @pytest.mark.parametrize("back", [cancel("inputbox"), esc("inputbox")], ids=["cancel", "esc"])
    def test_data_input_back_keeps_independent_ip_on_next_control_edit(self, host, target, back):
        stack = "host" if target == "bare-metal" else "container"
        partial = self.service_answers(target, "192.0.2.20:9200", "unused")[:-1]
        run = run_setup(host, [yes(), yes(), menu(target), checklist("ppk2"), menu(stack),
                               *self.service_answers(target, "192.0.2.10:9200", "192.0.2.55:9201"),
                               no(), *partial, back, menu(stack),
                               *self.service_answers(target, "192.0.2.30:9200", "192.0.2.55:9201"),
                               yes()])
        assert run.returncode == 0, run.stderr
        data = [screen for screen in screens_named(run, "input")
                if "data" in screen["text"].lower()]
        assert [screen["init"] for screen in data] == ["192.0.2.10:9001", "192.0.2.55:9201",
                                                     "192.0.2.55:9201"]
        assert "MONITORING_DATA_ADDR=192.0.2.55:9201" in printed_command(run.stdout)[0]
        assert_nothing_changed(host)

    def test_docker_settings_are_six_exact_bullets_and_keep_uses_them(self, host):
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("container"),
                               *self.service_answers("docker", "192.0.2.10:9200", "192.0.2.55:9201"),
                               no(), no(), yes()])
        before, changed = screens_named(run, "names")
        labels = ["Image", "Container", "Compose project", "Deployment directory", "Control endpoint",
                  "Data endpoint"]
        defaults = ["monitoring-service", "monitoring-service", "monitoring", str(host.docker_dir),
                    "0.0.0.0:9000", "0.0.0.0:9001"]
        custom = ["test-image", "test-container", "test-project", "/srv/test-monitoring",
                  "192.0.2.10:9200", "192.0.2.55:9201"]
        for screen, values in ((before, defaults), (changed, custom)):
            assert [line for line in screen["text"].splitlines() if line.startswith("- ")] == [
                f"- {label}: {value}" for label, value in zip(labels, values, strict=True)]
        assert printed_command(run.stdout)[0] == sorted([
            "DRIVERS=ppk2", "MONITORING_IMAGE_NAME=test-image", "MONITORING_CONTAINER=test-container",
            "MONITORING_PROJECT=test-project", "MONITORING_DOCKER_DIR=/srv/test-monitoring",
            "MONITORING_CONTROL_ADDR=192.0.2.10:9200", "MONITORING_DATA_ADDR=192.0.2.55:9201"])
        assert_nothing_changed(host)

    @pytest.mark.parametrize("target", ["bare-metal", "docker"])
    @pytest.mark.parametrize("control", ["control.example:9200", "[2001:db8::123]:9200"])
    def test_inheritance_accepts_hostname_and_bracketed_ipv6(self, host, target, control):
        stack = "host" if target == "bare-metal" else "container"
        data = "control.example:9001" if control.startswith("control") else "[2001:db8::123]:9001"
        run = run_setup(host, [yes(), yes(), menu(target), checklist("ppk2"), menu(stack),
                               *self.service_answers(target, control, data), yes()])
        assert run.returncode == 0, run.stderr
        data_input, = [screen for screen in screens_named(run, "input")
                       if screen["text"].startswith("Data endpoint")]
        assert data_input["init"] == data
        env, _ = printed_command(run.stdout)
        assert f"MONITORING_CONTROL_ADDR={control}" in env
        assert f"MONITORING_DATA_ADDR={data}" in env
        assert_nothing_changed(host)

    @pytest.mark.parametrize("target", ["bare-metal", "docker"])
    def test_matching_ip_after_independent_choice_stays_explicit(self, host, target):
        stack = "host" if target == "bare-metal" else "container"
        run = run_setup(host, [yes(), yes(), menu(target), checklist("ppk2"), menu(stack),
                               *self.service_answers(target, "192.0.2.10:9200", "192.0.2.55:9201"),
                               no(),
                               *self.service_answers(target, "192.0.2.10:9200", "192.0.2.10:9201"),
                               no(),
                               *self.service_answers(target, "192.0.2.20:9200", "192.0.2.10:9201"),
                               yes()])
        assert run.returncode == 0, run.stderr
        data_inputs = [screen for screen in screens_named(run, "input")
                       if screen["text"].startswith("Data endpoint")]
        assert [screen["init"] for screen in data_inputs] == [
            "192.0.2.10:9001", "192.0.2.55:9201", "192.0.2.10:9201"]
        assert "MONITORING_DATA_ADDR=192.0.2.10:9201" in printed_command(run.stdout)[0]
        assert_nothing_changed(host)


# ------------------------------------ the deployment's recorded settings ----
#
# ADR 0019, amendment 3. A Docker deployment in place, its .env in the launch
# directory (MONITORING_DOCKER_DIR, else /opt/monitoring-docker), seeds the
# wizard's answers before its first screen: COMPOSE_PROJECT_NAME,
# MONITORING_IMAGE_NAME, MONITORING_CONTAINER, MONITORING_CONTROL_ADDR,
# MONITORING_DATA_ADDR and ADECWATTS_PORT. A line counts when, after optional
# leading blanks and an optional "export ", it starts with exactly NAME=; its
# value is the rest of the line, raw (quotes, a CR, blanks, a "# comment"
# kept); a line whose first non-blank character is # is a comment; the last
# counting line wins, even empty; a missing name or an empty last value is
# install-docker.sh's default. A .env read, the Docker command passes all six
# settings, defaults included; a shown value the wizard's checks refuse is
# marked and Keep is refused until Change gives a valid one. On Docker with
# the MV2, the deployment's own TOML copy is refused.

SETTING_LABELS = ("Image", "Container", "Compose project", "Control endpoint", "Data endpoint")
SETTING_VARIABLES = {"Image": "MONITORING_IMAGE_NAME", "Container": "MONITORING_CONTAINER",
                     "Compose project": "COMPOSE_PROJECT_NAME",
                     "Control endpoint": "MONITORING_CONTROL_ADDR",
                     "Data endpoint": "MONITORING_DATA_ADDR"}
# How the command passes each one to install-docker.sh.
PASSED_AS = {**SETTING_VARIABLES, "Compose project": "MONITORING_PROJECT"}
DEFAULT_SETTINGS = {"Image": "monitoring-service", "Container": "monitoring-service",
                    "Compose project": "monitoring", "Control endpoint": "0.0.0.0:9000",
                    "Data endpoint": "0.0.0.0:9001"}
# A test deployment's, both endpoints on one host (the data IP follows the control's).
RECORDED = {"Image": "rec-image", "Container": "rec-container", "Compose project": "rec-project",
            "Control endpoint": "127.0.0.1:9100", "Data endpoint": "127.0.0.1:9101"}
# Valid values a wrong reading would take: earlier lines, comments, look-alike names.
STALE = {"Image": "old-image", "Container": "old-container", "Compose project": "old-project",
         "Control endpoint": "192.0.2.66:9300", "Data endpoint": "192.0.2.66:9301"}
NOT_ACCEPTED = " (not accepted: Change it)"
NAMES_QUESTION = "Change these names and endpoints (for a test deployment beside another one)?"
# Each kind's own refusal box (ADR 0019 amendment 4, commit 5).
PROJECT_REFUSAL = ("{}: lowercase letters, digits, '_', '-', starting with a letter or digit "
                   "(a Compose project name).")
IMAGE_REFUSAL = ("{}: an image name: lowercase letters and digits, '.', '_' or '-' between them, "
                 "'/' between path parts, an optional :tag.")
CONTAINER_REFUSAL = ("{}: lowercase letters, digits, '_', '.', '-', starting with a letter or "
                     "digit, two characters at least.")
ADDR_REFUSAL = ("{}: expected HOST:PORT (HOST: letters, digits, '.', '-', ':', '[', ']', not "
                "starting with '-'), the port within 1..65535.")
DIR_REFUSAL = ("{}: expected an absolute path (letters, digits, '.', '_', '-', '/') without '.' "
               "or '..' components, other than the root directory.")
TOML_COPY_REFUSAL = ("{}: this is the deployment's copy ({}/adecwatts.toml), which the install "
                     "replaces: give the original or a copy elsewhere.")
# A Pi 4B (no PPS/PTP screen) on Docker with the PPK2, up to the Change/Keep screen.
TO_NAMES = [yes(), yes(), menu("docker"), checklist("ppk2")]
# From the Change/Keep screen back to the welcome, then Abort (a Pi 4B).
ABORT_FROM_NAMES = [esc("yesno"), cancel("checklist"), cancel("menu"), no(), no(), yes()]
ABORT_NAMES = ["names", "drivers", "target", "hardware", "welcome", "abort"]


def env_lines(values: dict[str, str], template: str = "{}={}") -> list[str]:
    """One .env line per setting of ``values``, ``template`` taking its variable and value."""
    return [template.format(SETTING_VARIABLES[label], value) for label, value in values.items()]


def env_body(lines: list[str], *, final_newline: bool = True, newline: str = "\n") -> bytes:
    return (newline.join(lines) + (newline if final_newline else "")).encode()


def recorded_env(host: Host, body: bytes, directory: Path | None = None) -> dict[str, bytes]:
    """A deployment in place whose .env is ``body``, byte for byte; its files."""
    directory = directory or host.docker_dir
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "docker-compose.yml").write_text("# the deployment manifest\n")
    (directory / ".env").write_bytes(body)
    return {path.name: path.read_bytes() for path in directory.iterdir()}


def recorded_deployment(host: Host, values: dict[str, str] = RECORDED, stack: str | None = "none",
                        extra: tuple[str, ...] = (), directory: Path | None = None
                        ) -> dict[str, bytes]:
    """A deployment recording ``values``, its .env as install-docker.sh writes it (the
    stack line unless None), then ``extra``; its files."""
    return recorded_env(host, env_body([
        ENV_COMMENT, f"COMPOSE_PROJECT_NAME={values['Compose project']}",
        f"MONITORING_IMAGE_NAME={values['Image']}", f"MONITORING_CONTAINER={values['Container']}",
        *([f"MONITORING_PTP_STACK={stack}"] if stack is not None else []),
        f"MONITORING_CONTROL_ADDR={values['Control endpoint']}",
        f"MONITORING_DATA_ADDR={values['Data endpoint']}", *extra]), directory)


def setting_lines(screen: dict) -> list[str]:
    """The "- " lines of a screen, split at newlines only (a CR stays in its value)."""
    return [line for line in screen["text"].split("\n") if line.startswith("- ")]


def shown_settings(directory: Path | str, values: dict[str, str], refused=()) -> list[str]:
    """The Change/Keep screen's six lines, each refused label's value marked."""
    rows = [(label, values[label]) for label in SETTING_LABELS]
    rows.insert(3, ("Deployment directory", str(directory)))
    return [f"- {label}: {value}{NOT_ACCEPTED if label in refused else ''}" for label, value in rows]


def names_text(directory: Path | str, values: dict[str, str], refused=()) -> str:
    return "\n".join(["Current Docker settings:", *shown_settings(directory, values, refused), "",
                      NAMES_QUESTION])


def passed_settings(directory: Path | str, values: dict[str, str]) -> list[str]:
    """The six settings of a Docker command, as install-docker.sh takes them."""
    return [*(f"{PASSED_AS[label]}={values[label]}" for label in SETTING_LABELS),
            f"MONITORING_DOCKER_DIR={directory}"]


def keep_refusal(directory: Path | str, values: dict[str, str], refused) -> str:
    return "\n".join([f"These settings from {directory}/.env are not accepted by the wizard:",
                      *(f"- {label}: {values[label]}" for label in SETTING_LABELS
                        if label in refused),
                      "", "Choose Change to enter valid values."])


def summary_docker_lines(directory: Path | str, values: dict[str, str]) -> list[str]:
    return [f"Deployment:   image {values['Image']}, container {values['Container']}, "
            f"project {values['Compose project']}",
            f"Directory:    {directory}",
            f"Endpoints:    {values['Control endpoint']}, {values['Data endpoint']}"]


def docker_lines_of(screen: dict) -> list[str]:
    return [line for line in screen["text"].split("\n")
            if line.startswith(("Deployment:", "Directory:", "Endpoints:"))]


def lookalikes(values: dict[str, str]) -> list[str]:
    """Lines naming no setting: other names holding one's, no blank after export (a
    blank before = assigns since amendment 4, as Compose reads it)."""
    return [line for template in ("X{}={}", "{}_OLD={}", "{}ESS={}", "export{}={}")
            for line in env_lines(values, template)]


# The reasons install-docker.sh refuses a .env for (ADR 0019 amendment 5, C8 rule 5).
UNTERMINATED = "an unterminated quoted value, which Compose refuses"
INVALID_NAME = "an invalid name, which Compose refuses"
DOLLAR = "{} holds a '$', which Compose replaces"


def refused_file_line(env: Path | str, line: int, reason: str) -> str:
    """The Docker settings screen's line for a launch .env install-docker.sh refuses."""
    return (f"{env}, line {line}: {reason}: install-docker.sh refuses the file. Fix or remove "
            "it, or Change the deployment directory.")


def refused_dir_box(value: str, line: int, reason: str) -> str:
    """The box refusing a directory typed under Change whose .env install-docker.sh refuses."""
    return (f"{value}/.env, line {line}: {reason}: install-docker.sh refuses the file. Fix or "
            "remove it, or choose another directory.")


def refused_names_text(directory: Path | str, line: int, reason: str,
                       values: dict[str, str] = DEFAULT_SETTINGS) -> str:
    """The Change/Keep screen over a refused launch .env: the six, then its line."""
    return "\n".join(["Current Docker settings:", *shown_settings(directory, values), "",
                      refused_file_line(f"{directory}/.env", line, reason), "", NAMES_QUESTION])


def refused_keep_box(directory: Path | str, line: int, reason: str) -> str:
    return "\n".join([f"These settings from {directory}/.env are not accepted by the wizard:",
                      f"- {refused_file_line(f'{directory}/.env', line, reason)}", "",
                      "Choose Change to enter valid values."])


def check_refused_file(host: Host, before: dict, line: int, reason: str) -> Run:
    """A Pi 4B's Docker run over a launch .env install-docker.sh refuses: no setting read
    (the defaults shown), its line on the screen, Keep refused by its box, then abort."""
    run = run_setup(host, [*TO_NAMES, no(), *ABORT_FROM_NAMES])
    assert run.returncode == 1, run.stderr
    assert names(run) == [*START_NAMES, "names", "msgbox", *ABORT_NAMES]
    shown = screens_named(run, "names")
    assert shown[0]["text"] == refused_names_text(host.docker_dir, line, reason), shown[0]["text"]
    assert shown[1]["text"] == shown[0]["text"]
    assert screens_named(run, "msgbox")[0]["text"] == refused_keep_box(host.docker_dir, line,
                                                                       reason)
    assert command_lines(run.stdout) == []
    assert_nothing_changed(host, before)
    return run


class TestRecordedDockerSettings:
    """What the deployment's .env records, as the Change/Keep screen shows it (ADR 0019,
    amendment 3), on a Pi 4B: each name, the last line winning, comments, look-alike
    names, ``export``, indentation, a last line without a newline, and raw values the
    wizard refuses (marked, Keep refused)."""

    # (the .env's lines, its last line ends with a newline, the values shown, the
    # labels refused)
    CASES = {
        "as-installed": ([ENV_COMMENT, *env_lines(RECORDED), "MONITORING_PTP_STACK=none"], True,
                         RECORDED, ()),
        **{f"alone-{SETTING_VARIABLES[label]}": ([f"{SETTING_VARIABLES[label]}={RECORDED[label]}"],
                                                 True, {**DEFAULT_SETTINGS, label: RECORDED[label]},
                                                 ())
           for label in SETTING_LABELS},
        "empty-file": ([], False, DEFAULT_SETTINGS, ()),
        "the-last-wins": ([*env_lines(STALE), *env_lines(RECORDED)], True, RECORDED, ()),
        "an-empty-last-is-the-default": ([*env_lines(RECORDED), *env_lines(dict.fromkeys(RECORDED, ""))],
                                         True, DEFAULT_SETTINGS, ()),
        "empty-then-a-value": ([*env_lines(dict.fromkeys(RECORDED, "")), *env_lines(RECORDED)],
                               True, RECORDED, ()),
        "comments-after": ([*env_lines(RECORDED), *env_lines(STALE, "#{}={}"),
                            *env_lines(STALE, "  # {}={}"), *env_lines(STALE, "\t#export {}={}")],
                           True, RECORDED, ()),
        "empty-and-blank-lines": (["", *[line for setting in env_lines(RECORDED)
                                         for line in (setting, "", "   ", "\t")]], True, RECORDED, ()),
        "lookalikes-after": ([*env_lines(RECORDED), *lookalikes(STALE)], True, RECORDED, ()),
        "lookalikes-only": (lookalikes(STALE), True, DEFAULT_SETTINGS, ()),
        "export": (env_lines(RECORDED, "export {}={}"), True, RECORDED, ()),
        "indented": ([*env_lines(STALE), "  " + f"MONITORING_IMAGE_NAME={RECORDED['Image']}",
                      "\t" + f"MONITORING_CONTAINER={RECORDED['Container']}",
                      " \t export " + f"COMPOSE_PROJECT_NAME={RECORDED['Compose project']}",
                      "    " + f"MONITORING_CONTROL_ADDR={RECORDED['Control endpoint']}",
                      "\texport " + f"MONITORING_DATA_ADDR={RECORDED['Data endpoint']}"],
                     True, RECORDED, ()),
        "no-final-newline": ([*env_lines(STALE), *env_lines(RECORDED)], False, RECORDED, ()),
        # Raw values the wizard refuses: listed as they are, marked.
        "quoted": ([*env_lines(RECORDED), 'MONITORING_IMAGE_NAME="rec-image"',
                    "MONITORING_CONTROL_ADDR='127.0.0.1:9100'"], True,
                   {**RECORDED, "Image": '"rec-image"', "Control endpoint": "'127.0.0.1:9100'"},
                   ("Image", "Control endpoint")),
        "inline-comment": (["MONITORING_CONTAINER=rec-container # renamed",
                            "MONITORING_DATA_ADDR=127.0.0.1:9101 # old"], True,
                           {**DEFAULT_SETTINGS, "Container": "rec-container # renamed",
                            "Data endpoint": "127.0.0.1:9101 # old"},
                           ("Container", "Data endpoint")),
        # Blanks around the value dropped, as Compose does (amendment 4, commit 5).
        "trailing-blanks": (["COMPOSE_PROJECT_NAME=rec-project  ",
                             "MONITORING_CONTROL_ADDR=127.0.0.1:9100\t"], True,
                            {**DEFAULT_SETTINGS, "Compose project": "rec-project",
                             "Control endpoint": "127.0.0.1:9100"}, ()),
        "blank-after-equals": (["MONITORING_IMAGE_NAME= rec-image"], True,
                               {**DEFAULT_SETTINGS, "Image": "rec-image"}, ()),
        "equals-in-the-value": (["MONITORING_CONTAINER=rec=container"], True,
                                {**DEFAULT_SETTINGS, "Container": "rec=container"}, ("Container",)),
        "crlf": ([ENV_COMMENT, *env_lines(RECORDED)], True,
                 {label: value + "\r" for label, value in RECORDED.items()}, SETTING_LABELS),
        "the-wizard-s-checks": (["MONITORING_IMAGE_NAME=Rec-Image", "COMPOSE_PROJECT_NAME=-rec",
                                 "MONITORING_CONTAINER=_rec", "MONITORING_CONTROL_ADDR=127.0.0.1:0",
                                 "MONITORING_DATA_ADDR=:9101"], True,
                                {"Image": "Rec-Image", "Container": "_rec", "Compose project": "-rec",
                                 "Control endpoint": "127.0.0.1:0", "Data endpoint": ":9101"},
                                SETTING_LABELS),
        "a-valid-first-and-a-refused-last": ([*env_lines(RECORDED),
                                              'MONITORING_CONTAINER="rec-container"'], True,
                                             {**RECORDED, "Container": '"rec-container"'},
                                             ("Container",)),
        "port-without-host-alone": (["MONITORING_DATA_ADDR=9101"], True,
                                    {**DEFAULT_SETTINGS, "Data endpoint": "9101"}, ("Data endpoint",)),
        # A backslash and blanks around the value stay as they are (no read escapes);
        # the screen names a backslash <backslash> (amendment 5, C8 rule 7).
        "backslash": (["MONITORING_IMAGE_NAME=rec\\-image", "MONITORING_CONTAINER=rec-container\\"],
                      True, {**DEFAULT_SETTINGS, "Image": "rec<backslash>-image",
                             "Container": "rec-container<backslash>"}, ("Image", "Container")),
        "blanks-around-alone": (["MONITORING_CONTAINER= \trec-container \t"], True,
                                {**DEFAULT_SETTINGS, "Container": "rec-container"}, ()),
        # Values whiptail would take for options were they not after "--".
        "leading-dash": (["MONITORING_IMAGE_NAME=--bogus", "MONITORING_CONTAINER=-x",
                          "MONITORING_DATA_ADDR=-9101"], True,
                         {**DEFAULT_SETTINGS, "Image": "--bogus", "Container": "-x",
                          "Data endpoint": "-9101"},
                         ("Image", "Container", "Data endpoint")),
    }

    # The stack the launch directory's .env records, read with the same grammar
    # as the other settings: (the .env's lines, the stack preselected). A CM4,
    # nothing in place: a new install's preselection is container.
    STACK_CASES = {
        "plain": (["MONITORING_PTP_STACK=none"], "none"),
        "export": (["export MONITORING_PTP_STACK=none"], "none"),
        "indented": (["  \tMONITORING_PTP_STACK=none"], "none"),
        "indented-export": (["\t export MONITORING_PTP_STACK=none"], "none"),
        "commented-later": (["MONITORING_PTP_STACK=none", "#MONITORING_PTP_STACK=container",
                             "  # MONITORING_PTP_STACK=container"], "none"),
        "lookalike-later": (["MONITORING_PTP_STACK=none", "XMONITORING_PTP_STACK=container",
                             "MONITORING_PTP_STACK_OLD=container"], "none"),
        "the-last-wins": (["MONITORING_PTP_STACK=ptp-container", "MONITORING_PTP_STACK=none"],
                          "none"),
        "an-empty-last": (["MONITORING_PTP_STACK=none", "MONITORING_PTP_STACK="], "container"),
        "no-final-newline": (["MONITORING_PTP_STACK=ptp-container", "MONITORING_PTP_STACK=none"],
                             "none"),
    }

    @pytest.mark.parametrize("case", list(STACK_CASES))
    def test_the_recorded_stack_is_read_as_the_other_settings(self, host, case):
        lines, stack = self.STACK_CASES[case]
        before = recorded_env(host, env_body([ENV_COMMENT, *lines],
                                             final_newline=case != "no-final-newline"))
        choices, default = probed_stacks(host, "docker", "ppk2")
        assert "none" in choices and "container" in choices
        assert default == stack
        assert_nothing_changed(host, before)

    @pytest.mark.parametrize("case", list(CASES))
    def test_the_change_keep_screen_shows_what_the_env_records(self, host, case):
        # Valid: Keep passes them, all six (defaults included). Refused: Keep
        # shows the refusal, then the same screen again; nothing printed.
        lines, final_newline, values, refused = self.CASES[case]
        host.model(PI4B)
        before = recorded_env(host, env_body(lines, final_newline=final_newline,
                                             newline="\r\n" if case == "crlf" else "\n"))
        answers = [*TO_NAMES, no(), *(ABORT_FROM_NAMES if refused else [yes()])]
        run = run_setup(host, answers)
        first = screens_named(run, "names")[0]
        assert first["text"] == names_text(host.docker_dir, values, refused), first["text"]
        if refused:
            assert run.returncode == 1, run.stderr
            assert names(run) == [*START_NAMES, "names", "msgbox", *ABORT_NAMES]
            assert run.screens[len(START_NAMES) + 1]["text"] == keep_refusal(host.docker_dir,
                                                                             values, refused)
            assert screens_named(run, "names")[1]["text"] == first["text"]
            assert command_lines(run.stdout) == []
        else:
            assert run.returncode == 0, run.stderr
            assert names(run) == [*START_NAMES, "names", "summary"]
            assert printed_command(run.stdout) == (
                sorted(["DRIVERS=ppk2", *passed_settings(host.docker_dir, values)]),
                ["bash", str(host.install_docker_sh), "--ptp", "none"])
            assert docker_lines_of(screens_named(run, "summary")[0]) == summary_docker_lines(
                host.docker_dir, values)
        assert_nothing_changed(host, before)

    @pytest.mark.parametrize("deployment", ["recorded", "elsewhere"])
    def test_only_the_launch_directory_s_env_counts(self, host, deployment):
        # A .env in another directory is no deployment of this run's: the
        # control of today's screen and command.
        host.model(PI4B)
        directory = host.docker_dir if deployment == "recorded" else host.root / "opt" / "another"
        before = recorded_deployment(host, directory=directory)
        run = run_setup(host, [*TO_NAMES, no(), yes()])
        assert run.returncode == 0, run.stderr
        values = RECORDED if deployment == "recorded" else DEFAULT_SETTINGS
        (shown,) = screens_named(run, "names")
        assert shown["text"] == names_text(host.docker_dir, values)
        # Elsewhere: no .env read, the launch six (amendment 4, 4.3), the defaults.
        assert printed_command(run.stdout) == (
            docker_env(host, "DRIVERS=ppk2", *passed_settings(host.docker_dir, values)),
            ["bash", str(host.install_docker_sh), "--ptp", "none"])
        if deployment == "recorded":
            assert_nothing_changed(host, before)
        else:
            assert_nothing_changed(host)
            assert {path.name: path.read_bytes() for path in directory.iterdir()} == before

    def test_the_launch_directory_is_not_one_of_the_refused_values(self, host):
        # The launch directory comes from MONITORING_DOCKER_DIR, not from the
        # .env: only .env values are marked. One the Change input would refuse
        # (a blank in it) is shown unmarked, and Keep passes it with the six.
        host.model(PI4B)
        host.docker_dir = host.root / "opt" / "monitoring docker"
        before = recorded_deployment(host)
        run = run_setup(host, [*TO_NAMES, no(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "names", "summary"]
        (shown,) = screens_named(run, "names")
        assert shown["text"] == names_text(host.docker_dir, RECORDED)
        assert printed_command(run.stdout) == (
            sorted(["DRIVERS=ppk2", *passed_settings(host.docker_dir, RECORDED)]),
            ["bash", str(host.install_docker_sh), "--ptp", "none"])
        assert_nothing_changed(host, before)


class TestRecordedDockerRuns:
    """The recorded settings through whole runs (ADR 0019, amendment 3): seeded once
    before the first screen, shown, prefilled, kept, passed (all six), probed with."""

    @pytest.mark.parametrize("deployment", ["test-deployment", "written-with-defaults",
                                            "empty-env", "no-env"])
    @pytest.mark.parametrize("mode", ["dry", "dry-as-root", "dry-without-curl", "real"])
    def test_keep_passes_the_recorded_settings(self, host, mode, deployment, tools_without_curl):
        # The headline: Keep over a deployment on 127.0.0.1 passes its
        # endpoints, so install-docker.sh does not rewrite them to 0.0.0.0.
        # A .env holding the defaults, or nothing, passes all six too; no
        # .env: today's command (the control). A recorded ADECWATTS_PORT
        # reaches no command without adecwatts.
        host.model(PI4B)
        values = RECORDED if deployment == "test-deployment" else DEFAULT_SETTINGS
        before = {"test-deployment": lambda: recorded_deployment(
                      host, extra=(f"ADECWATTS_PORT={host.port(LINK_1)}",)),
                  "written-with-defaults": lambda: deployed(host, "none"),
                  "empty-env": lambda: recorded_env(host, b""),
                  "no-env": lambda: None}[deployment]()
        if mode == "dry-without-curl":
            host.without_curl(tools_without_curl)
        args = () if mode in ("dry", "real") else ("--dry-run",)
        run = run_setup(host, [*TO_NAMES, no(), yes()], *args, as_root=mode != "dry")
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "names", "summary",
                              *(["msgbox"] if mode == "real" else [])]
        (shown,) = screens_named(run, "names")
        assert shown["text"] == names_text(host.docker_dir, values)
        (summary,) = screens_named(run, "summary")
        assert docker_lines_of(summary) == summary_docker_lines(host.docker_dir, values)
        # No .env: the launch directory differs from /opt/monitoring-docker,
        # so the six too (amendment 4, 4.3; TestLaunchDockerDir has the default).
        six = passed_settings(host.docker_dir, values)
        expected = (sorted(["DRIVERS=ppk2", *six]),
                    ["bash", str(host.install_docker_sh), "--ptp", "none"])
        if mode == "real":
            log = host.log_file.read_text().splitlines()
            header = next(i for i, line in enumerate(log) if line.startswith("=== "))
            assert split_command(log[header + 1]) == expected
            _, environment = host.installer_run()
            # The five names reach the installer only through the command
            # (MONITORING_DOCKER_DIR is also in the test's own environment).
            assert {PASSED_AS[label]: environment.get(PASSED_AS[label]) for label in SETTING_LABELS} == {
                PASSED_AS[label]: values[label] for label in SETTING_LABELS}
            assert environment["MONITORING_DOCKER_DIR"] == str(host.docker_dir)
            assert "ADECWATTS_PORT" not in environment
            last = run.screens[-1]["text"].split("\n")
            # The project's containers, pasteable (amendment 4, commit 7).
            assert f"Check it:  docker compose -p {values['Compose project']} ps" in last
            assert [line for line in last if line.startswith("Logs:")] == [
                f"Logs:      docker logs -f {values['Container']}"]
            if before is not None:
                assert {path.name: path.read_bytes() for path in host.docker_dir.iterdir()} == before
        else:
            env, cmd = printed_command(run.stdout)
            assert (env, cmd) == expected
            assert_nothing_changed(host, before)
            # install-docker.sh takes the seeded command up to its first change.
            checks = install_docker_checks(host, env, cmd[2:])
            assert checks.returncode == 0, checks.stdout + checks.stderr
            assert checks.stdout.splitlines()[-1] == "accepted --ptp none"

    @pytest.mark.parametrize("tcp", [True, False], ids=["tcp-unit", "no-tcp-unit"])
    @pytest.mark.parametrize(("recorded_data", "typed_control", "data_init"), [
        # One host: the data IP follows the control's as typed.
        ("127.0.0.1:9101", "192.0.2.30:9100", "192.0.2.30:9101"),
        # Two hosts: the recorded data IP is independent, kept.
        ("192.0.2.7:9101", "192.0.2.30:9100", "192.0.2.7:9101"),
    ], ids=["one-host", "two-hosts"])
    def test_bare_metal_s_tcp_unit_is_prefilled_and_gets_no_docker_name(
            self, host, recorded_data, typed_control, data_init, tcp):
        # The endpoints are the same answers as the TCP unit's: its inputs
        # show the recorded ones; the bare-metal command never gets the
        # Docker names or directory (a real run's installer neither).
        host.model(PI4B)
        before = recorded_deployment(host, {**RECORDED, "Data endpoint": recorded_data})
        service = [yes(), text(typed_control), text(data_init)] if tcp else [no()]
        run = run_setup(host, [yes(), yes(), menu("bare-metal"), checklist("ppk2"), *service,
                               yes()], as_root=True)
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "service", *(["input"] * 2 if tcp else []), "summary",
                              "msgbox"]
        if tcp:
            assert [screen["init"] for screen in screens_named(run, "input")] == [
                RECORDED["Control endpoint"], data_init]
        _, environment = host.installer_run()
        assert {name: environment.get(name) for name in (
            "MONITORING_IMAGE_NAME", "MONITORING_CONTAINER", "MONITORING_PROJECT",
            "MONITORING_CONTROL_ADDR", "MONITORING_DATA_ADDR")} == {
            "MONITORING_IMAGE_NAME": None, "MONITORING_CONTAINER": None,
            "MONITORING_PROJECT": None,
            "MONITORING_CONTROL_ADDR": typed_control if tcp else None,
            "MONITORING_DATA_ADDR": data_init if tcp else None}
        log = host.log_file.read_text().splitlines()
        header = next(i for i, line in enumerate(log) if line.startswith("=== "))
        assert split_command(log[header + 1]) == (
            sorted(["DRIVERS=ppk2", "INSTALL_SERVICES=0",
                    *([f"MONITORING_CONTROL_ADDR={typed_control}",
                       f"MONITORING_DATA_ADDR={data_init}"] if tcp else [])]),
            ["bash", str(host.install_sh), *(["--tcp-service"] if tcp else [])])
        assert {path.name: path.read_bytes() for path in host.docker_dir.iterdir()} == before

    @pytest.mark.parametrize(("recorded_data", "data_init"), [
        ("127.0.0.1:9101", "192.0.2.30:9101"), ("192.0.2.7:9101", "192.0.2.7:9101"),
    ], ids=["one-host", "two-hosts"])
    def test_change_prefills_the_recorded_values(self, host, recorded_data, data_init):
        host.model(PI4B)
        values = {**RECORDED, "Data endpoint": recorded_data}
        before = recorded_deployment(host, values)
        run = run_setup(host, [*TO_NAMES, yes(), text("rec-image"), text("new-container"),
                               text("rec-project"), text(str(host.docker_dir)),
                               text("192.0.2.30:9100"), text(data_init), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "names", *["input"] * 6, "summary"]
        assert [screen["init"] for screen in screens_named(run, "input")] == [
            "rec-image", "rec-container", "rec-project", str(host.docker_dir),
            "127.0.0.1:9100", data_init]
        changed = {**values, "Container": "new-container", "Control endpoint": "192.0.2.30:9100",
                   "Data endpoint": data_init}
        assert printed_command(run.stdout) == (
            sorted(["DRIVERS=ppk2", *passed_settings(host.docker_dir, changed)]),
            ["bash", str(host.install_docker_sh), "--ptp", "none"])
        assert_nothing_changed(host, before)

    def test_back_across_the_target_keeps_seeded_and_edited_answers(self, host):
        # Docker (the container and both endpoints changed), back to bare
        # metal (its TCP unit's inputs show the edited endpoints), back to
        # Docker: the screen shows the seeded and edited values, Keep passes
        # them; the .env is not read again.
        host.model(PI4B)
        before = recorded_deployment(host)
        run = run_setup(host, [
            *TO_NAMES, yes(), text("rec-image"), text("new-container"), text("rec-project"),
            text(str(host.docker_dir)), text("192.0.2.40:9100"), text("192.0.2.40:9101"),
            no(),                                   # summary: Back
            esc("yesno"), esc("checklist"),         # names, drivers: back to the target
            menu("bare-metal"), checklist("ppk2"),
            yes(), text("192.0.2.40:9100"), text("192.0.2.40:9101"),
            no(),                                   # summary: Back
            esc("yesno"), esc("checklist"),         # service, drivers: back to the target
            menu("docker"), checklist("ppk2"),
            no(),                                   # names: Keep
            yes()])                                 # summary: Print
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "names", *["input"] * 6, "summary", "names", "drivers",
                              "target", "drivers", "service", "input", "input", "summary",
                              "service", "drivers", "target", "drivers", "names", "summary"]
        edited = {**RECORDED, "Container": "new-container", "Control endpoint": "192.0.2.40:9100",
                  "Data endpoint": "192.0.2.40:9101"}
        first, escaped, last = screens_named(run, "names")
        assert first["text"] == names_text(host.docker_dir, RECORDED)
        assert escaped["text"] == last["text"] == names_text(host.docker_dir, edited)
        assert [screen["init"] for screen in screens_named(run, "input")][6:] == [
            "192.0.2.40:9100", "192.0.2.40:9101"]
        assert printed_command(run.stdout) == (
            sorted(["DRIVERS=ppk2", *passed_settings(host.docker_dir, edited)]),
            ["bash", str(host.install_docker_sh), "--ptp", "none"])
        assert_nothing_changed(host, before)

    @pytest.mark.parametrize("back", [cancel("inputbox"), esc("inputbox")], ids=["cancel", "esc"])
    def test_a_directory_typed_under_change_is_not_read(self, host, back):
        # Change to another deployment's directory, Cancel or Esc on the
        # control endpoint: back on the screen, the names typed and that
        # directory, the endpoints still this deployment's (the other .env
        # holds STALE ones); its control endpoint never prefilled from there.
        host.model(PI4B)
        other = host.root / "srv" / "other"
        before = recorded_deployment(host)
        other_before = recorded_deployment(host, STALE, directory=other)
        run = run_setup(host, [*TO_NAMES, yes(), text("new-image"), text("new-container"),
                               text("new-project"), text(str(other)), back,
                               checklist("ppk2"),   # drivers (the step before), then the screen
                               no(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "names", *["input"] * 5, "drivers", "names", "summary"]
        assert screens_named(run, "input")[4]["init"] == RECORDED["Control endpoint"]
        mixed = {**RECORDED, "Image": "new-image", "Container": "new-container",
                 "Compose project": "new-project"}
        assert screens_named(run, "names")[1]["text"] == names_text(other, mixed)
        assert printed_command(run.stdout) == (
            sorted(["DRIVERS=ppk2", *passed_settings(other, mixed)]),
            ["bash", str(host.install_docker_sh), "--ptp", "none"])
        assert_nothing_changed(host, before)
        assert {path.name: path.read_bytes() for path in other.iterdir()} == other_before

    TYPED = ["new-image", "new-container", "new-project", "/srv/new-deployment",
             "192.0.2.50:9100", "192.0.2.50:9101"]

    @pytest.mark.parametrize("back", [cancel("inputbox"), esc("inputbox")], ids=["cancel", "esc"])
    @pytest.mark.parametrize("at", range(6), ids=["image", "container", "project", "directory",
                                                  "control", "data"])
    def test_cancel_or_esc_on_a_change_input_keeps_the_other_answers(self, host, at, back):
        # A CM4, a PPK2 plugged in, the PicoScope chosen alone and
        # ptp-container (neither the default): Cancel or Esc on the input
        # ``at`` goes back to the PPS/PTP menu, ptp-container still
        # highlighted; the screen comes back with the inputs before ``at``
        # as typed, the rest as recorded; Keep passes them. The two endpoints go
        # together: the control one typed is dropped with the data one.
        host.usb("1-1", "1915", "c00a")
        before = recorded_deployment(host)
        typed = self.TYPED[:at]
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("picoscope"),
                               menu("ptp-container"), yes(), *[text(value) for value in typed],
                               back, enter_menu(), no(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", *["input"] * (at + 1), "ptp", "names",
                              "summary"]
        assert [screen["init"] for screen in screens_named(run, "input")] == [
            "rec-image", "rec-container", "rec-project", str(host.docker_dir), "127.0.0.1:9100",
            # The data IP follows the control IP typed.
            "192.0.2.50:9101" if at == 5 else "127.0.0.1:9101"][:at + 1]
        first_ptp, again = screens_named(run, "ptp")
        assert highlighted(first_ptp) == "none" and highlighted(again) == "ptp-container"
        labels = ["Image", "Container", "Compose project", "Deployment directory",
                  "Control endpoint", "Data endpoint"]
        values = {**RECORDED, **{labels[i]: value for i, value in enumerate(typed[:4])
                                 if labels[i] != "Deployment directory"}}
        directory = typed[3] if at > 3 else str(host.docker_dir)
        assert screens_named(run, "names")[1]["text"] == names_text(directory, values)
        assert printed_command(run.stdout) == (
            sorted(["DRIVERS=picoscope", *passed_settings(directory, values)]),
            ["bash", str(host.install_docker_sh), "--ptp", "ptp-container"])
        assert_nothing_changed(host, before)

    def test_esc_on_the_change_keep_screen_keeps_every_answer(self, host):
        host.usb("1-1", "1915", "c00a")
        before = recorded_deployment(host)
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("picoscope"),
                               menu("ptp-container"), esc("yesno"), enter_menu(), no(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", "ptp", "names", "summary"]
        first, again = screens_named(run, "names")
        assert first["text"] == again["text"] == names_text(host.docker_dir, RECORDED)
        assert highlighted(screens_named(run, "ptp")[1]) == "ptp-container"
        assert printed_command(run.stdout) == (
            sorted(["DRIVERS=picoscope", *passed_settings(host.docker_dir, RECORDED)]),
            ["bash", str(host.install_docker_sh), "--ptp", "ptp-container"])
        assert_nothing_changed(host, before)

    @pytest.mark.parametrize("units", ["inactive", "active"])
    def test_the_host_s_units_first_get_none_of_them(self, host, units):
        # Docker with host: install.sh's pre-command (the units not active)
        # gets DRIVERS and the source only; install-docker.sh's the six. A
        # real run: install.sh's environment holds none of the five names.
        if units == "active":
            host.extra.update({"STUB_ACTIVE": " ".join(HOST_UNITS), "STUB_ENABLED": " ".join(HOST_UNITS)})
        before = recorded_deployment(host)
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("host"), no(),
                               yes()], as_root=True)
        assert run.returncode == 0, run.stderr
        log = host.log_file.read_text().splitlines()
        header = next(i for i, line in enumerate(log) if line.startswith("=== "))
        docker = (sorted(["DRIVERS=ppk2", *passed_settings(host.docker_dir, RECORDED)]),
                  ["bash", str(host.install_docker_sh), "--ptp", "host"])
        if units == "inactive":
            assert [split_command(line) for line in log[header + 1:header + 3]] == [
                (["DRIVERS=ppk2"], ["bash", str(host.install_sh), "--ptp", "host"]), docker]
            _, environment = host.installer_run_of("install.sh")
            assert [name for name in ("MONITORING_IMAGE_NAME", "MONITORING_CONTAINER",
                                      "MONITORING_PROJECT", "MONITORING_CONTROL_ADDR",
                                      "MONITORING_DATA_ADDR") if name in environment] == []
        else:
            assert split_command(log[header + 1]) == docker
            assert not (host.root / "installer.record.install.sh").exists()
        _, environment = host.installer_run_of("install-docker.sh")
        assert environment["MONITORING_CONTROL_ADDR"] == RECORDED["Control endpoint"]
        assert {path.name: path.read_bytes() for path in host.docker_dir.iterdir()} == before

    REFUSED = {**RECORDED, "Container": "rec-container # renamed",
               "Control endpoint": '"127.0.0.1:9100"'}

    @pytest.mark.parametrize("msgbox", ["ok", "esc"])
    def test_keep_is_refused_until_change_gives_valid_values(self, host, msgbox):
        # Keep twice: the refusal, then the same screen. Change: the raw
        # values prefilled and refused by the inputs' own checks until valid
        # ones are typed; back on the screen, no mark, Keep accepted.
        host.model(PI4B)
        if msgbox == "esc":
            host.extra["STUB_MSGBOX_STATUS"] = "255"
        before = recorded_deployment(host, self.REFUSED)
        container, control = self.REFUSED["Container"], self.REFUSED["Control endpoint"]
        run = run_setup(host, [*TO_NAMES, no(), no(), yes(),
                               text("rec-image"), text(container), text("rec-container"),
                               text("rec-project"), text(str(host.docker_dir)),
                               text(control), text("127.0.0.1:9100"), text("127.0.0.1:9101"),
                               no(),                # summary: Back
                               no(),                # names: Keep, now accepted
                               yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "names", "msgbox", "names", "msgbox", "names",
                              "input", "input", "msgbox", "input", "input", "input", "input",
                              "msgbox", "input", "input", "summary", "names", "summary"]
        refused = ("Container", "Control endpoint")
        shown = screens_named(run, "names")
        marked = names_text(host.docker_dir, self.REFUSED, refused)
        assert [screen["text"] for screen in shown[:3]] == [marked] * 3
        assert shown[3]["text"] == names_text(host.docker_dir, RECORDED)
        boxes = [screen["text"] for screen in screens_named(run, "msgbox")]
        refusal = keep_refusal(host.docker_dir, self.REFUSED, refused)
        assert boxes == [refusal, refusal, CONTAINER_REFUSAL.format(container),
                         ADDR_REFUSAL.format(control)]
        assert [screen["init"] for screen in screens_named(run, "input")] == [
            "rec-image", container, container, "rec-project", str(host.docker_dir), control,
            control, "127.0.0.1:9101"]
        for summary in screens_named(run, "summary"):
            assert docker_lines_of(summary) == summary_docker_lines(host.docker_dir, RECORDED)
        assert printed_command(run.stdout) == (
            sorted(["DRIVERS=ppk2", *passed_settings(host.docker_dir, RECORDED)]),
            ["bash", str(host.install_docker_sh), "--ptp", "none"])
        assert_nothing_changed(host, before)

    def test_the_refusal_names_the_launch_directory_s_env_after_a_changed_directory(self, host):
        # Change: the container made valid, another directory typed, Cancel
        # on the control endpoint (still the refused raw one). Back on the
        # screen, that directory shown and the control endpoint still marked;
        # Keep's box names the .env read, the launch directory's, not the
        # typed one (whose valid STALE endpoints are never read).
        host.model(PI4B)
        other = host.root / "srv" / "other"
        before = recorded_deployment(host, self.REFUSED)
        other_before = recorded_deployment(host, STALE, directory=other)
        container, control = self.REFUSED["Container"], self.REFUSED["Control endpoint"]
        run = run_setup(host, [*TO_NAMES, yes(), text("rec-image"), text(container),
                               text("rec-container"), text("rec-project"), text(str(other)),
                               cancel("inputbox"), checklist("ppk2"), no(), *ABORT_FROM_NAMES],
                        as_root=True)
        assert run.returncode == 1, run.stderr
        assert names(run) == [*START_NAMES, "names", "input", "input", "msgbox", "input", "input",
                              "input", "input", "drivers", "names", "msgbox", *ABORT_NAMES]
        assert screens_named(run, "input")[-1]["init"] == control
        kept = {**self.REFUSED, "Container": "rec-container"}
        again = screens_named(run, "names")[1]
        assert again["text"] == names_text(other, kept, ("Control endpoint",))
        assert screens_named(run, "msgbox")[1]["text"] == keep_refusal(
            host.docker_dir, kept, ("Control endpoint",))
        assert screens_named(run, "names")[2]["text"] == again["text"]
        assert command_lines(run.stdout) == []
        assert_nothing_changed(host, before)
        assert {path.name: path.read_bytes() for path in other.iterdir()} == other_before

    def test_a_refused_keep_installs_nothing(self, host):
        # A real run: Keep refused, then back to the welcome and Abort.
        host.model(PI4B)
        before = recorded_deployment(host, self.REFUSED)
        run = run_setup(host, [*TO_NAMES, no(), *ABORT_FROM_NAMES], as_root=True)
        assert run.returncode == 1, run.stderr
        assert names(run) == [*START_NAMES, "names", "msgbox", *ABORT_NAMES]
        assert_nothing_changed(host, before)

    # The service's container recorded, its PTP container running or not, beside
    # monitoring-service's (a probe of the default name shows): (containers,
    # the recorded PTP container runs, the hardware screen's container status)
    CONTAINERS = {
        "recorded-ptp-runs": ("monitoring-service:running monitoring-service-ptp:exited "
                              "rec-container:running rec-container-ptp:running", True,
                              "Up 5 minutes"),
        "default-ptp-runs": ("monitoring-service:running monitoring-service-ptp:running "
                             "rec-container:exited rec-container-ptp:exited", False,
                             "Exited (0) 5 minutes ago"),
    }

    @pytest.mark.parametrize("target", ["bare-metal", "docker"])
    @pytest.mark.parametrize("containers", list(CONTAINERS))
    @pytest.mark.parametrize("deployment", ["recorded", "no-env"])
    def test_the_probes_look_for_the_recorded_container(self, host, containers, target,
                                                        deployment):
        # A CM4, a stack outside the host's units (FOREIGN). The .env
        # records no stack, so the PTP container decides: bare metal offers
        # ptp-container beside it; Docker preselects it. Without a .env
        # (the control) the same host's monitoring-service decides.
        table, ptp_runs, status = self.CONTAINERS[containers]
        host.extra.update({**FOREIGN, **DAEMON, "STUB_CONTAINERS": table})
        before = recorded_deployment(host, stack=None) if deployment == "recorded" else None
        if deployment == "no-env":
            ptp_runs = not ptp_runs
            status = "Up 5 minutes"
        container = "rec-container" if deployment == "recorded" else "monitoring-service"
        run = run_setup(host, [yes(), yes(), menu(target), checklist("ppk2"), enter_menu(), no(),
                               yes()])
        assert run.returncode == 0, run.stderr
        (hardware,) = screens_named(run, "hardware")
        assert [line for line in hardware["text"].split("\n") if line.startswith("Docker:")] == [
            f"Docker:      running; container {container} ({status})"]
        (ptp,) = screens_named(run, "ptp")
        if target == "bare-metal":
            stack = "ptp-container" if ptp_runs else "container"
            assert (ptp["items"], ptp["default"]) == ([stack, "none"], stack)
            assert printed_command(run.stdout) == (
                ["DRIVERS=ppk2"], ["bash", str(host.install_sh), "--ptp", stack])
        else:
            stack = "ptp-container" if ptp_runs else "container"
            assert (ptp["items"], ptp["default"]) == (["container", "ptp-container", "none"], stack)
            assert ptp["descriptions"][1] == (
                f"In a container of its own, beside the service's ({container}-ptp)")
            values = RECORDED if deployment == "recorded" else DEFAULT_SETTINGS
            assert printed_command(run.stdout) == (
                docker_env(host, "DRIVERS=ppk2", *passed_settings(host.docker_dir, values)),
                ["bash", str(host.install_docker_sh), "--ptp", stack])
        assert_nothing_changed(host, before)

    def test_the_summary_names_the_recorded_ptp_container(self, host):
        before = recorded_deployment(host, stack="ptp-container")
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), enter_menu(), no(),
                               yes()])
        assert run.returncode == 0, run.stderr
        (ptp,) = screens_named(run, "ptp")
        assert ptp["default"] == "ptp-container"
        assert summary_block_of(screens_named(run, "summary")[0]) == [
            "PPS/PTP:      ptp-container", "              container rec-container-ptp"]
        assert_nothing_changed(host, before)

    # A recorded name holding a '.', which docker's name filter (a regular
    # expression) would match against any character: (containers, the hardware
    # screen's Docker line, the stack preselected).
    DOTTED = {
        # Decoys only: neither is this deployment's container nor its PTP one.
        "decoys": ("labXtest:running labXtest-ptp:running", "Docker:      running", "container"),
        # The control: the deployment's own two, beside the decoys.
        "control": ("labXtest:running labXtest-ptp:running lab.test:running lab.test-ptp:running",
                    "Docker:      running; container lab.test (Up 5 minutes)", "ptp-container"),
    }

    @pytest.mark.parametrize("containers", list(DOTTED))
    def test_the_probes_match_a_dotted_name_literally(self, host, containers):
        # A CM4, a stack outside the host's units (FOREIGN), the .env recording
        # no stack: the PTP container decides the preselection.
        table, docker_line, stack = self.DOTTED[containers]
        host.extra.update({**FOREIGN, **DAEMON, "STUB_CONTAINERS": table})
        values = {**RECORDED, "Container": "lab.test"}
        before = recorded_deployment(host, values, stack=None)
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), enter_menu(), no(),
                               yes()])
        assert run.returncode == 0, run.stderr
        (hardware,) = screens_named(run, "hardware")
        assert [line for line in hardware["text"].split("\n") if line.startswith("Docker:")] == [
            docker_line]
        (ptp,) = screens_named(run, "ptp")
        assert (ptp["items"], ptp["default"]) == (["container", "ptp-container", "none"], stack)
        assert printed_command(run.stdout) == (
            sorted(["DRIVERS=ppk2", *passed_settings(host.docker_dir, values)]),
            ["bash", str(host.install_docker_sh), "--ptp", stack])
        assert_nothing_changed(host, before)

    def test_the_recorded_stack_is_the_launch_directory_s(self, host):
        # A CM4: the launch .env records host, a directory typed under Change
        # ptp-container. container chosen first; Cancel on the control
        # endpoint: the PPS/PTP menu, container (the answer) focused; Esc
        # there keeps it (amendment 4, 1.1), to the drivers; the MV2 alone
        # then withdraws container, so the menu falls back to its
        # preselection: the launch .env's host, never the typed directory's
        # ptp-container (offered there), nor the MV2 alone's new-install none.
        other = host.root / "srv" / "other"
        before = recorded_deployment(host, stack="host")
        other_before = recorded_deployment(host, STALE, stack="ptp-container", directory=other)
        mv2, given = mv2_on(host)
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("container"),
                               yes(), text("new-image"), text("new-container"), text("new-project"),
                               text(str(other)), cancel("inputbox"),
                               esc("menu"), checklist("adecwatts"), menu("none"),
                               no(), *mv2, yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", *["input"] * 5, "ptp", "drivers", "ptp",
                              "names", "mv2_action", "mv2_config", "mv2_port", "summary"]
        ptps = screens_named(run, "ptp")
        assert [highlighted(screen) for screen in ptps] == ["host", "container", "host"]
        assert "ptp-container" in ptps[2]["items"] and "container" not in ptps[2]["items"]
        assert MV2_ALONE_NEW_DEFAULT != "host"
        mixed = {**RECORDED, "Image": "new-image", "Container": "new-container",
                 "Compose project": "new-project"}
        assert screens_named(run, "names")[1]["text"] == names_text(other, mixed)
        assert printed_command(run.stdout) == (
            sorted(["DRIVERS=adecwatts", *given, *passed_settings(other, mixed)]),
            ["bash", str(host.install_docker_sh), "--ptp", "none"])
        assert_nothing_changed(host, before)
        assert {path.name: path.read_bytes() for path in other.iterdir()} == other_before

    @pytest.mark.parametrize("kind", [
        pytest.param("unreadable", marks=pytest.mark.skipif(
            os.geteuid() == 0, reason="root reads a file of mode 000")),
        "directory"])
    def test_an_env_it_cannot_read_is_no_env(self, host, kind):
        # A CM4, a non-root dry run: nothing seeded (the names screen shows
        # the defaults), no recorded stack (a new install's container, not
        # the none it holds), today's command, and no error from reading it.
        env = host.docker_dir / ".env"
        if kind == "unreadable":
            before = recorded_deployment(host, stack="none")
            env.chmod(0)
        else:
            host.docker_dir.mkdir(parents=True)
            (host.docker_dir / "docker-compose.yml").write_text("# the deployment manifest\n")
            env.mkdir()
            (env / "MONITORING_PTP_STACK=none").write_text("MONITORING_CONTAINER=rec-container\n")
            before = None
        try:
            run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), enter_menu(),
                                   no(), yes()])
        finally:
            if kind == "unreadable":
                env.chmod(0o644)
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", "summary"]
        assert highlighted(screens_named(run, "ptp")[0]) == "container"
        (shown,) = screens_named(run, "names")
        assert shown["text"] == names_text(host.docker_dir, DEFAULT_SETTINGS)
        assert printed_command(run.stdout) == (
            docker_env(host, "DRIVERS=ppk2"), ["bash", str(host.install_docker_sh), "--ptp", "container"])
        assert str(env) not in run.stdout and str(env) not in run.stderr, (run.stdout, run.stderr)
        if before is not None:
            assert {path.name: path.read_bytes() for path in host.docker_dir.iterdir()} == before

    def test_change_prefills_recorded_values_starting_with_a_dash(self, host):
        # whiptail takes an initial value starting with '-' for an option
        # unless it follows "--": the inputs show the raw values, valid ones
        # typed over them are taken.
        host.model(PI4B)
        values = {**RECORDED, "Image": "--bogus", "Container": "-x", "Control endpoint": "-9100"}
        before = recorded_deployment(host, values)
        run = run_setup(host, [*TO_NAMES, yes(), text("rec-image"), text("rec-container"),
                               text("rec-project"), text(str(host.docker_dir)),
                               text("127.0.0.1:9100"), text("127.0.0.1:9101"), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "names", *["input"] * 6, "summary"]
        assert screens_named(run, "names")[0]["text"] == names_text(
            host.docker_dir, values, ("Image", "Container", "Control endpoint"))
        assert [screen["init"] for screen in screens_named(run, "input")] == [
            "--bogus", "-x", "rec-project", str(host.docker_dir), "-9100", "127.0.0.1:9101"]
        assert printed_command(run.stdout) == (
            sorted(["DRIVERS=ppk2", *passed_settings(host.docker_dir, RECORDED)]),
            ["bash", str(host.install_docker_sh), "--ptp", "none"])
        assert_nothing_changed(host, before)

    # A value starting with '-' typed in each Change input but the directory:
    # (the value, its refusal box), the inputs' valid answers otherwise.
    DASHED = {"image": ("--bogus", IMAGE_REFUSAL), "container": ("-x", CONTAINER_REFUSAL),
              "project": ("-x", PROJECT_REFUSAL), "control": ("-x", ADDR_REFUSAL),
              "data": ("-x", ADDR_REFUSAL)}
    VALID = ["new-image", "new-container", "new-project", None, "192.0.2.50:9100",
             "192.0.2.50:9101"]

    @pytest.mark.parametrize("at", list(DASHED))
    def test_a_value_typed_with_a_leading_dash_is_refused_and_shown_again(self, host, at):
        # No .env. The refusal box names the value, then the input comes back
        # holding it; a valid answer is then taken.
        host.model(PI4B)
        index = ["image", "container", "project", None, "control", "data"].index(at)
        bad, refusal = self.DASHED[at]
        valid = [*self.VALID[:3], str(host.root / "srv" / "new"), *self.VALID[4:]]
        typed = [text(value) for value in valid]
        typed[index:index] = [text(bad)]
        run = run_setup(host, [*TO_NAMES, yes(), *typed, yes()])
        assert run.returncode == 0, run.stderr
        inits = [screen["init"] for screen in screens_named(run, "input")]
        assert inits[index + 1] == bad
        assert names(run) == [*START_NAMES, "names", *["input"] * (index + 1), "msgbox",
                              *["input"] * (6 - index), "summary"]
        (box,) = screens_named(run, "msgbox")
        assert box["text"] == refusal.format(bad)
        settings = dict(zip(SETTING_LABELS, [*valid[:3], *valid[4:]]))
        assert printed_command(run.stdout) == (
            sorted(["DRIVERS=ppk2", *passed_settings(valid[3], settings)]),
            ["bash", str(host.install_docker_sh), "--ptp", "none"])
        assert_nothing_changed(host)


class TestRecordedMv2Port:
    """The recorded ADECWATTS_PORT preselects its link in the MV2's port menu (ADR 0019,
    amendment 3) when offered; an answer of the same run wins; not offered: the first."""

    @pytest.mark.parametrize(("ports", "highlight"), [
        # Two lines: the last wins (LINK_2, not the first offered).
        (lambda host: [host.port(LINK_1), host.port(LINK_2)], LINK_2),
        # A comment after it records nothing.
        (lambda host: [host.port(LINK_2), f"#ADECWATTS_PORT={host.port(LINK_1)}"], LINK_2),
        # The last empty: none recorded, the first offered.
        (lambda host: [host.port(LINK_2), ""], LINK_1),
        # Not offered (not plugged in): the first.
        (lambda host: [host.port(LINK_3)], LINK_1),
    ], ids=["last-wins", "comment-after", "empty-last", "not-offered"])
    def test_the_recorded_link_is_preselected(self, host, ports, highlight):
        host.model(PI4B)
        toml = host.toml()
        host.serial(LINK_1, "ttyUSB0")
        host.serial(LINK_2, "ttyUSB1")
        lines = [value if value.startswith("#") else f"ADECWATTS_PORT={value}"
                 for value in ports(host)]
        before = recorded_deployment(host, extra=tuple(lines))
        run = run_setup(host, [*to_mv2("docker", "adecwatts"), menu("existing"), text(str(toml)),
                               enter_menu(), yes()])
        assert run.returncode == 0, run.stderr
        (port_menu,) = screens_named(run, "mv2_port")
        assert (port_menu["items"], highlighted(port_menu)) == ([LINK_1, LINK_2], highlight)
        assert printed_command(run.stdout) == (
            sorted(["DRIVERS=adecwatts", f"ADECWATTS_CONFIG={toml}",
                    f"ADECWATTS_PORT={host.port(highlight)}",
                    *passed_settings(host.docker_dir, RECORDED)]),
            ["bash", str(host.install_docker_sh), "--ptp", "none"])
        assert_nothing_changed(host, before)

    def test_an_answer_of_the_run_wins_over_the_record(self, host):
        host.model(PI4B)
        toml = host.toml()
        host.serial(LINK_1, "ttyUSB0")
        host.serial(LINK_2, "ttyUSB1")
        before = recorded_deployment(host, extra=(f"ADECWATTS_PORT={host.port(LINK_2)}",))
        run = run_setup(host, [*to_mv2("docker", "adecwatts"), menu("existing"), text(str(toml)),
                               menu(LINK_1), no(),          # summary: Back, to the port
                               enter_menu(), yes()])
        assert run.returncode == 0, run.stderr
        assert [highlighted(screen) for screen in screens_named(run, "mv2_port")] == [LINK_2, LINK_1]
        assert printed_command(run.stdout)[0] == sorted([
            "DRIVERS=adecwatts", f"ADECWATTS_CONFIG={toml}", f"ADECWATTS_PORT={host.port(LINK_1)}",
            *passed_settings(host.docker_dir, RECORDED)])
        assert_nothing_changed(host, before)


class TestDeploymentTomlCopy:
    """The MV2's TOML input refuses the deployment's own copy on Docker (ADR 0019,
    amendment 3): a file that is the same file (bash ``-ef``) as
    ``<DOCKER_DIR>/adecwatts.toml``, DOCKER_DIR the directory the command deploys
    to, which install-docker.sh would copy onto itself. Refused in a box naming the
    value and that copy, the input asked again with the value; another file of
    that name, or bare metal, accepted. A Pi 4B."""

    @staticmethod
    def deployment_with_copy(host: Host, directory: Path | None = None) -> dict[str, bytes]:
        directory = directory or host.docker_dir
        recorded_deployment(host, DEFAULT_SETTINGS, directory=directory)
        (directory / "adecwatts.toml").write_text('[device]\nport = "/dev/ttyUSB0"\n')
        return {path.name: path.read_bytes() for path in directory.iterdir()}

    @pytest.mark.parametrize("msgbox", ["ok", "esc"])
    @pytest.mark.parametrize("kind", ["absolute", "symlink", "relative-through-a-linked-directory",
                                      "hard-link", "relative-with-dots"])
    def test_the_deployment_s_copy_is_refused(self, host, kind, msgbox):
        host.model(PI4B)
        if msgbox == "esc":
            host.extra["STUB_MSGBOX_STATUS"] = "255"
        before = self.deployment_with_copy(host)
        copy = host.docker_dir / "adecwatts.toml"
        if kind == "absolute":
            value = str(copy)
        elif kind == "symlink":
            (host.root / "mv2.toml").symlink_to(copy)
            value = str(host.root / "mv2.toml")
        elif kind == "relative-through-a-linked-directory":
            (host.root / "deployment").symlink_to(host.docker_dir, target_is_directory=True)
            value = "deployment/adecwatts.toml"
        elif kind == "hard-link":
            os.link(copy, host.root / "hard.toml")
            value = str(host.root / "hard.toml")
        else:
            value = "opt/./monitoring-docker/../monitoring-docker/adecwatts.toml"
        original = host.toml()
        port = host.serial(LINK_1, "ttyUSB0")
        run = run_setup(host, [*to_mv2("docker", "adecwatts"), menu("existing"), text(value),
                               text(str(original)), menu(LINK_1), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["docker"], "mv2_action", "mv2_config", "msgbox",
                              "mv2_config", "mv2_port", "summary"]
        (refusal,) = screens_named(run, "msgbox")
        assert refusal["text"] == TOML_COPY_REFUSAL.format(value, host.docker_dir)
        assert screens_named(run, "mv2_config")[1]["init"] == value
        assert printed_command(run.stdout) == (
            sorted(["DRIVERS=adecwatts", f"ADECWATTS_CONFIG={original}", f"ADECWATTS_PORT={port}",
                    *passed_settings(host.docker_dir, DEFAULT_SETTINGS)]),
            ["bash", str(host.install_docker_sh), "--ptp", "none"])
        assert_nothing_changed(host, before)

    @pytest.mark.parametrize("case", ["same-name-elsewhere", "bare-metal"])
    def test_another_file_or_bare_metal_takes_it(self, host, case):
        # The controls: a file of the same name and bytes in another
        # directory, taken on Docker; the deployment's copy itself on bare
        # metal, which has no such check.
        host.model(PI4B)
        before = self.deployment_with_copy(host)
        if case == "same-name-elsewhere":
            elsewhere = host.root / "other" / "adecwatts.toml"
            elsewhere.parent.mkdir()
            elsewhere.write_bytes((host.docker_dir / "adecwatts.toml").read_bytes())
            value = str(elsewhere)
        else:
            value = str(host.docker_dir / "adecwatts.toml")
        port = host.serial(LINK_1, "ttyUSB0")
        docker = case != "bare-metal"
        run = run_setup(host, [*to_mv2("docker" if docker else "bare-metal", "adecwatts"),
                               menu("existing"), text(value), *([menu(LINK_1)] if docker else []),
                               yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["docker" if docker else "bare-metal"], "mv2_action",
                              "mv2_config", *(["mv2_port"] if docker else []), "summary"]
        if docker:
            six = passed_settings(host.docker_dir, DEFAULT_SETTINGS)
            assert printed_command(run.stdout) == (
                sorted(["DRIVERS=adecwatts", f"ADECWATTS_CONFIG={value}",
                        f"ADECWATTS_PORT={port}", *six]),
                ["bash", str(host.install_docker_sh), "--ptp", "none"])
        else:
            assert printed_command(run.stdout) == bare_command(host, "adecwatts", value)
        assert_nothing_changed(host, before)

    def test_a_changed_directory_s_copy_is_refused_and_the_launch_one_taken(self, host):
        host.model(PI4B)
        before = self.deployment_with_copy(host)
        test_dir = host.root / "srv-test"
        test_before = self.deployment_with_copy(host, test_dir)
        launch_copy = host.docker_dir / "adecwatts.toml"
        port = host.serial(LINK_1, "ttyUSB0")
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("adecwatts"), yes(),
                               text("test-image"), text("test-container"), text("test-project"),
                               text(str(test_dir)), text("127.0.0.1:9200"), text("127.0.0.1:9201"),
                               menu("existing"), text(str(test_dir / "adecwatts.toml")),
                               text(str(launch_copy)), menu(LINK_1), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "names", *["input"] * 6, "mv2_action", "mv2_config",
                              "msgbox", "mv2_config", "mv2_port", "summary"]
        (refusal,) = screens_named(run, "msgbox")
        assert refusal["text"] == TOML_COPY_REFUSAL.format(test_dir / "adecwatts.toml", test_dir)
        assert printed_command(run.stdout) == (
            sorted(["DRIVERS=adecwatts", f"ADECWATTS_CONFIG={launch_copy}", f"ADECWATTS_PORT={port}",
                    *passed_settings(test_dir, {
                        "Image": "test-image", "Container": "test-container",
                        "Compose project": "test-project", "Control endpoint": "127.0.0.1:9200",
                        "Data endpoint": "127.0.0.1:9201"})]),
            ["bash", str(host.install_docker_sh), "--ptp", "none"])
        assert_nothing_changed(host, before)
        assert {path.name: path.read_bytes() for path in test_dir.iterdir()} == test_before

    def test_back_to_change_the_directory_checks_it_again(self, host):
        # Kept first: srv-test's copy is another file, taken. Back to the
        # screen, Change to srv-test: the same TOML is now the deployment's
        # copy, refused.
        host.model(PI4B)
        before = self.deployment_with_copy(host)
        test_dir = host.root / "srv-test"
        self.deployment_with_copy(host, test_dir)
        toml = test_dir / "adecwatts.toml"
        original = host.toml()
        port = host.serial(LINK_1, "ttyUSB0")
        run = run_setup(host, [
            yes(), yes(), menu("docker"), checklist("adecwatts"), no(),
            menu("existing"), text(str(toml)), menu(LINK_1),
            no(),                                   # summary: Back
            esc("menu"), esc("menu"),               # port, action: back to the screen
            yes(), text("monitoring-service"), text("monitoring-service"), text("monitoring"),
            text(str(test_dir)), text("0.0.0.0:9000"), text("0.0.0.0:9001"),
            menu("existing"), text(str(toml)), text(str(original)), enter_menu(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "names", "mv2_action", "mv2_config", "mv2_port",
                              "summary", "mv2_port", "mv2_action", "names", *["input"] * 6,
                              "mv2_action", "mv2_config", "msgbox", "mv2_config", "mv2_port",
                              "summary"]
        (refusal,) = screens_named(run, "msgbox")
        assert refusal["text"] == TOML_COPY_REFUSAL.format(toml, test_dir)
        first, last = screens_named(run, "summary")
        assert f"Adecwatts:    TOML {toml}, port {port}" in first["text"].split("\n")
        assert printed_command(run.stdout) == (
            sorted(["DRIVERS=adecwatts", f"ADECWATTS_CONFIG={original}", f"ADECWATTS_PORT={port}",
                    *passed_settings(test_dir, DEFAULT_SETTINGS)]),
            ["bash", str(host.install_docker_sh), "--ptp", "none"])
        assert_nothing_changed(host, before)


class TestMv2TemplateSave:
    """Saving an editable example never silently selects it as configured TOML."""

    @pytest.mark.parametrize("target", ["bare-metal", "docker"])
    @pytest.mark.parametrize("custom", [False, True], ids=["default", "path-with-spaces"])
    def test_saved_template_is_verbatim_persistent_and_not_automatically_selected(self, host,
                                                                               target, custom):
        host.model(PI4B)
        destination = host.root / ("my mv2/example config.toml" if custom else "adecwatts.toml")
        destination.parent.mkdir(exist_ok=True)
        configured = host.toml("configured.toml")
        host.serial(LINK_1, "ttyUSB0")
        template = host.setup_sh.parent / "adecwatts/examples/adecwatts.example.toml"
        expected = template.read_bytes()
        run = run_setup(host, [*to_mv2(target, "adecwatts"), menu("save"), text(str(destination)),
                               menu("existing"), text(str(configured)),
                               *([menu(LINK_1)] if target == "docker" else []), yes()], as_root=True)
        assert run.returncode == 0, run.stderr
        actions = screens_named(run, "mv2_action")
        assert len(actions) == 2
        for action in actions:
            assert action["items"] == ["existing", "save"]
            assert action["descriptions"] == ["Use existing TOML", "Save example TOML"]
            assert highlighted(action) == "existing"
        saves = [screen for screen in run.screens if screen["kind"] == "inputbox"
                 and screen["text"].startswith("Save example TOML")]
        assert len(saves) == 1 and saves[0]["init"] == str(host.root / "adecwatts.toml")
        assert screens_named(run, "mv2_config")[0]["init"] == ""
        guidance = next(screen["text"] for screen in run.screens
                        if screen["kind"] == "msgbox" and "another terminal" in screen["text"])
        for term in ("serial port", "serial numbers", "modules", "channels", "Use existing TOML"):
            assert term in guidance
        assert destination.read_bytes() == expected
        assert destination.stat().st_mode & 0o777 == 0o644
        shutil.rmtree(host.setup_sh.parent)
        assert destination.read_bytes() == expected
        _, environment = host.installer_run()
        key = "ADECWATTS_CONFIG" if target == "docker" else "MONITORING_ADECWATTS_CONFIG"
        assert environment[key] == str(configured)

    @pytest.mark.parametrize("bad", ["existing", "directory", "dangling", "missing-parent", "transient",
                                    "transient-symlink", "transient-sibling"])
    def test_refused_destinations_preserve_existing_files_and_require_config(self, host, bad):
        host.model(PI4B)
        configured = host.toml()
        destination = host.root / "example.toml"
        if bad == "existing":
            destination.write_bytes(b"operator content\n")
        elif bad == "directory":
            destination.mkdir()
        elif bad == "dangling":
            destination.symlink_to(host.root / "missing.toml")
        elif bad == "missing-parent":
            destination = host.root / "missing" / "example.toml"
        else:
            host.extra["MONITORING_WIZARD_TEMP_ROOT"] = str(host.setup_sh.parent)
            if bad == "transient-sibling":
                host.extra["MONITORING_WIZARD_TEMP_ROOT"] = str(host.root)
            elif bad == "transient-symlink":
                (host.root / "linked-source").symlink_to(host.setup_sh.parent, target_is_directory=True)
                destination = host.root / "linked-source" / "example.toml"
            else:
                destination = host.setup_sh.parent / "example.toml"
        run = run_setup(host, [*to_mv2("bare-metal", "adecwatts"), menu("save"), text(str(destination)),
                               menu("existing"), text(str(configured)), yes()], as_root=True)
        assert run.returncode == 0, run.stderr
        assert len(screens_named(run, "mv2_action")) == 2
        assert screens_named(run, "mv2_config")[0]["init"] == ""
        if bad == "existing":
            assert destination.read_bytes() == b"operator content\n"
        elif bad == "directory":
            assert destination.is_dir() and list(destination.iterdir()) == []
        elif bad == "dangling":
            assert destination.is_symlink() and not destination.exists()
        else:
            assert not destination.exists()
        assert not list(destination.parent.glob(".adecwatts-example.*"))

    @pytest.mark.parametrize("without_curl", [False, True], ids=["root", "root-without-curl"])
    def test_dry_save_creates_nothing_and_still_requires_configured_file(self, host, without_curl,
                                                                       tools_without_curl):
        host.model(PI4B)
        if without_curl:
            host.without_curl(tools_without_curl)
        configured = host.toml()
        destination = host.root / "adecwatts.toml"
        run = run_setup(host, [*to_mv2("bare-metal", "adecwatts"), menu("save"), text(str(destination)),
                               menu("existing"), text(str(destination)), text(str(configured)), yes()],
                        "--dry-run", as_root=True)
        assert run.returncode == 0, run.stderr
        assert not destination.exists()
        assert screens_named(run, "not_readable")[0]["text"] == f"Not a readable file: {destination}"
        assert any("Dry run:" in screen["text"] and "no file written" in screen["text"]
                   for screen in run.screens if screen["kind"] == "msgbox")
        assert_nothing_changed(host)

    def test_action_and_config_escape_keep_other_docker_choices(self, host):
        host.model(PI4B)
        configured = host.toml("chosen configured.toml")
        host.serial(LINK_1, "ttyUSB0")
        port = host.serial(LINK_2, "ttyUSB1")
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2", "adecwatts"),
                               *TestInstallerFollowupScreens.service_answers(
                                   "docker", "192.0.2.10:9200", "192.0.2.55:9201"),
                               menu("existing"), text(str(configured)), menu(LINK_2), no(),
                               cancel("menu"), esc("menu"), no(),
                               menu("existing"), esc("inputbox"), no(),
                               menu("existing"), text(str(configured)), enter_menu(), yes()])
        assert run.returncode == 0, run.stderr
        assert printed_command(run.stdout)[0] == sorted([
            "DRIVERS=ppk2,adecwatts", "MONITORING_IMAGE_NAME=test-image",
            "MONITORING_CONTAINER=test-container", "MONITORING_PROJECT=test-project",
            "MONITORING_DOCKER_DIR=/srv/test-monitoring", "MONITORING_CONTROL_ADDR=192.0.2.10:9200",
            "MONITORING_DATA_ADDR=192.0.2.55:9201", f"ADECWATTS_CONFIG={configured}",
            f"ADECWATTS_PORT={port}"])
        assert [screen["init"] for screen in screens_named(run, "mv2_config")] == [
            "", str(configured), str(configured)]
        assert [highlighted(screen) for screen in screens_named(run, "mv2_port")] == [
            LINK_1, LINK_2, LINK_2]
        assert_nothing_changed(host)

    @pytest.mark.parametrize("back", [cancel("inputbox"), esc("inputbox")], ids=["cancel", "esc"])
    def test_cancel_save_destination_returns_menu_and_preserves_config(self, host, back):
        host.model(PI4B)
        configured = host.toml()
        run = run_setup(host, [*to_mv2("bare-metal", "adecwatts"), menu("existing"),
                               text(str(configured)), no(), menu("save"), back, menu("existing"),
                               text(str(configured)), yes()])
        assert run.returncode == 0, run.stderr
        assert screens_named(run, "mv2_config")[-1]["init"] == str(configured)
        assert not (host.root / "adecwatts.toml").exists()
        assert len(screens_named(run, "mv2_action")) == 3
        assert_nothing_changed(host)

    @pytest.mark.parametrize("back", [cancel("inputbox"), esc("inputbox")], ids=["cancel", "esc"])
    def test_cancel_save_destination_offers_the_default_again(self, host, back):
        # docs/installation.md: the destination defaults to adecwatts.toml in
        # the directory the wizard was started from. Cancel or Esc on it
        # (which clears the answer) leaves that default for the next save, not
        # an empty field, after a refused typed destination too.
        host.model(PI4B)
        configured = host.toml()
        typed = host.root / "missing" / "mine.toml"  # its parent missing: refused
        run = run_setup(host, [*to_mv2("bare-metal", "adecwatts"), menu("save"), back,
                               menu("save"), text(str(typed)), menu("save"), back,
                               menu("save"), back, menu("existing"), text(str(configured)), yes()])
        assert run.returncode == 0, run.stderr
        assert len(screens_named(run, "mv2_action")) == 5
        saves = [screen["init"] for screen in run.screens if screen["kind"] == "inputbox"
                 and screen["text"].startswith("Save example TOML")]
        default = str(host.root / "adecwatts.toml")
        assert len(saves) == 4, saves
        # The third, after the refusal, is not this rule's.
        assert (saves[0], saves[1], saves[3]) == (default, default, default)
        assert not (host.root / "adecwatts.toml").exists() and not typed.parent.exists()
        assert screens_named(run, "mv2_config")[-1]["init"] == ""
        assert_nothing_changed(host)

    def test_sudo_saved_template_belongs_to_invoking_user(self, host):
        host.model(PI4B)
        uid, gid = (65534, 65534) if os.geteuid() == 0 else (os.geteuid(), os.getegid())
        host.extra.update({"SUDO_USER": "invoking-user", "SUDO_UID": str(uid), "SUDO_GID": str(gid)})
        destination = host.root / "adecwatts.toml"
        configured = host.toml()
        run = run_setup(host, [*to_mv2("bare-metal", "adecwatts"), menu("save"), text(str(destination)),
                               menu("existing"), text(str(configured)), yes()], as_root=True)
        assert run.returncode == 0, run.stderr
        assert (destination.stat().st_uid, destination.stat().st_gid) == (uid, gid)
        assert destination.stat().st_mode & 0o777 == 0o644

    @pytest.mark.parametrize("back", [cancel("menu"), esc("menu")], ids=["cancel", "esc"])
    def test_action_menu_back_preserves_previous_config(self, host, back):
        host.model(PI4B)
        configured = host.toml()
        run = run_setup(host, [*to_mv2("bare-metal", "adecwatts"), menu("existing"),
                               text(str(configured)), no(), back,
                               yes(), text("0.0.0.0:9000"), text("0.0.0.0:9001"),
                               menu("existing"), text(str(configured)), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["bare-metal"], "mv2_action", "mv2_config", "summary",
                              "mv2_action", "service", "input", "input", "mv2_action",
                              "mv2_config", "summary"]
        assert screens_named(run, "mv2_config")[-1]["init"] == str(configured)
        assert_nothing_changed(host)

    def test_aborting_after_save_keeps_template_and_explains_that_it_remains(self, host):
        # Once nested in a module-level function and never collected. Back
        # from the action menu to the welcome, then Abort: the saved example
        # stays, the abort question says so, and nothing was installed.
        host.model(PI4B)
        destination = host.root / "adecwatts.toml"
        run = run_setup(host, [*to_mv2("bare-metal", "adecwatts"), menu("save"), text(str(destination)),
                               esc("menu"), esc("yesno"), esc("checklist"), esc("menu"),
                               no(), no(), yes()], as_root=True)
        assert run.returncode == 1, run.stderr
        assert names(run) == [*TO_MV2_NAMES["bare-metal"], "mv2_action", "input", "msgbox",
                              "mv2_action", "service", "drivers", "target", "hardware", "welcome",
                              "abort"]
        assert destination.read_bytes() == (host.setup_sh.parent /
                                            "adecwatts/examples/adecwatts.example.toml").read_bytes()
        assert screens_named(run, "abort")[0]["text"] == (
            "Abort the installation? Saved example TOMLs will be kept.")
        assert not host.record.exists()
        assert not host.log_file.exists()
        assert not host.install_dir.exists()
        assert not host.docker_dir.exists()


class TestMv2TemplateFailures:
    """Publication failures retain operator files and remove staged temporaries."""

    @staticmethod
    def save(host, destination, *, failure="", race=""):
        bin_dir = host.root / "save-tools"
        bin_dir.mkdir()
        events = host.root / "save-events.jsonl"
        wrapper = r'''import json, os, pathlib, subprocess, sys
name = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
with open(os.environ["SAVE_EVENTS"], "a") as log:
    log.write(json.dumps([name, args]) + "\n")
if os.environ.get("SAVE_FAIL") == name:
    sys.exit(44)
if name == "ln" and os.environ.get("SAVE_RACE"):
    target = pathlib.Path(args[-1])
    race = os.environ["SAVE_RACE"]
    if race == "file":
        target.write_bytes(b"concurrent operator content\n")
    elif race == "symlink":
        target.symlink_to(target.parent / "missing.toml")
    else:
        target.mkdir()
sys.exit(subprocess.run(["/usr/bin/" + name, *args], timeout=5).returncode)
'''
        for name in ("cat", "chmod", "chown", "ln", "mktemp"):
            path = bin_dir / name
            path.write_text(f"#!{sys.executable}\n{wrapper}")
            path.chmod(0o755)
        environment = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
                       "SAVE_EVENTS": str(events), "SAVE_FAIL": failure, "SAVE_RACE": race,
                       "SUDO_USER": "invoking-user", "SUDO_UID": str(os.geteuid()),
                       "SUDO_GID": str(os.getegid())}
        command = "\n".join([f"source {shlex.quote(str(host.setup_sh))}",
                              "is_root() { return 0; }",
                              f"save_template adecwatts {shlex.quote(str(destination))}"])
        result = subprocess.run(["bash", "-c", command], cwd=host.root, env=environment,
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
        calls = [json.loads(line) for line in events.read_text().splitlines()]
        assert not list(destination.parent.glob(".adecwatts-example.*"))
        return result, calls

    @pytest.mark.parametrize("failure", ["mktemp", "cat", "chmod", "chown", "ln"])
    def test_each_save_stage_failure_cleans_up_without_publishing(self, host, failure):
        destination = host.root / "example.toml"
        result, calls = self.save(host, destination, failure=failure)
        assert result.returncode != 0
        assert not destination.exists() and not destination.is_symlink()
        expected = ["mktemp", "cat", "chmod", "chown", "ln"]
        assert [name for name, _ in calls] == expected[:expected.index(failure) + 1]
        assert "Saved the example" not in result.stdout

    @pytest.mark.parametrize("race", ["file", "symlink", "directory"])
    def test_concurrent_destination_is_never_overwritten(self, host, race):
        destination = host.root / "example.toml"
        result, calls = self.save(host, destination, race=race)
        assert result.returncode != 0
        assert [name for name, _ in calls] == ["mktemp", "cat", "chmod", "chown", "ln"]
        if race == "file":
            assert destination.read_bytes() == b"concurrent operator content\n"
        elif race == "symlink":
            assert destination.is_symlink()
            assert destination.readlink() == host.root / "missing.toml"
        else:
            assert destination.is_dir() and list(destination.iterdir()) == []
        assert "without overwriting" in result.stderr


@pytest.mark.parametrize("saved", [False, True], ids=["no-save", "saved-copy"])
def test_aborting_after_template_work_reports_kept_files_truthfully(host, saved):
    host.model(PI4B)
    destination = host.root / "adecwatts.toml"
    template = host.setup_sh.parent / "adecwatts/examples/adecwatts.example.toml"
    expected = template.read_bytes()
    save = [menu("save"), text(str(destination))] if saved else []
    run = run_setup(host, [*to_mv2("bare-metal", "adecwatts"), *save,
                           esc("menu"), esc("yesno"), esc("checklist"), esc("menu"),
                           no(), no(), yes()], as_root=True)
    assert run.returncode == 1, run.stderr
    assert run.screens[-1]["text"] == (
        "Abort the installation? Saved example TOMLs will be kept." if saved else
        "Abort the installation? Nothing has been changed.")
    if saved:
        shutil.rmtree(host.setup_sh.parent)
        assert destination.read_bytes() == expected
    else:
        assert not destination.exists()
    assert not host.record.exists() and not host.log_file.exists()


@pytest.mark.parametrize("status", [1, 255], ids=["cancel", "esc"])
def test_canceling_the_data_endpoint_retains_the_previous_pair(host, status):
    """Neither the control typed nor the data suggestion is taken before the data's own OK."""
    command = "\n".join([
        f"source {shlex.quote(str(host.setup_sh))}",
        "CONTROL_ADDR=192.0.2.10:9200; DATA_ADDR=192.0.2.10:9201",
        "DATA_IP_INDEPENDENT=0",
        'ui_input() { case "$1" in Control*) echo 192.0.2.20:9200 ;; '
        f'Data*) return {status} ;; esac; }}',
        "rc=0; ask_endpoints || rc=$?",
        'printf "%s\\n" "$rc" "$CONTROL_ADDR" "$DATA_ADDR" "$DATA_IP_INDEPENDENT"',
    ])
    result = subprocess.run(["bash", "-c", command], cwd=host.root, env=host.env(),
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["1", "192.0.2.10:9200", "192.0.2.10:9201", "0"]
    assert_nothing_changed(host)


# ------------------------------------------ the MCP39F511N in the wizard ----
#
# ADR 0023, its wizard addendum "The MCP39F511N in the wizard", with the
# Adecwatts MV2's screens (ADR 0021 A1) as the model. The drivers checklist's
# fourth item, mcp39f: an MCP2221 (04d8:00dd, the board's USB bridge, a
# generic chip) reported, never ticked by detection. Records drivers only
# (adecwatts, mcp39f, either or both) on Docker: no container stack. After the
# MV2's two steps: the MCP39F's configuration (an action menu, Save example
# TOML, then its TOML; on Docker, or bare metal with the TCP unit) and its
# port (Docker only: the /dev/serial/by-id links whose tty's USB device is an
# MCP2221; a CDC ACM tty's "device" is the USB interface, so the USB device is
# device/..). Docker's command gets MCP39F_CONFIG and MCP39F_PORT, bare metal
# with the unit MONITORING_MCP39F_CONFIG, each after the MV2's; the summary
# and a real run's last screen an MCP39F: line after the Adecwatts one. Cancel
# or Esc on each new screen goes back one step and changes no answer; the
# wizard's own environment is no source.

MCP2221_IDS = ("04d8", "00dd")
# Other chips' IDs beside the MCP2221's: Microchip's next product, the same
# product of other vendors.
NOT_MCP2221 = {"microchip-00de": ("04d8", "00de"), "microchip-000a": ("04d8", "000a"),
               "00dd-of-another-vendor": ("04d9", "00dd"), "00dd-of-wch": ("1a86", "00dd")}
WELCOME_LINE = "This wizard installs monitoring for PPK2, PicoScope, Adecwatts MV2 and MCP39F511N."
MCP_TOML_TEXT = ("MCP39F511N: configured TOML on this host (edit the serial port, device name, "
                 "channels and register resolutions first):")
SAVE_TEXT = "Save example TOML to a persistent file (an existing writable parent; no overwrite):"
MCP_GUIDANCE = ("Edit the serial port, the device name, the channels and the board's register "
                "resolutions (mcp39f/docs/configuration.md) in another terminal. Then choose Use "
                "existing TOML and select the configured file. A dry run saves nothing; copy and "
                "edit the example separately if needed.")
MCP_PORT_TEXT = ("MCP39F511N: its serial port (an MCP2221). The TOML must name it as "
                 "{}/serial/by-id/<name>: the container sees it at that path.")
MCP_NO_PORT_TEXT = ("MCP39F511N: no MCP2221 serial port in {}/serial/by-id. Plug the meter's USB "
                    "cable in, then Rescan.")
MCP_COPY_REFUSAL = ("{}: this is the deployment's copy ({}/mcp39f.toml), which the install "
                    "replaces: give the original or a copy elsewhere.")
BACKSLASH_REFUSAL = ("{}: a newline or a backslash cannot go into /etc/default/monitoring-service, "
                     "which the TCP unit reads.")
MCP39F_CONTAINER_NOTE = ("Not offered: container (with the MCP39F511N alone the container runs "
                         "unprivileged, without the stack: ptp-container runs it in a container of "
                         "its own; MCP39F runs use the host clock).")
RECORDS_CONTAINER_NOTE = ("Not offered: container (with the Adecwatts MV2 and the MCP39F511N alone "
                          "the container runs unprivileged, without the stack: ptp-container runs "
                          "it in a container of its own; their runs use the host clock).")
ABORT_SAVED = "Abort the installation? Saved example TOMLs will be kept."
ABORT_NOTHING = "Abort the installation? Nothing has been changed."
MCP_NAMES = ["mcp39f_action", "mcp39f_config", "mcp39f_port"]
MV2_NAMES = ["mv2_action", "mv2_config", "mv2_port"]
# The records drivers' settings, in the order the commands pass them.
RECORD_SETTINGS = ("ADECWATTS_CONFIG", "ADECWATTS_PORT", "MCP39F_CONFIG", "MCP39F_PORT",
                   "MONITORING_ADECWATTS_CONFIG", "MONITORING_MCP39F_CONFIG")
# The USB devices of TestDrivers, and the MCP2221.
MCP2221_USB = ("1-4", "04d8", "00dd")


def mcp_link(serial: str) -> str:
    """An MCP2221's name in /dev/serial/by-id, as udev gives it (its serial number set)."""
    return f"usb-Microchip_Technology_Inc._MCP2221_USB-I2C_UART_Combo_{serial}-if00"


MCP_1, MCP_2, MCP_3 = mcp_link("0001"), mcp_link("0002"), mcp_link("0010")
# An MCP2221 whose product string its maker rewrote: its name says nothing of
# the chip (before the others by name).
MCP_MAKER = "usb-Acme_Power_Meter_A1-if00"


def acm_port(sys_root: Path, dev_root: Path, name: str, tty: str, usb=MCP2221_IDS, *,
             hub=("2109", "2813"), node: bool = True, sysfs: bool = True,
             target: str | None = None) -> None:
    """A CDC ACM serial port (an MCP2221's) as udev and the kernel lay it out.

    ``sys_root/devices/platform/usb3/3-<tty>`` is a hub (``hub``: its
    idVendor and idProduct), the USB device ``3-<tty>.2`` under it holds
    ``usb``, its interface ``3-<tty>.2:1.0`` the tty: ``class/tty/<tty>``
    links to ``<interface>/tty/<tty>``, whose ``device`` links back to the
    interface. So ``device/..`` is the USB device, ``device/../..`` the hub.
    ``dev_root/serial/by-id/<name>`` links to ``../../<tty>`` (``node``
    False: missing, the link dangles), or to ``target`` (an absolute path, a
    real character device, whose basename is then the tty). ``sysfs`` False:
    no sysfs entry at all.
    """
    tty_name = Path(target).name if target else tty
    if sysfs:
        hub_dir = sys_root / "devices" / "platform" / "usb3" / f"3-{tty_name}"
        hub_dir.mkdir(parents=True)
        (hub_dir / "idVendor").write_text(f"{hub[0]}\n")
        (hub_dir / "idProduct").write_text(f"{hub[1]}\n")
        device = hub_dir / f"{hub_dir.name}.2"
        device.mkdir()
        (device / "idVendor").write_text(f"{usb[0]}\n")
        (device / "idProduct").write_text(f"{usb[1]}\n")
        interface = device / f"{device.name}:1.0"
        entry = interface / "tty" / tty_name
        entry.mkdir(parents=True)
        (entry / "device").symlink_to(f"../../../{interface.name}")
        classes = sys_root / "class" / "tty"
        classes.mkdir(parents=True, exist_ok=True)
        (classes / tty_name).symlink_to(os.path.relpath(entry, classes))
    by_id = dev_root / "serial" / "by-id"
    by_id.mkdir(parents=True, exist_ok=True)
    if target:
        (by_id / name).symlink_to(target)
        return
    (by_id / name).symlink_to(f"../../{tty}")
    if node:
        (dev_root / tty).touch()


def mcp_port(host: Host, name: str, tty: str = "", usb=MCP2221_IDS, **options) -> str:
    """A CDC ACM port on this host (:func:`acm_port`); its by-id path."""
    acm_port(Path(host.probes["SYS_ROOT"]), Path(host.probes["DEV_ROOT"]), name, tty, usb,
             **options)
    return host.port(name)


def mcp_plug(host: Host, name: str, tty: str) -> list[str]:
    """A hook (the stub's fourth element) plugging an MCP2221 in: ``name`` to ``tty``."""
    staging = host.root / f"plugged-{tty}"
    acm_port(staging / "sys", staging / "dev", name, tty)
    return ["cp", "-a", f"{staging}/.", f"{host.root}/"]


def mcp_toml(host: Host, relative: str = "meter.toml") -> Path:
    """A readable TOML for the MCP39F511N under this host's root."""
    path = host.root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('[[device]]\nname = "meter1"\nport = "/dev/serial/by-id/x"\n')
    return path


def mcp39f_on(host: Host) -> tuple[list, list[str]]:
    """An MCP39F511N on this host as install-docker.sh accepts it: a readable TOML, and an
    MCP2221's by-id link to a character device (/dev/zero: its ``-c``).

    Returns the answers of its three screens (Use existing TOML, that TOML, that
    link), and the Docker command's variables they give.
    """
    toml = mcp_toml(host)
    port = mcp_port(host, MCP_1, target="/dev/zero")
    return ([menu("existing"), text(str(toml)), menu(MCP_1)],
            [f"MCP39F_CONFIG={toml}", f"MCP39F_PORT={port}"])


def command_words(stdout: str) -> list[str]:
    """The words of the one installer command line in ``stdout``, in order."""
    (line,) = command_lines(stdout)
    return shlex.split(line)


def record_order(words: list[str]) -> list[str]:
    """The records drivers' settings a command passes, by name, in its order."""
    return [word.split("=", 1)[0] for word in words if word.split("=", 1)[0] in RECORD_SETTINGS]


def record_lines(text: str, prefix: str = "") -> list[str]:
    """The Adecwatts: and MCP39F: lines of a summary or last screen, in order."""
    return [line for line in text.split("\n") if line.startswith(("Adecwatts:", "MCP39F:"))]


def mcp_docker(host: Host, drivers: str, toml, port, *extra: str,
               stack: str = "none") -> tuple[list[str], list[str]]:
    """Docker's command with the MCP39F511N's two settings (``extra``: the others)."""
    return (sorted(with_six(host, [f"DRIVERS={drivers}", f"MCP39F_CONFIG={toml}",
                                   f"MCP39F_PORT={port}", *extra])),
            ["bash", str(host.install_docker_sh), "--ptp", stack])


def mcp_bare(host: Host, drivers: str, toml, *extra: str,
             stack: str = "none") -> tuple[list[str], list[str]]:
    """Bare metal's command with the TCP unit on its default endpoints and the MCP39F's TOML."""
    return (sorted([f"DRIVERS={drivers}", *(["INSTALL_SERVICES=0"] if stack == "none" else []),
                    "MONITORING_CONTROL_ADDR=0.0.0.0:9000", "MONITORING_DATA_ADDR=0.0.0.0:9001",
                    f"MONITORING_MCP39F_CONFIG={toml}", *extra]),
            ["bash", str(host.install_sh), *(["--ptp", stack] if stack != "none" else []),
             "--tcp-service"])


class TestMcp39fDrivers:
    """The welcome and the drivers checklist with the MCP39F511N (ADR 0023), Pi 4B dry
    runs: the fourth item mcp39f, an MCP2221 reported found, never ticked by itself."""

    def test_the_welcome_names_it_on_its_first_line(self, host):
        run = run_setup(host, [yes(), no(), cancel("yesno"), yes()])
        assert run.returncode == 1, run.stderr
        assert names(run) == ["infobox", "welcome", "hardware", "welcome", "abort"]
        shown = screens_named(run, "welcome")[0]["text"].split("\n")
        assert shown[0] == WELCOME_LINE
        # The rest unchanged.
        assert shown[1:3] == ["PPS/PTP timestamps are available on supported hosts.", ""]
        assert shown[3].startswith("To install:  ")
        assert shown[4:] == ["Installed:   none", "",
                             "It detects the hardware first, offers only what this host can use,",
                             "and shows the exact command before running it.", "",
                             "Dry run: nothing will be changed."]
        assert_nothing_changed(host)

    @pytest.mark.parametrize("devices", [
        [], ["MCP2221"], ["MCP2221", "PPK2"], ["MCP2221", "PICO"], ["MCP2221", "CP2102"],
        ["MCP2221", "PPK2", "PICO", "CP2102"], ["PPK2", "PICO", "CP2102"],
    ], ids=["none", "mcp2221", "mcp2221-ppk2", "mcp2221-picoscope", "mcp2221-cp2102", "all-four",
            "all-but-mcp2221"])
    def test_an_mcp2221_is_reported_found_and_never_ticked(self, host, devices):
        host.model(PI4B)
        known = {"PPK2": TestDrivers.PPK2, "PICO": TestDrivers.PICO,
                 "CP2102": TestDrivers.CP2102, "MCP2221": MCP2221_USB}
        for device in devices:
            host.usb(*known[device])
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), no(), yes()])
        assert run.returncode == 0, run.stderr
        (drivers,) = screens_named(run, "drivers")
        assert drivers["items"] == [["ppk2", "ON"], ["picoscope", "ON" if "PICO" in devices else "OFF"],
                                    ["adecwatts", "OFF"], ["mcp39f", "OFF"]]
        assert drivers["labels"] == TestDrivers.labels("PPK2" in devices, "PICO" in devices,
                                                       "CP2102" in devices, "MCP2221" in devices)
        assert printed_command(run.stdout) == (
            docker_env(host, "DRIVERS=ppk2"), ["bash", str(host.install_docker_sh), "--ptp", "none"])
        assert_nothing_changed(host)

    @pytest.mark.parametrize("ids", list(NOT_MCP2221.values()), ids=list(NOT_MCP2221))
    def test_another_device_is_no_mcp2221(self, host, ids):
        host.model(PI4B)
        host.usb("1-4", *ids)
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), no(), yes()])
        assert run.returncode == 0, run.stderr
        (drivers,) = screens_named(run, "drivers")
        assert drivers["labels"][3] == TestDrivers.labels(False, False, False, False)[3]
        assert drivers["items"][3] == ["mcp39f", "OFF"]

    def test_the_mcp2221_leaves_the_hardware_screen_as_it_was(self, host):
        # Reported on the drivers screen only, as the CP2102. The control: a
        # PPK2 does change this screen.
        def hardware() -> str:
            run = run_setup(host, [yes(), no(), cancel("yesno"), yes()])
            assert run.returncode == 1
            return screens_named(run, "hardware")[0]["text"]
        before = hardware()
        host.usb(*MCP2221_USB)
        assert hardware() == before
        host.usb(*TestDrivers.PPK2)
        assert hardware() != before

    @pytest.mark.parametrize("ticked", [
        ["mcp39f"], ["ppk2", "mcp39f"], ["picoscope", "mcp39f"], ["adecwatts", "mcp39f"],
        ["ppk2", "picoscope", "adecwatts", "mcp39f"],
    ], ids=["alone", "ppk2", "picoscope", "adecwatts", "all-four"])
    @pytest.mark.parametrize("target", ["docker", "bare-metal"])
    def test_mcp39f_ticked_reaches_drivers_in_the_checklist_order(self, host, target, ticked):
        # Docker: the MV2's screens (with adecwatts), then the MCP39F's; bare
        # metal without the TCP unit: none.
        host.model(PI4B)
        host.usb(*MCP2221_USB)
        host.extra["STUB_LDCONFIG"] = LIBPS2000A
        mv2, mv2_settings = mv2_on(host) if "adecwatts" in ticked else ([], [])
        mcp, mcp_settings = mcp39f_on(host)
        docker = target == "docker"
        run = run_setup(host, [yes(), yes(), menu(target), checklist(*ticked), no(),
                               *((mv2 + mcp) if docker else []), yes()])
        assert run.returncode == 0, run.stderr
        drivers = ",".join(ticked)
        assert names(run) == [*START_NAMES, "names" if docker else "service",
                              *((mv2_names(mv2) + MCP_NAMES) if docker else []), "summary"]
        if docker:
            assert printed_command(run.stdout) == (
                docker_env(host, f"DRIVERS={drivers}", *mv2_settings, *mcp_settings),
                ["bash", str(host.install_docker_sh), "--ptp", "none"])
        else:
            assert printed_command(run.stdout) == (
                sorted([f"DRIVERS={drivers}", "INSTALL_SERVICES=0"]), ["bash", str(host.install_sh)])
        assert f"Drivers:      {drivers}" in screens_named(run, "summary")[0]["text"].split("\n")

    @pytest.mark.parametrize("plugged", [False, True], ids=["no-mcp2221", "mcp2221"])
    @pytest.mark.parametrize(("chosen", "again"), [
        (["mcp39f"], [["ppk2", "OFF"], ["picoscope", "OFF"], ["adecwatts", "OFF"], ["mcp39f", "ON"]]),
        (["ppk2", "mcp39f"],
         [["ppk2", "ON"], ["picoscope", "OFF"], ["adecwatts", "OFF"], ["mcp39f", "ON"]]),
        (["adecwatts", "mcp39f"],
         [["ppk2", "OFF"], ["picoscope", "OFF"], ["adecwatts", "ON"], ["mcp39f", "ON"]]),
        (["ppk2"], [["ppk2", "ON"], ["picoscope", "OFF"], ["adecwatts", "OFF"], ["mcp39f", "OFF"]]),
    ], ids=["mcp39f", "ppk2-mcp39f", "adecwatts-mcp39f", "ppk2-alone"])
    def test_back_to_the_drivers_shows_mcp39f_as_chosen(self, host, chosen, again, plugged):
        # Esc on the names back to the drivers, then Cancel there to the
        # target and Docker again: only the user's choice ticks mcp39f.
        host.model(PI4B)
        if plugged:
            host.usb(*MCP2221_USB)
        mv2, mv2_settings = mv2_on(host) if "adecwatts" in chosen else ([], [])
        mcp, mcp_settings = mcp39f_on(host) if "mcp39f" in chosen else ([], [])
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist(*chosen),
                               esc("yesno"),        # names: Esc, back to the drivers
                               cancel("checklist"),  # drivers: Back, to the target
                               menu("docker"), checklist(*chosen),
                               no(), *mv2, *mcp, yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "names", "drivers", "target", "drivers", "names",
                              *mv2_names(mv2), *(MCP_NAMES if mcp else []), "summary"]
        first, backed, last = screens_named(run, "drivers")
        assert first["items"] == [["ppk2", "ON"], ["picoscope", "OFF"], ["adecwatts", "OFF"],
                                  ["mcp39f", "OFF"]]
        assert (backed["items"], last["items"]) == (again, again)
        assert printed_command(run.stdout)[0] == docker_env(
            host, f"DRIVERS={','.join(chosen)}", *mv2_settings, *mcp_settings)

    @pytest.mark.parametrize(("answer", "expected"), [
        ("mcp39f\n", "mcp39f"),
        ("ppk2\npicoscope\nadecwatts\nmcp39f\n", "ppk2,picoscope,adecwatts,mcp39f"),
        ('adecwatts\n"mcp39f"\nmcp39f2\nmcp\nMCP39F\nmcp39f\n', "adecwatts,mcp39f"),
    ], ids=["alone", "all-four", "with-strays"])
    def test_the_answer_keeps_mcp39f_among_the_known_tags(self, tmp_path, answer, expected):
        # As test_the_answer_keeps_only_the_three_known_tags: step_drivers
        # sourced, its whiptail answering once, then Cancel.
        log, mark = tmp_path / "whiptail.log", tmp_path / "answered"
        whiptail = tmp_path / "whiptail"
        whiptail.write_text("\n".join([
            "#!/bin/sh",
            'box=other',
            'for arg in "$@"; do [ "$arg" = --checklist ] && box=checklist; done',
            f'echo "$box" >> {shlex.quote(str(log))}',
            f'if [ "$box" = checklist ] && [ ! -e {shlex.quote(str(mark))} ]; then',
            f'    : > {shlex.quote(str(mark))}',
            f"    printf %s {shlex.quote(answer)} >&2",
            "    exit 0",
            "fi",
            "exit 1",
            ""]))
        whiptail.chmod(0o755)
        result = source('TARGET=docker; step_drivers && rc=0 || rc=$?; echo "$rc|$DRIVERS"',
                        {"WHIPTAIL": str(whiptail)})
        assert lines(result) == [f"0|{expected}"]
        assert log.read_text().splitlines() == ["checklist"]


class TestMcp39fPtpScreen:
    """The PPS/PTP screen with the MCP39F511N (ADR 0023), on a CM4: on Docker with records
    drivers only (mcp39f, or adecwatts and mcp39f) no container stack, its note, a new
    install preselecting none (a recorded stack offered or the host's units in use
    still win); beside ppk2 or picoscope as before; bare metal unchanged."""

    # (drivers, the host's units, the .env's stack, items, preselected, its note)
    DOCKER_ROWS = [
        ("mcp39f", "nothing", None, [P, H, N], N, MCP39F_CONTAINER_NOTE),
        ("adecwatts,mcp39f", "nothing", None, [P, H, N], N, RECORDS_CONTAINER_NOTE),
        ("mcp39f", "enabled", None, [P, H, N], H, MCP39F_CONTAINER_NOTE),
        ("adecwatts,mcp39f", "enabled", None, [P, H, N], H, RECORDS_CONTAINER_NOTE),
        ("mcp39f", "all-active", None, [P, H, N], H, MCP39F_CONTAINER_NOTE),
        ("mcp39f", "nothing", P, [P, H, N], P, MCP39F_CONTAINER_NOTE),
        ("adecwatts,mcp39f", "nothing", "host", [P, H, N], H, RECORDS_CONTAINER_NOTE),
        # A recorded container, not offered: ignored, none.
        ("mcp39f", "nothing", C, [P, H, N], N, MCP39F_CONTAINER_NOTE),
        ("adecwatts,mcp39f", "nothing", C, [P, H, N], N, RECORDS_CONTAINER_NOTE),
        ("ppk2,mcp39f", "nothing", None, [C, P, H, N], C, None),
        ("picoscope,mcp39f", "nothing", None, [C, P, H, N], C, None),
        ("ppk2,adecwatts,mcp39f", "nothing", None, [C, P, H, N], C, None),
        ("ppk2,mcp39f", "nothing", C, [C, P, H, N], C, None),
    ]
    DOCKER_IDS = ["mcp39f-new", "both-new", "mcp39f-units-enabled", "both-units-enabled",
                  "mcp39f-units-active", "mcp39f-recorded-ptp-container", "both-recorded-host",
                  "mcp39f-recorded-container", "both-recorded-container", "beside-ppk2",
                  "beside-picoscope", "beside-ppk2-with-adecwatts", "beside-ppk2-recorded-container"]

    @pytest.mark.parametrize(("drivers", "state", "recorded", "items", "default", "note"),
                             DOCKER_ROWS, ids=DOCKER_IDS)
    def test_docker_s_menu_and_enter(self, host, drivers, state, recorded, items, default, note):
        stubs, active, _, _ = UNIT_STATES[state]
        host.extra.update(stubs)
        deployment = deployed(host, recorded) if recorded else None
        ticked = drivers.split(",")
        mv2, mv2_settings = mv2_on(host) if "adecwatts" in ticked else ([], [])
        mcp, mcp_settings = mcp39f_on(host)
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist(*ticked),
                               enter_menu(),        # PPS/PTP: Enter on what it highlights
                               no(), *mv2, *mcp, yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", *mv2_names(mv2), *MCP_NAMES, "summary"]
        (ptp,) = screens_named(run, "ptp")
        assert (ptp["items"], highlighted(ptp)) == (items, default)
        assert ptp["text"].split("\n\n") == [PTP_QUESTION, *([note] if note else [])]
        assert not_offered(ptp) == (["container"] if note else [])
        assert MV2_CONTAINER_NOTE not in ptp["text"]
        first = default == H and not active
        docker = (docker_env(host, f"DRIVERS={drivers}", *mv2_settings, *mcp_settings,
                             *(deployed_settings(host) if recorded else [])),
                  ["bash", str(host.install_docker_sh), "--ptp", default])
        assert printed_commands(run.stdout) == [
            *([([f"DRIVERS={drivers}"], ["bash", str(host.install_sh), "--ptp", "host"])]
              if first else []), docker]
        assert_nothing_changed(host, deployment)
        if first:
            checks = install_sh_checks(host, [f"DRIVERS={drivers}"], ["--ptp", "host"])
            assert (checks.returncode, checks.stdout.splitlines()[-1]) == (0, "accepted"), (
                checks.stderr)
            host.extra["STUB_ACTIVE"] = ALL_UNITS
        env, cmd = docker
        checks = install_docker_checks(host, env, cmd[2:])
        assert checks.returncode == 0, checks.stderr
        assert checks.stdout.splitlines()[-1] == f"accepted --ptp {default}"
        if note:
            # The control: install-docker.sh refuses the container's stack
            # there, even with the consent to retire the host's units.
            refused = install_docker_checks(host, [*env, "STOP_HOST_PTP=1"], ["--ptp", "container"])
            assert refused.returncode == 1
            assert not [line for line in refused.stdout.splitlines() if line.startswith("accepted")], (
                refused.stdout)

    @pytest.mark.parametrize("drivers", ["mcp39f", "ppk2,mcp39f", "adecwatts,mcp39f"])
    def test_bare_metal_s_menu_is_unchanged(self, host, drivers):
        # No to the TCP unit: no MCP39F screen either.
        run = run_setup(host, [yes(), yes(), menu("bare-metal"), checklist(*drivers.split(",")),
                               enter_menu(), no(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "service", "summary"]
        (ptp,) = screens_named(run, "ptp")
        assert (ptp["items"], highlighted(ptp)) == ([H, N], H)
        assert ptp["text"] == PTP_QUESTION
        assert printed_command(run.stdout) == (
            [f"DRIVERS={drivers}"], ["bash", str(host.install_sh), "--ptp", "host"])

    @pytest.mark.parametrize("back", [cancel("menu"), esc("menu")], ids=["cancel", "esc"])
    @pytest.mark.parametrize(("then", "items", "note"), [
        (["mcp39f"], [P, H, N], MCP39F_CONTAINER_NOTE),
        (["adecwatts", "mcp39f"], [P, H, N], RECORDS_CONTAINER_NOTE),
    ], ids=["mcp39f-alone", "both"])
    def test_a_withdrawn_answer_leaves_the_preselection_focused(self, host, back, then, items,
                                                               note):
        # container beside ppk2, kept when Esc on the names comes back to the
        # menu; back to the drivers, records drivers only: container is no
        # longer offered, the menu focuses the preselection (none), not its
        # first item (ptp-container).
        mv2, mv2_settings = mv2_on(host) if "adecwatts" in then else ([], [])
        mcp, mcp_settings = mcp39f_on(host)
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("container"),
                               esc("yesno"),        # names: Esc, back to the menu
                               back,                # the menu: back to the drivers
                               checklist(*then),
                               enter_menu(),        # the menu: Enter on what it highlights
                               no(), *mv2, *mcp, yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", "ptp", "drivers", "ptp", "names",
                              *mv2_names(mv2), *MCP_NAMES, "summary"]
        first, kept, last = screens_named(run, "ptp")
        assert (first["items"], highlighted(first), highlighted(kept)) == (
            [C, P, H, N], C, C)
        assert (last["items"], highlighted(last)) == (items, N)
        assert last["text"].split("\n\n") == [PTP_QUESTION, note]
        assert printed_commands(run.stdout) == [(
            docker_env(host, f"DRIVERS={','.join(then)}", *mv2_settings, *mcp_settings),
            ["bash", str(host.install_docker_sh), "--ptp", "none"])]
        assert_nothing_changed(host)

    @pytest.mark.parametrize("back", ["names", "mcp39f_action"])
    @pytest.mark.parametrize("stack", [H, P])
    def test_an_answer_still_offered_stays_focused(self, host, stack, back):
        # The MCP39F alone, host or ptp-container answered (neither the
        # preselection, none, and host not the first item); back to the menu
        # from the names, or from the MCP39F's action menu through the names:
        # still focused.
        mcp, mcp_settings = mcp39f_on(host)
        way_back = ([esc("yesno")] if back == "names"
                    else [no(), cancel("menu"), esc("yesno")])
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("mcp39f"), menu(stack),
                               *way_back, enter_menu(), no(), *mcp, yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names",
                              *(["mcp39f_action", "names"] if back != "names" else []),
                              "ptp", "names", *MCP_NAMES, "summary"]
        first, again = screens_named(run, "ptp")
        assert (highlighted(first), highlighted(again)) == (N, stack)
        commands = printed_commands(run.stdout)
        assert commands[-1] == (docker_env(host, "DRIVERS=mcp39f", *mcp_settings),
                                ["bash", str(host.install_docker_sh), "--ptp", stack])
        assert len(commands) == (2 if stack == H else 1)
        assert_nothing_changed(host)


class TestMcp39fScreens:
    """The MCP39F511N's configuration and port screens (ADR 0023), dry runs on a Pi 4B
    (no PPS/PTP screen) unless named: after the MV2's, before the groups; the
    configuration with mcp39f on Docker and on bare metal with the TCP unit, the port
    on Docker only. Each new screen's Cancel or Esc goes back one step and changes no
    answer."""

    @pytest.mark.parametrize("drivers", ["mcp39f", "ppk2,mcp39f", "picoscope,mcp39f"])
    def test_docker_asks_the_toml_then_the_port(self, host, drivers):
        host.model(PI4B)
        toml = mcp_toml(host)
        port = mcp_port(host, MCP_1, "ttyACM0")
        run = run_setup(host, [*to_mv2("docker", *drivers.split(",")), menu("existing"),
                               text(str(toml)), menu(MCP_1), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["docker"], *MCP_NAMES, "summary"]
        (action,) = screens_named(run, "mcp39f_action")
        assert (action["text"], action["items"], action["descriptions"], highlighted(action)) == (
            MCP_ACTION_TEXT, ["existing", "save"], ["Use existing TOML", "Save example TOML"],
            "existing")
        (config,) = screens_named(run, "mcp39f_config")
        assert (config["text"], config["init"]) == (MCP_TOML_TEXT, "")
        (ports,) = screens_named(run, "mcp39f_port")
        assert ports["text"] == MCP_PORT_TEXT.format(host.probes["DEV_ROOT"])
        assert (ports["items"], ports["descriptions"], highlighted(ports)) == (
            [MCP_1], ["(ttyACM0)"], MCP_1)
        assert printed_command(run.stdout) == mcp_docker(host, drivers, toml, port)
        (shown,) = screens_named(run, "summary")
        assert record_lines(shown["text"]) == [f"MCP39F:       TOML {toml}, port {port}"]
        assert_nothing_changed(host)

    @pytest.mark.parametrize("drivers", ["mcp39f", "ppk2,mcp39f", "picoscope,mcp39f"])
    def test_bare_metal_with_the_tcp_unit_asks_the_toml_only(self, host, drivers):
        # An MCP2221 plugged in: still no port screen.
        host.model(PI4B)
        host.extra["STUB_LDCONFIG"] = LIBPS2000A
        toml = mcp_toml(host)
        mcp_port(host, MCP_1, "ttyACM0")
        run = run_setup(host, [*to_mv2("bare-metal", *drivers.split(",")), menu("existing"),
                               text(str(toml)), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["bare-metal"], "mcp39f_action", "mcp39f_config",
                              "summary"]
        (action,) = screens_named(run, "mcp39f_action")
        assert (action["text"], highlighted(action)) == (MCP_ACTION_TEXT, "existing")
        (config,) = screens_named(run, "mcp39f_config")
        assert (config["text"], config["init"]) == (MCP_TOML_TEXT, "")
        assert printed_command(run.stdout) == mcp_bare(host, drivers, toml)
        (shown,) = screens_named(run, "summary")
        assert record_lines(shown["text"]) == [f"MCP39F:       TOML {toml}, read by the TCP service"]
        assert_nothing_changed(host)

    @pytest.mark.parametrize(("target", "drivers", "tcp"), [
        ("bare-metal", "mcp39f", False), ("bare-metal", "ppk2,mcp39f", False),
        ("bare-metal", "ppk2", True), ("bare-metal", "adecwatts", True),
        ("docker", "ppk2", False), ("docker", "adecwatts", False),
        ("docker", "ppk2,adecwatts", False),
    ], ids=["bare-metal-no-unit", "bare-metal-beside-ppk2-no-unit", "bare-metal-unit-ppk2",
            "bare-metal-unit-adecwatts", "docker-ppk2", "docker-adecwatts", "docker-ppk2-adecwatts"])
    def test_no_mcp39f_screen_where_it_does_not_apply(self, host, target, drivers, tcp):
        # A TOML, an MCP2221 and the MCP39F's variables around: none of it
        # asked, passed or shown.
        host.model(PI4B)
        host.usb(*MCP2221_USB)
        host.extra.update(MCP39F_DECOYS)
        mcp_toml(host)
        mcp_port(host, MCP_1, "ttyACM0")
        ticked = drivers.split(",")
        mv2, mv2_settings = mv2_on(host) if "adecwatts" in ticked else ([], [])
        docker = target == "docker"
        if docker:
            service, mv2_answers = [no()], mv2
        elif tcp:
            service = [yes(), text("0.0.0.0:9000"), text("0.0.0.0:9001")]
            mv2_answers = mv2[:2]
        else:
            service, mv2_answers = [no()], []
        run = run_setup(host, [yes(), yes(), menu(target), checklist(*ticked), *service,
                               *mv2_answers, yes()])
        assert run.returncode == 0, run.stderr
        assert not [name for name in names(run) if name.startswith("mcp39f")], names(run)
        env, _ = printed_command(run.stdout)
        assert not [word for word in env if MCP39F_SETTING.match(word)], env
        (shown,) = screens_named(run, "summary")
        assert [line for line in record_lines(shown["text"]) if line.startswith("MCP39F")] == []
        # The commands' -u words apart (amendment 4, 4.2: run_setup checks them).
        assert MCP39F_SETTING.search(no_unset(run.stdout)) is None
        assert_nothing_changed(host)

    @pytest.mark.parametrize("groups", [False, True], ids=["no-groups", "groups"])
    @pytest.mark.parametrize("target", ["docker", "bare-metal"])
    def test_both_records_drivers_ask_the_mv2_s_screens_first(self, host, target, groups):
        # The MV2's two steps, then the MCP39F's, then the groups (bare metal,
        # alice lacking gpio), then the summary; each driver's settings in
        # its own variables, the MCP39F's after the MV2's, and its summary
        # line after the Adecwatts one.
        host.model(PI4B)
        if groups:
            host.extra.update(ALICE_LACKS_GPIO)
        mv2_toml = host.toml("mv2.toml")
        mv2_port = host.serial(LINK_1, "ttyUSB0")
        toml = mcp_toml(host)
        port = mcp_port(host, MCP_1, "ttyACM0")
        docker = target == "docker"
        run = run_setup(host, [*to_mv2(target, "adecwatts", "mcp39f"),
                               menu("existing"), text(str(mv2_toml)),
                               *([menu(LINK_1)] if docker else []),
                               menu("existing"), text(str(toml)),
                               *([menu(MCP_1)] if docker else []),
                               *([no()] if groups and not docker else []), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES[target], "mv2_action", "mv2_config",
                              *(["mv2_port"] if docker else []), "mcp39f_action", "mcp39f_config",
                              *(["mcp39f_port"] if docker else []),
                              *(["groups"] if groups and not docker else []), "summary"]
        words = command_words(run.stdout)
        (shown,) = screens_named(run, "summary")
        if docker:
            assert record_order(words) == ["ADECWATTS_CONFIG", "ADECWATTS_PORT", "MCP39F_CONFIG",
                                           "MCP39F_PORT"]
            assert printed_command(run.stdout) == mcp_docker(
                host, "adecwatts,mcp39f", toml, port, f"ADECWATTS_CONFIG={mv2_toml}",
                f"ADECWATTS_PORT={mv2_port}")
            assert record_lines(shown["text"]) == [f"Adecwatts:    TOML {mv2_toml}, port {mv2_port}",
                                                   f"MCP39F:       TOML {toml}, port {port}"]
        else:
            assert record_order(words) == ["MONITORING_ADECWATTS_CONFIG", "MONITORING_MCP39F_CONFIG"]
            assert printed_command(run.stdout) == mcp_bare(
                host, "adecwatts,mcp39f", toml, f"MONITORING_ADECWATTS_CONFIG={mv2_toml}")
            assert record_lines(shown["text"]) == [
                f"Adecwatts:    TOML {mv2_toml}, read by the TCP service",
                f"MCP39F:       TOML {toml}, read by the TCP service"]
        assert_nothing_changed(host)

    def test_esc_on_the_groups_goes_back_to_the_mcp39f_s_configuration(self, host):
        # Bare metal: back from the groups over the port step (Docker only)
        # to the MCP39F's action menu; its TOML then holds the answer.
        host.model(PI4B)
        host.extra.update(ALICE_LACKS_GPIO)
        toml = mcp_toml(host)
        run = run_setup(host, [*to_mv2("bare-metal", "mcp39f"), menu("existing"), text(str(toml)),
                               esc("yesno"),        # groups: Esc
                               menu("existing"), text(str(toml)), no(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["bare-metal"], "mcp39f_action", "mcp39f_config",
                              "groups", "mcp39f_action", "mcp39f_config", "groups", "summary"]
        assert [screen["init"] for screen in screens_named(run, "mcp39f_config")] == ["", str(toml)]
        assert printed_command(run.stdout) == mcp_bare(host, "mcp39f", toml)

    BAD_TOML = ["empty", "missing", "directory", "dangling-link", "leading-dash",
                pytest.param("unreadable", marks=pytest.mark.skipif(
                    os.geteuid() == 0, reason="root reads a file of mode 000"))]

    @pytest.mark.parametrize("kind", BAD_TOML)
    @pytest.mark.parametrize(("target", "msgbox"), [("docker", "esc"), ("bare-metal", "ok")])
    def test_a_toml_that_is_not_a_readable_file_is_asked_again(self, host, target, kind, msgbox):
        host.model(PI4B)
        if msgbox == "esc":
            host.extra["STUB_MSGBOX_STATUS"] = "255"
        bad = TestMv2Screens._bad_toml(host, kind)
        toml = mcp_toml(host)
        port = mcp_port(host, MCP_1, "ttyACM0")
        docker = target == "docker"
        run = run_setup(host, [*to_mv2(target, "mcp39f"), menu("existing"), text(bad),
                               text(str(toml)), *([menu(MCP_1)] if docker else []), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES[target], "mcp39f_action", "mcp39f_config",
                              "not_readable", "mcp39f_config", *(["mcp39f_port"] if docker else []),
                              "summary"]
        (refusal,) = screens_named(run, "not_readable")
        assert refusal["text"] == f"{NOT_READABLE} {bad}"
        _, again = screens_named(run, "mcp39f_config")
        assert again["init"] == bad
        assert printed_command(run.stdout) == (mcp_docker(host, "mcp39f", toml, port) if docker
                                               else mcp_bare(host, "mcp39f", toml))
        assert_nothing_changed(host)

    @pytest.mark.parametrize("target", ["docker", "bare-metal"])
    def test_a_relative_toml_is_taken_from_the_start_directory(self, host, target):
        # Beside setup.sh only: not the one meant (refused, naming the value
        # typed). From the start directory: made absolute; back from the
        # summary the input holds that absolute path.
        host.model(PI4B)
        (host.setup_sh.parent / "only-here.toml").write_text("[[device]]\n")
        mcp_toml(host, "meters/m.toml")
        absolute = str(host.root.resolve() / "meters" / "m.toml")
        port = mcp_port(host, MCP_1, "ttyACM0")
        docker = target == "docker"
        port_answer = [menu(MCP_1)] if docker else []
        run = run_setup(host, [*to_mv2(target, "mcp39f"), menu("existing"), text("only-here.toml"),
                               text("meters/m.toml"), *port_answer,
                               no(),                                   # summary: Back
                               *([cancel("menu")] if docker else []),  # port: back to the TOML
                               menu("existing"), text(absolute), *port_answer, yes()])
        assert run.returncode == 0, run.stderr
        (refusal,) = screens_named(run, "not_readable")
        assert refusal["text"] == f"{NOT_READABLE} only-here.toml"
        assert [screen["init"] for screen in screens_named(run, "mcp39f_config")] == [
            "", "only-here.toml", absolute]
        first, _ = screens_named(run, "summary")
        assert f"MCP39F:       TOML {absolute}," in first["text"]
        assert printed_command(run.stdout) == (mcp_docker(host, "mcp39f", absolute, port) if docker
                                               else mcp_bare(host, "mcp39f", absolute))

    @pytest.mark.parametrize("target", ["docker", "bare-metal"])
    def test_a_toml_through_a_symlink_is_passed_as_typed(self, host, target):
        # Absolute: the path given, not where its links lead. Relative
        # through a linked directory: made absolute, links kept.
        host.model(PI4B)
        real = mcp_toml(host, "benches/a.toml")
        (host.root / "meter.toml").symlink_to(real)
        (host.root / "current").symlink_to(host.root / "benches")
        port = mcp_port(host, MCP_1, "ttyACM0")
        docker = target == "docker"
        port_answer = [menu(MCP_1)] if docker else []
        linked = host.root.resolve() / "current" / "a.toml"
        run = run_setup(host, [*to_mv2(target, "mcp39f"), menu("existing"),
                               text(str(host.root / "meter.toml")), *port_answer,
                               no(), *([cancel("menu")] if docker else []),
                               menu("existing"), text("current/a.toml"), *port_answer, yes()])
        assert run.returncode == 0, run.stderr
        first, last = screens_named(run, "summary")
        for shown, toml in ((first, host.root / "meter.toml"), (last, linked)):
            assert record_lines(shown["text"]) == [
                f"MCP39F:       TOML {toml}, port {port}" if docker
                else f"MCP39F:       TOML {toml}, read by the TCP service"]
        assert printed_command(run.stdout) == (mcp_docker(host, "mcp39f", linked, port) if docker
                                               else mcp_bare(host, "mcp39f", linked))

    @pytest.mark.parametrize("msgbox", ["ok", "esc"])
    @pytest.mark.parametrize("odd", ["meters\\m.toml", "meters\nm.toml", "meters\\"],
                             ids=["backslash", "newline", "trailing-backslash"])
    def test_bare_metal_refuses_a_backslash_or_a_newline(self, host, odd, msgbox):
        # install.sh would refuse it (the control), its unit's environment
        # file altering it: the box names the value typed, OK or Esc on it
        # back to the input holding it.
        host.model(PI4B)
        if msgbox == "esc":
            host.extra["STUB_MSGBOX_STATUS"] = "255"
        bad = mcp_toml(host, odd + "x.toml" if odd.endswith("\\") else odd)
        toml = mcp_toml(host)
        run = run_setup(host, [*to_mv2("bare-metal", "mcp39f"), menu("existing"), text(str(bad)),
                               text(str(toml)), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["bare-metal"], "mcp39f_action", "mcp39f_config",
                              "msgbox", "mcp39f_config", "summary"]
        (box,) = screens_named(run, "msgbox")
        assert box["text"] == BACKSLASH_REFUSAL.format(bad)
        assert screens_named(run, "mcp39f_config")[1]["init"] == str(bad)
        env, cmd = printed_command(run.stdout)
        assert (env, cmd) == mcp_bare(host, "mcp39f", toml)
        checks = install_sh_checks(host, env, cmd[2:])
        assert (checks.returncode, checks.stdout.splitlines()[-1]) == (0, "accepted"), checks.stderr
        refused = install_sh_checks(host, [f"MONITORING_MCP39F_CONFIG={bad}"
                                           if word.startswith("MONITORING_MCP39F_CONFIG=") else word
                                           for word in env], cmd[2:])
        assert refused.returncode == 1, refused.stdout
        assert not [line for line in refused.stdout.splitlines() if line.startswith("accepted")]
        assert "MONITORING_MCP39F_CONFIG" in refused.stderr

    def test_bare_metal_refuses_a_relative_toml_with_a_backslash(self, host):
        # Taken from the start directory, then checked: the box names the
        # value as typed.
        host.model(PI4B)
        odd = host.root / "odd\\dir"
        odd.mkdir()
        toml = mcp_toml(host)
        mcp_toml(host, "odd\\dir/m.toml")
        result = run_setup(host, [*to_mv2("bare-metal", "mcp39f"), menu("existing"),
                                  text("odd\\dir/m.toml"), text(str(toml)), yes()])
        assert result.returncode == 0, result.stderr
        (box,) = screens_named(result, "msgbox")
        assert box["text"] == BACKSLASH_REFUSAL.format("odd\\dir/m.toml")
        assert printed_command(result.stdout) == mcp_bare(host, "mcp39f", toml)

    @pytest.mark.parametrize("model", [CM4, None], ids=["cm4", "pc"])
    def test_docker_takes_a_toml_with_a_backslash(self, host, model):
        # Bare metal's refusal only: install-docker.sh copies the TOML.
        host.model(model)
        odd = mcp_toml(host, "meters\\m.toml")
        port = mcp_port(host, MCP_1, target="/dev/zero")
        ptp = [enter_menu()] if model == CM4 else []
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("mcp39f"), *ptp, no(),
                               menu("existing"), text(str(odd)), menu(MCP_1), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, *(["ptp"] if ptp else []), "names", *MCP_NAMES,
                              "summary"]
        env, cmd = printed_command(run.stdout)
        assert (env, cmd) == mcp_docker(host, "mcp39f", odd, port)
        checks = install_docker_checks(host, env, cmd[2:])
        assert checks.returncode == 0, checks.stderr
        assert checks.stdout.splitlines()[-1] == "accepted --ptp none"
        assert not host.docker_dir.exists()

    @staticmethod
    def deployment_with_copies(host: Host, directory: Path | None = None) -> dict[str, bytes]:
        """A deployment in place with both drivers' copies; its files."""
        directory = directory or host.docker_dir
        recorded_deployment(host, DEFAULT_SETTINGS, directory=directory)
        (directory / "mcp39f.toml").write_text('[[device]]\nname = "deployed"\n')
        (directory / "adecwatts.toml").write_text('[device]\nport = "/dev/ttyUSB0"\n')
        return {path.name: path.read_bytes() for path in directory.iterdir()}

    @pytest.mark.parametrize("msgbox", ["ok", "esc"])
    @pytest.mark.parametrize("kind", ["absolute", "symlink", "relative-through-a-linked-directory",
                                      "hard-link", "relative-with-dots"])
    def test_the_deployment_s_copy_is_refused_on_docker(self, host, kind, msgbox):
        host.model(PI4B)
        if msgbox == "esc":
            host.extra["STUB_MSGBOX_STATUS"] = "255"
        before = self.deployment_with_copies(host)
        copy = host.docker_dir / "mcp39f.toml"
        if kind == "absolute":
            value = str(copy)
        elif kind == "symlink":
            (host.root / "meter.toml").symlink_to(copy)
            value = str(host.root / "meter.toml")
        elif kind == "relative-through-a-linked-directory":
            (host.root / "deployment").symlink_to(host.docker_dir, target_is_directory=True)
            value = "deployment/mcp39f.toml"
        elif kind == "hard-link":
            os.link(copy, host.root / "hard.toml")
            value = str(host.root / "hard.toml")
        else:
            value = "opt/./monitoring-docker/../monitoring-docker/mcp39f.toml"
        original = mcp_toml(host, "original.toml")
        port = mcp_port(host, MCP_1, "ttyACM0")
        run = run_setup(host, [*to_mv2("docker", "mcp39f"), menu("existing"), text(value),
                               text(str(original)), menu(MCP_1), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["docker"], "mcp39f_action", "mcp39f_config",
                              "mcp39f_copy", "mcp39f_config", "mcp39f_port", "summary"]
        (refusal,) = screens_named(run, "mcp39f_copy")
        assert refusal["text"] == MCP_COPY_REFUSAL.format(value, host.docker_dir)
        assert screens_named(run, "mcp39f_config")[1]["init"] == value
        assert printed_command(run.stdout) == mcp_docker(
            host, "mcp39f", original, port, *passed_settings(host.docker_dir, DEFAULT_SETTINGS))
        assert_nothing_changed(host, before)

    @pytest.mark.parametrize("case", ["mv2-copy-for-the-mcp39f", "mcp39f-copy-for-the-mv2",
                                      "same-name-elsewhere", "bare-metal"])
    def test_another_driver_s_copy_another_file_or_bare_metal_takes_it(self, host, case):
        # Each driver refuses its own copy only: the MV2's adecwatts.toml is
        # taken as the MCP39F's TOML, the MCP39F's mcp39f.toml as the MV2's;
        # a file of that name elsewhere is taken; bare metal has no such check.
        host.model(PI4B)
        before = self.deployment_with_copies(host)
        port = mcp_port(host, MCP_1, "ttyACM0")
        mv2_port = host.serial(LINK_1, "ttyUSB0")
        six = passed_settings(host.docker_dir, DEFAULT_SETTINGS)
        if case == "mcp39f-copy-for-the-mv2":
            value = str(host.docker_dir / "mcp39f.toml")
            run = run_setup(host, [*to_mv2("docker", "adecwatts"), menu("existing"), text(value),
                                   menu(LINK_1), yes()])
            assert run.returncode == 0, run.stderr
            assert names(run) == [*TO_MV2_NAMES["docker"], *MV2_NAMES, "summary"]
            assert printed_command(run.stdout) == (
                sorted(["DRIVERS=adecwatts", f"ADECWATTS_CONFIG={value}",
                        f"ADECWATTS_PORT={mv2_port}", *six]),
                ["bash", str(host.install_docker_sh), "--ptp", "none"])
            assert_nothing_changed(host, before)
            return
        if case == "mv2-copy-for-the-mcp39f":
            value = str(host.docker_dir / "adecwatts.toml")
        elif case == "same-name-elsewhere":
            elsewhere = host.root / "other" / "mcp39f.toml"
            elsewhere.parent.mkdir()
            elsewhere.write_bytes((host.docker_dir / "mcp39f.toml").read_bytes())
            value = str(elsewhere)
        else:
            value = str(host.docker_dir / "mcp39f.toml")
        docker = case != "bare-metal"
        run = run_setup(host, [*to_mv2("docker" if docker else "bare-metal", "mcp39f"),
                               menu("existing"), text(value), *([menu(MCP_1)] if docker else []),
                               yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["docker" if docker else "bare-metal"],
                              "mcp39f_action", "mcp39f_config", *(["mcp39f_port"] if docker else []),
                              "summary"]
        assert printed_command(run.stdout) == (mcp_docker(host, "mcp39f", value, port, *six)
                                               if docker else mcp_bare(host, "mcp39f", value))
        assert_nothing_changed(host, before)

    def test_a_changed_directory_s_copy_is_refused_and_the_launch_one_taken(self, host):
        host.model(PI4B)
        before = self.deployment_with_copies(host)
        test_dir = host.root / "srv-test"
        test_before = self.deployment_with_copies(host, test_dir)
        launch_copy = host.docker_dir / "mcp39f.toml"
        port = mcp_port(host, MCP_1, "ttyACM0")
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("mcp39f"), yes(),
                               text("test-image"), text("test-container"), text("test-project"),
                               text(str(test_dir)), text("127.0.0.1:9200"), text("127.0.0.1:9201"),
                               menu("existing"), text(str(test_dir / "mcp39f.toml")),
                               text(str(launch_copy)), menu(MCP_1), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "names", *["input"] * 6, "mcp39f_action",
                              "mcp39f_config", "mcp39f_copy", "mcp39f_config", "mcp39f_port",
                              "summary"]
        (refusal,) = screens_named(run, "mcp39f_copy")
        assert refusal["text"] == MCP_COPY_REFUSAL.format(test_dir / "mcp39f.toml", test_dir)
        assert printed_command(run.stdout) == mcp_docker(
            host, "mcp39f", launch_copy, port, *passed_settings(test_dir, {
                "Image": "test-image", "Container": "test-container",
                "Compose project": "test-project", "Control endpoint": "127.0.0.1:9200",
                "Data endpoint": "127.0.0.1:9201"}))
        assert_nothing_changed(host, before)
        assert {path.name: path.read_bytes() for path in test_dir.iterdir()} == test_before

    # Both records drivers selected on Docker: either TOML screen refuses the
    # deployment's copy of either driver (install-docker.sh copies the MV2's
    # TOML into DOCKER_DIR/adecwatts.toml before it reads the MCP39F's).

    @staticmethod
    def same_file_as(host: Host, copy: Path, kind: str) -> str:
        """A value naming ``copy`` (in ``host.docker_dir``) in one of five ways bash's
        ``-ef`` sees through."""
        if kind == "absolute":
            return str(copy)
        if kind == "symlink":
            (host.root / "linked.toml").symlink_to(copy)
            return str(host.root / "linked.toml")
        if kind == "relative-through-a-linked-directory":
            (host.root / "deployment").symlink_to(host.docker_dir, target_is_directory=True)
            return f"deployment/{copy.name}"
        if kind == "hard-link":
            os.link(copy, host.root / "hard.toml")
            return str(host.root / "hard.toml")
        return f"opt/./monitoring-docker/../monitoring-docker/{copy.name}"

    @pytest.mark.parametrize("kind", ["absolute", "symlink", "relative-through-a-linked-directory",
                                      "hard-link", "relative-with-dots"])
    @pytest.mark.parametrize("side", ["mcp39f-given-the-mv2-s", "mv2-given-the-mcp39f-s"])
    def test_both_on_docker_each_toml_refuses_the_other_driver_s_copy(self, host, side, kind):
        # The refusal names the copy the value is (not the screen's own
        # driver's), the input asked again with the value, then a good file
        # taken; the deployment untouched.
        host.model(PI4B)
        before = self.deployment_with_copies(host)
        mv2_toml = host.toml("mv2.toml")
        mv2_port = host.serial(LINK_1, "ttyUSB0")
        toml = mcp_toml(host, "original.toml")
        port = mcp_port(host, MCP_1, "ttyACM0")
        mcp_side = side == "mcp39f-given-the-mv2-s"
        value = self.same_file_as(
            host, host.docker_dir / ("adecwatts.toml" if mcp_side else "mcp39f.toml"), kind)
        mv2 = ([menu("existing"), text(str(mv2_toml)), menu(LINK_1)] if mcp_side
               else [menu("existing"), text(value), text(str(mv2_toml)), menu(LINK_1)])
        mcp = ([menu("existing"), text(value), text(str(toml)), menu(MCP_1)] if mcp_side
               else [menu("existing"), text(str(toml)), menu(MCP_1)])
        run = run_setup(host, [*to_mv2("docker", "adecwatts", "mcp39f"), *mv2, *mcp, yes()])
        assert run.returncode == 0, run.stderr
        if mcp_side:
            assert names(run) == [*TO_MV2_NAMES["docker"], *MV2_NAMES, "mcp39f_action",
                                  "mcp39f_config", "msgbox", "mcp39f_config", "mcp39f_port",
                                  "summary"]
            (refusal,) = screens_named(run, "msgbox")
            assert refusal["text"] == TOML_COPY_REFUSAL.format(value, host.docker_dir)
            assert [shown["init"] for shown in screens_named(run, "mcp39f_config")] == ["", value]
        else:
            assert names(run) == [*TO_MV2_NAMES["docker"], "mv2_action", "mv2_config",
                                  "mcp39f_copy", "mv2_config", "mv2_port", *MCP_NAMES, "summary"]
            (refusal,) = screens_named(run, "mcp39f_copy")
            assert refusal["text"] == MCP_COPY_REFUSAL.format(value, host.docker_dir)
            assert [shown["init"] for shown in screens_named(run, "mv2_config")] == ["", value]
        assert printed_command(run.stdout) == mcp_docker(
            host, "adecwatts,mcp39f", toml, port, f"ADECWATTS_CONFIG={mv2_toml}",
            f"ADECWATTS_PORT={mv2_port}", *passed_settings(host.docker_dir, DEFAULT_SETTINGS))
        assert_nothing_changed(host, before)

    def test_both_on_docker_each_toml_still_refuses_its_own_copy(self, host):
        # The MV2 given adecwatts.toml, the MCP39F given mcp39f.toml: each
        # refused naming its own copy.
        host.model(PI4B)
        before = self.deployment_with_copies(host)
        mv2_toml = host.toml("mv2.toml")
        mv2_port = host.serial(LINK_1, "ttyUSB0")
        toml = mcp_toml(host, "original.toml")
        port = mcp_port(host, MCP_1, "ttyACM0")
        mv2_copy, mcp_copy = (str(host.docker_dir / "adecwatts.toml"),
                              str(host.docker_dir / "mcp39f.toml"))
        run = run_setup(host, [*to_mv2("docker", "adecwatts", "mcp39f"),
                               menu("existing"), text(mv2_copy), text(str(mv2_toml)), menu(LINK_1),
                               menu("existing"), text(mcp_copy), text(str(toml)), menu(MCP_1),
                               yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["docker"], "mv2_action", "mv2_config", "msgbox",
                              "mv2_config", "mv2_port", "mcp39f_action", "mcp39f_config",
                              "mcp39f_copy", "mcp39f_config", "mcp39f_port", "summary"]
        assert [screen["text"] for screen in run.screens if screen["kind"] == "msgbox"] == [
            TOML_COPY_REFUSAL.format(mv2_copy, host.docker_dir),
            MCP_COPY_REFUSAL.format(mcp_copy, host.docker_dir)]
        assert printed_command(run.stdout) == mcp_docker(
            host, "adecwatts,mcp39f", toml, port, f"ADECWATTS_CONFIG={mv2_toml}",
            f"ADECWATTS_PORT={mv2_port}", *passed_settings(host.docker_dir, DEFAULT_SETTINGS))
        assert_nothing_changed(host, before)

    def test_both_on_docker_a_changed_directory_s_copies_are_refused(self, host):
        # A test deployment in srv-test: its copies refused, each naming
        # srv-test's; the launch directory's copies, no longer the
        # deployment's, taken (the MV2 given the launch mcp39f.toml, the
        # MCP39F the launch adecwatts.toml).
        host.model(PI4B)
        before = self.deployment_with_copies(host)
        test_dir = host.root / "srv-test"
        test_before = self.deployment_with_copies(host, test_dir)
        launch_mcp, launch_mv2 = host.docker_dir / "mcp39f.toml", host.docker_dir / "adecwatts.toml"
        mv2_port = host.serial(LINK_1, "ttyUSB0")
        port = mcp_port(host, MCP_1, "ttyACM0")
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("adecwatts", "mcp39f"), yes(),
                               text("test-image"), text("test-container"), text("test-project"),
                               text(str(test_dir)), text("127.0.0.1:9200"), text("127.0.0.1:9201"),
                               menu("existing"), text(str(test_dir / "mcp39f.toml")),
                               text(str(launch_mcp)), menu(LINK_1),
                               menu("existing"), text(str(test_dir / "adecwatts.toml")),
                               text(str(launch_mv2)), menu(MCP_1), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "names", *["input"] * 6, "mv2_action", "mv2_config",
                              "mcp39f_copy", "mv2_config", "mv2_port", "mcp39f_action",
                              "mcp39f_config", "msgbox", "mcp39f_config", "mcp39f_port", "summary"]
        assert [screen["text"] for screen in run.screens if screen["kind"] == "msgbox"] == [
            MCP_COPY_REFUSAL.format(test_dir / "mcp39f.toml", test_dir),
            TOML_COPY_REFUSAL.format(test_dir / "adecwatts.toml", test_dir)]
        assert printed_command(run.stdout) == mcp_docker(
            host, "adecwatts,mcp39f", launch_mv2, port, f"ADECWATTS_CONFIG={launch_mcp}",
            f"ADECWATTS_PORT={mv2_port}", *passed_settings(test_dir, {
                "Image": "test-image", "Container": "test-container",
                "Compose project": "test-project", "Control endpoint": "127.0.0.1:9200",
                "Data endpoint": "127.0.0.1:9201"}))
        assert_nothing_changed(host, before)
        assert {path.name: path.read_bytes() for path in test_dir.iterdir()} == test_before

    def test_both_on_bare_metal_take_the_other_driver_s_copy(self, host):
        # Bare metal has no copy check: the MV2 given mcp39f.toml, the MCP39F
        # adecwatts.toml, both taken.
        host.model(PI4B)
        before = self.deployment_with_copies(host)
        mcp_copy, mv2_copy = host.docker_dir / "mcp39f.toml", host.docker_dir / "adecwatts.toml"
        run = run_setup(host, [*to_mv2("bare-metal", "adecwatts", "mcp39f"),
                               menu("existing"), text(str(mcp_copy)),
                               menu("existing"), text(str(mv2_copy)), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["bare-metal"], "mv2_action", "mv2_config",
                              "mcp39f_action", "mcp39f_config", "summary"]
        assert printed_command(run.stdout) == mcp_bare(
            host, "adecwatts,mcp39f", mv2_copy, f"MONITORING_ADECWATTS_CONFIG={mcp_copy}")
        assert_nothing_changed(host, before)

    @pytest.mark.parametrize("back", [cancel, esc], ids=["cancel", "esc"])
    @pytest.mark.parametrize(("target", "drivers", "before"), [
        ("docker", "mcp39f", ["names"]),
        ("docker", "adecwatts,mcp39f", ["mv2_port"]),
        ("bare-metal", "mcp39f", ["service"]),
        ("bare-metal", "adecwatts,mcp39f", ["mv2_action"]),
    ], ids=["docker-alone", "docker-after-the-mv2", "bare-metal-alone", "bare-metal-after-the-mv2"])
    @pytest.mark.parametrize("screen", ["action", "toml"])
    def test_cancel_or_esc_goes_back_one_step(self, host, screen, target, drivers, before, back):
        # From the action menu, or the TOML input, back to the step before:
        # the names (Docker) or the TCP unit's question (bare metal), the
        # MV2's port (Docker) or its action menu (bare metal). The MV2's port
        # answered (LINK_2, not the first) still focused there.
        host.model(PI4B)
        mv2_toml = host.toml("mv2.toml")
        host.serial(LINK_1, "ttyUSB0")
        mv2_port = host.serial(LINK_2, "ttyUSB1")
        toml = mcp_toml(host)
        port = mcp_port(host, MCP_1, "ttyACM0")
        docker = target == "docker"
        mv2 = "adecwatts" in drivers
        mv2_answers = [menu("existing"), text(str(mv2_toml)), *([menu(LINK_2)] if docker else [])]
        going_back = ([cancel("menu") if back is cancel else esc("menu")] if screen == "action"
                      else [menu("existing"), back("inputbox")])
        if not mv2:
            redo = to_mv2(target, *drivers.split(","))[len(START_NAMES) - 1:]
        elif docker:
            redo = [enter_menu()]                       # the MV2's port: Enter
        else:
            redo = [menu("existing"), text(str(mv2_toml))]
        run = run_setup(host, [*to_mv2(target, *drivers.split(",")),
                               *(mv2_answers if mv2 else []), *going_back, *redo,
                               menu("existing"), text(str(toml)),
                               *([enter_menu()] if docker else []), yes()])
        assert run.returncode == 0, run.stderr
        first = [*TO_MV2_NAMES[target], *(["mv2_action", "mv2_config"] if mv2 else []),
                 *(["mv2_port"] if mv2 and docker else []), "mcp39f_action",
                 *(["mcp39f_config"] if screen == "toml" else [])]
        assert names(run)[:len(first)] == first
        assert names(run)[len(first)] == before[0]
        configs = screens_named(run, "mcp39f_config")
        assert [config["init"] for config in configs] == ([""] * len(configs))
        if mv2 and docker:
            assert [highlighted(shown) for shown in screens_named(run, "mv2_port")] == [
                LINK_1, LINK_2]
        if mv2 and not docker:
            assert [shown["init"] for shown in screens_named(run, "mv2_config")] == [
                "", str(mv2_toml)]
        extra = ([f"ADECWATTS_CONFIG={mv2_toml}", f"ADECWATTS_PORT={mv2_port}"] if mv2 and docker
                 else [f"MONITORING_ADECWATTS_CONFIG={mv2_toml}"] if mv2 else [])
        assert printed_command(run.stdout) == (mcp_docker(host, drivers, toml, port, *extra)
                                               if docker else mcp_bare(host, drivers, toml, *extra))
        assert_nothing_changed(host)

    @pytest.mark.parametrize("back", [cancel, esc], ids=["cancel", "esc"])
    def test_no_answer_changes_on_the_way_back(self, host, back):
        # A CM4, both records drivers, every earlier answer not the first or
        # not the default: ptp-container (none preselected), a test
        # deployment's names, the MV2's second port, the MCP39F's second port.
        # From the summary back through each new screen (port, action, then
        # the TOML from the MV2's side) to the PPS/PTP menu, then forward on
        # Enter, Keep and OK: each screen shows its earlier answer, the
        # command is the first one.
        custom = TestNavigation.CUSTOM
        mv2_toml = host.toml("mv2.toml")
        host.serial(LINK_1, "ttyUSB0")
        mv2_port = host.serial(LINK_2, "ttyUSB1")
        toml = mcp_toml(host)
        mcp_port(host, MCP_1, "ttyACM0")
        port = mcp_port(host, MCP_2, "ttyACM1")
        menu_back = cancel("menu") if back is cancel else esc("menu")
        run = run_setup(host, [
            yes(), yes(), menu("docker"), checklist("adecwatts", "mcp39f"), menu("ptp-container"),
            yes(), *[text(value) for value in custom],
            menu("existing"), text(str(mv2_toml)), menu(LINK_2),
            menu("existing"), text(str(toml)), menu(MCP_2),
            no(),                                   # summary: Back
            menu_back,                              # MCP39F port: back to its action menu
            menu_back,                              # MCP39F action: back to the MV2's port
            enter_menu(),                           # MV2 port: Enter
            menu("existing"), back("inputbox"),     # MCP39F TOML: back to the MV2's port
            menu_back,                              # MV2 port: back to its action menu
            menu_back,                              # MV2 action: back to the names
            esc("yesno"),                           # names: back to the PPS/PTP menu
            enter_menu(), no(),                     # PPS/PTP: Enter; names: Keep
            menu("existing"), text(str(mv2_toml)), enter_menu(),
            menu("existing"), text(str(toml)), enter_menu(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [
            *START_NAMES, "ptp", "names", *["input"] * 6, *MV2_NAMES, *MCP_NAMES, "summary",
            "mcp39f_port", "mcp39f_action", "mv2_port", "mcp39f_action", "mcp39f_config",
            "mv2_port", "mv2_action", "names", "ptp", "names", *MV2_NAMES, *MCP_NAMES, "summary"]
        assert [highlighted(shown) for shown in screens_named(run, "ptp")] == [N, P]
        assert [highlighted(shown) for shown in screens_named(run, "mv2_port")] == [
            LINK_1, LINK_2, LINK_2, LINK_2]
        assert [highlighted(shown) for shown in screens_named(run, "mcp39f_port")] == [
            MCP_1, MCP_2, MCP_2]
        assert [shown["init"] for shown in screens_named(run, "mcp39f_config")] == [
            "", str(toml), str(toml)]
        assert [shown["init"] for shown in screens_named(run, "mv2_config")] == ["", str(mv2_toml)]
        names_screens = screens_named(run, "names")
        assert names_screens[1]["text"] == names_screens[2]["text"]
        assert setting_lines(names_screens[2]) == [
            f"- {label}: {value}" for label, value in zip(
                ["Image", "Container", "Compose project", "Deployment directory",
                 "Control endpoint", "Data endpoint"], custom, strict=True)]
        first, last = screens_named(run, "summary")
        assert first["text"] == last["text"]
        assert printed_command(run.stdout) == mcp_docker(
            host, "adecwatts,mcp39f", toml, port, f"ADECWATTS_CONFIG={mv2_toml}",
            f"ADECWATTS_PORT={mv2_port}", "MONITORING_IMAGE_NAME=mon-image",
            "MONITORING_CONTAINER=mon-test", "MONITORING_PROJECT=mon-project",
            "MONITORING_DOCKER_DIR=/srv/mon-test", "MONITORING_CONTROL_ADDR=127.0.0.1:9100",
            "MONITORING_DATA_ADDR=127.0.0.1:9101", stack=P)
        assert_nothing_changed(host)

    @pytest.mark.parametrize("back", [cancel("menu"), esc("menu")], ids=["cancel", "esc"])
    def test_cancel_or_esc_on_the_port_goes_back_to_the_configuration(self, host, back):
        # Reached going forward (from the TOML), then going back (from the
        # summary): back to the action menu both times.
        host.model(PI4B)
        toml = mcp_toml(host)
        mcp_port(host, MCP_1, "ttyACM0")
        port = mcp_port(host, MCP_2, "ttyACM1")
        run = run_setup(host, [*to_mv2("docker", "mcp39f"), menu("existing"), text(str(toml)),
                               back,                # port: back to the action menu
                               menu("existing"), text(str(toml)),
                               menu(MCP_2), no(),   # summary: Back, to the port
                               back,                # port: back to the action menu
                               menu("existing"), text(str(toml)), enter_menu(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["docker"], *MCP_NAMES, *MCP_NAMES, "summary",
                              "mcp39f_port", *MCP_NAMES, "summary"]
        assert [highlighted(shown) for shown in screens_named(run, "mcp39f_port")] == [
            MCP_1, MCP_1, MCP_2, MCP_2]
        assert [shown["init"] for shown in screens_named(run, "mcp39f_config")] == [
            "", str(toml), str(toml)]
        assert printed_command(run.stdout) == mcp_docker(host, "mcp39f", toml, port)
        assert_nothing_changed(host)

    @pytest.mark.parametrize("first", [["mcp39f"], ["ppk2", "mcp39f"], ["adecwatts", "mcp39f"]],
                             ids=["alone", "beside-ppk2", "beside-adecwatts"])
    def test_unticking_mcp39f_drops_the_toml_and_the_port(self, host, first):
        host.model(PI4B)
        toml = mcp_toml(host)
        port = mcp_port(host, MCP_1, "ttyACM0")
        mv2, mv2_settings = mv2_on(host) if "adecwatts" in first else ([], [])
        then = [driver for driver in first if driver != "mcp39f"] or ["ppk2"]
        run = run_setup(host, [*to_mv2("docker", *first), *mv2, menu("existing"), text(str(toml)),
                               menu(MCP_1),
                               no(),                # summary: Back
                               esc("menu"),         # port: back to the action menu
                               esc("menu"),         # action: back a step
                               *([esc("menu"), esc("menu")] if mv2 else []),  # MV2's port, action
                               esc("yesno"),        # names: back to the drivers
                               checklist(*then), no(), *mv2, yes()])
        assert run.returncode == 0, run.stderr
        assert printed_command(run.stdout) == (
            docker_env(host, f"DRIVERS={','.join(then)}", *mv2_settings),
            ["bash", str(host.install_docker_sh), "--ptp", "none"])
        last = screens_named(run, "summary")[-1]["text"]
        assert [line for line in record_lines(last) if line.startswith("MCP39F")] == []
        assert str(toml) not in last and port not in last

    def test_no_to_the_tcp_unit_after_yes_drops_the_toml(self, host):
        host.model(PI4B)
        toml = mcp_toml(host)
        run = run_setup(host, [*to_mv2("bare-metal", "mcp39f"), menu("existing"), text(str(toml)),
                               no(),                # summary: Back, to the MCP39F's action
                               esc("menu"),         # action: back to the TCP unit's question
                               no(),                # TCP unit: No
                               yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["bare-metal"], "mcp39f_action", "mcp39f_config",
                              "summary", "mcp39f_action", "service", "summary"]
        assert printed_command(run.stdout) == (
            ["DRIVERS=mcp39f", "INSTALL_SERVICES=0"], ["bash", str(host.install_sh)])
        last = screens_named(run, "summary")[-1]["text"]
        assert record_lines(last) == [] and str(toml) not in last

    def test_back_across_the_target_and_back_again(self, host):
        # Docker (the second MCP2221 answered), back to the target, bare
        # metal with the unit (the TOML only, the port never passed), back
        # again to Docker: the TOML and the port kept.
        host.model(PI4B)
        toml = mcp_toml(host)
        mcp_port(host, MCP_1, "ttyACM0")
        port = mcp_port(host, MCP_2, "ttyACM1")
        run = run_setup(host, [
            *to_mv2("docker", "mcp39f"), menu("existing"), text(str(toml)), menu(MCP_2),
            no(),                                   # summary: Back
            esc("menu"), esc("menu"),               # port, action: back to the names
            esc("yesno"), esc("checklist"),         # names, drivers: back to the target
            menu("bare-metal"), checklist("mcp39f"),
            yes(), text("0.0.0.0:9000"), text("0.0.0.0:9001"),
            menu("existing"), text(str(toml)),
            no(),                                   # summary: Back
            esc("menu"),                            # action: back to the TCP unit's question
            esc("yesno"), esc("checklist"),         # service, drivers: back to the target
            menu("docker"), checklist("mcp39f"), no(),
            menu("existing"), text(str(toml)), enter_menu(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [
            *TO_MV2_NAMES["docker"], *MCP_NAMES, "summary", "mcp39f_port", "mcp39f_action",
            "names", "drivers", "target", "drivers", "service", "input", "input",
            "mcp39f_action", "mcp39f_config", "summary", "mcp39f_action", "service", "drivers",
            "target", "drivers", "names", *MCP_NAMES, "summary"]
        docker_first, bare, docker_last = screens_named(run, "summary")
        assert record_lines(bare["text"]) == [f"MCP39F:       TOML {toml}, read by the TCP service"]
        assert port not in bare["text"]
        assert record_lines(docker_last["text"]) == record_lines(docker_first["text"]) == [
            f"MCP39F:       TOML {toml}, port {port}"]
        bare_line = summary_commands(bare["text"])[1]
        assert [split_command(line) for line in bare_line] == [mcp_bare(host, "mcp39f", toml)]
        assert [shown["init"] for shown in screens_named(run, "mcp39f_config")] == [
            "", str(toml), str(toml)]
        assert highlighted(screens_named(run, "mcp39f_port")[-1]) == MCP_2
        assert printed_command(run.stdout) == mcp_docker(host, "mcp39f", toml, port)
        assert_nothing_changed(host)


class TestMcp2221PortMenu:
    """The MCP39F511N's port menu (ADR 0023), Docker dry runs on a Pi 4B: the
    /dev/serial/by-id links whose tty's USB device (device/.. of a CDC ACM tty) is an
    MCP2221 04d8:00dd, by name, each described by its tty; none: Rescan or Back."""

    def test_it_offers_the_mcp2221_links_by_name(self, host):
        # Made out of name order, beside decoys: a CP2102, an FTDI and a
        # CH340 (usb-serial ttys), the MCP2221's IDs on a usb-serial tty
        # (device/../.., where the CP2102's are), a CDC ACM tty under a hub
        # bearing the MCP2221's IDs (device/../..), Microchip's next product
        # and the same product of another vendor on CDC ACM ttys, a PPK2, a
        # dangling MCP2221 link and one without sysfs. The three that resolve
        # (one whose name says nothing of the chip), the first highlighted.
        host.model(PI4B)
        toml = mcp_toml(host)
        mcp_port(host, MCP_2, "ttyACM1")
        mcp_port(host, MCP_1, "ttyACM0")
        host.serial(LINK_1, "ttyUSB0")
        host.serial("usb-FTDI_FT232R_USB_UART_A1-if00-port0", "ttyUSB1", OTHER_CHIPS["ftdi"])
        host.serial("usb-1a86_USB_Serial-if00-port0", "ttyUSB2", OTHER_CHIPS["ch340"])
        host.serial(mcp_link("0005"), "ttyUSB3", MCP2221_IDS)
        mcp_port(host, mcp_link("0006"), "ttyACM5", ("1915", "c00a"), hub=MCP2221_IDS)
        mcp_port(host, mcp_link("0007"), "ttyACM6", NOT_MCP2221["microchip-00de"])
        mcp_port(host, mcp_link("0008"), "ttyACM7", NOT_MCP2221["00dd-of-another-vendor"])
        mcp_port(host, PPK2_LINK, "ttyACM8", ("1915", "c00a"))
        mcp_port(host, MCP_MAKER, "ttyACM3")
        mcp_port(host, MCP_3, "ttyACM9", node=False)
        mcp_port(host, mcp_link("0004"), "ttyACM4", sysfs=False)
        run = run_setup(host, [*to_mv2("docker", "mcp39f"), menu("existing"), text(str(toml)),
                               menu(MCP_2), yes()])
        assert run.returncode == 0, run.stderr
        (ports,) = screens_named(run, "mcp39f_port")
        assert (ports["items"], ports["descriptions"], highlighted(ports)) == (
            [MCP_MAKER, MCP_1, MCP_2], ["(ttyACM3)", "(ttyACM0)", "(ttyACM1)"], MCP_MAKER)
        assert printed_command(run.stdout) == mcp_docker(host, "mcp39f", toml, host.port(MCP_2))
        assert_nothing_changed(host)

    def test_each_driver_s_menu_offers_its_own_chip(self, host):
        # Both drivers, both chips plugged in: the MV2's menu the CP2102 only,
        # the MCP39F's the MCP2221 only.
        host.model(PI4B)
        mv2_toml = host.toml("mv2.toml")
        mv2_port = host.serial(LINK_1, "ttyUSB0")
        toml = mcp_toml(host)
        port = mcp_port(host, MCP_1, "ttyACM0")
        run = run_setup(host, [*to_mv2("docker", "adecwatts", "mcp39f"), menu("existing"),
                               text(str(mv2_toml)), menu(LINK_1), menu("existing"),
                               text(str(toml)), menu(MCP_1), yes()])
        assert run.returncode == 0, run.stderr
        (mv2_menu,) = screens_named(run, "mv2_port")
        (mcp_menu,) = screens_named(run, "mcp39f_port")
        assert (mv2_menu["items"], mcp_menu["items"]) == ([LINK_1], [MCP_1])
        assert printed_command(run.stdout) == mcp_docker(
            host, "adecwatts,mcp39f", toml, port, f"ADECWATTS_CONFIG={mv2_toml}",
            f"ADECWATTS_PORT={mv2_port}")

    NO_MCP2221 = {
        "no-by-id-directory": [],
        "empty-by-id-directory": None,
        "other-chips-only": [("serial", LINK_1, "ttyUSB0", CP2102_IDS, {}),
                             ("serial", mcp_link("0005"), "ttyUSB3", MCP2221_IDS, {}),
                             ("acm", mcp_link("0006"), "ttyACM5", ("1915", "c00a"),
                              {"hub": MCP2221_IDS}),
                             ("acm", MCP_3, "ttyACM9", MCP2221_IDS, {"node": False})],
    }

    def _no_mcp2221(self, host: Host, ports: str) -> None:
        if self.NO_MCP2221[ports] is None:
            (Path(host.probes["DEV_ROOT"]) / "serial" / "by-id").mkdir(parents=True)
        for layout, name, tty, ids, options in self.NO_MCP2221[ports] or []:
            if layout == "serial":
                host.serial(name, tty, ids, **options)
            else:
                mcp_port(host, name, tty, ids, **options)

    @pytest.mark.parametrize("answer", ["back", "esc"])
    @pytest.mark.parametrize("ports", list(NO_MCP2221))
    def test_without_an_mcp2221_back_or_esc_returns_to_the_configuration(self, host, ports,
                                                                         answer):
        host.model(PI4B)
        self._no_mcp2221(host, ports)
        toml = mcp_toml(host)
        run = run_setup(host, [*to_mv2("docker", "mcp39f"), menu("existing"), text(str(toml)),
                               no() if answer == "back" else esc("yesno"),
                               menu("existing"), text(str(toml)),
                               hooked(yes(), mcp_plug(host, MCP_1, "ttyACM0")),  # Rescan
                               menu(MCP_1), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["docker"], "mcp39f_action", "mcp39f_config",
                              "mcp39f_no_port", "mcp39f_action", "mcp39f_config", "mcp39f_no_port",
                              "mcp39f_port", "summary"]
        first, _ = screens_named(run, "mcp39f_no_port")
        assert first["text"] == MCP_NO_PORT_TEXT.format(host.probes["DEV_ROOT"])
        # Rescan focused.
        assert first["defaultno"] is False
        assert screens_named(run, "mcp39f_config")[1]["init"] == str(toml)
        (ports_screen,) = screens_named(run, "mcp39f_port")
        assert (ports_screen["items"], ports_screen["descriptions"]) == ([MCP_1], ["(ttyACM0)"])
        assert printed_command(run.stdout) == mcp_docker(host, "mcp39f", toml, host.port(MCP_1))
        assert_nothing_changed(host)

    def test_rescan_asks_again_until_an_mcp2221_is_plugged_in(self, host):
        host.model(PI4B)
        toml = mcp_toml(host)
        run = run_setup(host, [*to_mv2("docker", "mcp39f"), menu("existing"), text(str(toml)),
                               yes(),               # Rescan: still none
                               hooked(yes(), mcp_plug(host, MCP_2, "ttyACM1")),
                               menu(MCP_2), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["docker"], "mcp39f_action", "mcp39f_config",
                              "mcp39f_no_port", "mcp39f_no_port", "mcp39f_port", "summary"]
        assert printed_command(run.stdout) == mcp_docker(host, "mcp39f", toml, host.port(MCP_2))

    def test_a_port_unplugged_is_no_longer_offered_nor_focused(self, host):
        host.model(PI4B)
        toml = mcp_toml(host)
        mcp_port(host, MCP_1, "ttyACM0")
        mcp_port(host, MCP_2, "ttyACM1")
        run = run_setup(host, [*to_mv2("docker", "mcp39f"), menu("existing"), text(str(toml)),
                               menu(MCP_2), no(),
                               hooked(cancel("menu"), host.unplug(MCP_2)),
                               menu("existing"), text(str(toml)), enter_menu(), yes()])
        assert run.returncode == 0, run.stderr
        *_, last = screens_named(run, "mcp39f_port")
        assert (last["items"], highlighted(last)) == ([MCP_1], MCP_1)
        assert printed_command(run.stdout) == mcp_docker(host, "mcp39f", toml, host.port(MCP_1))

    @pytest.mark.parametrize(("lines_of", "highlight"), [
        # Two lines: the last wins (MCP_2, not the first offered).
        (lambda host: [f"MCP39F_PORT={host.port(MCP_1)}", f"MCP39F_PORT={host.port(MCP_2)}"],
         MCP_2),
        # A comment and look-alike names after it record nothing.
        (lambda host: [f"MCP39F_PORT={host.port(MCP_2)}", f"#MCP39F_PORT={host.port(MCP_1)}",
                       f"XMCP39F_PORT={host.port(MCP_1)}", f"MCP39F_PORT_OLD={host.port(MCP_1)}"],
         MCP_2),
        # export, indented.
        (lambda host: [f"  export MCP39F_PORT={host.port(MCP_2)}"], MCP_2),
        # The last empty: none recorded, the first offered.
        (lambda host: [f"MCP39F_PORT={host.port(MCP_2)}", "MCP39F_PORT="], MCP_1),
        # Not offered (not plugged in): the first.
        (lambda host: [f"MCP39F_PORT={host.port(MCP_3)}"], MCP_1),
        # The MV2's port only: not the MCP39F's.
        (lambda host: [f"ADECWATTS_PORT={host.port(MCP_2)}"], MCP_1),
    ], ids=["last-wins", "comment-and-lookalikes-after", "export-indented", "empty-last",
            "not-offered", "the-mv2-s-only"])
    def test_the_recorded_link_is_preselected(self, host, lines_of, highlight):
        host.model(PI4B)
        toml = mcp_toml(host)
        mcp_port(host, MCP_1, "ttyACM0")
        mcp_port(host, MCP_2, "ttyACM1")
        before = recorded_deployment(host, extra=tuple(lines_of(host)))
        run = run_setup(host, [*to_mv2("docker", "mcp39f"), menu("existing"), text(str(toml)),
                               enter_menu(), yes()])
        assert run.returncode == 0, run.stderr
        (port_menu,) = screens_named(run, "mcp39f_port")
        assert (port_menu["items"], highlighted(port_menu)) == ([MCP_1, MCP_2], highlight)
        assert printed_command(run.stdout) == mcp_docker(
            host, "mcp39f", toml, host.port(highlight), *passed_settings(host.docker_dir, RECORDED))
        assert_nothing_changed(host, before)

    @pytest.mark.parametrize("swapped", [False, True], ids=["each-its-own", "swapped"])
    def test_each_driver_preselects_its_own_record(self, host, swapped):
        # Both records ports, each a second link: each menu focuses its own.
        # Swapped (each records the other chip's link): neither is offered
        # there, both menus on their first.
        host.model(PI4B)
        mv2_toml = host.toml("mv2.toml")
        host.serial(LINK_1, "ttyUSB0")
        host.serial(LINK_2, "ttyUSB1")
        toml = mcp_toml(host)
        mcp_port(host, MCP_1, "ttyACM0")
        mcp_port(host, MCP_2, "ttyACM1")
        recorded = ((host.port(MCP_2), host.port(LINK_2)) if swapped
                    else (host.port(LINK_2), host.port(MCP_2)))
        before = recorded_deployment(host, extra=(f"ADECWATTS_PORT={recorded[0]}",
                                                  f"MCP39F_PORT={recorded[1]}"))
        run = run_setup(host, [*to_mv2("docker", "adecwatts", "mcp39f"), menu("existing"),
                               text(str(mv2_toml)), enter_menu(), menu("existing"),
                               text(str(toml)), enter_menu(), yes()])
        assert run.returncode == 0, run.stderr
        (mv2_menu,) = screens_named(run, "mv2_port")
        (mcp_menu,) = screens_named(run, "mcp39f_port")
        expected = (LINK_1, MCP_1) if swapped else (LINK_2, MCP_2)
        assert (highlighted(mv2_menu), highlighted(mcp_menu)) == expected
        assert printed_command(run.stdout) == mcp_docker(
            host, "adecwatts,mcp39f", toml, host.port(expected[1]),
            f"ADECWATTS_CONFIG={mv2_toml}", f"ADECWATTS_PORT={host.port(expected[0])}",
            *passed_settings(host.docker_dir, RECORDED))
        assert_nothing_changed(host, before)

    def test_an_answer_of_the_run_wins_over_the_record(self, host):
        host.model(PI4B)
        toml = mcp_toml(host)
        mcp_port(host, MCP_1, "ttyACM0")
        mcp_port(host, MCP_2, "ttyACM1")
        before = recorded_deployment(host, extra=(f"MCP39F_PORT={host.port(MCP_2)}",))
        run = run_setup(host, [*to_mv2("docker", "mcp39f"), menu("existing"), text(str(toml)),
                               menu(MCP_1), no(),   # summary: Back, to the port
                               enter_menu(), yes()])
        assert run.returncode == 0, run.stderr
        assert [highlighted(shown) for shown in screens_named(run, "mcp39f_port")] == [MCP_2, MCP_1]
        assert printed_command(run.stdout) == mcp_docker(
            host, "mcp39f", toml, host.port(MCP_1), *passed_settings(host.docker_dir, RECORDED))
        assert_nothing_changed(host, before)


def save_wrappers(host: Host) -> Path:
    """mktemp, chmod, chown and ln on this host's PATH, each logging its call (name, then
    its arguments, one per line after a "--- <name>" line) when an argument holds
    "-example.", then failing (44) if SAVE_FAIL names it, ln first making its
    destination appear if SAVE_RACE says how (file, symlink, directory); else the real
    command. Returns the log."""
    events = host.root / "save-events.log"
    for name in ("mktemp", "chmod", "chown", "ln"):
        real = shutil.which(name, path=host.path)
        assert real, name
        race = ""
        if name == "ln":
            race = (
                '    if [ -n "${SAVE_RACE:-}" ]; then\n'
                '        for last; do :; done\n'
                '        case "$SAVE_RACE" in\n'
                "            file) printf 'concurrent operator content\\n' > \"$last\" ;;\n"
                f'            symlink) {shlex.quote(real)} -s "$(dirname "$last")/missing.toml" "$last" ;;\n'
                '            directory) mkdir "$last" ;;\n'
                "        esac\n"
                "    fi\n")
        (host.bin / name).write_text(
            "#!/bin/sh\n"
            'case "$*" in\n'
            "    *-example.*)\n"
            f"    echo '--- {name}' >> {shlex.quote(str(events))}\n"
            f'    for arg; do printf "%s\\n" "$arg" >> {shlex.quote(str(events))}; done\n'
            f'    [ "${{SAVE_FAIL:-}}" != {name} ] || exit 44\n'
            f"{race}"
            "    ;;\n"
            "esac\n"
            f'exec {shlex.quote(real)} "$@"\n')
        (host.bin / name).chmod(0o755)
    return events


def save_calls(events: Path) -> list[list[str]]:
    """The wrappers' calls: each [name, *arguments]."""
    if not events.exists():
        return []
    calls: list[list[str]] = []
    for line in events.read_text().splitlines():
        if line.startswith("--- "):
            calls.append([line[4:]])
        else:
            calls[-1].append(line)
    return calls


def saves(run: Run) -> list[str]:
    """The Save example TOML inputs' initial values."""
    return [screen["init"] for screen in run.screens
            if screen["kind"] == "inputbox" and screen["text"] == SAVE_TEXT]


class TestMcp39fTemplateSave:
    """Save example TOML for the MCP39F511N (ADR 0023), with the MV2's rules: the bundled
    mcp39f/examples/mcp39f.example.toml beside setup.sh copied byte for byte to a new
    file (no overwrite), staged as .mcp39f-example.XXXXXX in its parent and linked,
    owned by the sudo user, never selected as the configured TOML; a dry run writes
    nothing. Pi 4B runs, the root check stubbed."""

    @staticmethod
    def marked_template(host: Host) -> bytes:
        """The bundled example beside the wizard's copy, marked: neither the checkout's
        nor the MV2's."""
        template = host.setup_sh.parent / "mcp39f" / "examples" / "mcp39f.example.toml"
        template.write_bytes(template.read_bytes() + b"# the copy beside this setup.sh\n")
        return template.read_bytes()

    @pytest.mark.parametrize("target", ["bare-metal", "docker"])
    @pytest.mark.parametrize("custom", [False, True], ids=["default", "path-with-spaces"])
    def test_the_saved_example_is_verbatim_persistent_and_not_selected(self, host, target, custom):
        host.model(PI4B)
        expected = self.marked_template(host)
        destination = host.root / ("my meter/example config.toml" if custom else "mcp39f.toml")
        destination.parent.mkdir(exist_ok=True)
        configured = mcp_toml(host, "configured.toml")
        port = mcp_port(host, MCP_1, "ttyACM0")
        docker = target == "docker"
        run = run_setup(host, [*to_mv2(target, "mcp39f"), menu("save"), text(str(destination)),
                               menu("existing"), text(str(configured)),
                               *([menu(MCP_1)] if docker else []), yes()], as_root=True)
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES[target], "mcp39f_action", "input", "msgbox",
                              "mcp39f_action", "mcp39f_config", *(["mcp39f_port"] if docker else []),
                              "summary", "msgbox"]
        for action in screens_named(run, "mcp39f_action"):
            assert (action["text"], action["items"], action["descriptions"],
                    highlighted(action)) == (MCP_ACTION_TEXT, ["existing", "save"],
                                             ["Use existing TOML", "Save example TOML"], "existing")
        # Its default: mcp39f.toml in the directory the wizard was started from.
        assert saves(run) == [str(host.root / "mcp39f.toml")]
        guidance = run.screens[len(TO_MV2_NAMES[target]) + 2]["text"].split("\n\n")
        assert len(guidance) == 2 and guidance[1] == MCP_GUIDANCE, guidance
        assert destination.name in guidance[0]
        assert screens_named(run, "mcp39f_config")[0]["init"] == ""
        assert destination.read_bytes() == expected
        assert expected != (host.setup_sh.parent / "adecwatts/examples/adecwatts.example.toml"
                            ).read_bytes()
        assert destination.stat().st_mode & 0o777 == 0o644
        assert not list(destination.parent.glob(".*-example.*"))
        shutil.rmtree(host.setup_sh.parent)
        assert destination.read_bytes() == expected
        _, environment = host.installer_run()
        assert environment["MCP39F_CONFIG" if docker else "MONITORING_MCP39F_CONFIG"] == str(
            configured)
        if docker:
            assert environment["MCP39F_PORT"] == port

    @pytest.mark.parametrize("bad", [
        "existing", "directory", "trailing-slash", "dangling", "missing-parent", "transient",
        "transient-symlink", "transient-sibling",
        pytest.param("unwritable-parent", marks=pytest.mark.skipif(
            os.geteuid() == 0, reason="root writes into a directory of mode 555"))])
    def test_refused_destinations_keep_what_is_there(self, host, bad):
        host.model(PI4B)
        configured = mcp_toml(host)
        destination = host.root / "example.toml"
        value = str(destination)
        if bad == "existing":
            destination.write_bytes(b"operator content\n")
        elif bad == "directory":
            destination.mkdir()
        elif bad == "trailing-slash":
            value = str(host.root / "newdir") + "/"
            destination = host.root / "newdir"
        elif bad == "dangling":
            destination.symlink_to(host.root / "missing.toml")
        elif bad == "missing-parent":
            destination = host.root / "missing" / "example.toml"
            value = str(destination)
        elif bad == "unwritable-parent":
            (host.root / "locked").mkdir(mode=0o555)
            destination = host.root / "locked" / "example.toml"
            value = str(destination)
        else:
            host.extra["MONITORING_WIZARD_TEMP_ROOT"] = str(host.setup_sh.parent)
            if bad == "transient-sibling":
                host.extra["MONITORING_WIZARD_TEMP_ROOT"] = str(host.root)
            elif bad == "transient-symlink":
                (host.root / "linked-source").symlink_to(host.setup_sh.parent,
                                                         target_is_directory=True)
                destination = host.root / "linked-source" / "example.toml"
            else:
                destination = host.setup_sh.parent / "example.toml"
            value = str(destination)
        run = run_setup(host, [*to_mv2("bare-metal", "mcp39f"), menu("save"), text(value),
                               menu("existing"), text(str(configured)), yes()], as_root=True)
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["bare-metal"], "mcp39f_action", "input", "msgbox",
                              "mcp39f_action", "mcp39f_config", "summary", "msgbox"]
        box = run.screens[len(TO_MV2_NAMES["bare-metal"]) + 2]["text"]
        assert MCP_GUIDANCE not in box
        assert screens_named(run, "mcp39f_config")[0]["init"] == ""
        if bad == "existing":
            assert destination.read_bytes() == b"operator content\n"
        elif bad == "directory":
            assert destination.is_dir() and list(destination.iterdir()) == []
        elif bad == "dangling":
            assert destination.is_symlink() and not destination.exists()
        else:
            assert not destination.exists()
        assert not list(destination.parent.glob(".*-example.*"))
        # The abort question would say nothing was saved: the installer ran.
        _, environment = host.installer_run()
        assert environment["MONITORING_MCP39F_CONFIG"] == str(configured)

    def test_the_sudo_user_owns_the_saved_example(self, host):
        host.model(PI4B)
        uid, gid = (65534, 65534) if os.geteuid() == 0 else (os.geteuid(), os.getegid())
        host.extra.update({"SUDO_USER": "invoking-user", "SUDO_UID": str(uid), "SUDO_GID": str(gid)})
        destination = host.root / "mcp39f.toml"
        configured = mcp_toml(host)
        run = run_setup(host, [*to_mv2("bare-metal", "mcp39f"), menu("save"), text(str(destination)),
                               menu("existing"), text(str(configured)), yes()], as_root=True)
        assert run.returncode == 0, run.stderr
        assert (destination.stat().st_uid, destination.stat().st_gid) == (uid, gid)
        assert destination.stat().st_mode & 0o777 == 0o644

    def test_it_is_staged_in_the_parent_then_linked(self, host):
        host.model(PI4B)
        events = save_wrappers(host)
        host.extra.update({"SUDO_USER": "invoking-user", "SUDO_UID": str(os.geteuid()),
                           "SUDO_GID": str(os.getegid())})
        (host.root / "meters").mkdir()
        destination = host.root / "meters" / "new.toml"
        configured = mcp_toml(host)
        run = run_setup(host, [*to_mv2("bare-metal", "mcp39f"), menu("save"), text(str(destination)),
                               menu("existing"), text(str(configured)), yes()], as_root=True)
        assert run.returncode == 0, run.stderr
        calls = save_calls(events)
        assert [call[0] for call in calls] == ["mktemp", "chmod", "chown", "ln"]
        parent = destination.parent.resolve()
        assert calls[0][1:] == [f"{parent}/.mcp39f-example.XXXXXX"]
        stage = calls[1][-1]
        assert stage.startswith(f"{parent}/.mcp39f-example.") and len(stage) == len(
            calls[0][1])
        assert calls[3][-2:] == [stage, str(parent / "new.toml")]
        assert destination.read_bytes() == (
            host.setup_sh.parent / "mcp39f/examples/mcp39f.example.toml").read_bytes()
        assert sorted(path.name for path in parent.iterdir()) == ["new.toml"]

    @pytest.mark.parametrize("failure", ["mktemp", "chmod", "chown", "ln"])
    def test_a_failed_stage_publishes_nothing_and_leaves_no_stage(self, host, failure):
        host.model(PI4B)
        events = save_wrappers(host)
        host.extra.update({"SUDO_USER": "invoking-user", "SUDO_UID": str(os.geteuid()),
                           "SUDO_GID": str(os.getegid()), "SAVE_FAIL": failure})
        (host.root / "meters").mkdir()
        destination = host.root / "meters" / "new.toml"
        configured = mcp_toml(host)
        run = run_setup(host, [*to_mv2("bare-metal", "mcp39f"), menu("save"), text(str(destination)),
                               menu("existing"), text(str(configured)), yes()], as_root=True)
        assert run.returncode == 0, run.stderr
        expected = ["mktemp", "chmod", "chown", "ln"]
        assert [call[0] for call in save_calls(events)] == expected[:expected.index(failure) + 1]
        assert list(destination.parent.iterdir()) == []
        box = run.screens[len(TO_MV2_NAMES["bare-metal"]) + 2]
        assert box["kind"] == "msgbox" and MCP_GUIDANCE not in box["text"]

    @pytest.mark.parametrize("race", ["file", "symlink", "directory"])
    def test_a_destination_made_meanwhile_is_never_overwritten(self, host, race):
        host.model(PI4B)
        events = save_wrappers(host)
        host.extra["SAVE_RACE"] = race
        (host.root / "meters").mkdir()
        destination = host.root / "meters" / "new.toml"
        configured = mcp_toml(host)
        run = run_setup(host, [*to_mv2("bare-metal", "mcp39f"), menu("save"), text(str(destination)),
                               menu("existing"), text(str(configured)), yes()], as_root=True)
        assert run.returncode == 0, run.stderr
        assert [call[0] for call in save_calls(events)] == ["mktemp", "chmod", "ln"]
        if race == "file":
            assert destination.read_bytes() == b"concurrent operator content\n"
        elif race == "symlink":
            assert destination.is_symlink()
        else:
            assert destination.is_dir() and list(destination.iterdir()) == []
        assert [path.name for path in destination.parent.iterdir()] == ["new.toml"]

    def test_a_missing_bundled_example_is_refused(self, host):
        host.model(PI4B)
        (host.setup_sh.parent / "mcp39f" / "examples" / "mcp39f.example.toml").unlink()
        destination = host.root / "mcp39f.toml"
        configured = mcp_toml(host)
        run = run_setup(host, [*to_mv2("bare-metal", "mcp39f"), menu("save"), text(str(destination)),
                               menu("existing"), text(str(configured)), yes()], as_root=True)
        assert run.returncode == 0, run.stderr
        assert names(run)[len(TO_MV2_NAMES["bare-metal"]):] == [
            "mcp39f_action", "input", "msgbox", "mcp39f_action", "mcp39f_config", "summary",
            "msgbox"]
        assert MCP_GUIDANCE not in run.screens[len(TO_MV2_NAMES["bare-metal"]) + 2]["text"]
        assert not destination.exists()
        assert not list(host.root.glob(".*-example.*"))

    @pytest.mark.parametrize("without_curl", [False, True], ids=["root", "root-without-curl"])
    def test_a_dry_run_saves_nothing_and_says_so(self, host, without_curl, tools_without_curl):
        host.model(PI4B)
        if without_curl:
            host.without_curl(tools_without_curl)
        configured = mcp_toml(host)
        destination = host.root / "mcp39f.toml"
        run = run_setup(host, [*to_mv2("bare-metal", "mcp39f"), menu("save"), text(str(destination)),
                               menu("existing"), text(str(destination)), text(str(configured)),
                               yes()], "--dry-run", as_root=True)
        assert run.returncode == 0, run.stderr
        assert not destination.exists()
        box = run.screens[len(TO_MV2_NAMES["bare-metal"]) + 2]["text"].split("\n\n")
        assert "Dry run:" in box[0] and "no file written" in box[0], box
        assert box[1:] == [MCP_GUIDANCE]
        assert screens_named(run, "not_readable")[0]["text"] == f"{NOT_READABLE} {destination}"
        assert not list(host.root.glob(".*-example.*"))
        assert_nothing_changed(host)

    @pytest.mark.parametrize("back", [cancel("inputbox"), esc("inputbox")], ids=["cancel", "esc"])
    def test_cancel_on_the_destination_returns_to_the_menu_and_resets_it(self, host, back):
        # Cancel or Esc on it: the action menu again, the next save offering
        # the default again, after a refused typed destination too; the TOML
        # answered before kept.
        host.model(PI4B)
        configured = mcp_toml(host)
        typed = host.root / "missing" / "mine.toml"
        run = run_setup(host, [*to_mv2("bare-metal", "mcp39f"), menu("existing"),
                               text(str(configured)), no(),          # summary: Back
                               menu("save"), back, menu("save"), text(str(typed)),
                               menu("save"), back, menu("save"), back,
                               menu("existing"), text(str(configured)), yes()])
        assert run.returncode == 0, run.stderr
        assert len(screens_named(run, "mcp39f_action")) == 6
        default = str(host.root / "mcp39f.toml")
        offered = saves(run)
        assert len(offered) == 4, offered
        assert (offered[0], offered[1], offered[3]) == (default, default, default)
        assert [screen["init"] for screen in screens_named(run, "mcp39f_config")] == [
            "", str(configured)]
        assert not (host.root / "mcp39f.toml").exists() and not typed.parent.exists()
        assert printed_command(run.stdout) == mcp_bare(host, "mcp39f", configured)
        assert_nothing_changed(host)

    @pytest.mark.parametrize("saved", ["real", "dry", "none"])
    def test_the_abort_question_says_whether_examples_were_saved(self, host, saved):
        # Back from the MCP39F's action menu to the welcome, then Abort.
        host.model(PI4B)
        destination = host.root / "mcp39f.toml"
        save = [menu("save"), text(str(destination))] if saved != "none" else []
        run = run_setup(host, [*to_mv2("bare-metal", "mcp39f"), *save,
                               esc("menu"), esc("yesno"), esc("checklist"), esc("menu"),
                               no(), no(), yes()],
                        *(["--dry-run"] if saved == "dry" else []), as_root=True)
        assert run.returncode == 1, run.stderr
        assert names(run) == [*TO_MV2_NAMES["bare-metal"], "mcp39f_action",
                              *(["input", "msgbox", "mcp39f_action"] if save else []),
                              "service", "drivers", "target", "hardware", "welcome", "abort"]
        assert screens_named(run, "abort")[0]["text"] == (ABORT_SAVED if saved == "real"
                                                          else ABORT_NOTHING)
        assert destination.exists() == (saved == "real")
        assert not host.record.exists() and not host.log_file.exists()


class TestMcp39fRuns:
    """The MCP39F511N's settings in the commands, the summary, a real run's installers
    and last screen (ADR 0023): from its screens only, never from the wizard's own
    environment; accepted by the real installers."""

    # (target, drivers, the TCP unit asked), a Pi 4B.
    CASES = [("docker", "mcp39f", False), ("docker", "ppk2,mcp39f", False),
             ("docker", "adecwatts,mcp39f", False), ("bare-metal", "mcp39f", True),
             ("bare-metal", "adecwatts,mcp39f", True), ("bare-metal", "mcp39f", False),
             ("bare-metal", "ppk2,adecwatts,mcp39f", False)]
    CASE_IDS = ["docker-alone", "docker-beside-ppk2", "docker-with-adecwatts", "bare-metal-unit",
                "bare-metal-unit-with-adecwatts", "bare-metal-no-unit",
                "bare-metal-no-unit-with-adecwatts"]

    @staticmethod
    def answers(host: Host, target: str, drivers: str, tcp: bool
                ) -> tuple[list, dict[str, str], dict[str, str]]:
        """The run's answers; the MV2's and the MCP39F's settings its command passes."""
        ticked = drivers.split(",")
        mv2 = "adecwatts" in ticked
        mv2_toml = host.toml("my mv2/bench.toml")
        mv2_port = host.serial(LINK_1, "ttyUSB0")
        toml = mcp_toml(host, "my meter/meter.toml")
        port = mcp_port(host, MCP_1, "ttyACM0")
        queue = [yes(), yes(), menu(target), checklist(*ticked)]
        mv2_settings: dict[str, str] = {}
        settings: dict[str, str] = {}
        if target == "docker":
            queue += [no(), *([menu("existing"), text(str(mv2_toml)), menu(LINK_1)] if mv2 else []),
                      menu("existing"), text(str(toml)), menu(MCP_1)]
            mv2_settings = ({"ADECWATTS_CONFIG": str(mv2_toml), "ADECWATTS_PORT": mv2_port}
                            if mv2 else {})
            settings = {"MCP39F_CONFIG": str(toml), "MCP39F_PORT": port}
        elif tcp:
            queue += [yes(), text("0.0.0.0:9000"), text("0.0.0.0:9001"),
                      *([menu("existing"), text(str(mv2_toml))] if mv2 else []),
                      menu("existing"), text(str(toml))]
            mv2_settings = {"MONITORING_ADECWATTS_CONFIG": str(mv2_toml)} if mv2 else {}
            settings = {"MONITORING_MCP39F_CONFIG": str(toml)}
        else:
            queue += [no()]
        return [*queue, yes()], mv2_settings, settings

    @staticmethod
    def expected_env(host: Host, target: str, drivers: str, tcp: bool,
                     *settings: dict[str, str]) -> list[str]:
        bare = target == "bare-metal"
        words = [f"DRIVERS={drivers}",
                 *(f"{name}={value}" for group in settings for name, value in group.items()),
                 *(["INSTALL_SERVICES=0"] if bare else []),
                 *(["MONITORING_CONTROL_ADDR=0.0.0.0:9000", "MONITORING_DATA_ADDR=0.0.0.0:9001"]
                   if bare and tcp else [])]
        return sorted(words) if bare else docker_env(host, *words)

    @staticmethod
    def expected_lines(host: Host, target: str, drivers: str, tcp: bool) -> tuple[list, list]:
        """The summary's and the last screen's Adecwatts: and MCP39F: lines, in order."""
        mv2 = "adecwatts" in drivers.split(",")
        mv2_toml, toml = host.root / "my mv2" / "bench.toml", host.root / "my meter" / "meter.toml"
        mv2_port, port = host.port(LINK_1), host.port(MCP_1)
        if target == "docker":
            summary = [*([f"Adecwatts:    TOML {mv2_toml}, port {mv2_port}"] if mv2 else []),
                       f"MCP39F:       TOML {toml}, port {port}"]
            last = [*([f"Adecwatts: TOML {mv2_toml}, deployed as {host.docker_dir}/adecwatts.toml; "
                       f"port {mv2_port} (docker/README.md, 'An Adecwatts MV2 host')."] if mv2 else []),
                    f"MCP39F:    TOML {toml}, deployed as {host.docker_dir}/mcp39f.toml; port {port} "
                    "(docker/README.md, 'An MCP39F511N host')."]
        elif tcp:
            summary = [*([f"Adecwatts:    TOML {mv2_toml}, read by the TCP service"] if mv2 else []),
                       f"MCP39F:       TOML {toml}, read by the TCP service"]
            # A pasteable end: printf %q, no period (amendment 4, commit 7).
            q_mv2, q_toml = printf_q([str(mv2_toml), str(toml)])
            last = [*([f"Adecwatts: the service reads {mv2_toml} (MONITORING_ADECWATTS_CONFIG in "
                       "/etc/default/monitoring-service); CLI runs take: --driver adecwatts "
                       f"--driver-config {q_mv2}"] if mv2 else []),
                    f"MCP39F:    the service reads {toml} (MONITORING_MCP39F_CONFIG in "
                    "/etc/default/monitoring-service); CLI runs take: --driver mcp39f "
                    f"--driver-config {q_toml}"]
        else:
            summary = []
            last = [*([TestNextSteps.BARE_LINE] if mv2 else []),
                    "MCP39F:    write its TOML (mcp39f/examples/mcp39f.example.toml); run with "
                    "--driver mcp39f --driver-config <toml>, and for the TCP service set "
                    "MONITORING_MCP39F_CONFIG=<toml> in /etc/default/monitoring-service."]
        return summary, last

    @pytest.mark.parametrize(("target", "drivers", "tcp"), CASES, ids=CASE_IDS)
    def test_the_dry_run_prints_the_settings_its_screens_gave(self, host, target, drivers, tcp):
        host.model(PI4B)
        answers, mv2_settings, settings = self.answers(host, target, drivers, tcp)
        run = run_setup(host, answers)
        assert run.returncode == 0, run.stderr
        env, cmd = printed_command(run.stdout)
        assert env == self.expected_env(host, target, drivers, tcp, mv2_settings, settings)
        installer = host.install_docker_sh if target == "docker" else host.install_sh
        assert cmd == ["bash", str(installer), *(["--ptp", "none"] if target == "docker" else []),
                       *(["--tcp-service"] if target == "bare-metal" and tcp else [])]
        assert record_order(command_words(run.stdout)) == [
            name for name in RECORD_SETTINGS if name in {**mv2_settings, **settings}]
        summary, last = self.expected_lines(host, target, drivers, tcp)
        assert record_lines(run.stdout) == summary
        (shown,) = screens_named(run, "summary")
        assert record_lines(shown["text"]) == summary
        # The next steps follow a real install only.
        assert [line for line in last if line in run.stdout] == []
        assert run.screens[-1]["kind"] == "yesno"
        assert_nothing_changed(host)

    @pytest.mark.parametrize("environment", ["clean", "decoys", "empty"])
    @pytest.mark.parametrize(("target", "drivers", "tcp"), CASES, ids=CASE_IDS)
    def test_a_real_run_gives_the_installer_its_command_s_settings_only(self, host, target,
                                                                       drivers, tcp, environment):
        # setup.sh's own MCP39F (and MV2) names, other values or set but
        # empty: the installer gets the command's, or none of them.
        host.model(PI4B)
        if environment == "decoys":
            host.extra.update({**DECOYS, **MCP39F_DECOYS})
        elif environment == "empty":
            host.extra.update(dict.fromkeys([*MV2_VARIABLES, *MCP39F_VARIABLES], ""))
        answers, mv2_settings, settings = self.answers(host, target, drivers, tcp)
        run = run_setup(host, answers, as_root=True)
        assert run.returncode == 0, run.stderr
        installer = "install-docker.sh" if target == "docker" else "install.sh"
        assert host.events() == [f"start {installer}", f"end {installer} 0"]
        _, recorded = host.installer_run_of(installer)
        assert recorded["DRIVERS"] == drivers
        assert {name: recorded.get(name) for name in (*MV2_VARIABLES, *MCP39F_VARIABLES)} == {
            name: {**mv2_settings, **settings}.get(name)
            for name in (*MV2_VARIABLES, *MCP39F_VARIABLES)}
        assert [split_command(line)[0] for line in log_commands(host)] == [
            self.expected_env(host, target, drivers, tcp, mv2_settings, settings)]
        last = run.screens[-1]
        assert (last["kind"], last["text"].split("\n")[0]) == ("msgbox", "Installation complete.")
        _, expected = self.expected_lines(host, target, drivers, tcp)
        assert record_lines(last["text"]) == expected
        shown = "\n".join([run.stdout, *(json.dumps(screen) for screen in run.screens)])
        assert [value for value in (*DECOYS.values(), *MCP39F_DECOYS.values())
                if value in shown] == []

    @pytest.mark.parametrize("drivers", ["mcp39f", "adecwatts,mcp39f", "ppk2,mcp39f"])
    def test_a_host_install_s_first_installer_gets_none_of_them(self, host, drivers):
        # A CM4 whose units are not all active, Docker's host stack: install.sh
        # --ptp host first with DRIVERS only, then install-docker.sh with the
        # records drivers' settings.
        host.extra.update(UNIT_STATES["enabled"][0])
        host.extra.update(MCP39F_DECOYS)
        ticked = drivers.split(",")
        mv2, mv2_settings = mv2_on(host) if "adecwatts" in ticked else ([], [])
        mcp, settings = mcp39f_on(host)
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist(*ticked), menu("host"), no(),
                               *mv2, *mcp, yes()], as_root=True)
        assert run.returncode == 0, run.stderr
        assert host.events() == TestHostUnitsInstall.BOTH
        given = dict(word.split("=", 1) for word in [*mv2_settings, *settings])
        for installer, expected in (
                ("install.sh", dict.fromkeys((*MV2_VARIABLES, *MCP39F_VARIABLES))),
                ("install-docker.sh", {name: given.get(name)
                                       for name in (*MV2_VARIABLES, *MCP39F_VARIABLES)})):
            _, recorded = host.installer_run_of(installer)
            assert {name: recorded.get(name)
                    for name in (*MV2_VARIABLES, *MCP39F_VARIABLES)} == expected, installer
            assert recorded.get("DRIVERS") == drivers
        assert [split_command(line) for line in log_commands(host)] == [
            ([f"DRIVERS={drivers}"], ["bash", str(host.install_sh), "--ptp", "host"]),
            (docker_env(host, f"DRIVERS={drivers}", *mv2_settings, *settings),
             ["bash", str(host.install_docker_sh), "--ptp", "host"])]

    @pytest.mark.parametrize("target", ["docker", "bare-metal"])
    def test_dry_runs_as_root_and_without_curl_change_nothing(self, host, target,
                                                              tools_without_curl):
        host.model(PI4B)
        answers, mv2_settings, settings = self.answers(host, target, "adecwatts,mcp39f", True)
        run = run_setup(host, answers, "--dry-run", as_root=True)
        assert run.returncode == 0, run.stderr
        assert (run.screens[-1]["yes"], run.screens[-1]["no"]) == ("Print", "Back")
        expected = self.expected_env(host, target, "adecwatts,mcp39f", True, mv2_settings, settings)
        assert printed_command(run.stdout)[0] == expected
        assert_nothing_changed(host)
        host.without_curl(tools_without_curl)
        again = run_setup(host, answers, "--dry-run", as_root=True)
        assert again.returncode == 0, again.stderr
        assert printed_command(again.stdout)[0] == expected
        assert_nothing_changed(host)

    @pytest.mark.parametrize("drivers", ["mcp39f", "ppk2,mcp39f", "adecwatts,mcp39f"])
    @pytest.mark.parametrize("model", [CM4, None], ids=["cm4", "pc"])
    def test_the_docker_command_is_accepted_by_install_docker_sh(self, host, model, drivers):
        # Up to its first change. A CM4: Enter on the PPS/PTP menu (none
        # with records drivers only, else container); a PC: none.
        host.model(model)
        ticked = drivers.split(",")
        mv2, mv2_settings = mv2_on(host) if "adecwatts" in ticked else ([], [])
        mcp, settings = mcp39f_on(host)
        ptp = [enter_menu()] if model == CM4 else []
        stack = "container" if model == CM4 and "ppk2" in ticked else "none"
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist(*ticked), *ptp, no(),
                               *mv2, *mcp, yes()])
        assert run.returncode == 0, run.stderr
        env, cmd = docker_env(host, f"DRIVERS={drivers}", *mv2_settings, *settings), [
            "bash", str(host.install_docker_sh), "--ptp", stack]
        assert printed_commands(run.stdout) == [(env, cmd)]
        checks = install_docker_checks(host, env, cmd[2:])
        assert checks.returncode == 0, checks.stderr
        assert checks.stdout.splitlines()[-1] == f"accepted --ptp {stack}"
        # The control: without the port, refused.
        refused = install_docker_checks(
            host, [word for word in env if not word.startswith("MCP39F_PORT=")], cmd[2:])
        assert refused.returncode == 1
        assert not [line for line in refused.stdout.splitlines() if line.startswith("accepted")]
        assert "MCP39F_PORT" in refused.stderr
        assert not host.docker_dir.exists()

    @pytest.mark.parametrize("drivers", ["mcp39f", "adecwatts,mcp39f"])
    @pytest.mark.parametrize("model", [CM4, None], ids=["cm4", "pc"])
    def test_the_bare_metal_command_is_accepted_by_install_sh(self, host, model, drivers):
        host.model(model)
        ticked = drivers.split(",")
        mv2_toml = host.toml("my mv2/bench.toml")
        toml = mcp_toml(host, "my meter/meter.toml")
        ptp = [menu("host")] if model == CM4 else []
        stack = "host" if model == CM4 else "none"
        run = run_setup(host, [yes(), yes(), menu("bare-metal"), checklist(*ticked), *ptp, yes(),
                               text("0.0.0.0:9000"), text("0.0.0.0:9001"),
                               *([menu("existing"), text(str(mv2_toml))] if "adecwatts" in ticked
                                 else []),
                               menu("existing"), text(str(toml)), yes()])
        assert run.returncode == 0, run.stderr
        env, cmd = printed_command(run.stdout)
        assert (env, cmd) == mcp_bare(
            host, drivers, toml, *([f"MONITORING_ADECWATTS_CONFIG={mv2_toml}"]
                                   if "adecwatts" in ticked else []), stack=stack)
        checks = install_sh_checks(host, env, cmd[2:])
        assert checks.returncode == 0, checks.stderr
        assert checks.stdout.splitlines()[-1] == "accepted"
        # The control: install.sh does check the TOML, refusing a missing one.
        missing = [f"MONITORING_MCP39F_CONFIG={host.root / 'missing.toml'}"
                   if word.startswith("MONITORING_MCP39F_CONFIG=") else word for word in env]
        refused = install_sh_checks(host, missing, cmd[2:])
        assert refused.returncode == 1, refused.stdout
        assert not [line for line in refused.stdout.splitlines() if line.startswith("accepted")]
        assert "MONITORING_MCP39F_CONFIG" in refused.stderr

    @pytest.mark.parametrize("target", ["docker", "bare-metal"])
    def test_the_environment_is_no_source(self, host, target):
        # Readable TOMLs and an offered port (the second) named by setup.sh's
        # own MCP39F_CONFIG, MCP39F_PORT and MONITORING_MCP39F_CONFIG: the run
        # shows and prints what it does without them (the TOML input empty,
        # the port menu on its first), dry run then real run.
        host.model(PI4B)
        toml = mcp_toml(host)
        mcp_port(host, MCP_1, "ttyACM0")
        decoy_port = mcp_port(host, MCP_2, "ttyACM1")
        mine = {"MCP39F_CONFIG": str(mcp_toml(host, "decoy/env.toml")), "MCP39F_PORT": decoy_port,
                "MONITORING_MCP39F_CONFIG": str(mcp_toml(host, "decoy/service.toml"))}
        docker = target == "docker"
        answers = [*to_mv2(target, "mcp39f"), menu("existing"), text(str(toml)),
                   *([enter_menu()] if docker else []), yes()]
        without = run_setup(host, answers)
        assert without.returncode == 0, without.stderr
        host.extra.update(mine)
        run = run_setup(host, answers)
        assert run.returncode == 0, run.stderr
        # Apart from the commands' -u words (amendment 4, 4.2).
        assert (unset_free(run.screens), no_unset(run.stdout)) == (
            unset_free(without.screens), no_unset(without.stdout))
        assert screens_named(run, "mcp39f_config")[0]["init"] == ""
        if docker:
            assert highlighted(screens_named(run, "mcp39f_port")[0]) == MCP_1
        assert printed_command(run.stdout) == (mcp_docker(host, "mcp39f", toml, host.port(MCP_1))
                                               if docker else mcp_bare(host, "mcp39f", toml))
        assert [value for value in mine.values() if value in run.stdout] == []
        assert_nothing_changed(host)
        for extra in (mine, {}):
            for name in MCP39F_VARIABLES:
                host.extra.pop(name, None)
            host.extra.update(extra)
            real = run_setup(host, answers, as_root=True)
            assert real.returncode == 0, real.stderr
            # Apart from the commands' -u words (amendment 4, 4.2).
            if extra:
                with_them = unset_free(real.screens)
            else:
                assert unset_free(real.screens) == with_them

    @pytest.mark.parametrize("target", ["docker", "bare-metal"])
    def test_no_screen_gives_usb_advice(self, host, target):
        # Every screen of a run with both records drivers and both chips
        # plugged in, its labels and descriptions included, the last screen
        # too: no USB advice on a Pi 4B (no board note).
        host.model(PI4B)
        host.usb(*TestDrivers.CP2102)
        host.usb(*MCP2221_USB)
        answers, _, _ = self.answers(host, target, "adecwatts,mcp39f", True)
        run = run_setup(host, answers, as_root=True)
        assert run.returncode == 0, run.stderr
        assert "drivers" in names(run) and run.screens[-1]["kind"] == "msgbox"
        for screen in run.screens:
            assert_no_foreign_usb_advice(screen_words(screen), "")

    @pytest.mark.parametrize("drivers", [["mcp39f"], ["adecwatts", "mcp39f"]],
                             ids=["mcp39f-alone", "both"])
    def test_the_ptp_note_and_the_no_port_question_give_no_usb_advice(self, host, drivers):
        # The screens the runs above do not show: a CM4's PPS/PTP note
        # (records drivers only), and the no-port question (no MCP2221 until
        # the Rescan).
        mv2, _ = mv2_on(host) if "adecwatts" in drivers else ([], [])
        toml = mcp_toml(host)
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist(*drivers), enter_menu(),
                               no(), *mv2, menu("existing"), text(str(toml)),
                               hooked(yes(), mcp_plug(host, MCP_1, "ttyACM0")),  # Rescan
                               menu(MCP_1), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run)[-4:] == ["mcp39f_config", "mcp39f_no_port", "mcp39f_port", "summary"]
        assert screens_named(run, "ptp")[0]["text"].split("\n\n")[1] == (
            MCP39F_CONTAINER_NOTE if drivers == ["mcp39f"] else RECORDS_CONTAINER_NOTE)
        for screen in run.screens:
            assert_no_foreign_usb_advice(screen_words(screen), "")


class TestMcp39fNextSteps:
    """next_steps' MCP39F: line (ADR 0023), sourced: the deployment directory the command
    deploys to (a test deployment's, not the default), and bare metal without the TCP
    unit keeping its generic line when answers were left by an earlier path."""

    ANSWERS = {"MCP39F_CONFIG": "/srv/my meter/m.toml",
               "MCP39F_PORT": "/dev/serial/by-id/" + mcp_link("0002")}
    BARE_LINE = ("MCP39F:    write its TOML (mcp39f/examples/mcp39f.example.toml); run with "
                 "--driver mcp39f --driver-config <toml>, and for the TCP service set "
                 "MONITORING_MCP39F_CONFIG=<toml> in /etc/default/monitoring-service.")

    @pytest.mark.parametrize("deployment", ["default", "test"])
    def test_docker_names_the_command_s_deployment_directory(self, deployment):
        settings = TestNextSteps.DOCKER if deployment == "default" else TestNextSteps.TEST_DOCKER
        steps = next_steps(DRIVERS="adecwatts,mcp39f", **settings, **MV2_ANSWERS, **self.ANSWERS)
        assert record_lines("\n".join(steps)) == [
            f"Adecwatts: TOML {MV2_CONFIG}, deployed as {settings['DOCKER_DIR']}/adecwatts.toml; "
            f"port {MV2_PORT} (docker/README.md, 'An Adecwatts MV2 host').",
            f"MCP39F:    TOML /srv/my meter/m.toml, deployed as {settings['DOCKER_DIR']}/mcp39f.toml; "
            f"port {self.ANSWERS['MCP39F_PORT']} (docker/README.md, 'An MCP39F511N host')."]

    @pytest.mark.parametrize("drivers", ["mcp39f", "adecwatts,mcp39f"])
    def test_bare_metal_without_the_unit_ignores_answers_left(self, drivers):
        # A TOML and a port answered on Docker's screens, then bare metal
        # without the unit: the generic line, naming neither.
        steps = next_steps(DRIVERS=drivers, TCP_SERVICE="0", **TestNextSteps.BARE,
                           **MV2_ANSWERS, **self.ANSWERS)
        assert record_lines("\n".join(steps)) == [
            *([TestNextSteps.BARE_LINE] if "adecwatts" in drivers else []), self.BARE_LINE]


# ------------------------------------------- ADR 0019 amendment 4 ----


def menu_defaults(run: Run, name: str) -> list[str]:
    """What each visit of the menu ``name`` highlighted, in order."""
    return [highlighted(screen) for screen in screens_named(run, name)]


def in_ptp_step(host: Host, answers: list, entry_stack: str, entry_stop: str,
                target: str = "docker") -> tuple[str, list[dict]]:
    """step_ptp alone, sourced after the probes, entered with ``entry_stack`` and
    ``entry_stop`` (PTP_STACK, STOP_HOST_PTP), the stub whiptail answering
    ``answers``: "<status>|<PTP_STACK>|<STOP_HOST_PTP>" after it, and its screens."""
    host.queue.write_text(json.dumps(answers))
    host.index.write_text("0")
    host.screens_log.unlink(missing_ok=True)
    script = "\n".join([
        f"source {shlex.quote(str(host.setup_sh))}", "probe_all >/dev/null", "ui_init",
        f"TARGET={target}; DRIVERS=ppk2; PTP_STACK={shlex.quote(entry_stack)}; "
        f"STOP_HOST_PTP={shlex.quote(entry_stop)}",
        "step_ptp && rc=0 || rc=$?",
        'printf "%s|%s|%s\\n" "${rc}" "${PTP_STACK}" "${STOP_HOST_PTP}"'])
    result = subprocess.run(["bash", "-c", script], env=host.env(), cwd=host.root,
                            stdin=subprocess.DEVNULL, capture_output=True, text=True,
                            timeout=TIMEOUT, start_new_session=True)
    screens = ([json.loads(line) for line in host.screens_log.read_text().splitlines()]
               if host.screens_log.exists() else [])
    assert [screen for screen in screens if screen["kind"] == "UNEXPECTED"] == [], screens
    assert int(host.index.read_text() or 0) == len(answers), screens
    return result.stdout.strip().splitlines()[-1] if result.stdout.strip() else "", screens


class TestMenusKeepTheirAnswer:
    """ADR 0019 amendment 4, 1.1: Cancel or Esc on the target menu or the PPS/PTP
    menu goes back one step and changes no answer (TARGET, PTP_STACK and
    STOP_HOST_PTP as on the step's entry); back on that menu, the earlier answer
    is focused while offered. Proved with NON-first earlier answers (docker,
    bare-metal being first; none, the default being container or host), through
    the next visit's focus, Enter on it, and the final command."""

    @pytest.mark.parametrize("back", [cancel("menu"), esc("menu")], ids=["cancel", "esc"])
    def test_back_on_the_target_menu_keeps_docker(self, host, back):
        host.model(PI4B)   # no PPS/PTP step
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"),
                               esc("yesno"),        # names: Esc, back to the drivers
                               cancel("checklist"),  # drivers: back to the target
                               back,                # target: Cancel or Esc, to the hardware
                               yes(),               # hardware: Continue
                               enter_menu(),        # target: Enter on what it focuses
                               checklist("ppk2"),
                               no(),                # names: Keep
                               yes()])              # summary: Print
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "names", "drivers", "target", "hardware", "target",
                              "drivers", "names", "summary"]
        first = screens_named(run, "target")[0]
        assert first["items"] == ["bare-metal", "docker"]
        assert menu_defaults(run, "target") == ["bare-metal", "docker", "docker"]
        assert printed_command(run.stdout)[1] == [
            "bash", str(host.install_docker_sh), "--ptp", "none"]
        assert_nothing_changed(host)

    @pytest.mark.parametrize("back", [cancel("menu"), esc("menu")], ids=["cancel", "esc"])
    def test_back_on_the_target_menu_keeps_the_drivers(self, host, back):
        # The other steps' answers too: the drivers ticked before come back.
        host.model(PI4B)
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("picoscope"),
                               esc("yesno"), cancel("checklist"), back, yes(), enter_menu(),
                               checklist("picoscope"), no(), yes()])
        assert run.returncode == 0, run.stderr
        last = screens_named(run, "drivers")[-1]
        assert last["items"] == [["ppk2", "OFF"], ["picoscope", "ON"], ["adecwatts", "OFF"],
                                 ["mcp39f", "OFF"]]
        env, cmd = printed_command(run.stdout)
        assert "DRIVERS=picoscope" in env
        assert cmd == ["bash", str(host.install_docker_sh), "--ptp", "none"]

    @pytest.mark.parametrize("back", [cancel("menu"), esc("menu")], ids=["cancel", "esc"])
    @pytest.mark.parametrize("target", ["docker", "bare-metal"])
    def test_back_on_the_ptp_menu_keeps_none(self, host, target, back):
        # none chosen (the default is container on Docker, host on bare
        # metal), back to the step, then Cancel or Esc on its menu: the
        # drivers, then the menu again focuses none and Enter keeps it.
        run = run_setup(host, [yes(), yes(), menu(target), checklist("ppk2"), menu("none"),
                               esc("yesno"),        # names / service: Esc, back to the menu
                               back,                # PPS/PTP: Cancel or Esc, to the drivers
                               checklist("ppk2"),
                               enter_menu(),        # PPS/PTP: Enter on what it focuses
                               no(),                # names: Keep / service: No
                               yes()])              # summary: Print
        assert run.returncode == 0, run.stderr
        after = "names" if target == "docker" else "service"
        assert names(run) == [*START_NAMES, "ptp", after, "ptp", "drivers", "ptp", after,
                              "summary"]
        default = "container" if target == "docker" else "host"
        assert menu_defaults(run, "ptp") == [default, "none", "none"]
        if target == "docker":
            assert printed_command(run.stdout)[1] == [
                "bash", str(host.install_docker_sh), "--ptp", "none"]
        else:
            assert printed_command(run.stdout) == (["DRIVERS=ppk2", "INSTALL_SERVICES=0"],
                                                   ["bash", str(host.install_sh)])
        assert_nothing_changed(host)

    @pytest.mark.parametrize("back", [cancel("menu"), esc("menu")], ids=["cancel", "esc"])
    def test_back_after_a_declined_consent_restores_the_entry_stack(self, host, back):
        # The host's units in use: container asks the consent; its Back shows
        # the menu again focused on container (unchanged); Cancel or Esc there
        # restores the step's entry value, none, focused on the next visit.
        host.extra["STUB_ENABLED"] = "pps-enable.service"
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("none"),
                               esc("yesno"),        # names: Esc, back to the menu
                               menu("container"),
                               cancel("yesno"),     # consent: Back
                               back,                # PPS/PTP: Cancel or Esc
                               checklist("ppk2"),
                               enter_menu(),        # PPS/PTP: Enter
                               no(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", "ptp", "consent", "ptp", "drivers",
                              "ptp", "names", "summary"]
        assert menu_defaults(run, "ptp")[1:] == ["none", "container", "none"]
        assert printed_command(run.stdout)[1] == [
            "bash", str(host.install_docker_sh), "--ptp", "none"]
        assert "STOP_HOST_PTP=1" not in printed_command(run.stdout)[0]
        assert_nothing_changed(host)

    @pytest.mark.parametrize("back", [cancel("menu"), esc("menu")], ids=["cancel", "esc"])
    @pytest.mark.parametrize(("entry_stack", "entry_stop", "chosen"), [
        ("container", "1", "ptp-container"), ("container", "1", "container"),
        ("ptp-container", "1", "container"), ("none", "0", "container"),
        ("ptp-container", "0", "container"),
    ], ids=["container-consented-then-ptp-container", "container-consented-again",
            "ptp-container-consented-then-container", "none", "ptp-container-unconsented"])
    def test_the_step_s_entry_values_come_back(self, host, entry_stack, entry_stop, chosen,
                                               back):
        # step_ptp alone: a stack chosen, its consent declined (Back), then
        # Cancel or Esc on the menu: status 1, PTP_STACK and STOP_HOST_PTP as on
        # entry, STOP_HOST_PTP included (no later screen of a run can show it,
        # every choice resetting it).
        host.extra["STUB_ENABLED"] = "pps-enable.service"
        outcome, screens = in_ptp_step(host, [menu(chosen), cancel("yesno"), back],
                                       entry_stack, entry_stop)
        assert outcome == f"1|{entry_stack}|{entry_stop}"
        assert [screen["kind"] for screen in screens] == ["menu", "yesno", "menu"]
        assert highlighted(screens[2]) == chosen

    @pytest.mark.parametrize(("answers", "expected"), [
        ([menu("ptp-container"), yes()], "0|ptp-container|1"),
        ([menu("none")], "0|none|0"),
        ([menu("container"), cancel("yesno"), menu("none")], "0|none|0"),
    ], ids=["consented", "none", "declined-then-none"])
    def test_an_answer_in_the_step_replaces_the_entry_values(self, host, answers, expected):
        # The controls: an answer given, the step's values are the new ones.
        host.extra["STUB_ENABLED"] = "pps-enable.service"
        outcome, _ = in_ptp_step(host, answers, "container", "1")
        assert outcome == expected


class TestMessageBoxesNeverMoveTheWizard:
    """ADR 0019 amendment 4, 1.2: a message box (OK only) never moves the wizard: OK
    or Esc (whiptail's 255) dismisses it and the step goes on as after OK. Each run
    is made twice, every message box closed by OK, then by Esc: the same screens,
    the same exit status and command."""

    @staticmethod
    def _scenario(host: Host, case: str) -> tuple[list, list[str], tuple[str, ...], dict]:
        """The answers, the screens expected, run_setup's args, its keywords."""
        host.model(PI4B)
        if case == "no-driver":
            return ([yes(), yes(), menu("docker"), checklist(), checklist("ppk2"), no(), yes()],
                    [*START_NAMES, "msgbox", "drivers", "names", "summary"], (), {})
        if case == "picoscope-warning":
            host.model(CM4)
            return ([yes(), yes(), menu("bare-metal"), checklist("picoscope"), menu("host"),
                     no(), yes()],
                    [*START_NAMES, "msgbox", "ptp", "service", "summary"], (), {})
        if case == "endpoint-refused":
            return ([yes(), yes(), menu("bare-metal"), checklist("ppk2"), yes(), text("9100"),
                     text("127.0.0.1:9100"), text("127.0.0.1:65536"), text("127.0.0.1:9101"),
                     yes()],
                    [*START_NAMES, "service", "input", "msgbox", "input", "input", "msgbox",
                     "input", "summary"], (), {})
        if case == "docker-values-refused":
            entries = [("Mon-Image", "mon-image"), ("_c", "mon-test"), ("-p", "mon-project"),
                       ("srv/x", "/srv/mon-test"), ("9100", "127.0.0.1:9100"),
                       ("127.0.0.1:0", "127.0.0.1:9101")]
            return ([yes(), yes(), menu("docker"), checklist("ppk2"), yes(),
                     *[text(value) for pair in entries for value in pair], yes()],
                    [*START_NAMES, "names", *["input", "msgbox", "input"] * 6, "summary"], (), {})
        if case == "keep-refused":
            recorded_deployment(host, {**RECORDED, "Image": '"rec-image"'})
            values = ["mon-image", "mon-test", "mon-project", "/srv/mon-test", "127.0.0.1:9100",
                      "127.0.0.1:9101"]
            return ([*TO_NAMES, no(), yes(), *[text(value) for value in values], yes()],
                    [*START_NAMES, "names", "msgbox", "names", *["input"] * 6, "summary"], (), {})
        if case == "mv2-not-readable":
            toml = host.toml()
            return ([*to_mv2("bare-metal", "adecwatts"), menu("existing"),
                     text(str(host.root / "missing.toml")), text(str(toml)), yes()],
                    [*TO_MV2_NAMES["bare-metal"], "mv2_action", "mv2_config", "not_readable",
                     "mv2_config", "summary"], (), {})
        if case == "mcp39f-not-readable":
            toml = mcp_toml(host)
            return ([*to_mv2("bare-metal", "mcp39f"), menu("existing"),
                     text(str(host.root / "missing.toml")), text(str(toml)), yes()],
                    [*TO_MV2_NAMES["bare-metal"], "mcp39f_action", "mcp39f_config",
                     "not_readable", "mcp39f_config", "summary"], (), {})
        if case == "save-refused":
            toml = host.toml()
            (host.root / "taken.toml").write_bytes(b"operator content\n")
            return ([*to_mv2("bare-metal", "adecwatts"), menu("save"),
                     text(str(host.root / "taken.toml")), menu("existing"), text(str(toml)), yes()],
                    [*TO_MV2_NAMES["bare-metal"], "mv2_action", "input", "msgbox", "mv2_action",
                     "mv2_config", "summary"], (), {})
        if case == "save-dry-run":
            toml = host.toml()
            return ([*to_mv2("bare-metal", "adecwatts"), menu("save"),
                     text(str(host.root / "adecwatts.toml")), menu("existing"), text(str(toml)),
                     yes()],
                    [*TO_MV2_NAMES["bare-metal"], "mv2_action", "input", "msgbox", "mv2_action",
                     "mv2_config", "summary"], ("--dry-run",), {"as_root": True})
        assert case == "saved"
        return ([*to_mv2("bare-metal", "mcp39f"), menu("save"), text(str(host.root / "m.toml")),
                 menu("existing"), text(str(mcp_toml(host))), yes()],
                [*TO_MV2_NAMES["bare-metal"], "mcp39f_action", "input", "msgbox", "mcp39f_action",
                 "mcp39f_config", "summary", "msgbox"], (), {"as_root": True})

    CASES = ["no-driver", "picoscope-warning", "endpoint-refused", "docker-values-refused",
             "keep-refused", "mv2-not-readable", "mcp39f-not-readable", "save-refused",
             "save-dry-run", "saved"]

    @pytest.mark.parametrize("case", CASES)
    def test_ok_or_esc_on_a_message_box_goes_on(self, tmp_path, case):
        outcomes = {}
        for status in ("0", "255"):
            root = tmp_path / f"status-{status}"
            root.mkdir()
            host = Host(root)
            answers, expected, args, keywords = self._scenario(host, case)
            host.extra["STUB_MSGBOX_STATUS"] = status
            run = run_setup(host, answers, *args, **keywords)
            assert run.returncode == 0, (status, run.stderr)
            assert names(run) == expected, status
            texts = [screen["text"].replace(str(root), "<root>") for screen in run.screens
                     if screen["kind"] == "msgbox"]
            commands = [line.replace(str(root), "<root>") for line in command_lines(run.stdout)]
            outcomes[status] = (texts, commands)
        assert outcomes["255"] == outcomes["0"]

    @pytest.mark.parametrize("ldconfig", ["", LIBPS2000A], ids=["without-lib", "with-lib"])
    def test_docker_on_host_units_to_install_never_warns_of_the_picoscope(self, host, ldconfig):
        # 1.3: the PicoScope warning is for bare metal only, Docker installing
        # the host's units with install.sh first (amendment 2) included: back
        # from the names to the PPS/PTP menu, Esc to the drivers, the PicoScope
        # again, host kept (focused) and taken by Enter.
        host.extra["STUB_LDCONFIG"] = ldconfig
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("picoscope"), menu("host"),
                               esc("yesno"),        # names: Esc
                               esc("menu"),         # PPS/PTP: Esc, to the drivers
                               checklist("picoscope"),
                               enter_menu(),        # PPS/PTP: Enter on host
                               no(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", "ptp", "drivers", "ptp", "names",
                              "summary"]
        assert menu_defaults(run, "ptp")[1:] == ["host", "host"]
        assert screens_named(run, "ptp")[-1]["descriptions"][2] == HOST_INSTALLED_FIRST
        assert [cmd for _, cmd in printed_commands(run.stdout)] == [
            ["bash", str(host.install_sh), "--ptp", "host"],
            ["bash", str(host.install_docker_sh), "--ptp", "host"]]
        assert_nothing_changed(host)


class TestGroupsFailure:
    """ADR 0019 amendment 4, 2.1: after a successful install with the groups answered
    Yes, a failing ``usermod -aG <groups joined by commas> <user>`` shows its box,
    then the completion box; the wizard exits 0; usermod's output goes to the log.
    A Pi 4B on bare metal, alice lacking dialout and gpio."""

    ANSWERS = [yes(), yes(), menu("bare-metal"), checklist("ppk2"),
               no(),                # service: No
               yes(),               # groups: Yes
               yes()]               # summary: Install

    @pytest.fixture
    def alice(self, host) -> Host:
        host.model(PI4B)
        host.extra.update({"SUDO_USER": "alice", "STUB_GROUPS": "dialout gpio",
                           "STUB_USER_GROUPS": "alice"})
        return host

    def usermod_argv(self, host: Host) -> list[str]:
        return Path(f"{host.calls_log}.usermod.argv").read_text().splitlines()

    @pytest.mark.parametrize("msgbox", ["0", "255"], ids=["ok", "esc"])
    def test_a_failed_usermod_is_shown_then_the_completion(self, alice, msgbox):
        host = alice
        host.extra.update({"STUB_USERMOD_EXIT": "6", "STUB_MSGBOX_STATUS": msgbox})
        run = run_setup(host, self.ANSWERS, as_root=True)
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "service", "groups", "summary", "msgbox", "msgbox"]
        failure, done = run.screens[-2:]
        assert failure["text"] == (
            f"Installed, but adding alice to dialout,gpio failed ({host.log_file}).")
        assert done["text"].startswith("Installation complete.\n\n")
        assert [call.split()[0] for call in host.calls()
                if call.split()[0] in ("installer", "usermod")] == ["installer", "usermod"]
        assert self.usermod_argv(host) == ["-aG", "dialout,gpio", "alice"]
        log = host.log_file.read_text()
        assert "usermod output\n" in log
        assert "usermod error output\n" in log
        # After the installer's output.
        assert log.index("installer output\n") < log.index("usermod output\n")

    def test_a_usermod_that_succeeds_shows_no_failure(self, alice):
        host = alice
        run = run_setup(host, self.ANSWERS, as_root=True)
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "service", "groups", "summary", "msgbox"]
        assert run.screens[-1]["text"].startswith("Installation complete.\n\n")
        assert "Installed, but adding" not in run.screens[-1]["text"]
        assert self.usermod_argv(host) == ["-aG", "dialout,gpio", "alice"]

    def test_a_single_missing_group_is_passed_alone(self, alice):
        host = alice
        host.extra.update({"STUB_USER_GROUPS": "alice dialout", "STUB_USERMOD_EXIT": "1"})
        run = run_setup(host, self.ANSWERS, as_root=True)
        assert run.returncode == 0, run.stderr
        assert run.screens[-2]["text"] == (
            f"Installed, but adding alice to gpio failed ({host.log_file}).")
        assert self.usermod_argv(host) == ["-aG", "gpio", "alice"]


class TestServiceQuestionFocus:
    """ADR 0019 amendment 4, 2.2: the bare-metal TCP service question focuses No
    (--defaultno) on its first visit; after a Yes in this run, coming back focuses
    Yes; after a No, No. Esc goes back and changes no answer (amendment 1)."""

    @pytest.mark.parametrize("answer", ["yes", "no"])
    def test_coming_back_focuses_the_earlier_answer(self, host, answer):
        host.model(PI4B)
        given = ([yes(), text("127.0.0.1:9100"), text("127.0.0.1:9101")] if answer == "yes"
                 else [no()])
        run = run_setup(host, [yes(), yes(), menu("bare-metal"), checklist("ppk2"), *given,
                               no(),                # summary: Back
                               esc("yesno"),        # service: Esc, to the drivers
                               checklist("ppk2"),
                               no(),                # service: No
                               yes()])              # summary: Print
        assert run.returncode == 0, run.stderr
        inputs = ["input", "input"] if answer == "yes" else []
        assert names(run) == [*START_NAMES, "service", *inputs, "summary", "service", "drivers",
                              "service", "summary"]
        first, back, again = screens_named(run, "service")
        assert first["defaultno"] is True
        assert (back["defaultno"], again["defaultno"]) == ((answer == "no"), (answer == "no"))
        assert printed_command(run.stdout) == (["DRIVERS=ppk2", "INSTALL_SERVICES=0"],
                                               ["bash", str(host.install_sh)])
        assert_nothing_changed(host)


# ADR 0019 amendment 4, commit 4: the wizard's command is the installers' only
# input. Decoys for every listed name but MONITORING_DOCKER_DIR (the wizard's
# own input, 4.3): the spec's examples, on/off values neither 0 nor 1, and
# set-but-empty.
ON_OFF = ("BUILD_TESTPTP", "INSTALL_DEV", "INSTALL_SERVICES", "SKIP_CLONE", "STOP_HOST_PTP",
          "TCP_SERVICE", "PTP_ONLY")
SPEC_DECOYS = {
    **{name: f"/srv/decoy/{name.lower()}" for name in ISOLATED if name != "MONITORING_DOCKER_DIR"},
    "PTP_ONLY": "1", "INSTALL_SERVICES": "0", "TCP_SERVICE": "1", "STOP_HOST_PTP": "1",
    "BUILD_TESTPTP": "1", "INSTALL_DEV": "1", "SKIP_CLONE": "1",
    "MONITORING_CONTROL_ADDR": "192.0.2.7:9700", "MONITORING_DATA_ADDR": "192.0.2.7:9701",
    "ARCHIVE": "/srv/decoy/m.tar.gz", "MONITORING_PTP_STACK": "container", "PTP_STACK": "none",
    "FORCE_EXTRA": "cm5", "GPIO_EXTRA": "cm5", "MONITORING_GPIO_EXTRA": "cm5",
    "REPO_URL": "https://example.org/decoy.git", "REPO_REF": "decoy",
    "MONITORING_IMAGE_NAME": "decoy-image", "MONITORING_CONTAINER": "decoy-container",
    "MONITORING_PROJECT": "decoy-project", "MONITORING_IMAGE": "decoy/image:1"}
ODD_DECOYS = {**SPEC_DECOYS, **dict.fromkeys(ON_OFF, "true")}
EMPTY_DECOYS = dict.fromkeys(SPEC_DECOYS, "")
DECOY_SETS = {"spec": SPEC_DECOYS, "true": ODD_DECOYS, "empty": EMPTY_DECOYS}
# Not listed: they pass through (the positive control).
PASSING = {"http_proxy": "http://192.0.2.1:3128", "UV_INDEX_URL": "https://192.0.2.2/simple",
           "FOO": "kept foo"}
# Variables a shell keeps for itself, never compared.
SHELL_OWN = {"_", "SHLVL", "PWD", "OLDPWD"}


def recorded_env_of(host: Host, installer: str) -> dict[str, str]:
    """The stub ``installer``'s recorded environment, without the shell's own variables."""
    return {name: value for name, value in host.installer_run_of(installer)[1].items()
            if name not in SHELL_OWN}


def clear_records(host: Host) -> None:
    for path in host.root.glob("installer.record*"):
        path.unlink()


def paste(host: Host, lines: list[str], environment: dict[str, str]) -> None:
    """The printed command ``lines`` pasted into bash, from the wizard's directory."""
    result = subprocess.run(["bash", "-c", "\n".join(lines)], env=environment, cwd=host.root,
                            stdin=subprocess.DEVNULL, capture_output=True, text=True,
                            timeout=TIMEOUT, start_new_session=True)
    assert result.returncode == 0, result.stderr


def running_lines(stdout: str) -> list[str]:
    """The command lines of a real run's stdout, its "[INFO] Running: " prefix removed."""
    return [line.removeprefix("[INFO] Running: ") for line in command_lines(stdout)]


class TestInstallerIsolation:
    """ADR 0019 amendment 4, 4.1 and 4.2: each command is
    ``env [-u NAME]... DEBIAN_FRONTEND=noninteractive NAME=value... bash <installer> ...``,
    printf %q word by word, the same in the summary, the dry run, the log and the
    ``[INFO] Running:`` line; ``-u NAME`` for each listed name set (even empty) at
    launch and not assigned, in the list's order; other variables pass through."""

    @pytest.mark.parametrize("value", ["decoy-value", ""], ids=["set", "empty"])
    @pytest.mark.parametrize("name", ISOLATED)
    def test_each_listed_name_set_at_launch_is_unset(self, name, value):
        # Bare metal, host stack, no TCP unit: the command assigns DRIVERS
        # only, so every listed name set at launch is unset, alone.
        out = lines(source("TARGET=bare-metal; DRIVERS=ppk2; PTP_STACK=host; TCP_SERVICE=0; "
                           "build_command; render_command", {name: value}))
        (line,) = out
        unset, assigns, cmd = split_full(line)
        assert (unset, assigns, cmd) == ([name], ["DRIVERS=ppk2"],
                                         ["bash", INSTALL_SH, "--ptp", "host"])
        assert line == shell_line(["DRIVERS=ppk2"], ["bash", INSTALL_SH, "--ptp", "host"], [name])

    def test_without_a_listed_name_there_is_no_u(self):
        out = lines(source("TARGET=bare-metal; DRIVERS=ppk2; PTP_STACK=host; TCP_SERVICE=0; "
                           "build_command; render_command", PASSING))
        assert out == [shell_line(["DRIVERS=ppk2"], ["bash", INSTALL_SH, "--ptp", "host"])]
        assert out[0].startswith("env DEBIAN_FRONTEND=noninteractive DRIVERS=ppk2 bash ")

    @pytest.mark.parametrize("value", ["x", ""], ids=["set", "empty"])
    def test_all_of_them_in_the_list_s_order(self, value):
        environment = {name: value for name in ISOLATED if name != "MONITORING_DOCKER_DIR"}
        out = lines(source("TARGET=bare-metal; DRIVERS=ppk2; PTP_STACK=host; TCP_SERVICE=0; "
                           "build_command; render_command", environment))
        expected = [name for name in ISOLATED if name != "MONITORING_DOCKER_DIR"]
        assert split_full(out[0])[0] == expected
        # An assigned name is not unset: the TCP unit's endpoints.
        out = lines(source("TARGET=bare-metal; DRIVERS=ppk2; PTP_STACK=none; TCP_SERVICE=1; "
                           "CONTROL_ADDR=127.0.0.1:9100; DATA_ADDR=127.0.0.1:9101; "
                           "build_command; render_command", environment))
        unset, assigns, _ = split_full(out[0])
        assert unset == [name for name in expected if name not in (
            "INSTALL_SERVICES", "MONITORING_CONTROL_ADDR", "MONITORING_DATA_ADDR")]
        assert sorted(assigns) == ["DRIVERS=ppk2", "INSTALL_SERVICES=0",
                                   "MONITORING_CONTROL_ADDR=127.0.0.1:9100",
                                   "MONITORING_DATA_ADDR=127.0.0.1:9101"]

    def test_two_commands_each_with_its_own_env(self):
        # Docker with the host's units to install (amendment 2): install.sh
        # first; each line its own env prefix and its own -u names.
        environment = {"MONITORING_CONTAINER": "decoy", "PTP_ONLY": "1"}
        out = lines(source("TARGET=docker; DRIVERS=ppk2; PTP_STACK=host; HOST_UNITS_ACTIVE=0; "
                           "CUSTOM_DOCKER=1; IMAGE_NAME=i1; CONTAINER_NAME=c1; PROJECT_NAME=p1; "
                           "DOCKER_DIR=/srv/d1; CONTROL_ADDR=127.0.0.1:9100; "
                           "DATA_ADDR=127.0.0.1:9101; build_command; render_command", environment))
        assert len(out) == 2, out
        first, second = (split_full(line) for line in out)
        assert first == (["PTP_ONLY", "MONITORING_CONTAINER"], ["DRIVERS=ppk2"],
                         ["bash", INSTALL_SH, "--ptp", "host"])
        assert (second[0], second[2]) == (["PTP_ONLY"], ["bash", INSTALL_DOCKER_SH, "--ptp", "host"])
        assert sorted(second[1]) == sorted([
            "DRIVERS=ppk2", "MONITORING_IMAGE_NAME=i1", "MONITORING_CONTAINER=c1",
            "MONITORING_PROJECT=p1", "MONITORING_DOCKER_DIR=/srv/d1",
            "MONITORING_CONTROL_ADDR=127.0.0.1:9100", "MONITORING_DATA_ADDR=127.0.0.1:9101"])

    def test_an_assigned_value_holding_an_equals_sign_is_not_unset(self):
        # The assigned name is all before the FIRST '=': a TOML path holding
        # one is still the command's assignment, never unset as well.
        environment = {"ADECWATTS_CONFIG": "/srv/decoy.toml", "MONITORING_DATA_ADDR": ""}
        out = lines(source("TARGET=docker; DRIVERS=adecwatts; PTP_STACK=none; CUSTOM_DOCKER=0; "
                           "MV2_CONFIG=/srv/a=b.toml; MV2_PORT=/dev/ttyUSB7; "
                           "build_command; render_command", environment))
        (line,) = out
        assert split_full(line) == (
            ["MONITORING_DATA_ADDR"],
            ["DRIVERS=adecwatts", "ADECWATTS_CONFIG=/srv/a=b.toml", "ADECWATTS_PORT=/dev/ttyUSB7"],
            ["bash", INSTALL_DOCKER_SH, "--ptp", "none"])

    BARE_TCP =[yes(), yes(), menu("bare-metal"), checklist("ppk2"), menu("host"), yes(),
                text("127.0.0.1:9100"), text("127.0.0.1:9101"), yes()]
    BARE_NO_TCP = [yes(), yes(), menu("bare-metal"), checklist("ppk2"), menu("host"), no(), yes()]
    DOCKER_KEEP = [yes(), yes(), menu("docker"), checklist("ppk2"), menu("container"), no(), yes()]
    HOST_UNITS = [yes(), yes(), menu("docker"), checklist("ppk2"), menu("host"), no(), yes()]
    RUNS = {"bare-tcp": BARE_TCP, "bare-no-tcp": BARE_NO_TCP, "docker-keep": DOCKER_KEEP,
            "host-units": HOST_UNITS}

    @pytest.mark.parametrize("decoys", list(DECOY_SETS))
    @pytest.mark.parametrize("case", list(RUNS))
    def test_the_environment_is_no_source(self, host, case, decoys):
        # A dry run's screens and output with every decoy set, as without
        # them, the commands' -u words apart (which run_setup checks).
        without = run_setup(host, self.RUNS[case])
        assert without.returncode == 0, without.stderr
        host.extra.update(DECOY_SETS[decoys])
        run = run_setup(host, self.RUNS[case])
        assert run.returncode == 0, run.stderr
        assert unset_free(run.screens) == unset_free(without.screens)
        assert no_unset(run.stdout) == no_unset(without.stdout)
        expected = [name for name in ISOLATED if name in DECOY_SETS[decoys]
                    or name == "MONITORING_DOCKER_DIR"]
        for line in command_lines(run.stdout):
            unset, assigns, _ = split_full(line)
            assigned = {word.split("=", 1)[0] for word in assigns}
            assert unset == [name for name in expected if name not in assigned]
        assert_nothing_changed(host)

    @staticmethod
    def expected_runs(host: Host, case: str) -> dict[str, tuple[list[str], dict[str, str]]]:
        """Per installer, in order: its argv and the command's assignments."""
        six = dict(word.split("=", 1) for word in launch_six(host))
        docker = ["--ptp", "container"] if case == "docker-keep" else ["--ptp", "host"]
        return {
            "bare-tcp": {"install.sh": (["--ptp", "host", "--tcp-service"], {
                "DRIVERS": "ppk2", "MONITORING_CONTROL_ADDR": "127.0.0.1:9100",
                "MONITORING_DATA_ADDR": "127.0.0.1:9101"})},
            "bare-no-tcp": {"install.sh": (["--ptp", "host"], {"DRIVERS": "ppk2"})},
            "docker-keep": {"install-docker.sh": (docker, {"DRIVERS": "ppk2", **six})},
            "host-units": {"install.sh": (["--ptp", "host"], {"DRIVERS": "ppk2"}),
                           "install-docker.sh": (docker, {"DRIVERS": "ppk2", **six})},
        }[case]

    @pytest.mark.parametrize("decoys", list(DECOY_SETS))
    @pytest.mark.parametrize("case", list(RUNS))
    def test_a_real_run_s_installers_get_only_their_command_s_settings(self, host, case, decoys):
        host.extra.update({**DECOY_SETS[decoys], **PASSING})
        run = run_setup(host, self.RUNS[case], as_root=True)
        assert run.returncode == 0, run.stderr
        expected = self.expected_runs(host, case)
        assert host.events() == [event for name in expected
                                 for event in (f"start {name}", f"end {name} 0")]
        for installer, (argv, assigned) in expected.items():
            assert sorted(host.argv_of(installer)) == sorted(printf_q(argv)), installer
            environment = recorded_env_of(host, installer)
            # Each listed name: the command's value, else absent.
            assert {name: environment.get(name) for name in ISOLATED} == {
                name: assigned.get(name) for name in ISOLATED}, installer
            assert environment["DRIVERS"] == assigned["DRIVERS"]
            assert environment["DEBIAN_FRONTEND"] == "noninteractive"
            # The others pass through.
            assert {name: environment.get(name) for name in PASSING} == PASSING, installer
            assert environment["PATH"] == host.env()["PATH"]
        # The summary's, the log's and the [INFO] Running: lines: the same.
        (summary,) = screens_named(run, "summary")
        shown = command_lines(summary["text"])
        assert len(shown) == len(expected)
        assert log_commands(host) == shown
        assert running_lines(run.stdout) == shown

    @pytest.mark.parametrize("case", list(RUNS))
    def test_a_printed_command_pasted_runs_what_the_wizard_runs(self, host, case):
        host.extra.update({**SPEC_DECOYS, **PASSING})
        dry = run_setup(host, self.RUNS[case])
        assert dry.returncode == 0, dry.stderr
        printed = command_lines(dry.stdout)
        run = run_setup(host, self.RUNS[case], as_root=True)
        assert run.returncode == 0, run.stderr
        installers = list(self.expected_runs(host, case))
        ran = {name: (host.argv_of(name), recorded_env_of(host, name)) for name in installers}
        events = host.events()
        clear_records(host)
        paste(host, printed, host.env())
        assert host.events() == events
        assert {name: (host.argv_of(name), recorded_env_of(host, name))
                for name in installers} == ran

    @pytest.mark.parametrize("name", ["my mv2.toml", "my\nmv2.toml", "my\\mv2.toml"],
                             ids=["space", "newline", "backslash"])
    def test_a_docker_toml_path_pastes_as_one_argument_of_env(self, host, name):
        # 4.1: a NAME=value word quoted by %q is an argument of env, never a
        # command name; the installer gets the path whole.
        host.model(PI4B)
        toml = host.toml(name)
        port = host.serial(LINK_1, target="/dev/null")
        answers = [yes(), yes(), menu("docker"), checklist("adecwatts"), no(), menu("existing"),
                   text(str(toml)), menu(LINK_1), yes()]
        dry = run_setup(host, answers)
        assert dry.returncode == 0, dry.stderr
        printed = command_lines(dry.stdout)
        assert [split_command(line) for line in printed] == [
            docker_command(host, "adecwatts", toml, port)]
        run = run_setup(host, answers, as_root=True)
        assert run.returncode == 0, run.stderr
        dump = (host.root / "installer.record.install-docker.sh.env").read_text()
        assert f"\nADECWATTS_CONFIG={toml}\n" in f"\n{dump}"
        ran = (host.argv_of("install-docker.sh"), recorded_env_of(host, "install-docker.sh"))
        clear_records(host)
        paste(host, printed, host.env())
        assert (host.argv_of("install-docker.sh"), recorded_env_of(host, "install-docker.sh")) == ran
        # The value whole, its newline included: the stub's env dump.
        dump = (host.root / "installer.record.install-docker.sh.env").read_text()
        assert f"\nADECWATTS_CONFIG={toml}\n" in f"\n{dump}"


class TestLaunchDockerDir:
    """ADR 0019 amendment 4, 4.3: MONITORING_DOCKER_DIR at launch is the wizard's own
    input (the .env read, the Change screen's initial directory). A launch value
    differing from /opt/monitoring-docker makes Keep pass all six settings, a fresh
    install included; one equal to it passes none (unchanged)."""

    SIX_NAMES = ("MONITORING_IMAGE_NAME", "MONITORING_CONTAINER", "MONITORING_PROJECT",
                 "MONITORING_DOCKER_DIR", "MONITORING_CONTROL_ADDR", "MONITORING_DATA_ADDR")

    DEPLOYMENT_ENV = Path("/opt/monitoring-docker/.env")

    @classmethod
    def _without_a_deployment(cls) -> list[str]:
        """A prefix running the child where /opt/monitoring-docker holds no .env: none
        where it holds none (CI), else bwrap mounting an empty tmpfs over it for that
        child alone (nothing in /opt touched); skipped without a working bwrap."""
        if not cls.DEPLOYMENT_ENV.exists():
            return []
        prefix = ["bwrap", "--dev-bind", "/", "/", "--tmpfs", str(cls.DEPLOYMENT_ENV.parent),
                  "--die-with-parent", "--"]
        try:
            probe = subprocess.run([*prefix, "test", "!", "-e", str(cls.DEPLOYMENT_ENV)],
                                   capture_output=True, timeout=TIMEOUT)
        except (OSError, subprocess.SubprocessError):
            pytest.skip("this host has a deployment in /opt/monitoring-docker, and no bwrap")
        if probe.returncode != 0:
            pytest.skip("this host has a deployment in /opt/monitoring-docker, which bwrap "
                        f"cannot hide: {probe.stderr!r}")
        return prefix

    @pytest.mark.parametrize(("launch", "six"), [
        ({}, False), ({"MONITORING_DOCKER_DIR": "/opt/monitoring-docker"}, False),
        # Set but empty: the default directory, as install-docker.sh reads it
        # (4.3 clarified): none passed, the inherited empty variable unset.
        ({"MONITORING_DOCKER_DIR": ""}, False),
        ({"MONITORING_DOCKER_DIR": "/srv/other-docker"}, True),
    ], ids=["unset", "the-default", "empty", "another"])
    def test_keep_on_a_fresh_install(self, host, launch, six):
        # The probes a run makes first (the .env read: none), then Keep on
        # the Change/Keep screen (step_service sourced on the whiptail stub).
        # Where /opt/monitoring-docker holds a deployment (a dev PC), the
        # child runs with it hidden.
        prefix = [] if six else self._without_a_deployment()
        environment = {name: value for name, value in host.env().items()
                       if name != "MONITORING_DOCKER_DIR"}
        host.queue.write_text(json.dumps([no()]))
        host.index.write_text("0")
        script = "\n".join([
            f"source {shlex.quote(str(host.setup_sh))}", "probe_all >/dev/null", "ui_init",
            "TARGET=docker; DRIVERS=ppk2; PTP_STACK=container",
            "step_service >/dev/null && build_command && render_command"])
        result = subprocess.run([*prefix, "bash", "-c", script], env={**environment, **launch},
                                cwd=host.root, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, timeout=TIMEOUT, start_new_session=True)
        assert result.returncode == 0, result.stderr
        assert host.index.read_text() == "1"
        (screen,) = [json.loads(line) for line in host.screens_log.read_text().splitlines()]
        assert screen_name(screen) == "names"
        out = command_lines(result.stdout)
        (line,) = out
        unset, assigns, cmd = split_full(line)
        expected = ["DRIVERS=ppk2", *(
            ["MONITORING_IMAGE_NAME=monitoring-service", "MONITORING_CONTAINER=monitoring-service",
             "MONITORING_PROJECT=monitoring",
             f"MONITORING_DOCKER_DIR={launch.get('MONITORING_DOCKER_DIR')}",
             "MONITORING_CONTROL_ADDR=0.0.0.0:9000", "MONITORING_DATA_ADDR=0.0.0.0:9001"]
            if six else [])]
        assert sorted(assigns) == sorted(expected)
        assert cmd == ["bash", str(host.install_docker_sh), "--ptp", "container"]
        # Equal to the default and set: unset, not passed.
        assert unset == (["MONITORING_DOCKER_DIR"] if launch and not six else [])

    def test_a_fresh_keep_run_passes_the_six(self, host):
        # A real run: the installer gets the six from its command, the launch
        # directory included, and none of them from setup.sh's environment.
        host.extra.update({"MONITORING_CONTROL_ADDR": "192.0.2.7:9700",
                           "MONITORING_CONTAINER": "decoy-container"})
        assert not host.docker_dir.exists()
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("container"),
                               no(), yes()], as_root=True)
        assert run.returncode == 0, run.stderr
        environment = recorded_env_of(host, "install-docker.sh")
        assert {name: environment.get(name) for name in self.SIX_NAMES} == dict(
            word.split("=", 1) for word in launch_six(host))
        (summary,) = screens_named(run, "summary")
        assert docker_lines_of(summary) == summary_docker_lines(host.docker_dir, DEFAULT_SETTINGS)

    def test_with_a_env_keep_passes_its_six(self, host):
        host.model(PI4B)
        before = recorded_deployment(host)
        run = run_setup(host, [*TO_NAMES, no(), yes()])
        assert run.returncode == 0, run.stderr
        assert printed_command(run.stdout) == (
            sorted(["DRIVERS=ppk2", *passed_settings(host.docker_dir, RECORDED)]),
            ["bash", str(host.install_docker_sh), "--ptp", "none"])
        assert_nothing_changed(host, before)

    def test_the_change_screen_starts_from_the_launch_directory(self, host):
        host.model(PI4B)
        host.docker_dir = host.root / "srv" / "launch-docker"
        run = run_setup(host, [*TO_NAMES, yes(), text("mon-image"), text("mon-test"),
                               text("mon-project"), text("/srv/mon-test"), text("127.0.0.1:9100"),
                               text("127.0.0.1:9101"), yes()])
        assert run.returncode == 0, run.stderr
        inits = [screen["init"] for screen in screens_named(run, "input")]
        assert inits[3] == str(host.docker_dir)


class TestInheritedShellOptions:
    """ADR 0019 amendment 4, review additions to 4.1/4.2: shell options inherited
    through SHELLOPTS or BASHOPTS change nothing."""

    ALLEXPORT = "braceexpand:hashall:interactive-comments:allexport"

    def test_allexport_leaks_no_wizard_variable(self, host):
        # A bare-metal run with the TCP unit: the installer's environment as
        # without allexport, SHELLOPTS itself apart.
        answers = TestInstallerIsolation.BARE_TCP
        run = run_setup(host, answers, as_root=True)
        assert run.returncode == 0, run.stderr
        plain = recorded_env_of(host, "install.sh")
        clear_records(host)
        host.extra["SHELLOPTS"] = self.ALLEXPORT
        run = run_setup(host, answers, as_root=True)
        assert run.returncode == 0, run.stderr
        exported = recorded_env_of(host, "install.sh")
        assert {name: value for name, value in exported.items() if name != "SHELLOPTS"} == plain
        # The host's MONITORING_DOCKER_DIR the only listed name set: its -u alone.
        (line,) = running_lines(run.stdout)
        assert split_full(line)[0] == ["MONITORING_DOCKER_DIR"]

    def test_allexport_without_a_listed_name_gives_no_u(self):
        out = lines(source("TARGET=bare-metal; DRIVERS=ppk2; PTP_STACK=host; TCP_SERVICE=0; "
                           "build_command; render_command", {"SHELLOPTS": self.ALLEXPORT}))
        assert out == [shell_line(["DRIVERS=ppk2"], ["bash", INSTALL_SH, "--ptp", "host"])]

    def test_xpg_echo_keeps_a_backslash_pasteable(self, host):
        archive = "/tmp/a\\b.tar.gz"
        host.extra["BASHOPTS"] = "xpg_echo"
        answers = TestInstallerIsolation.BARE_NO_TCP
        dry = run_setup(host, answers, "--dry-run", "--archive", archive)
        assert dry.returncode == 0, dry.stderr
        printed = command_lines(dry.stdout)
        assert [split_command(line)[1] for line in printed] == [
            ["bash", str(host.install_sh), "--archive", archive, "--ptp", "host"]]
        run = run_setup(host, answers, "--archive", archive, as_root=True)
        assert run.returncode == 0, run.stderr
        ran = host.argv_of("install.sh")
        assert ran == printf_q(["--archive", archive, "--ptp", "host"])
        clear_records(host)
        environment = {name: value for name, value in host.env().items() if name != "BASHOPTS"}
        paste(host, printed, environment)
        assert host.argv_of("install.sh") == ran

    def test_nocasematch_does_not_pass_an_uppercase_name(self, host):
        host.model(PI4B)
        host.extra["BASHOPTS"] = "nocasematch"
        run = run_setup(host, [*TO_NAMES, yes(), text("MON-IMAGE"), text("mon-image"),
                               text("mon-test"), text("mon-project"), text("/srv/mon-test"),
                               text("127.0.0.1:9100"), text("127.0.0.1:9101"), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "names", "input", "msgbox", *["input"] * 6, "summary"]
        assert screens_named(run, "msgbox")[0]["text"].startswith("MON-IMAGE: ")
        assert "MONITORING_IMAGE_NAME=mon-image" in printed_command(run.stdout)[0]


# ADR 0019 amendment 4, commit 5: valid values under the new checks that the
# old shared name check did not cover (a tag, a path, an IPv6 host, a dashed host).
NEW_VALID = {"Image": "lab/monitoring:v1.2", "Container": "rec.container",
             "Compose project": "rec_project-1", "Control endpoint": "[::1]:9000",
             "Data endpoint": "node-1:9001"}


def docker_names(calls: list[str]) -> list[str]:
    """The names the docker calls give (a word, or a ``name=`` filter's value), each
    read as the name it matches: anchors and regex escapes removed."""
    found = []
    for call in calls:
        if not call.startswith("docker "):
            continue
        for word in call.split()[2:]:
            value = word.split("name=", 1)[1] if "name=" in word else word
            found.append(value.removeprefix("^").removesuffix("$").replace("\\", ""))
    return found


class TestDockerNamesChecks:
    """ADR 0019 amendment 4, commit 5: each Docker setting checked by its own rule
    where it is typed (Change) and where a recorded value is marked (Keep); the
    probes never give docker a recorded container name its check refuses; the
    container note only where container is offered. A Pi 4B unless named."""

    def test_change_refuses_each_kind_with_its_own_box(self, host):
        # Each value refused only by its own kind's rule (a dotted project, a
        # one-character container, an image ending with '-', a '.'
        # component, a dashed host, an oversized port), then a valid one.
        host.model(PI4B)
        directory = str(host.root / "srv" / "deploy")
        pairs = [("a-", NEW_VALID["Image"]), ("r", NEW_VALID["Container"]),
                 ("rec.project", NEW_VALID["Compose project"]), ("/opt/./x", directory),
                 ("-x:9101", NEW_VALID["Control endpoint"]),
                 ("a:65536", NEW_VALID["Data endpoint"])]
        run = run_setup(host, [*TO_NAMES, yes(), *[text(value) for pair in pairs for value in pair],
                               yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "names", *["input", "msgbox", "input"] * 6, "summary"]
        assert [screen["text"] for screen in screens_named(run, "msgbox")] == [
            IMAGE_REFUSAL.format("a-"), CONTAINER_REFUSAL.format("r"),
            PROJECT_REFUSAL.format("rec.project"), DIR_REFUSAL.format("/opt/./x"),
            ADDR_REFUSAL.format("-x:9101"), ADDR_REFUSAL.format("a:65536")]
        # Each refused value shown again in its input.
        inits = [screen["init"] for screen in screens_named(run, "input")]
        assert inits[1::2] == [bad for bad, _ in pairs]
        assert printed_command(run.stdout) == (
            sorted(["DRIVERS=ppk2", *passed_settings(directory, NEW_VALID)]),
            ["bash", str(host.install_docker_sh), "--ptp", "none"])
        assert_nothing_changed(host)

    @pytest.mark.parametrize(("label", "value"), [
        ("Compose project", "rec.project"), ("Compose project", "Rec"), ("Image", "a-"),
        ("Image", "a:-x"), ("Image", "a..b"), ("Container", "r"), ("Container", "_rc"),
        ("Control endpoint", "-x:9101"), ("Control endpoint", "[::1]:0"),
        ("Data endpoint", "a b:9000"), ("Data endpoint", "node:99999999999999999999")])
    def test_keep_marks_a_recorded_value_its_check_refuses(self, host, label, value):
        host.model(PI4B)
        values = {**NEW_VALID, label: value}
        before = recorded_deployment(host, values)
        run = run_setup(host, [*TO_NAMES, no(), *ABORT_FROM_NAMES])
        assert run.returncode == 1, run.stderr
        assert names(run) == [*START_NAMES, "names", "msgbox", *ABORT_NAMES]
        assert screens_named(run, "names")[0]["text"] == names_text(host.docker_dir, values,
                                                                    (label,))
        assert screens_named(run, "msgbox")[0]["text"] == keep_refusal(host.docker_dir, values,
                                                                       (label,))
        assert command_lines(run.stdout) == []
        assert_nothing_changed(host, before)

    def test_keep_passes_recorded_values_the_new_checks_accept(self, host):
        host.model(PI4B)
        before = recorded_deployment(host, NEW_VALID)
        run = run_setup(host, [*TO_NAMES, no(), yes()])
        assert run.returncode == 0, run.stderr
        assert screens_named(run, "names")[0]["text"] == names_text(host.docker_dir, NEW_VALID)
        assert printed_command(run.stdout) == (
            sorted(["DRIVERS=ppk2", *passed_settings(host.docker_dir, NEW_VALID)]),
            ["bash", str(host.install_docker_sh), "--ptp", "none"])
        assert_nothing_changed(host, before)

    @pytest.mark.parametrize("recorded", ["r", "lab.*", "rec[", "_rec"])
    def test_the_probes_never_give_docker_a_refused_container_name(self, host, recorded):
        # Containers the name would match as a regex or a prefix run: no
        # docker call names it, and the hardware screen shows no container.
        host.model(PI4B)
        host.extra.update({**DAEMON, "STUB_CONTAINERS": (
            "monitoring-service:running r:running lab.test:running labXtest:running "
            "rec:running _rec:running r-ptp:running")})
        values = {**RECORDED, "Container": recorded}
        before = recorded_deployment(host, values)
        run = run_setup(host, [*TO_NAMES, no(), *ABORT_FROM_NAMES])
        assert run.returncode == 1, run.stderr
        hardware = screens_named(run, "hardware")[0]
        assert [line for line in hardware["text"].split("\n") if line.startswith("Docker:")] == [
            "Docker:      running"]
        docker_calls = [call for call in host.calls() if call.startswith("docker ")]
        assert any(call.startswith("docker info") or call.startswith("docker ps")
                   for call in docker_calls), docker_calls
        assert [name for name in docker_names(docker_calls)
                if name in (recorded, f"{recorded}-ptp")] == [], docker_calls
        assert screens_named(run, "names")[0]["text"] == names_text(host.docker_dir, values,
                                                                    ("Container",))
        assert_nothing_changed(host, before)

    def test_a_valid_recorded_name_is_probed_exactly(self, host):
        # The control: a valid dotted name reaches docker, matched exactly
        # (labXtest, a regex match of lab.test, is not it).
        host.model(PI4B)
        host.extra.update({**DAEMON, "STUB_CONTAINERS": "labXtest:running lab.test:exited"})
        values = {**RECORDED, "Container": "lab.test"}
        before = recorded_deployment(host, values)
        run = run_setup(host, [*TO_NAMES, no(), yes()])
        assert run.returncode == 0, run.stderr
        (hardware,) = screens_named(run, "hardware")
        assert [line for line in hardware["text"].split("\n") if line.startswith("Docker:")] == [
            "Docker:      running; container lab.test (Exited (0) 5 minutes ago)"]
        assert "lab.test" in docker_names(host.calls()), host.calls()
        assert_nothing_changed(host, before)

    @pytest.mark.parametrize(("drivers", "noted"), [
        (("ppk2",), True), (("ppk2", "adecwatts"), True), (("adecwatts",), False),
        (("mcp39f",), False), (("adecwatts", "mcp39f"), False), (("ppk2", "mcp39f"), True)])
    def test_the_stack_note_shows_only_where_container_is_offered(self, host, drivers, noted):
        # A CM4 on Docker beside a foreign stack: the note about container is
        # shown when container is offered (not with records drivers only).
        host.extra.update(FOREIGN)
        mv2, _ = mv2_on(host) if "adecwatts" in drivers else ([], [])
        mcp, _ = mcp39f_on(host) if "mcp39f" in drivers else ([], [])
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist(*drivers), menu("none"),
                               no(), *mv2, *mcp, yes()])
        assert run.returncode == 0, run.stderr
        (ptp,) = screens_named(run, "ptp")
        assert ("container" in ptp["items"]) == noted
        paragraphs = ptp["text"].split("\n\n")
        assert (STACK_RUNS_NOTE in paragraphs) == noted, ptp["text"]
        assert ("it must be this deployment's container" in ptp["text"]) == noted
        assert_nothing_changed(host)


class TestRootDirectoryRefused:
    """ADR 0019 amendment 5, C6: a deployment directory typed under Change holds a
    character other than '/'; the root however spelled refused by its exact box, then
    the input again holding it; valid trailing and doubled slashes passed as typed;
    Cancel or Esc after a refusal keeping the earlier directory. A Pi 4B."""

    @staticmethod
    def _change(directory: list, endpoints: bool = True) -> list:
        """Change, the names kept, then ``directory``'s answers (and the endpoints kept)."""
        return [yes(), text(DEFAULT_SETTINGS["Image"]), text(DEFAULT_SETTINGS["Container"]),
                text(DEFAULT_SETTINGS["Compose project"]), *directory,
                *([text(DEFAULT_SETTINGS["Control endpoint"]),
                   text(DEFAULT_SETTINGS["Data endpoint"])] if endpoints else [])]

    @pytest.mark.parametrize("msgbox", ["0", "255"], ids=["ok", "esc"])
    @pytest.mark.parametrize("bad", ["/", "//", "///", "/./", "/x/../"])
    def test_the_root_is_refused_by_its_box(self, host, bad, msgbox):
        host.model(PI4B)
        host.extra["STUB_MSGBOX_STATUS"] = msgbox
        good = str(host.root / "srv" / "deploy")
        run = run_setup(host, [*TO_NAMES, *self._change([text(bad), text(good)]), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "names", "input", "input", "input", "input", "msgbox",
                              "input", "input", "input", "summary"]
        assert [screen["text"] for screen in screens_named(run, "msgbox")] == [
            DIR_REFUSAL.format(bad)]
        assert [screen["init"] for screen in screens_named(run, "input")][3:5] == [
            str(host.docker_dir), bad]
        assert printed_command(run.stdout) == (
            sorted(["DRIVERS=ppk2", *passed_settings(good, DEFAULT_SETTINGS)]),
            ["bash", str(host.install_docker_sh), "--ptp", "none"])
        assert_nothing_changed(host)

    @pytest.mark.parametrize("spelling", ["{}/site/", "{}//site///"],
                             ids=["trailing-slash", "doubled-slashes"])
    def test_valid_slashes_are_passed_as_typed(self, host, spelling):
        host.model(PI4B)
        typed = spelling.format(host.root)
        run = run_setup(host, [*TO_NAMES, *self._change([text(typed)]), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "names", *["input"] * 6, "summary"]
        assert printed_command(run.stdout) == (
            sorted(["DRIVERS=ppk2", *passed_settings(typed, DEFAULT_SETTINGS)]),
            ["bash", str(host.install_docker_sh), "--ptp", "none"])
        (summary,) = screens_named(run, "summary")
        assert f"Directory:    {typed}" in summary["text"].split("\n")
        assert_nothing_changed(host)

    @pytest.mark.parametrize("how", ["cancel", "esc"])
    def test_cancel_or_esc_after_a_refusal_keeps_the_earlier_directory(self, host, how):
        # Back to the drivers, then the screen again: the launch directory, which
        # Keep passes; the refused root nowhere.
        host.model(PI4B)
        back = cancel("inputbox") if how == "cancel" else esc("inputbox")
        run = run_setup(host, [*TO_NAMES, *self._change([text("//"), back], endpoints=False),
                               checklist("ppk2"), no(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "names", "input", "input", "input", "input", "msgbox",
                              "input", "drivers", "names", "summary"]
        assert screens_named(run, "names")[1]["text"] == names_text(host.docker_dir,
                                                                    DEFAULT_SETTINGS)
        assert printed_command(run.stdout) == (
            docker_env(host, "DRIVERS=ppk2", *passed_settings(host.docker_dir, DEFAULT_SETTINGS)),
            ["bash", str(host.install_docker_sh), "--ptp", "none"])
        assert "MONITORING_DOCKER_DIR=//" not in run.stdout
        assert_nothing_changed(host)

    def test_esc_after_a_refusal_keeps_a_directory_changed_before(self, host):
        # The earlier directory is the one a first Change chose, not the launch
        # one: Back from the summary, Change again, // refused, then Esc.
        host.model(PI4B)
        earlier = str(host.root / "srv" / "earlier")
        run = run_setup(host, [*TO_NAMES, *self._change([text(earlier)]), no(),
                               *self._change([text("//"), esc("inputbox")], endpoints=False),
                               checklist("ppk2"), no(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "names", *["input"] * 6, "summary", "names",
                              *["input"] * 4, "msgbox", "input", "drivers", "names", "summary"]
        assert [screen["init"] for screen in screens_named(run, "input")][9:11] == [earlier, "//"]
        assert [screen["text"] for screen in screens_named(run, "msgbox")] == [
            DIR_REFUSAL.format("//")]
        assert screens_named(run, "names")[2]["text"] == names_text(earlier, DEFAULT_SETTINGS)
        assert printed_command(run.stdout) == (
            sorted(["DRIVERS=ppk2", *passed_settings(earlier, DEFAULT_SETTINGS)]),
            ["bash", str(host.install_docker_sh), "--ptp", "none"])
        assert_nothing_changed(host)

    def test_a_launch_directory_is_taken_as_given(self, host):
        # MONITORING_DOCKER_DIR at launch is not checked: Keep passes it, even //.
        host.model(PI4B)
        host.docker_dir = Path("//")
        run = run_setup(host, [*TO_NAMES, no(), yes()])
        assert run.returncode == 0, run.stderr
        (shown,) = screens_named(run, "names")
        assert shown["text"] == names_text("//", DEFAULT_SETTINGS)
        assert printed_command(run.stdout) == (
            docker_env(host, "DRIVERS=ppk2", *passed_settings("//", DEFAULT_SETTINGS)),
            ["bash", str(host.install_docker_sh), "--ptp", "none"])
        assert not host.record.exists()
        assert not [call for call in host.calls() if call.split()[0] in ("apt-get", "installer")]


class TestEnvReadAsCompose:
    """ADR 0019 amendment 4, commit 5: the wizard reads the .env as Compose v5.8.1
    does: ``NAME = value`` (spaces or tabs around '=' or ':'), after optional blanks
    and ``export `` plus blanks; the value's leading spaces and tabs dropped, a
    quote, a CR or a comment kept (marked); a UTF-8 BOM at the start dropped; the
    last assignment wins, even empty; look-alike names not read. Amendment 5 (C8):
    the white space ending a value dropped, U+2003 included; a U+2003 in a name
    or a BOM after the file's start refuses the file. A Pi 4B, Keep (or the
    refusal, then abort)."""

    CASES = {
        "spaces-around-equals": (env_lines(RECORDED, "{} = {}"), RECORDED, ()),
        "tabs-around-equals": (env_lines(RECORDED, "{}\t=\t{}"), RECORDED, ()),
        "mixed-blanks": (env_lines(RECORDED, " \t{} \t= \t{}"), RECORDED, ()),
        "export-spaced": (env_lines(RECORDED, "export {} = {}"), RECORDED, ()),
        "export-blanks": (env_lines(RECORDED, "  export   {}\t= {}"), RECORDED, ()),
        "trailing-blanks-trimmed": (env_lines(RECORDED, "{}={} \t "), RECORDED, ()),
        "both-sides-trimmed": (env_lines(RECORDED, "{}= \t{}\t "), RECORDED, ()),
        "the-last-wins": ([*env_lines(STALE, "{} = {}"), *env_lines(RECORDED, "{}\t=\t{}")],
                          RECORDED, ()),
        "the-last-wins-even-empty": ([*env_lines(RECORDED, "{} = {}"),
                                      *env_lines(dict.fromkeys(RECORDED, ""), "{} = {}")],
                                     DEFAULT_SETTINGS, ()),
        "comment-after-a-real-line": ([*env_lines(RECORDED, "{} = {}"),
                                       *env_lines(STALE, "# {} = {}"),
                                       *env_lines(STALE, " \t#{}={}")], RECORDED, ()),
        "lookalikes-after": ([*env_lines(RECORDED, "{} = {}"),
                              *env_lines(STALE, "X{} = {}"), *env_lines(STALE, "{}_X = {}"),
                              *env_lines(STALE, "{}X = {}"),
                              # A tab inside a name is part of it (amendment 5: a
                              # space there refuses the file, TestRefusedEnvFile).
                              *env_lines(STALE, "exportX\t{} = {}"),
                              *env_lines(STALE, "export{} = {}")],
                             RECORDED, ()),
        "colon": (["MONITORING_IMAGE_NAME: rec-image", "MONITORING_CONTAINER : rec-container",
                   "export COMPOSE_PROJECT_NAME: rec-project",
                   "MONITORING_CONTROL_ADDR: 127.0.0.1:9100",
                   "MONITORING_DATA_ADDR=127.0.0.1:9101"], RECORDED, ()),
        "colon-then-equals-last-wins": (["MONITORING_CONTAINER: old-container",
                                         "MONITORING_CONTAINER = rec-container",
                                         *env_lines({**RECORDED, "Container": "x"})[:1],
                                         *env_lines(RECORDED)[2:]],
                                        {**RECORDED, "Container": "rec-container"}, ()),
        "quotes-still-marked": (['MONITORING_IMAGE_NAME = "rec-image"',
                                 *env_lines(RECORDED)[1:]],
                                {**RECORDED, "Image": '"rec-image"'}, ("Image",)),
        "comment-after-the-value-marked": (["MONITORING_CONTAINER = rec-container # renamed"],
                                           {**DEFAULT_SETTINGS,
                                            "Container": "rec-container # renamed"},
                                           ("Container",)),
        # The white space ending a value dropped, as Compose does (amendment 5).
        "em-space-end-dropped": ([f"MONITORING_CONTAINER = rec-container{EM_SPACE}"],
                                 {**DEFAULT_SETTINGS, "Container": "rec-container"}, ()),
        "em-space-start-kept-and-marked": ([f"MONITORING_CONTAINER = {EM_SPACE}rec-container"],
                                           {**DEFAULT_SETTINGS,
                                            "Container": f"{EM_SPACE}rec-container"},
                                           ("Container",)),
    }

    @pytest.mark.parametrize("case", list(CASES))
    def test_the_screen_shows_what_compose_reads(self, host, case):
        lines_, values, refused = self.CASES[case]
        host.model(PI4B)
        before = recorded_env(host, env_body(lines_))
        self._check(host, before, values, refused)

    @staticmethod
    def _check(host: Host, before: dict, values: dict, refused: tuple) -> None:
        run = run_setup(host, [*TO_NAMES, no(), *(ABORT_FROM_NAMES if refused else [yes()])])
        first = screens_named(run, "names")[0]
        assert first["text"] == names_text(host.docker_dir, values, refused), first["text"]
        if refused:
            assert run.returncode == 1, run.stderr
            assert names(run) == [*START_NAMES, "names", "msgbox", *ABORT_NAMES]
            assert screens_named(run, "msgbox")[0]["text"] == keep_refusal(host.docker_dir,
                                                                           values, refused)
        else:
            assert run.returncode == 0, run.stderr
            assert printed_command(run.stdout) == (
                sorted(["DRIVERS=ppk2", *passed_settings(host.docker_dir, values)]),
                ["bash", str(host.install_docker_sh), "--ptp", "none"])
        assert_nothing_changed(host, before)

    @pytest.mark.parametrize("locale", _locales())
    @pytest.mark.parametrize("value", [f"{EM_SPACE}rec-container"], ids=["start"])
    def test_an_em_space_is_no_blank_in_a_utf8_locale(self, host, locale, value):
        # Blanks after the separator are Compose's in every locale (a UTF-8
        # one's [[:blank:]] and [[:space:]] hold U+2003): the value keeps an
        # opening U+2003, marked.
        _require_locale(locale)
        host.model(PI4B)
        host.extra.update({"LC_ALL": locale, "LANG": locale})
        before = recorded_env(host, env_body([f"MONITORING_CONTAINER = {value}"]))
        self._check(host, before, {**DEFAULT_SETTINGS, "Container": value}, ("Container",))

    @pytest.mark.parametrize("locale", [pytest.param(None, id="C"), *_locales()])
    @pytest.mark.parametrize("end", [EM_SPACE, chr(0x3000), chr(0xA0), chr(0x85), "\v", "\f",
                                     f" {EM_SPACE}\t"],
                             ids=["u2003", "u3000", "u00a0", "u0085", "vt", "ff", "mixed"])
    def test_the_white_space_ending_a_value_is_dropped_in_every_locale(self, host, locale, end):
        # Amendment 5 (C8, rule 2): Keep passes the endpoint Compose reads.
        if locale:
            _require_locale(locale)
            host.extra.update({"LC_ALL": locale, "LANG": locale})
        host.model(PI4B)
        before = recorded_env(host, env_body([*env_lines(RECORDED)[:3],
                                              f"MONITORING_CONTROL_ADDR=127.0.0.1:9100{end}",
                                              *env_lines(RECORDED)[4:]]))
        self._check(host, before, RECORDED, ())

    @pytest.mark.parametrize("locale", _locales())
    @pytest.mark.parametrize("separator", ["=", ":"])
    def test_an_em_space_in_a_name_refuses_the_file(self, host, locale, separator):
        # Amendment 5 (C8): a U+2003 before the separator is part of the name,
        # which Compose refuses with the whole file: no setting read from it,
        # the line named, in a UTF-8 locale too (the C locale's: the sourced
        # TestEnvStatementsAsCompose cases).
        _require_locale(locale)
        host.extra.update({"LC_ALL": locale, "LANG": locale})
        host.model(PI4B)
        lookalike = f"MONITORING_IMAGE_NAME{EM_SPACE}{separator} stale-image"
        before = recorded_env(host, env_body([*env_lines(RECORDED, "{} = {}"), lookalike]))
        check_refused_file(host, before, 6, INVALID_NAME)

    def test_a_bom_elsewhere_refuses_the_file(self, host):
        # Only at the start of the file: a later line starting with one holds
        # a name Compose refuses (amendment 5, C8).
        host.model(PI4B)
        body = env_body(env_lines(RECORDED)) + b"\xef\xbb\xbfMONITORING_IMAGE_NAME=stale-image\n"
        before = recorded_env(host, body)
        check_refused_file(host, before, 6, INVALID_NAME)

    def test_a_cr_still_marks_a_spaced_line(self, host):
        host.model(PI4B)
        before = recorded_env(host, env_body(env_lines(RECORDED, "{} = {}"), newline="\r\n"))
        self._check(host, before, {label: value + "\r" for label, value in RECORDED.items()},
                    SETTING_LABELS)

    @pytest.mark.parametrize("bom", [True, False], ids=["bom", "no-bom"])
    def test_a_bom_at_the_start_is_dropped(self, host, bom):
        # The first line names the image: read with or without the BOM.
        host.model(PI4B)
        body = env_body(env_lines(RECORDED))
        before = recorded_env(host, (b"\xef\xbb\xbf" if bom else b"") + body)
        self._check(host, before, RECORDED, ())

    @pytest.mark.parametrize(("line", "stack"), [
        ("MONITORING_PTP_STACK = none", "none"), ("MONITORING_PTP_STACK\t=\tnone", "none"),
        ("export MONITORING_PTP_STACK = none", "none"), ("MONITORING_PTP_STACK: none", "none"),
        ("MONITORING_PTP_STACK=none \t", "none"), ("MONITORING_PTP_STACKX = none", "container"),
        ("# MONITORING_PTP_STACK = none", "container")])
    def test_the_recorded_stack_is_read_with_the_same_grammar(self, host, line, stack):
        # A CM4, nothing in place: a new install preselects container.
        before = recorded_env(host, env_body([ENV_COMMENT, line]))
        choices, default = probed_stacks(host, "docker", "ppk2")
        assert "none" in choices and "container" in choices
        assert default == stack
        assert_nothing_changed(host, before)


def env_reading(tmp_path: Path, body: bytes, keys: tuple[str, ...], locale: str | None = None
                ) -> tuple[str, dict[str, bytes]]:
    """setup.sh's reading of a .env holding ``body`` (deployment_env): the refusal ("" for
    none) and each of ``keys``' raw value, byte for byte; under ``locale`` (LC_ALL)
    when given."""
    path = tmp_path / "read.env"
    path.write_bytes(body)
    script = f'source {shlex.quote(str(SETUP_SH))}\ndeployment_env "$@"'
    environment = {"PATH": os.environ["PATH"], **({"LC_ALL": locale} if locale else {})}
    result = subprocess.run(["bash", "-c", script, "read", str(path), *keys], env=environment,
                            capture_output=True, check=False, timeout=TIMEOUT)
    assert (result.returncode, result.stderr) == (0, b""), result.stderr
    refusal, *values, rest = result.stdout.split(b"\0")
    assert rest == b"" and len(values) == len(keys), result.stdout
    return refusal.decode(), dict(zip(keys, values))


# The shell's state a snapshot compares: its options, traps and variables, but
# those bash changes by itself.
SHELL_STATE = """snapshot() {
    { set +o; shopt; trap -p; declare -p; } > "$1"
}"""
BASH_S_OWN = re.compile(r"declare -\S+ (_|BASH_\w+|BASHPID|EPOCH\w+|FUNCNAME|LINENO|PIPESTATUS|"
                        r"RANDOM|SECONDS|SRANDOM)\b")


class TestDeploymentEnv:
    """deployment_env sources install-docker.sh, which sets shell options, an EXIT trap and
    globals named as the wizard's own: none of it reaches the wizard."""

    @staticmethod
    def _states(tmp_path: Path, statement: str) -> tuple[list[str], list[str], bytes, str]:
        """The wizard's state before and after ``statement``, what it printed, and what
        the wizard printed at its end."""
        (tmp_path / "read.env").write_text("COMPOSE_PROJECT_NAME=recorded\n")
        before, after, out = (tmp_path / name for name in ("before", "after", "out"))
        result = source("\n".join([
            SHELL_STATE, "set +e; shopt -s nocasematch; trap 'echo the wizard ends' EXIT",
            "DRIVERS=picoscope; PROJECT_NAME=typed; PTP_STACK=none; ARCHIVE=/srv/m.tar.gz",
            f"DOCKER_DIR={shlex.quote(str(tmp_path))}",
            f"snapshot {shlex.quote(str(before))}",
            f"{statement} > {shlex.quote(str(out))}",
            f"snapshot {shlex.quote(str(after))}"]))
        assert (result.returncode, result.stderr) == (0, "")
        states = [[line for line in path.read_text().splitlines() if not BASH_S_OWN.match(line)]
                  for path in (before, after)]
        return *states, out.read_bytes(), result.stdout

    def test_a_read_leaves_the_wizard_as_it_was(self, tmp_path):
        before, after, out, end = self._states(
            tmp_path, 'deployment_env "${DOCKER_DIR}/read.env" COMPOSE_PROJECT_NAME ABSENT')
        assert after == before
        assert out == b"\0recorded\0\0"
        assert end == "the wizard ends\n"

    def test_the_snapshot_sees_what_install_docker_sh_sets(self, tmp_path):
        # The control: sourced in the wizard's own shell, it changes all three.
        before, after, _, end = self._states(tmp_path, '. "${SCRIPT_DIR}/install-docker.sh"')
        changed = set(after) - set(before)
        assert "set -o errexit" in changed
        assert [line.split() for line in changed if line.startswith("nocasematch")] == [
            ["nocasematch", "off"]]
        assert [line for line in changed if line.startswith("declare -- DEPLOY_DIR=")]
        assert [line for line in changed if line.startswith("trap -- ")] and end == ""

    @pytest.mark.parametrize("kind", ["missing", "directory"])
    def test_a_file_it_cannot_read_gives_nothing(self, tmp_path, kind):
        path = tmp_path / "read.env"
        if kind == "directory":
            path.mkdir()
        result = source(f"deployment_env {shlex.quote(str(path))} COMPOSE_PROJECT_NAME")
        assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


NBSP, IDEO_SPACE, NEL, BOM = chr(0xA0), chr(0x3000), chr(0x85), chr(0xFEFF)
INSTALLER_KEYS = ("MONITORING_PTP_STACK", "MONITORING_CONTAINER", "COMPOSE_PROJECT_NAME")


class TestEnvStatementsAsCompose:
    """ADR 0019 amendment 5, C8 (rules 1, 2, 4, 5): setup.sh's reading of a .env
    (deployment_env, sourced) splits the file into statements as Compose v5.8.1
    does (each case checked with ``docker compose config`` on the dev PC): a quoted
    value owns its lines to its closing quote, the raw value kept from quote to
    quote; an unquoted value is the rest of its line, the white space ending it
    dropped but a CR; names compared after Compose's trimming; the first statement
    Compose refuses, else the first '$' it would replace in a key install-docker.sh
    reads, named with its line. Byte-wise in the C, C.UTF-8 and fr_FR.UTF-8
    locales. The refusals not here are test_install_docker_sh.py's TestEnvGrammar's:
    the reader is install-docker.sh's own."""

    # (the .env's text, {key: its raw value}, the refusal "<line>: <reason>" or "")
    CASES = {
        # A quoted value owns its lines: an assignment-looking one inside
        # assigns nothing (the NOTE example).
        "note-single": ("MONITORING_CONTROL_ADDR=127.0.0.1:9100\nNOTE='moved:\n"
                        "MONITORING_CONTROL_ADDR=0.0.0.0:9100\n'\n",
                        {"MONITORING_CONTROL_ADDR": "127.0.0.1:9100",
                         "NOTE": "'moved:\nMONITORING_CONTROL_ADDR=0.0.0.0:9100\n'"}, ""),
        "note-double": ('MONITORING_CONTAINER=rec\nNOTE="x\nMONITORING_CONTAINER=stale\n"\n',
                        {"MONITORING_CONTAINER": "rec",
                         "NOTE": '"x\nMONITORING_CONTAINER=stale\n"'}, ""),
        "real-assignment-after": ("C=1\nNOTE='\nC=2\n'\nC=3\n", {"C": "3"}, ""),
        "real-empty-after": ("C=1\nNOTE=\"\nC=2\n\"\nC=\n", {"C": ""}, ""),
        "escaped-double-quote": ('A="a\\"\nB=2"\nC=3\n',
                                 {"A": '"a\\"\nB=2"', "B": "", "C": "3"}, ""),
        "escaped-single-quote": ("A='a\\'\nB=2'\nC=3\n",
                                 {"A": "'a\\'\nB=2'", "B": "", "C": "3"}, ""),
        "escaped-backslash-closes": ('A="x\\\\"\nB=2\n', {"A": '"x\\\\"', "B": "2"}, ""),
        "backslash-ends-a-line": ('A="x\\\nB=2"\n', {"A": '"x\\\nB=2"', "B": ""}, ""),
        "blank-and-comment-lines-inside": ('A="\n\n# c\nB=1\n"\n',
                                           {"A": '"\n\n# c\nB=1\n"', "B": ""}, ""),
        "statement-after-quote": ('A="x" B=2\n', {"A": '"x"', "B": "2"}, ""),
        "statement-glued-after-quote": ('A="x"B=2\n', {"A": '"x"', "B": "2"}, ""),
        "rest-of-line-after-quote": ('A="x" B=2 C=3\n', {"A": '"x"', "B": "2 C=3", "C": ""}, ""),
        "comment-after-quote": ("A='x' #c B=3\n", {"A": "'x'", "B": ""}, ""),
        "bare-name-after-quote": ('A="x" junk\nB=2\n', {"A": '"x"', "B": "2"}, ""),
        "no-final-newline": ('A=1\nB="x\ny"', {"A": "1", "B": '"x\ny"'}, ""),
        "no-final-newline-unquoted": ("A=1\nB=2", {"A": "1", "B": "2"}, ""),
        # A CR alone ends no line: the rest of the line is the value.
        "lone-cr-in-a-value": ("A=1\rB=2\n", {"A": "1\rB=2", "B": ""}, ""),
        "quote-not-at-the-start": ('N=a"b\nB=2\n', {"N": 'a"b', "B": "2"}, ""),
        "quote-in-a-comment-line": ('# A="x\nB=1\n', {"A": "", "B": "1"}, ""),
        "spaces-before-the-quote": ('A =  "x\ny"\nB=2\n', {"A": '"x\ny"', "B": "2"}, ""),
        # The comment cut is Compose's: the raw value keeps it (marked).
        "comment-cuts": ("A=1#c\nB=x\t#c\nC= #c\nN=v #c\n",
                         {"A": "1#c", "B": "x\t#c", "C": "#c", "N": "v #c"}, ""),
        # The white space ending an unquoted value dropped, but a CR.
        "white-space-ends": (f"A=v{EM_SPACE}\nB=v{IDEO_SPACE}\nC=v{NBSP}\nN=v{NEL}\n"
                             "NOTE=v\v\f \t\n", {"A": "v", "B": "v", "C": "v", "N": "v",
                                                 "NOTE": "v"}, ""),
        "cr-kept": ("A=v\r\nB=v\r\v\nC=v\r\n", {"A": "v\r", "B": "v\r", "C": "v\r"}, ""),
        "inner-white-space-kept": (f"A=a b{EM_SPACE}c\n", {"A": f"a b{EM_SPACE}c"}, ""),
        "crlf-file": ("A=1\r\nB='2'\r\n", {"A": "1\r", "B": "'2'"}, ""),
        "crlf-quoted-lines": ("A='x\r\ny'\r\nB=2\r\n", {"A": "'x\r\ny'", "B": "2\r"}, ""),
        # White space opening a statement.
        "line-openings": (f"\vA=1\n\fB=2\n\rC=3\n{NBSP}N=4\n{IDEO_SPACE}NOTE=5\n{EM_SPACE}X=6\n"
                          f"{NEL}Y=7\n",
                          {"A": "1", "B": "2", "C": "3", "N": "4", "NOTE": "5", "X": "6",
                           "Y": "7"}, ""),
        "blanks-before-the-separator": (f"A\v=1\nB{NBSP}:2\nC\r=3\n",
                                        {"A": "1", "B": "2", "C": "3"}, ""),
        "more-blanks-before-the-separator": (f"A\f=1\nB{NEL}=2\nC\t:3\n",
                                             {"A": "1", "B": "2", "C": "3"}, ""),
        # Each blank after the separator skipped, before a quote too; an
        # opening U+2003 is no blank (kept: TestEnvReadAsCompose).
        "blanks-after-the-separator": (f"A=\v1\nB=\f2\nC={NBSP}\"x\"\nN={NEL}y\nX=\r1\n",
                                       {"A": "1", "B": "2", "C": '"x"', "N": "y", "X": "1"}, ""),
        # export, then a space, a tab, a FF or a CR; VT and U+00A0 are not.
        "export-separators": ("export A=1\nexport\tB=2\nexport\fC=3\nexport\rN=4\n",
                              {"A": "1", "B": "2", "C": "3", "N": "4"}, ""),
        "export-vt": ("export\vA=1\n", {"A": "", "export\vA": "1"}, ""),
        "export-nbsp": (f"export{NBSP}A=1\n", {"A": "", f"export{NBSP}A": "1"}, ""),
        # export glued to the separator is the name; export then a bare name.
        "export-as-the-name": ("export=1\nB:2\n", {"export": "1", "B": "2"}, ""),
        "export-then-a-bare-name": ("export A\nB=1\n", {"A": "", "B": "1"}, ""),
        # Names Compose accepts.
        "accepted-names": (f"[x]=1\n.=2\n-=3\n1A=4\n{E_ACUTE}=5\nA\tB=6\n",
                           {"[x]": "1", ".": "2", "-": "3", "1A": "4", E_ACUTE: "5",
                            "A\tB": "6"}, ""),
        "bare-names": ("hello\nA=1\nworld\n", {"A": "1", "hello": ""}, ""),
        "last-wins-even-empty": ("A=1\nA=\n", {"A": ""}, ""),
        "bom-at-the-start": (f"{BOM}A=1\n", {"A": "1"}, ""),
        # A NUL read as \001: kept in a value.
        "nul-in-a-value": ("A=1\x002\n", {"A": "1\x012"}, ""),
        # Refused: the first statement Compose refuses, with its line.
        "unterminated-at-eof": ('A=1\nB="x\n', {}, f"2: {UNTERMINATED}"),
        "unterminated-mid-file": ("A=1\nB='x\nC=2\n", {}, f"2: {UNTERMINATED}"),
        "unterminated-mixed-quotes": ("A=1\nB=\"x'\n", {}, f"2: {UNTERMINATED}"),
        "backslash-in-a-name": ("A\\=1\n", {}, f"1: {INVALID_NAME}"),
        "slash-in-a-name": ("A=1\n\nA/B=1\n", {}, f"3: {INVALID_NAME}"),
        "nul-in-a-name": ("A\x00=1\n", {}, f"1: {INVALID_NAME}"),
        "bare-export-blanks-after": ("A=1\nexport \t\nB=2\n", {}, f"2: {INVALID_NAME}"),
        "bare-export-space-then-vt": ("export \v\nA=1\n", {}, f"1: {INVALID_NAME}"),
        # export then a VT, U+0085 or U+00A0 alone: the bare name export
        # (its ending blanks dropped), accepted (Compose: A=1).
        "export-vt-alone-a-bare-name": ("export\v\nA=1\n", {"A": "1", "export": ""}, ""),
        "export-nel-alone-a-bare-name": (f"export{NEL}\nA=1\n", {"A": "1", "export": ""}, ""),
        "export-nbsp-alone-a-bare-name": (f"export{NBSP}{NBSP}\v\nA=1\n",
                                          {"A": "1", "export": ""}, ""),
        "bare-name-with-a-space": ("A=1\nhello world\n", {}, f"2: {INVALID_NAME}"),
        # The line counts the quoted value's lines (Compose names line 3, 2, 3).
        "invalid-name-after-quoted-lines": ("NOTE='a\nb'\nA B=1\n", {}, f"3: {INVALID_NAME}"),
        "words-after-a-closing-quote-line": ('A="x\ny" junk words\n', {}, f"2: {INVALID_NAME}"),
        "crlf-invalid-name-after-quoted-lines": ("A='x\r\ny'\r\nB C=1\r\n", {},
                                                 f"3: {INVALID_NAME}"),
        "first-refused-statement-wins": ("A=1\nA B=1\nC='x\n", {}, f"2: {INVALID_NAME}"),
        "unterminated-before-a-name": ("A='x\nA B=1\n", {}, f"1: {UNTERMINATED}"),
        # A '$' Compose would replace in a key install-docker.sh reads.
        **{f"dollar-unquoted-{key}": (f"A=1\n{key}=x$Y\n", {}, f"2: {DOLLAR.format(key)}")
           for key in INSTALLER_KEYS},
        **{f"dollar-double-quoted-{key}": (f'{key}="${{Y:-x}}"\n', {},
                                           f"1: {DOLLAR.format(key)}")
           for key in INSTALLER_KEYS},
        **{f"dollar-single-quoted-{key}": (f"{key}='x$Y'\n", {key: "'x$Y'"}, "")
           for key in INSTALLER_KEYS},
        "dollar-in-another-key": ("MONITORING_IMAGE_NAME=a$X\nADECWATTS_PORT=$P\n",
                                  {"MONITORING_IMAGE_NAME": "a$X", "ADECWATTS_PORT": "$P"}, ""),
        "dollar-the-smallest-line": ("MONITORING_PTP_STACK=$a\nMONITORING_CONTAINER=$b\n"
                                     "COMPOSE_PROJECT_NAME=p\nMONITORING_PTP_STACK=$c\n", {},
                                     f"2: {DOLLAR.format('MONITORING_CONTAINER')}"),
        # A quoted value spanning lines: the line it opens at, as an
        # unterminated one's (not its closing quote's).
        "dollar-quoted-lines-at-the-opening-line": ('A=1\nMONITORING_CONTAINER="$a\nb"\n', {},
                                                    f"2: {DOLLAR.format('MONITORING_CONTAINER')}"),
        "dollar-quoted-lines-the-smallest-line": ('MONITORING_CONTAINER="x\n\n$a"\n'
                                                  "MONITORING_PTP_STACK=$b\n", {},
                                                  f"1: {DOLLAR.format('MONITORING_CONTAINER')}"),
        "dollar-the-last-assignment-only": ("MONITORING_CONTAINER=$a\nMONITORING_CONTAINER=b\n",
                                            {"MONITORING_CONTAINER": "b"}, ""),
        "dollar-after-an-invalid-name": ("MONITORING_CONTAINER=$a\nA B=1\n", {},
                                         f"2: {INVALID_NAME}"),
        "dollar-inside-a-quoted-note": ("NOTE='\nMONITORING_CONTAINER=$a\n'\n",
                                        {"MONITORING_CONTAINER": ""}, ""),
    }

    @pytest.mark.parametrize("locale", [pytest.param(None, id="C"), *_locales()])
    @pytest.mark.parametrize("case", list(CASES))
    def test_statements_values_and_refusals(self, tmp_path, case, locale):
        if locale:
            _require_locale(locale)
        text, values, refusal = self.CASES[case]
        found, read = env_reading(tmp_path, text.encode(), tuple(values), locale)
        assert found == refusal
        assert read == {key: value.encode() for key, value in values.items()}

    @pytest.mark.parametrize("locale", [pytest.param(None, id="C"), *_locales()])
    def test_a_name_s_value_is_its_last_whole_statement(self, tmp_path, locale):
        # Every installer key and setting through one file: a quoted NOTE
        # holding stale assignments, then real ones (one empty).
        if locale:
            _require_locale(locale)
        stale = "\n".join([*env_lines(STALE), *(f"{key}=stale" for key in INSTALLER_KEYS)])
        text = "\n".join([*env_lines(RECORDED), f"NOTE='{stale}", "'",
                          "MONITORING_PTP_STACK=none", "ADECWATTS_PORT="]) + "\n"
        keys = (*SETTING_VARIABLES.values(), "MONITORING_PTP_STACK", "ADECWATTS_PORT")
        found, read = env_reading(tmp_path, text.encode(), keys, locale)
        assert found == ""
        assert read == {**{SETTING_VARIABLES[label]: RECORDED[label].encode()
                           for label in SETTING_LABELS},
                        "MONITORING_PTP_STACK": b"none", "ADECWATTS_PORT": b""}


class TestRefusedEnvFile:
    """ADR 0019 amendment 5, C8 (rules 1, 6, 7) through whole runs: a launch .env
    install-docker.sh refuses records nothing (the defaults shown, no recorded
    preselection), its line on the Docker settings screen, Keep refused by the
    existing box listing that line until a Change chooses a directory; under Change
    a directory whose .env it refuses (the launch one in any spelling) refused by
    its box, the same input again; one accepted ending the refusal; Esc keeping it.
    A quoted value owning its lines; a newline shown as <LF>. A Pi 4B unless named."""

    # (the .env's lines, the refused statement's line, its reason)
    REFUSED = {
        "unterminated-at-eof": ([*env_lines(RECORDED), 'MONITORING_IMAGE_NAME="stale'], 6,
                                UNTERMINATED),
        "unterminated-mid-file": ([*env_lines(RECORDED)[:2], "NOTE='open",
                                   *env_lines(RECORDED)[2:]], 3, UNTERMINATED),
        "mixed-quotes": (['MONITORING_CONTAINER="rec-container\'', *env_lines(RECORDED)], 1,
                         UNTERMINATED),
        "space-in-a-name": ([*env_lines(RECORDED), "exportX MONITORING_CONTAINER=stale"], 6,
                            INVALID_NAME),
        "dollar-in-a-name": ([*env_lines(RECORDED), "$MONITORING_CONTAINER=stale"], 6,
                             INVALID_NAME),
        "empty-name": ([*env_lines(RECORDED), "=stale"], 6, INVALID_NAME),
        "bare-name-with-a-space": ([*env_lines(RECORDED), "hello world"], 6, INVALID_NAME),
        "words-after-a-quote": ([*env_lines(RECORDED), 'NOTE="x" junk words'], 6, INVALID_NAME),
        "nul-in-a-name": ([*env_lines(RECORDED), "MONITORING\0CONTAINER=stale"], 6, INVALID_NAME),
        "ideographic-space-in-a-name": ([*env_lines(RECORDED), f"A{IDEO_SPACE}B=1"], 6,
                                        INVALID_NAME),
        "dollar-stack": ([*env_lines(RECORDED), "MONITORING_PTP_STACK=$STACK"], 6,
                         DOLLAR.format("MONITORING_PTP_STACK")),
        "dollar-container": ([*env_lines(RECORDED), 'MONITORING_CONTAINER="rec-$X"'], 6,
                             DOLLAR.format("MONITORING_CONTAINER")),
        "dollar-project": ([*env_lines(RECORDED), "COMPOSE_PROJECT_NAME=${P:-rec-project}"], 6,
                           DOLLAR.format("COMPOSE_PROJECT_NAME")),
        "first-statement-wins": ([*env_lines(RECORDED), "MONITORING_CONTAINER=$X", "A B=1",
                                  "NOTE='open"], 7, INVALID_NAME),
        "crlf": ([*env_lines(RECORDED), "A B=1"], 6, INVALID_NAME),
        # A line holding only export (blanks after it or not): an empty name.
        "bare-export-first": (["export", *env_lines(RECORDED)], 1, INVALID_NAME),
        "bare-export-blanks-after": ([*env_lines(RECORDED), "export \t", "A=1"], 6, INVALID_NAME),
    }

    # OK and Esc on Keep's box in turn: each reason meets both.
    @pytest.mark.parametrize(("case", "msgbox"), [
        pytest.param(case, status, id=f"{case}-{'esc' if status == '255' else 'ok'}")
        for case, status in zip(REFUSED, itertools.cycle(("0", "255")))])
    def test_a_refused_file_records_nothing_and_keep_waits(self, host, case, msgbox):
        host.model(PI4B)
        host.extra["STUB_MSGBOX_STATUS"] = msgbox
        lines_, line, reason = self.REFUSED[case]
        before = recorded_env(host, env_body(lines_, newline="\r\n" if case == "crlf" else "\n"))
        check_refused_file(host, before, line, reason)

    @pytest.mark.parametrize("locale", [pytest.param(None, id="C"), *_locales()])
    @pytest.mark.parametrize("case", ["unterminated-mid-file", "ideographic-space-in-a-name",
                                      "dollar-container"])
    def test_the_refusal_holds_in_every_locale(self, host, case, locale):
        if locale:
            _require_locale(locale)
            host.extra.update({"LC_ALL": locale, "LANG": locale})
        host.model(PI4B)
        lines_, line, reason = self.REFUSED[case]
        check_refused_file(host, recorded_env(host, env_body(lines_)), line, reason)

    # Files install-docker.sh takes: (the .env's lines, the values shown, the labels marked).
    ACCEPTED = {
        # Single-quoted: no '$' replaced (the value marked, as any quoted one).
        "dollar-single-quoted-container": ([*env_lines(RECORDED),
                                            "MONITORING_CONTAINER='rec-$X'"],
                                           {**RECORDED, "Container": "'rec-$X'"}, ("Container",)),
        "dollar-single-quoted-project": ([*env_lines(RECORDED), "COMPOSE_PROJECT_NAME='rec-$X'"],
                                         {**RECORDED, "Compose project": "'rec-$X'"},
                                         ("Compose project",)),
        "dollar-in-the-image": ([*env_lines(RECORDED), "MONITORING_IMAGE_NAME=rec-$X"],
                                {**RECORDED, "Image": "rec-$X"}, ("Image",)),
        "tab-inside-a-name": ([*env_lines(RECORDED), "MONITORING\tCONTAINER=stale"], RECORDED, ()),
        "bare-name": ([*env_lines(RECORDED), "MONITORING_CONTAINER"], RECORDED, ()),
        "statement-after-a-quote": (["NOTE='x' MONITORING_CONTAINER=rec-container",
                                     *env_lines(RECORDED)[:1], *env_lines(RECORDED)[2:]],
                                    RECORDED, ()),
        "comment-after-a-quote": ([*env_lines(RECORDED),
                                   "NOTE='x' #MONITORING_CONTAINER=stale"], RECORDED, ()),
    }

    @pytest.mark.parametrize("case", list(ACCEPTED))
    def test_a_file_install_docker_sh_takes_is_read(self, host, case):
        host.model(PI4B)
        lines_, values, refused = self.ACCEPTED[case]
        before = recorded_env(host, env_body(lines_))
        TestEnvReadAsCompose._check(host, before, values, refused)

    @pytest.mark.parametrize("locale", [pytest.param(None, id="C"), *_locales()])
    @pytest.mark.parametrize("quote", ["'", '"'], ids=["single", "double"])
    def test_keep_keeps_loopback_in_the_note_example(self, host, quote, locale):
        # The NOTE quotes the old endpoints: they assign nothing, Keep passes
        # the deployment's loopback endpoints.
        if locale:
            _require_locale(locale)
            host.extra.update({"LC_ALL": locale, "LANG": locale})
        host.model(PI4B)
        before = recorded_env(host, env_body([
            ENV_COMMENT, *env_lines(RECORDED), f"NOTE={quote}moved to loopback; was:",
            "MONITORING_CONTROL_ADDR=0.0.0.0:9100", "MONITORING_DATA_ADDR=0.0.0.0:9101",
            *env_lines(STALE)[:3], quote]))
        TestEnvReadAsCompose._check(host, before, RECORDED, ())

    @pytest.mark.parametrize("last", ["after", ""], ids=["value", "empty"])
    def test_a_real_assignment_after_the_quote_is_taken(self, host, last):
        host.model(PI4B)
        before = recorded_env(host, env_body([
            *env_lines(RECORDED), "NOTE=\"", "MONITORING_CONTAINER=stale-container", '"',
            f"MONITORING_CONTAINER={last}"]))
        TestEnvReadAsCompose._check(host, before, {
            **RECORDED, "Container": "after" if last else DEFAULT_SETTINGS["Container"]}, ())

    def test_the_recorded_stack_inside_a_quote_is_none(self, host):
        # A CM4, nothing in place: the stack the file records (none), not the
        # one quoted in the NOTE (container, a new install's preselection).
        before = recorded_env(host, env_body([
            ENV_COMMENT, "MONITORING_PTP_STACK=none", "NOTE='",
            "MONITORING_PTP_STACK=container'"]))
        choices, default = probed_stacks(host, "docker", "ppk2")
        assert "none" in choices and "container" in choices
        assert default == "none"
        assert_nothing_changed(host, before)

    def test_a_newline_is_shown_as_lf_and_a_cr_raw(self, host):
        # Rule 7: the screen's line stays one line; the Keep box lists the same.
        host.model(PI4B)
        before = recorded_env(host, env_body([
            *env_lines(RECORDED), 'MONITORING_IMAGE_NAME="rec', 'image"',
            "MONITORING_CONTAINER=rec-container\r", "COMPOSE_PROJECT_NAME='rec\n\nproject'"]))
        values = {**RECORDED, "Image": '"rec<LF>image"', "Container": "rec-container\r",
                  "Compose project": "'rec<LF><LF>project'"}
        TestEnvReadAsCompose._check(host, before, values, ("Image", "Container", "Compose project"))

    def test_a_value_is_shown_cut_after_200_characters_a_backslash_named(self, host):
        # Rule 7: the first 200 characters (the raw value's), then "..." when
        # longer; a backslash as <backslash>, a newline as <LF>. 200 exactly: whole.
        host.model(PI4B)
        before = recorded_env(host, env_body([
            "MONITORING_IMAGE_NAME='" + "i" * 198 + "'",
            "MONITORING_CONTAINER='" + "c" * 199 + "'",
            "COMPOSE_PROJECT_NAME='" + "p" * 197 + "\\", "q'",
            "MONITORING_CONTROL_ADDR=127.0.0.1:9100\\",
            "MONITORING_DATA_ADDR=\\" + "d" * 300]))
        values = {"Image": "'" + "i" * 198 + "'",
                  "Container": "'" + "c" * 199 + "...",
                  "Compose project": "'" + "p" * 197 + "<backslash><LF>...",
                  "Control endpoint": "127.0.0.1:9100<backslash>",
                  "Data endpoint": "<backslash>" + "d" * 199 + "..."}
        TestEnvReadAsCompose._check(host, before, values, SETTING_LABELS)

    @pytest.mark.parametrize("locale", _locales())
    def test_a_value_is_cut_after_200_characters_in_a_utf8_locale(self, host, locale):
        # Characters, not bytes: an accented letter is one.
        _require_locale(locale)
        host.model(PI4B)
        host.extra.update({"LC_ALL": locale, "LANG": locale})
        before = recorded_env(host, env_body(["MONITORING_CONTAINER='" + E_ACUTE * 250 + "'"]))
        TestEnvReadAsCompose._check(host, before,
                                    {**DEFAULT_SETTINGS, "Container": "'" + E_ACUTE * 199 + "..."},
                                    ("Container",))

    def test_a_long_value_is_shown_cut_and_passed_whole(self, host):
        # Rule 7: the cut is the screen's only; a valid 250-character
        # container name, unmarked, reaches the installer whole on Keep.
        host.model(PI4B)
        long = "c" * 250
        before = recorded_env(host, env_body(env_lines({**RECORDED, "Container": long})))
        run = run_setup(host, [*TO_NAMES, no(), yes()])
        assert run.returncode == 0, run.stderr
        (shown,) = screens_named(run, "names")
        assert shown["text"] == names_text(host.docker_dir,
                                           {**RECORDED, "Container": "c" * 200 + "..."})
        assert printed_command(run.stdout) == (
            sorted(["DRIVERS=ppk2", *passed_settings(host.docker_dir,
                                                     {**RECORDED, "Container": long})]),
            ["bash", str(host.install_docker_sh), "--ptp", "none"])
        assert_nothing_changed(host, before)

    @staticmethod
    def _change_to(directories: list, endpoints: bool = True) -> list:
        """Change, the names kept, ``directories``' answers, then the endpoints kept."""
        return [yes(), text(DEFAULT_SETTINGS["Image"]), text(DEFAULT_SETTINGS["Container"]),
                text(DEFAULT_SETTINGS["Compose project"]), *directories,
                *([text(DEFAULT_SETTINGS["Control endpoint"]),
                   text(DEFAULT_SETTINGS["Data endpoint"])] if endpoints else [])]

    @pytest.mark.parametrize("other", ["absent", "valid-env", "env-a-directory"])
    @pytest.mark.parametrize("spelling", ["{}", "{}/", "{}//"], ids=["as-launched", "trailing-slash",
                                                                    "doubled-slash"])
    def test_change_refuses_the_launch_directory_and_takes_another(self, host, spelling, other):
        host.model(PI4B)
        lines_, line, reason = self.REFUSED["space-in-a-name"]
        before = recorded_env(host, env_body(lines_))
        same = spelling.format(host.docker_dir)
        directory = host.root / "srv" / "other"
        if other == "valid-env":
            recorded_deployment(host, directory=directory)
        elif other == "env-a-directory":
            (directory / ".env").mkdir(parents=True)
        run = run_setup(host, [*TO_NAMES, *self._change_to([text(same), text(str(directory))]),
                               no(),            # summary: Back, to the screen
                               no(), yes()])    # Keep, then Print
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "names", "input", "input", "input", "input", "msgbox",
                              "input", "input", "input", "summary", "names", "summary"]
        (box,) = screens_named(run, "msgbox")
        assert box["text"] == refused_dir_box(same, line, reason)
        assert [screen["init"] for screen in screens_named(run, "input")][3:5] == [
            str(host.docker_dir), same]
        shown = screens_named(run, "names")
        assert shown[0]["text"] == refused_names_text(host.docker_dir, line, reason)
        # The directory chosen ends the refusal; the settings stay the defaults
        # (another directory's .env is never read).
        assert shown[1]["text"] == names_text(directory, DEFAULT_SETTINGS)
        assert printed_command(run.stdout) == (
            sorted(["DRIVERS=ppk2", *passed_settings(directory, DEFAULT_SETTINGS)]),
            ["bash", str(host.install_docker_sh), "--ptp", "none"])
        assert_nothing_changed(host, before)

    @pytest.mark.parametrize("locale", _locales())
    def test_change_refuses_the_launch_directory_in_a_utf8_locale(self, host, locale):
        _require_locale(locale)
        host.extra.update({"LC_ALL": locale, "LANG": locale})
        host.model(PI4B)
        lines_, line, reason = self.REFUSED["ideographic-space-in-a-name"]
        before = recorded_env(host, env_body(lines_))
        directory = host.root / "srv" / "other"
        run = run_setup(host, [*TO_NAMES, *self._change_to([text(str(host.docker_dir)),
                                                             text(str(directory))]), yes()])
        assert run.returncode == 0, run.stderr
        (box,) = screens_named(run, "msgbox")
        assert box["text"] == refused_dir_box(str(host.docker_dir), line, reason)
        assert printed_command(run.stdout)[0] == sorted(
            ["DRIVERS=ppk2", *passed_settings(directory, DEFAULT_SETTINGS)])
        assert_nothing_changed(host, before)

    @pytest.mark.parametrize("case", ["unterminated-mid-file", "dollar-stack", "mixed-quotes"])
    def test_change_refuses_a_typed_directory_whose_env_is_refused(self, host, case):
        # The launch directory holds no .env: another directory's refused one
        # is refused all the same; a third accepted.
        host.model(PI4B)
        lines_, line, reason = self.REFUSED[case]
        refused = host.root / "srv" / "refused"
        refused_files = recorded_env(host, env_body(lines_), refused)
        directory = host.root / "srv" / "other"
        run = run_setup(host, [*TO_NAMES, *self._change_to([text(str(refused)),
                                                             text(str(directory))]), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "names", "input", "input", "input", "input", "msgbox",
                              "input", "input", "input", "summary"]
        (box,) = screens_named(run, "msgbox")
        assert box["text"] == refused_dir_box(str(refused), line, reason)
        assert screens_named(run, "names")[0]["text"] == names_text(host.docker_dir,
                                                                    DEFAULT_SETTINGS)
        assert printed_command(run.stdout)[0] == sorted(
            ["DRIVERS=ppk2", *passed_settings(directory, DEFAULT_SETTINGS)])
        assert_nothing_changed(host)
        assert {path.name: path.read_bytes() for path in refused.iterdir()} == refused_files

    @pytest.mark.parametrize("where", ["image", "directory"])
    def test_esc_under_change_keeps_the_refusal(self, host, where):
        # Esc on the first input, or on the directory's after its refusal: back
        # to the drivers, then the screen again with its line, Keep refused.
        host.model(PI4B)
        lines_, line, reason = self.REFUSED["dollar-container"]
        before = recorded_env(host, env_body(lines_))
        change = ([yes(), esc("inputbox")] if where == "image" else
                  self._change_to([text(str(host.docker_dir)), esc("inputbox")], endpoints=False))
        run = run_setup(host, [*TO_NAMES, *change, checklist("ppk2"), no(), *ABORT_FROM_NAMES])
        assert run.returncode == 1, run.stderr
        inputs = ["input"] if where == "image" else ["input"] * 4 + ["msgbox", "input"]
        assert names(run) == [*START_NAMES, "names", *inputs, "drivers", "names", "msgbox",
                              *ABORT_NAMES]
        shown = screens_named(run, "names")
        assert {screen["text"] for screen in shown} == {
            refused_names_text(host.docker_dir, line, reason)}
        assert screens_named(run, "msgbox")[-1]["text"] == refused_keep_box(host.docker_dir, line,
                                                                            reason)
        assert command_lines(run.stdout) == []
        assert_nothing_changed(host, before)

    @pytest.mark.parametrize("refused", [True, False], ids=["refused", "control"])
    def test_a_refused_file_preselects_nothing(self, host, refused):
        # A CM4 with the MV2: the recorded stack (none) and port (the second
        # link) preselected only from a file install-docker.sh takes. A Change
        # to another directory gets past the screen in both runs.
        toml = host.toml()
        host.serial(LINK_1, "ttyUSB0")
        host.serial(LINK_2, "ttyUSB1")
        before = recorded_deployment(host, extra=(f"ADECWATTS_PORT={host.port(LINK_2)}",
                                                  *(["A B=1"] if refused else [])))
        directory = host.root / "srv" / "other"
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2", "adecwatts"),
                               enter_menu(), *self._change_to([text(str(directory))]),
                               menu("existing"), text(str(toml)), enter_menu(), yes()])
        assert run.returncode == 0, run.stderr
        (ptp,) = screens_named(run, "ptp")
        (port,) = screens_named(run, "mv2_port")
        stack, link = ("container", LINK_1) if refused else ("none", LINK_2)
        assert (highlighted(ptp), highlighted(port)) == (stack, link)
        env, cmd = printed_command(run.stdout)
        assert cmd == ["bash", str(host.install_docker_sh), "--ptp", stack]
        assert f"ADECWATTS_PORT={host.port(link)}" in env
        assert_nothing_changed(host, before)


def pasted_words(text: str) -> list[str]:
    """``text`` pasted into bash as a command's arguments: the words it gets."""
    result = subprocess.run(["bash", "-c", f'printf "%s\\0" {text}'], capture_output=True,
                            text=True, timeout=TIMEOUT, check=True)
    return result.stdout.split("\0")[:-1]


class TestPasteableLastScreen:
    """ADR 0019 amendment 4, commit 7: the last screen's command-like hints paste as
    they read: ``docker compose -p <project> ps`` (no compose file), ``docker logs -f``
    and the bare-metal ``--driver-config <toml>`` with each value printf %q, the
    bare-metal lines ending with the path (no period); the descriptive lines kept."""

    DOCKER = {"TARGET": "docker", "DRIVERS": "ppk2", "BOARD": "pi4", "PTP_STACK": "none",
              "DOCKER_DIR": "/srv/mon-test"}

    @pytest.mark.parametrize(("project", "container"), [
        ("monitoring", "monitoring-service"), ("mon-project", "mon-test"),
        ("my project", "my container"), ("p$x", "c'x")])
    def test_docker_check_and_log_lines(self, project, container):
        steps = next_steps(**self.DOCKER, PROJECT_NAME=project, CONTAINER_NAME=container)
        q_project, q_container = printf_q([project, container])
        assert steps[:2] == [f"Check it:  docker compose -p {q_project} ps",
                             f"Logs:      docker logs -f {q_container}"]
        assert pasted_words(steps[0].removeprefix("Check it:  ")) == [
            "docker", "compose", "-p", project, "ps"]
        assert pasted_words(steps[1].removeprefix("Logs:      ")) == [
            "docker", "logs", "-f", container]
        assert not [line for line in steps if "docker-compose.yml" in line], steps

    @pytest.mark.parametrize("container", ["monitoring-service", "my container"])
    def test_the_ptp_container_s_log_line(self, container):
        steps = next_steps(**{**self.DOCKER, "PTP_STACK": "ptp-container"},
                           PROJECT_NAME="monitoring", CONTAINER_NAME=container)
        (line,) = [line for line in steps if line.startswith("PTP:")]
        assert line == f"PTP:       docker logs -f {printf_q([container + '-ptp'])[0]}"
        assert pasted_words(line.removeprefix("PTP:       ")) == [
            "docker", "logs", "-f", f"{container}-ptp"]

    @pytest.mark.parametrize("toml", ["/srv/my mv2/bench.toml", "/srv/plain/bench.toml",
                                      "/srv/a'b/c$d.toml"])
    def test_bare_metal_lines_with_the_tcp_unit(self, toml):
        answers = {"TARGET": "bare-metal", "PTP_STACK": "host", "BOARD": "cm4",
                   "TCP_SERVICE": "1", "DRIVERS": "adecwatts,mcp39f", "MV2_CONFIG": toml,
                   "MCP39F_CONFIG": toml.replace("bench", "meter")}
        steps = next_steps(**answers)
        quoted = printf_q([toml, answers["MCP39F_CONFIG"]])
        assert record_lines("\n".join(steps)) == [
            f"Adecwatts: the service reads {toml} (MONITORING_ADECWATTS_CONFIG in "
            "/etc/default/monitoring-service); CLI runs take: --driver adecwatts "
            f"--driver-config {quoted[0]}",
            f"MCP39F:    the service reads {answers['MCP39F_CONFIG']} (MONITORING_MCP39F_CONFIG in "
            "/etc/default/monitoring-service); CLI runs take: --driver mcp39f "
            f"--driver-config {quoted[1]}"]
        for line, driver, path in zip(record_lines("\n".join(steps)), ("adecwatts", "mcp39f"),
                                      (toml, answers["MCP39F_CONFIG"]), strict=True):
            assert pasted_words(line.split("CLI runs take: ", 1)[1]) == [
                "--driver", driver, "--driver-config", path]

    def test_a_real_docker_run_s_last_screen(self, host):
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"),
                               menu("ptp-container"), yes(), text("mon-image"), text("mon-test"),
                               text("mon-project"), text("/srv/mon-test"), text("127.0.0.1:9100"),
                               text("127.0.0.1:9101"), yes()], as_root=True)
        assert run.returncode == 0, run.stderr
        last = run.screens[-1]["text"].split("\n")
        assert [line for line in last if line.startswith(("Check it:", "Logs:", "PTP:"))] == [
            "Check it:  docker compose -p mon-project ps", "Logs:      docker logs -f mon-test",
            "PTP:       docker logs -f mon-test-ptp"]


class TestDataEndpointPrefill:
    """ADR 0019 amendment 4, commit 7: the data endpoint's initial value follows the
    control IP with the current data port while the data endpoint is valid; when it
    is refused, the port is 9001: after the control IP when the data IP follows it,
    after its own host when that host is independent. A Pi 4B, a .env in place."""

    @pytest.mark.parametrize(("control", "data", "expected", "refused"), [
        # Following the control IP (same recorded host).
        ("127.0.0.1:9100", "127.0.0.1:9101", "192.0.2.5:9101", False),
        ("127.0.0.1:9100", "127.0.0.1:node", "192.0.2.5:9001", True),
        ("127.0.0.1:9100", "127.0.0.1:0", "192.0.2.5:9001", True),
        # Independent (the hosts differ): its own host kept.
        ("0.0.0.0:9000", "node:node", "node:9001", True),
        ("0.0.0.0:9000", "node:99999999999999999999", "node:9001", True),
        ("0.0.0.0:9000", "10.0.0.7:9555", "10.0.0.7:9555", False),
    ], ids=["valid-follows", "refused-follows", "zero-follows", "refused-independent",
            "oversized-independent", "valid-independent"])
    def test_under_change(self, host, control, data, expected, refused):
        host.model(PI4B)
        values = {**RECORDED, "Control endpoint": control, "Data endpoint": data}
        before = recorded_deployment(host, values)
        run = run_setup(host, [*TO_NAMES, yes(), text("rec-image"), text("rec-container"),
                               text("rec-project"), text(str(host.docker_dir)),
                               text("192.0.2.5:9200"), text("192.0.2.5:9201"), yes()])
        assert run.returncode == 0, run.stderr
        assert screens_named(run, "names")[0]["text"] == names_text(
            host.docker_dir, values, ("Data endpoint",) if refused else ())
        inits = [screen["init"] for screen in screens_named(run, "input")]
        assert inits[4:] == [control, expected]
        assert_nothing_changed(host, before)

    @pytest.mark.parametrize(("data", "expected"), [
        ("127.0.0.1:node", "127.0.0.1:9001"), ("node:node", "node:9001"),
        ("127.0.0.1:9101", "127.0.0.1:9101")])
    def test_the_bare_metal_tcp_unit(self, host, data, expected):
        # The recorded endpoints prefill the TCP unit's; the control taken as
        # shown, then the data prefill.
        host.model(PI4B)
        before = recorded_deployment(host, {**RECORDED, "Data endpoint": data})
        run = run_setup(host, [yes(), yes(), menu("bare-metal"), checklist("ppk2"), yes(),
                               text("127.0.0.1:9100"), text("127.0.0.1:9101"), yes()])
        assert run.returncode == 0, run.stderr
        assert [screen["init"] for screen in screens_named(run, "input")] == [
            "127.0.0.1:9100", expected]
        assert_nothing_changed(host, before)


# ADR 0019 amendment 4, commit 8 (setup.sh mirror of install.sh's refusals).
BLANK_END_REFUSAL = ("{}: a path ending with a space or a tab cannot go into "
                     "/etc/default/monitoring-service, which the TCP unit reads.")
INSIDE_REFUSAL = "{}: inside {}, which the archive install replaces: keep the TOML outside it."
# Per records driver: its TOML writer, its screens' names, its service variable.
TOML_DRIVERS = {
    "adecwatts": (lambda host, name: host.toml(name), "mv2_action", "mv2_config",
                  "MONITORING_ADECWATTS_CONFIG"),
    "mcp39f": (lambda host, name: mcp_toml(host, name), "mcp39f_action", "mcp39f_config",
               "MONITORING_MCP39F_CONFIG"),
}


class TestTomlTheUnitWouldLose:
    """ADR 0019 amendment 4, commit 8: on bare metal with the TCP unit, each records
    driver's TOML screen refuses a path ending with a space or a tab (systemd strips
    it from the unit's EnvironmentFile) and, with --archive, a TOML reached through
    the wizard's INSTALL_DIR (the archive install replaces the tree; amendment 5,
    C15: install.sh's walk, whose further cases are TestTomlReachedThroughTheTree's);
    each by its exact box, OK or Esc going back to the input. Without --archive
    inside is accepted; on Docker neither applies. A Pi 4B."""

    @staticmethod
    def _run(host: Host, driver: str, bad: str, good: Path, *args: str, target="bare-metal",
             refused: str | None = None):
        write, action, config, _ = TOML_DRIVERS[driver]
        docker = target == "docker"
        port = []
        if docker:
            port = [menu(LINK_1)] if driver == "adecwatts" else [menu(MCP_1)]
            if driver == "adecwatts":
                host.serial(LINK_1, target="/dev/null")
            else:
                mcp_port(host, MCP_1, target="/dev/zero")
        answers = [*to_mv2(target, driver), menu("existing"), text(bad),
                   *([text(str(good))] if refused else []), *port, yes()]
        run = run_setup(host, answers, "--dry-run", *args)
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES[target], action, config,
                              *(["msgbox", config] if refused else []),
                              *([f"{driver.replace('adecwatts', 'mv2')}_port"] if docker else []),
                              "summary"]
        if refused:
            (box,) = screens_named(run, "msgbox")
            assert box["text"] == refused
            assert screens_named(run, config)[1]["init"] == bad
        return run

    @pytest.mark.parametrize("msgbox", ["0", "255"], ids=["ok", "esc"])
    @pytest.mark.parametrize("end", [" ", "\t", " \t"], ids=["space", "tab", "both"])
    @pytest.mark.parametrize("driver", list(TOML_DRIVERS))
    def test_a_path_ending_with_a_blank_is_refused(self, host, driver, end, msgbox):
        host.model(PI4B)
        host.extra["STUB_MSGBOX_STATUS"] = msgbox
        write = TOML_DRIVERS[driver][0]
        bad, good = write(host, f"meter.toml{end}"), write(host, "good.toml")
        run = self._run(host, driver, str(bad), good, refused=BLANK_END_REFUSAL.format(bad))
        env, _ = printed_command(run.stdout)
        assert f"{TOML_DRIVERS[driver][3]}={good}" in env
        assert_nothing_changed(host)

    @pytest.mark.parametrize("locale", [pytest.param(None, id="C"), *_locales()])
    @pytest.mark.parametrize("driver", list(TOML_DRIVERS))
    def test_an_em_space_at_the_end_is_no_blank(self, host, driver, locale):
        # Exactly space or tab: a name ending with U+2003 is taken, in every
        # locale (a UTF-8 one's [[:blank:]] and [[:space:]] hold U+2003).
        if locale:
            _require_locale(locale)
            host.extra.update({"LC_ALL": locale, "LANG": locale})
        host.model(PI4B)
        write = TOML_DRIVERS[driver][0]
        toml = write(host, f"meter.toml{EM_SPACE}")
        run = self._run(host, driver, str(toml), toml)
        env, _ = printed_command(run.stdout)
        assert f"{TOML_DRIVERS[driver][3]}={toml}" in env
        assert_nothing_changed(host)

    @pytest.mark.parametrize("driver", list(TOML_DRIVERS))
    def test_docker_takes_a_path_ending_with_a_blank(self, host, driver):
        host.model(PI4B)
        toml = TOML_DRIVERS[driver][0](host, "meter.toml ")
        run = self._run(host, driver, str(toml), toml, target="docker")
        env, _ = printed_command(run.stdout)
        key = "ADECWATTS_CONFIG" if driver == "adecwatts" else "MCP39F_CONFIG"
        assert f"{key}={toml}" in env
        assert_nothing_changed(host)

    @staticmethod
    def _inside(host: Host, driver: str, kind: str) -> tuple[str, bool]:
        """A TOML value of ``kind``, and whether reaching it goes through INSTALL_DIR (C15)."""
        write = TOML_DRIVERS[driver][0]
        install = host.install_dir
        install.mkdir(parents=True, exist_ok=True)
        if kind == "inside":
            return str(write(host, "opt/monitoring/meter.toml")), True
        if kind == "venv":
            return str(write(host, "opt/monitoring/.venv/etc/meter.toml")), True
        if kind == "bin":
            return str(write(host, "opt/monitoring/bin/meter.toml")), True
        if kind == "link-to-inside":
            target = write(host, "opt/monitoring/meter.toml")
            (host.root / "elsewhere.toml").symlink_to(target)
            return str(host.root / "elsewhere.toml"), True
        if kind == "link-inside-to-outside":
            target = write(host, "keep/meter.toml")
            (install / "meter.toml").symlink_to(target)
            return str(install / "meter.toml"), True
        if kind == "dots-into-it":
            write(host, "opt/monitoring/meter.toml")
            return str(host.root / "keep" / ".." / "opt" / "monitoring" / "meter.toml"), True
        # A link in the tree pointing outside, named through '..' or through a
        # linked directory: the walk meets the tree, the link goes with it.
        if kind == "dots-to-a-link-inside":
            (install / "meter.toml").symlink_to(write(host, "keep/meter.toml"))
            return str(host.root / "keep" / ".." / "opt" / "monitoring" / "meter.toml"), True
        if kind == "linked-dir-to-a-link-inside":
            (install / "meter.toml").symlink_to(write(host, "keep/meter.toml"))
            (host.root / "alias").symlink_to(install, target_is_directory=True)
            return str(host.root / "alias" / "meter.toml"), True
        if kind == "outside":
            return str(write(host, "keep/meter.toml")), False
        assert kind == "sibling-prefix"
        # /opt/monitoring-other is not inside /opt/monitoring.
        return str(write(host, "opt/monitoring-other/meter.toml")), False

    KINDS = ["inside", "venv", "bin", "link-to-inside", "link-inside-to-outside", "dots-into-it",
             "dots-to-a-link-inside", "linked-dir-to-a-link-inside", "outside", "sibling-prefix"]

    @pytest.mark.parametrize("kind", KINDS)
    @pytest.mark.parametrize("driver", list(TOML_DRIVERS))
    def test_with_an_archive_a_toml_inside_the_install_dir_is_refused(self, host, driver, kind):
        host.model(PI4B)
        (host.root / "keep").mkdir(exist_ok=True)
        value, inside = self._inside(host, driver, kind)
        good = TOML_DRIVERS[driver][0](host, "keep/good.toml")
        refusal = INSIDE_REFUSAL.format(value, host.install_dir) if inside else None
        run = self._run(host, driver, value, good, "--archive", "/srv/m.tar.gz", refused=refusal)
        env, _ = printed_command(run.stdout)
        taken = good if inside else value
        assert f"{TOML_DRIVERS[driver][3]}={taken}" in env

    @pytest.mark.parametrize("driver", list(TOML_DRIVERS))
    def test_an_install_dir_reached_through_a_link_is_resolved(self, host, driver):
        # INSTALL_DIR a link to the real tree: a TOML given by its real path
        # is inside it all the same.
        host.model(PI4B)
        real = host.root / "real-monitoring"
        real.mkdir()
        host.install_dir = host.root / "opt" / "monitoring-link"
        host.install_dir.parent.mkdir(parents=True, exist_ok=True)
        host.install_dir.symlink_to(real, target_is_directory=True)
        write = TOML_DRIVERS[driver][0]
        value = str(write(host, "real-monitoring/meter.toml"))
        good = write(host, "good.toml")
        self._run(host, driver, value, good, "--archive", "/srv/m.tar.gz",
                  refused=INSIDE_REFUSAL.format(value, host.install_dir))

    @pytest.mark.parametrize("kind", ["inside", "link-inside-to-outside"])
    @pytest.mark.parametrize("driver", list(TOML_DRIVERS))
    def test_without_an_archive_inside_is_taken(self, host, driver, kind):
        host.model(PI4B)
        (host.root / "keep").mkdir(exist_ok=True)
        value, _ = self._inside(host, driver, kind)
        run = self._run(host, driver, value, Path(value))
        env, _ = printed_command(run.stdout)
        assert f"{TOML_DRIVERS[driver][3]}={value}" in env

    @pytest.mark.parametrize("driver", list(TOML_DRIVERS))
    def test_docker_with_an_archive_takes_a_toml_inside(self, host, driver):
        host.model(PI4B)
        value, _ = self._inside(host, driver, "inside")
        run = self._run(host, driver, value, Path(value), "--archive", "/srv/m.tar.gz",
                        target="docker")
        env, _ = printed_command(run.stdout)
        key = "ADECWATTS_CONFIG" if driver == "adecwatts" else "MCP39F_CONFIG"
        assert f"{key}={value}" in env


# ADR 0019 amendment 5, C15 (E7): install.sh's own refusal of a TOML reached
# through the install tree (resolve_records_config): the variable, the value it
# got, INSTALL_DIR.
INSTALL_SH_THROUGH = ("[ERROR] {}={} is inside {}, which the archive install replaces: keep the "
                      "TOML outside it.\n")
ARCHIVE_ARGS = ("--archive", "/srv/m.tar.gz")


def lstat_snapshot(root: Path, names: tuple[str, ...]) -> dict[str, tuple]:
    """Every entry under ``root``'s ``names``, links never followed: its lstat (mode,
    inode, size, mtime), a link's target, a file's bytes."""
    found = {}
    for name in names:
        top = root / name
        if not os.path.lexists(top):
            continue
        entries = [top]
        if top.is_dir() and not top.is_symlink():
            for directory, dirs, files in os.walk(top):
                entries += [Path(directory) / entry for entry in (*dirs, *files)]
        for entry in entries:
            info = os.lstat(entry)
            content = (os.readlink(entry) if entry.is_symlink()
                       else entry.read_bytes() if entry.is_file() else None)
            found[str(entry.relative_to(root))] = (info.st_mode, info.st_ino, info.st_size,
                                                   info.st_mtime_ns, content)
    return found


class TestTomlReachedThroughTheTree:
    """ADR 0019 amendment 5, C15 (E7): with --archive, on bare metal with the TCP
    unit, each records driver's TOML screen refuses a path whose walk from /
    meets INSTALL_DIR at any step (each link followed one hop at a time, its
    target absolute or relative, chains; '..' a step; a relative value from the
    working directory as PWD names it), by INSIDE_REFUSAL naming the value as
    typed; OK or Esc go back to the same screen, which takes a good TOML; the
    links and files stay as they were. install.sh refuses exactly these values,
    with its own message. Without --archive (or on Docker) they are taken, as
    given. A Pi 4B."""

    # What the cases make under the host's root.
    FIXTURE = ("keep", "opt", "real-monitoring", "real-monitoring-old", "l", "l1", "l2", "work",
               "a\n")

    @staticmethod
    def _case(host: Host, driver: str, kind: str) -> tuple[str, bool, Path | None]:
        """The value typed for ``kind``, whether the rule refuses it, and the (symlinked)
        working directory the wizard starts in (None: the host's root)."""
        write = TOML_DRIVERS[driver][0]
        root, install = host.root, host.install_dir
        install.mkdir(parents=True, exist_ok=True)
        (root / "keep").mkdir(exist_ok=True)
        if kind == "tree-link-out":
            # /opt/monitoring/cal -> /srv/cal: the archive install deletes cal.
            write(host, "keep/cal/meter.toml")
            (install / "cal").symlink_to(root / "keep" / "cal", target_is_directory=True)
            return f"{install}/cal/meter.toml", True, None
        if kind == "tree-link-out-relative":
            write(host, "keep/cal/meter.toml")
            (install / "cal").symlink_to("../../keep/cal", target_is_directory=True)
            return f"{install}/cal/meter.toml", True, None
        if kind == "intermediate-tree-link":
            # /opt/monitoring/a -> /srv/a, TOML /opt/monitoring/a/b/m.toml.
            write(host, "keep/a/b/meter.toml")
            (install / "a").symlink_to(root / "keep" / "a", target_is_directory=True)
            return f"{install}/a/b/meter.toml", True, None
        if kind == "outside-link-in-and-out":
            # /srv/l -> /opt/monitoring/x, /opt/monitoring/x -> /srv/real.
            write(host, "keep/real/meter.toml")
            (install / "x").symlink_to(root / "keep" / "real", target_is_directory=True)
            (root / "l").symlink_to(install / "x", target_is_directory=True)
            return f"{root}/l/meter.toml", True, None
        if kind == "relative-chain-in-and-out":
            # l1 -> l2 -> opt/monitoring/x -> ../../keep/real, every target relative.
            write(host, "keep/real/meter.toml")
            (install / "x").symlink_to("../../keep/real", target_is_directory=True)
            (root / "l2").symlink_to("opt/monitoring/x", target_is_directory=True)
            (root / "l1").symlink_to("l2", target_is_directory=True)
            return f"{root}/l1/meter.toml", True, None
        if kind == "link-target-through-the-tree":
            # The target itself steps through the tree on its way out.
            write(host, "keep/real/meter.toml")
            (root / "l").symlink_to("opt/monitoring/../../keep/real", target_is_directory=True)
            return f"{root}/l/meter.toml", True, None
        if kind == "link-target-ending-with-a-newline":
            # l -> "a<newline>", a link into the tree: the newline is a byte of
            # the target (dropping it names a missing "a").
            write(host, "keep/real/meter.toml")
            (install / "x").symlink_to(root / "keep" / "real", target_is_directory=True)
            (root / "a\n").symlink_to(install / "x", target_is_directory=True)
            (root / "l").symlink_to("a\n", target_is_directory=True)
            return f"{root}/l/meter.toml", True, None
        if kind == "link-target-holding-a-newline":
            # l -> "a<newline>/../opt/monitoring/x": the walk goes on past the
            # newline, into the tree.
            write(host, "keep/real/meter.toml")
            (install / "x").symlink_to(root / "keep" / "real", target_is_directory=True)
            (root / "a\n").mkdir()
            (root / "l").symlink_to("a\n/../opt/monitoring/x", target_is_directory=True)
            return f"{root}/l/meter.toml", True, None
        if kind == "dots-through-the-tree":
            # <INSTALL_DIR>/../x.toml.
            write(host, "keep/meter.toml")
            return f"{install}/../../keep/meter.toml", True, None
        if kind == "dots-through-a-subdirectory":
            # Through <INSTALL_DIR>/sub/..: the archive may drop sub.
            write(host, "keep/meter.toml")
            (install / "sub").mkdir()
            return f"{install}/sub/../../../keep/meter.toml", True, None
        if kind == "linked-working-directory":
            # A relative name from a working directory reached through the tree.
            write(host, "keep/cal/meter.toml")
            (install / "cal").symlink_to(root / "keep" / "cal", target_is_directory=True)
            (root / "work").symlink_to(install / "cal", target_is_directory=True)
            return "meter.toml", True, root / "work"
        if kind == "outside-to-outside":
            write(host, "keep/real/meter.toml")
            (root / "l").symlink_to(root / "keep" / "real", target_is_directory=True)
            return f"{root}/l/meter.toml", False, None
        if kind == "outside-relative-chain":
            write(host, "keep/real/meter.toml")
            (root / "l2").symlink_to("keep/real", target_is_directory=True)
            (root / "l1").symlink_to("l2", target_is_directory=True)
            return f"{root}/l1/meter.toml", False, None
        if kind == "tree-old":
            # /opt/monitoring-old/m.toml: on no component boundary of the tree.
            return str(write(host, "opt/monitoring-old/meter.toml")), False, None
        if kind == "link-to-tree-old":
            write(host, "opt/monitoring-old/meter.toml")
            (root / "l").symlink_to("opt/monitoring-old", target_is_directory=True)
            return f"{root}/l/meter.toml", False, None
        if kind == "dot-steps-into-the-tree":
            # '.' is no step: <root>/./opt/./monitoring/./cal is the tree's cal.
            write(host, "keep/cal/meter.toml")
            (install / "cal").symlink_to(root / "keep" / "cal", target_is_directory=True)
            return f"{root}/./opt/./monitoring/./cal/meter.toml", True, None
        if kind == "dot-steps-in-a-link-target":
            # l -> ./opt/./monitoring/x, x -> <root>/keep/real.
            write(host, "keep/real/meter.toml")
            (install / "x").symlink_to(root / "keep" / "real", target_is_directory=True)
            (root / "l").symlink_to("./opt/./monitoring/x", target_is_directory=True)
            return f"{root}/l/meter.toml", True, None
        if kind == "dots-after-a-link-into-the-tree":
            # l -> <root>/opt/other: l/.. is opt (the link's target's parent, not
            # the root), so l/../monitoring/../../keep steps through the tree.
            write(host, "keep/meter.toml")
            (root / "opt" / "other").mkdir()
            (root / "l").symlink_to(root / "opt" / "other", target_is_directory=True)
            return f"{root}/l/../monitoring/../../keep/meter.toml", True, None
        if kind == "dots-after-a-link-out-of-opt":
            # opt/lnk -> <root>/keep/sub: opt/lnk/../monitoring is keep/monitoring,
            # not the tree.
            write(host, "keep/monitoring/meter.toml")
            (root / "keep" / "sub").mkdir()
            (root / "opt" / "lnk").symlink_to(root / "keep" / "sub", target_is_directory=True)
            return f"{root}/opt/lnk/../monitoring/meter.toml", False, None
        if kind == "dots-outside":
            write(host, "keep/meter.toml")
            (root / "keep" / "sub").mkdir()
            return f"{root}/keep/sub/../meter.toml", False, None
        assert kind == "linked-working-directory-outside"
        write(host, "keep/cal/meter.toml")
        (root / "work").symlink_to(root / "keep" / "cal", target_is_directory=True)
        return "meter.toml", False, root / "work"

    REFUSED = ["tree-link-out", "tree-link-out-relative", "intermediate-tree-link",
               "outside-link-in-and-out", "relative-chain-in-and-out",
               "link-target-through-the-tree", "link-target-ending-with-a-newline",
               "link-target-holding-a-newline", "dots-through-the-tree",
               "dots-through-a-subdirectory", "linked-working-directory",
               "dot-steps-into-the-tree", "dot-steps-in-a-link-target",
               "dots-after-a-link-into-the-tree"]
    TAKEN = ["outside-to-outside", "outside-relative-chain", "tree-old", "link-to-tree-old",
             "dots-outside", "linked-working-directory-outside", "dots-after-a-link-out-of-opt"]

    @staticmethod
    def _linked_case(host: Host, driver: str, kind: str) -> tuple[str, bool]:
        """INSTALL_DIR itself a link (opt/monitoring-link -> real-monitoring, whose cal
        leads out): the value typed for ``kind``, and whether the rule refuses it."""
        write = TOML_DRIVERS[driver][0]
        root = host.root
        real = root / "real-monitoring"
        real.mkdir()
        host.install_dir = root / "opt" / "monitoring-link"
        host.install_dir.parent.mkdir(parents=True)
        host.install_dir.symlink_to(real, target_is_directory=True)
        write(host, "keep/cal/meter.toml")
        (real / "cal").symlink_to(root / "keep" / "cal", target_is_directory=True)
        if kind == "through-its-name":
            return f"{host.install_dir}/cal/meter.toml", True
        if kind == "through-its-real-path":
            return f"{real}/cal/meter.toml", True
        if kind == "through-a-link-to-it":
            (root / "l").symlink_to("opt/monitoring-link", target_is_directory=True)
            return f"{root}/l/cal/meter.toml", True
        if kind == "real-path-old":
            return str(write(host, "real-monitoring-old/meter.toml")), False
        assert kind == "outside"
        return f"{root}/keep/cal/meter.toml", False

    LINKED = ["through-its-name", "through-its-real-path", "through-a-link-to-it",
              "real-path-old", "outside"]

    @staticmethod
    def _absolute(value: str, cwd: Path | None) -> str:
        """The value as the wizard passes it: a relative one after PWD, spelling kept."""
        return value if value.startswith("/") else f"{cwd}/{value}"

    @staticmethod
    def _run(host: Host, driver: str, value: str, good: Path, refused: bool, *args: str,
             cwd: Path | None = None) -> Run:
        """``value`` typed on ``driver``'s bare-metal TOML screen, started in ``cwd`` (PWD
        passed as named); refused: the exact box, the same screen again holding it,
        then ``good``. Every screen checked."""
        _, action, config, _ = TOML_DRIVERS[driver]
        if cwd is not None:
            host.extra["PWD"] = str(cwd)
        run = run_setup(host, [*to_mv2("bare-metal", driver), menu("existing"), text(value),
                               *([text(str(good))] if refused else []), yes()],
                        "--dry-run", *args, cwd=cwd)
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["bare-metal"], action, config,
                              *(["msgbox", config] if refused else []), "summary"]
        boxes = [screen["text"] for screen in screens_named(run, "msgbox")]
        assert boxes == ([INSIDE_REFUSAL.format(value, host.install_dir)] if refused else [])
        if refused:
            assert screens_named(run, config)[1]["init"] == value
        return run

    @staticmethod
    def _install_sh(host: Host, driver: str, value: str,
                    archive: bool = True) -> subprocess.CompletedProcess:
        """install.sh's resolve_records_config on ``value``, with an archive (unless
        ``archive`` is false), the TCP unit and ``driver``, INSTALL_DIR the host's;
        ``accepted`` printed if it passes."""
        script = "\n".join([f"source {shlex.quote(INSTALL_SH)}",
                            f"INSTALL_DIR={shlex.quote(str(host.install_dir))}",
                            "ARCHIVE=/srv/m.tar.gz" if archive else "ARCHIVE=",
                            f"resolve_records_config {driver}",
                            'echo "accepted"'])
        return subprocess.run(
            ["bash", "-c", script, "install.sh"],
            env={"PATH": os.environ["PATH"], "DRIVERS": driver, "TCP_SERVICE": "1",
                 TOML_DRIVERS[driver][3]: value},
            cwd=host.root, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            check=False, timeout=TIMEOUT)

    @classmethod
    def _assert_install_sh(cls, host: Host, driver: str, value: str, refused: bool) -> None:
        result = cls._install_sh(host, driver, value)
        if refused:
            assert (result.returncode, result.stdout, result.stderr) == (
                1, "", INSTALL_SH_THROUGH.format(TOML_DRIVERS[driver][3], value,
                                                 host.install_dir))
        else:
            assert (result.returncode, result.stdout, result.stderr) == (0, "accepted\n", "")

    # One whole wizard run per decision: the walk's other forms are
    # test_replaced_by_archive_is_install_sh_s_walk's and test_install_sh.py's.
    @pytest.mark.parametrize("kind", ["tree-link-out", "relative-chain-in-and-out",
                                      "linked-working-directory", "tree-old"])
    @pytest.mark.parametrize("driver", list(TOML_DRIVERS))
    def test_with_an_archive_the_walk_decides(self, host, driver, kind):
        host.model(PI4B)
        if kind == "tree-link-out":     # the box left with Esc, the others with OK
            host.extra["STUB_MSGBOX_STATUS"] = "255"
        value, refused, cwd = self._case(host, driver, kind)
        good = TOML_DRIVERS[driver][0](host, "keep/good.toml")
        before = lstat_snapshot(host.root, self.FIXTURE)
        run = self._run(host, driver, value, good, refused, *ARCHIVE_ARGS, cwd=cwd)
        env, _ = printed_command(run.stdout)
        taken = str(good) if refused else self._absolute(value, cwd)
        assert f"{TOML_DRIVERS[driver][3]}={taken}" in env
        # The links, the TOML and the tree as they were; no installer ran.
        assert lstat_snapshot(host.root, self.FIXTURE) == before
        assert not host.record.exists()
        # install.sh, given the path the wizard would pass, decides alike.
        self._assert_install_sh(host, driver, self._absolute(value, cwd), refused)

    @pytest.mark.parametrize("kind", LINKED)
    @pytest.mark.parametrize("driver", list(TOML_DRIVERS))
    def test_an_install_dir_that_is_a_link(self, host, driver, kind):
        # The box names INSTALL_DIR as the wizard got it (the link).
        host.model(PI4B)
        value, refused = self._linked_case(host, driver, kind)
        good = TOML_DRIVERS[driver][0](host, "keep/good.toml")
        before = lstat_snapshot(host.root, self.FIXTURE)
        run = self._run(host, driver, value, good, refused, *ARCHIVE_ARGS)
        env, _ = printed_command(run.stdout)
        assert f"{TOML_DRIVERS[driver][3]}={good if refused else value}" in env
        assert lstat_snapshot(host.root, self.FIXTURE) == before
        self._assert_install_sh(host, driver, value, refused)

    @pytest.mark.parametrize("missing", ["install-dir", "its-parent"])
    @pytest.mark.parametrize("driver", list(TOML_DRIVERS))
    def test_a_first_install_takes_an_outside_toml(self, host, driver, missing):
        # An archive's first install: no INSTALL_DIR yet (nor, for its-parent,
        # its parent directory). A TOML outside it, here through an outside link,
        # is taken; install.sh takes it too; the tree is not created.
        host.model(PI4B)
        if missing == "install-dir":
            host.install_dir.parent.mkdir(parents=True)
        TOML_DRIVERS[driver][0](host, "keep/real/meter.toml")
        (host.root / "l").symlink_to("keep/real", target_is_directory=True)
        value = f"{host.root}/l/meter.toml"
        run = self._run(host, driver, value, Path(value), False, *ARCHIVE_ARGS)
        env, _ = printed_command(run.stdout)
        assert f"{TOML_DRIVERS[driver][3]}={value}" in env
        self._assert_install_sh(host, driver, value, False)
        assert not os.path.lexists(host.install_dir)
        assert os.path.lexists(host.install_dir.parent) == (missing == "install-dir")

    @pytest.mark.parametrize("driver", list(TOML_DRIVERS))
    def test_without_an_archive_it_is_taken_as_given(self, host, driver):
        host.model(PI4B)
        value, _, _ = self._case(host, driver, "tree-link-out")
        run = self._run(host, driver, value, Path(value), False)
        env, _ = printed_command(run.stdout)
        assert f"{TOML_DRIVERS[driver][3]}={value}" in env
        # install.sh without an archive takes it too.
        result = self._install_sh(host, driver, value, archive=False)
        assert (result.returncode, result.stdout, result.stderr) == (0, "accepted\n", "")

    @pytest.mark.parametrize("driver", list(TOML_DRIVERS))
    def test_docker_with_an_archive_takes_a_toml_through_a_tree_link(self, host, driver):
        host.model(PI4B)
        value, _, _ = self._case(host, driver, "tree-link-out")
        run = TestTomlTheUnitWouldLose._run(host, driver, value, Path(value), *ARCHIVE_ARGS,
                                            target="docker")
        env, _ = printed_command(run.stdout)
        key = "ADECWATTS_CONFIG" if driver == "adecwatts" else "MCP39F_CONFIG"
        assert f"{key}={value}" in env

    @pytest.mark.parametrize("back", [cancel("inputbox"), esc("inputbox")], ids=["cancel", "esc"])
    @pytest.mark.parametrize("driver", list(TOML_DRIVERS))
    def test_cancel_or_esc_after_a_refusal_keeps_the_earlier_answers(self, host, driver, back):
        # A good TOML answered, Back from the summary to it, a refused one, then
        # Cancel or Esc: the service step again holds its endpoints, the TOML
        # screen the good TOML (not the refused one), which the command keeps.
        host.model(PI4B)
        _, action, config, var = TOML_DRIVERS[driver]
        value, _, _ = self._case(host, driver, "tree-link-out")
        good = TOML_DRIVERS[driver][0](host, "keep/good.toml")
        service = [yes(), text("127.0.0.1:9100"), text("127.0.0.1:9101")]
        run = run_setup(host, [
            yes(), yes(), menu("bare-metal"), checklist(driver), *service,
            menu("existing"), text(str(good)),
            no(),                                       # summary: Back, to the TOML
            menu("existing"), text(value), back,        # refused, then Cancel or Esc
            *service,                                   # the service step again
            menu("existing"), text(str(good)), yes()], *ARCHIVE_ARGS, "--dry-run")
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["bare-metal"], action, config, "summary",
                              action, config, "msgbox", config,
                              "service", "input", "input", action, config, "summary"]
        assert [screen["text"] for screen in screens_named(run, "msgbox")] == [
            INSIDE_REFUSAL.format(value, host.install_dir)]
        assert [screen["init"] for screen in screens_named(run, config)] == [
            "", str(good), value, str(good)]
        assert [screen["init"] for screen in screens_named(run, "input")][2:] == [
            "127.0.0.1:9100", "127.0.0.1:9101"]
        env, _ = printed_command(run.stdout)
        assert f"{var}={good}" in env

    # The wizard's answers with which install.sh replaces the tree, for replaced_by_archive.
    ARCHIVED = "ARCHIVE=/srv/m.tar.gz; TARGET=bare-metal; "

    @pytest.mark.parametrize("kind", REFUSED + TAKEN)
    def test_replaced_by_archive_is_install_sh_s_walk(self, host, kind):
        # Sourced: the wizard's check on the absolute path it passes.
        value, refused, cwd = self._case(host, "adecwatts", kind)
        result = source(f"{self.ARCHIVED}INSTALL_DIR={shlex.quote(str(host.install_dir))}; "
                        f"if replaced_by_archive {shlex.quote(self._absolute(value, cwd))}; "
                        "then echo through; else echo clear; fi", cwd=host.root)
        assert (result.stdout, result.stderr) == ("through\n" if refused else "clear\n", "")

    @pytest.mark.parametrize(("links", "expected"), [(40, "through"), (41, "clear")])
    def test_a_chain_over_forty_links_is_not_refused_here(self, host, links, expected):
        # c1 -> c2 -> ... -> c<links> -> <INSTALL_DIR>/x: up to 40 links followed
        # the walk reaches the tree; over 40 it stops, unrefused.
        host.install_dir.mkdir(parents=True)
        chain = host.root / "chain"
        chain.mkdir()
        for index in range(1, links):
            (chain / f"c{index}").symlink_to(f"c{index + 1}")
        (chain / f"c{links}").symlink_to(host.install_dir / "x")
        result = source(f"{self.ARCHIVED}INSTALL_DIR={shlex.quote(str(host.install_dir))}; "
                        f"if replaced_by_archive {shlex.quote(str(chain / 'c1' / 'meter.toml'))}; "
                        "then echo through; else echo clear; fi", cwd=host.root)
        assert (result.stdout, result.stderr) == (f"{expected}\n", "")

    @pytest.mark.parametrize("step", ["gone", "file.toml"], ids=["missing", "not-a-directory"])
    def test_the_walk_goes_on_past_a_step_the_kernel_would_refuse(self, host, step):
        # Amendment 5, kept open: <root>/<step>/../opt/monitoring/meter.toml is
        # refused though <step> is missing or a file (such a path is broken
        # anyway; C16's kept line has no readability check before the walk).
        host.install_dir.mkdir(parents=True)
        host.toml("file.toml")
        value = f"{host.root}/{step}/../opt/monitoring/meter.toml"
        result = source(f"{self.ARCHIVED}INSTALL_DIR={shlex.quote(str(host.install_dir))}; "
                        f"if replaced_by_archive {shlex.quote(value)}; "
                        "then echo through; else echo clear; fi", cwd=host.root)
        assert (result.stdout, result.stderr) == ("through\n", "")
        assert not (host.root / "gone").exists()

    @pytest.mark.parametrize(("name", "sibling"), [("mon*", "monitoring"), ("mon?", "monx"),
                                                   ("mon[i]", "moni")])
    def test_install_dir_s_name_is_no_pattern(self, host, name, sibling):
        # INSTALL_DIR's name is taken literally: a sibling its name would match
        # as a glob is outside; the tree under its own name is inside.
        host.install_dir = host.root / "opt" / name
        inside = host.toml(f"opt/{name}/meter.toml")
        outside = host.toml(f"opt/{sibling}/meter.toml")
        verdicts = []
        for value in (inside, outside):
            result = source(f"{self.ARCHIVED}INSTALL_DIR={shlex.quote(str(host.install_dir))}; "
                            f"if replaced_by_archive {shlex.quote(str(value))}; "
                            "then echo through; else echo clear; fi", cwd=host.root)
            verdicts.append((result.stdout, result.stderr))
        assert verdicts == [("through\n", ""), ("clear\n", "")]
        self._assert_install_sh(host, "adecwatts", str(inside), True)
        self._assert_install_sh(host, "adecwatts", str(outside), False)

    @pytest.mark.parametrize(("through", "expected"), [(False, "clear"), (True, "through")],
                             ids=["never-through-the-tree", "through-the-tree"])
    def test_a_link_loop_is_refused_only_through_the_tree(self, host, through, expected):
        # l1 -> l2 -> l1 never meets the tree: not this rule's (the file is not
        # readable anyway); l1 -> opt/monitoring/y -> ../../l1 meets it first.
        host.install_dir.mkdir(parents=True)
        if through:
            (host.root / "l1").symlink_to("opt/monitoring/y")
            (host.install_dir / "y").symlink_to("../../l1")
        else:
            (host.root / "l1").symlink_to("l2")
            (host.root / "l2").symlink_to("l1")
        result = source(f"{self.ARCHIVED}INSTALL_DIR={shlex.quote(str(host.install_dir))}; "
                        f"if replaced_by_archive {shlex.quote(str(host.root / 'l1' / 'meter.toml'))}; "
                        "then echo through; else echo clear; fi", cwd=host.root)
        assert (result.stdout, result.stderr) == (f"{expected}\n", "")


# install.sh's own diagnostic per rule (resolve_records_config), told apart by its
# rule's words after "[ERROR] <var>".
INSTALL_SH_RULES = {"characters": " cannot hold a newline or a backslash (",
                    "blank-end": " cannot end with a space or a tab (",
                    "readable": ": not a readable file ("}


class TestTomlCheckOrder:
    """ADR 0019 amendment 5, C7: a TOML path is checked in install.sh's order, the
    first rule broken named by its existing box: on bare metal with the TCP unit a
    newline or a backslash, then a final space or tab, then a readable file (then,
    with --archive, inside the install tree); on Docker no character rule. Paired
    with install.sh's own diagnostic on the same value. A Pi 4B."""

    # A MISSING file's name under the host's root: (the name, the rule broken first).
    CASES = {
        "backslash": ("mis\\sing.toml", "characters"),
        "newline": ("mis\nsing.toml", "characters"),
        "space-end": ("missing.toml ", "blank-end"),
        "tab-end": ("missing.toml\t", "blank-end"),
        "backslash-and-space-end": ("mis\\sing.toml ", "characters"),
        "newline-and-tab-end": ("mis\nsing.toml\t", "characters"),
        "plain": ("missing.toml", "readable"),
    }

    @staticmethod
    def _box(rule: str, value: str) -> str:
        return {"characters": BACKSLASH_REFUSAL, "blank-end": BLANK_END_REFUSAL,
                "readable": NOT_READABLE + " {}"}[rule].format(value)

    @classmethod
    def _run(cls, host: Host, driver: str, bad: str, good: Path, rule: str, *args: str,
             target="bare-metal", cwd: Path | None = None):
        """``bad`` typed on ``driver``'s TOML screen, refused by ``rule``'s exact box (OK or
        Esc per STUB_MSGBOX_STATUS), then ``good``; the dry run's screens checked. ``cwd``:
        the working directory the wizard starts in."""
        _, action, config, _ = TOML_DRIVERS[driver]
        docker = target == "docker"
        port = []
        if docker:
            port = [menu(LINK_1)] if driver == "adecwatts" else [menu(MCP_1)]
            if driver == "adecwatts":
                host.serial(LINK_1, target="/dev/null")
            else:
                mcp_port(host, MCP_1, target="/dev/zero")
        box = "not_readable" if rule == "readable" else "msgbox"
        run = run_setup(host, [*to_mv2(target, driver), menu("existing"), text(bad),
                               text(str(good)), *port, yes()], "--dry-run", *args, cwd=cwd)
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES[target], action, config, box, config,
                              *([f"{driver.replace('adecwatts', 'mv2')}_port"] if docker else []),
                              "summary"]
        assert [screen["text"] for screen in screens_named(run, box)] == [cls._box(rule, bad)]
        assert screens_named(run, config)[1]["init"] == bad
        return run

    @staticmethod
    def _install_sh_names(host: Host, driver: str, env: list[str], cmd: list[str], value: str,
                          rule: str) -> None:
        """install.sh, given ``value`` in place of the wizard's TOML, refuses it by ``rule``;
        the wizard's own command (the control) is accepted."""
        var = TOML_DRIVERS[driver][3]
        accepted = install_sh_checks(host, env, cmd[2:])
        assert (accepted.returncode, accepted.stdout.splitlines()[-1]) == (0, "accepted"), (
            accepted.stderr)
        refused = install_sh_checks(host, [f"{var}={value}" if word.startswith(f"{var}=") else word
                                           for word in env], cmd[2:])
        assert refused.returncode == 1, refused.stdout
        assert not [line for line in refused.stdout.splitlines() if line.startswith("accepted")]
        errors = [line for line in refused.stderr.split("\n") if line.startswith("[ERROR] ")]
        assert len(errors) == 1, refused.stderr
        assert errors[0].startswith(f"[ERROR] {var}"), errors
        assert [name for name, words in INSTALL_SH_RULES.items() if words in errors[0]] == [rule], (
            errors)

    @pytest.mark.parametrize("case", list(CASES))
    @pytest.mark.parametrize(("driver", "msgbox"), [("adecwatts", "0"), ("mcp39f", "255")],
                             ids=["adecwatts-ok", "mcp39f-esc"])
    def test_bare_metal_names_the_first_rule_install_sh_names(self, host, driver, case, msgbox):
        host.model(PI4B)
        host.extra["STUB_MSGBOX_STATUS"] = msgbox
        name, rule = self.CASES[case]
        value = str(host.root / "keep" / name)
        assert not Path(value).exists()
        good = TOML_DRIVERS[driver][0](host, "keep/good.toml")
        run = self._run(host, driver, value, good, rule)
        env, cmd = printed_command(run.stdout)
        assert f"{TOML_DRIVERS[driver][3]}={good}" in env
        self._install_sh_names(host, driver, env, cmd, value, rule)
        assert_nothing_changed(host)

    @pytest.mark.parametrize(("name", "rule"), [("mis\\sing.toml", "characters"),
                                                ("missing.toml ", "blank-end"),
                                                ("missing.toml", "readable")],
                             ids=["backslash", "space-end", "plain"])
    @pytest.mark.parametrize("driver", list(TOML_DRIVERS))
    def test_with_an_archive_a_missing_path_inside_names_its_first_rule(self, host, driver, name,
                                                                        rule):
        # Inside the install tree, missing: the character rules, then the
        # readable file, before the tree's own rule.
        host.model(PI4B)
        host.install_dir.mkdir(parents=True)
        value = str(host.install_dir / name)
        good = TOML_DRIVERS[driver][0](host, "keep/good.toml")
        run = self._run(host, driver, value, good, rule, "--archive", "/srv/m.tar.gz")
        env, cmd = printed_command(run.stdout)
        assert f"{TOML_DRIVERS[driver][3]}={good}" in env

    @pytest.mark.parametrize("name", ["mis\\sing.toml", "missing.toml ", "mis\nsing.toml"],
                             ids=["backslash", "space-end", "newline"])
    @pytest.mark.parametrize("driver", list(TOML_DRIVERS))
    def test_docker_names_only_the_readable_file(self, host, driver, name):
        # No character rule on Docker: a missing path is not a readable file.
        host.model(PI4B)
        value = str(host.root / "keep" / name)
        good = TOML_DRIVERS[driver][0](host, "keep/good.toml")
        run = self._run(host, driver, value, good, "readable", target="docker")
        env, _ = printed_command(run.stdout)
        key = "ADECWATTS_CONFIG" if driver == "adecwatts" else "MCP39F_CONFIG"
        assert f"{key}={good}" in env

    @pytest.mark.parametrize("cwd", ["plain", "backslash", "newline", "space-end"])
    @pytest.mark.parametrize("target", ["bare-metal", "docker"])
    @pytest.mark.parametrize("driver", list(TOML_DRIVERS))
    def test_an_empty_value_is_not_a_readable_file(self, host, driver, target, cwd):
        # Never a character message, whatever the working directory holds:
        # exactly "Not a readable file: " (C7).
        host.model(PI4B)
        launch = host.root / {"plain": "work", "backslash": "wo\\rk", "newline": "wo\nrk",
                              "space-end": "work "}[cwd]
        launch.mkdir()
        good = TOML_DRIVERS[driver][0](host, "keep/good.toml")
        run = self._run(host, driver, "", good, "readable", target=target, cwd=launch)
        assert screens_named(run, "not_readable")[0]["text"] == "Not a readable file: "
        env, _ = printed_command(run.stdout)
        key = (TOML_DRIVERS[driver][3] if target == "bare-metal"
               else "ADECWATTS_CONFIG" if driver == "adecwatts" else "MCP39F_CONFIG")
        assert f"{key}={good}" in env
        assert_nothing_changed(host)

    @pytest.mark.parametrize("readable", [False, True], ids=["missing", "readable"])
    @pytest.mark.parametrize("cwd", ["backslash", "newline"])
    @pytest.mark.parametrize("driver", list(TOML_DRIVERS))
    def test_a_relative_name_is_checked_as_the_path_install_sh_gets(self, host, driver, cwd,
                                                                    readable):
        # Started in a directory whose path holds a backslash or a newline: a
        # relative name is that directory's, the absolute path install.sh gets
        # and refuses by its character rule; the wizard names that rule first,
        # the file there or not (the box quoting the name as typed).
        host.model(PI4B)
        launch = host.root / {"backslash": "wo\\rk", "newline": "wo\nrk"}[cwd]
        launch.mkdir()
        if readable:
            TOML_DRIVERS[driver][0](host, f"{launch.name}/meter.toml")
        good = TOML_DRIVERS[driver][0](host, "keep/good.toml")
        run = self._run(host, driver, "meter.toml", good, "characters", cwd=launch)
        env, cmd = printed_command(run.stdout)
        assert f"{TOML_DRIVERS[driver][3]}={good}" in env
        self._install_sh_names(host, driver, env, cmd, str(launch / "meter.toml"), "characters")
        assert_nothing_changed(host)

    @pytest.mark.parametrize("name", ["my meter.toml", f"meter.toml{EM_SPACE}",
                                      f"my meter.toml{EM_SPACE}"],
                             ids=["inner-space", "em-space-end", "both"])
    @pytest.mark.parametrize("driver", list(TOML_DRIVERS))
    def test_bare_metal_takes_a_readable_name_no_rule_refuses(self, host, driver, name):
        host.model(PI4B)
        toml = TOML_DRIVERS[driver][0](host, f"keep/{name}")
        run = TestTomlTheUnitWouldLose._run(host, driver, str(toml), toml)
        env, cmd = printed_command(run.stdout)
        assert f"{TOML_DRIVERS[driver][3]}={toml}" in env
        accepted = install_sh_checks(host, env, cmd[2:])
        assert (accepted.returncode, accepted.stdout.splitlines()[-1]) == (0, "accepted"), (
            accepted.stderr)
        assert_nothing_changed(host)


# A recorded value Compose reads otherwise than written (ADR 0019 amendment 5, C9):
# (its .env lines for KEY and VALUE, as the screens show it). Each from a file
# install-docker.sh takes (a '$' single-quoted for the stack, which it reads).
REFUSED_RECORDS = {
    "single-quotes": (lambda key, value: [f"{key}='{value}'"], lambda value: f"'{value}'"),
    "double-quotes": (lambda key, value: [f'{key}="{value}"'], lambda value: f'"{value}"'),
    "empty-single": (lambda key, value: [f"{key}=''"], lambda value: "''"),
    "empty-double": (lambda key, value: [f'{key}=""'], lambda value: '""'),
    "cr": (lambda key, value: [f"{key}={value}\r"], lambda value: f"{value}\r"),
    "comment": (lambda key, value: [f"{key}={value} #c"], lambda value: f"{value} #c"),
    "dollar": (lambda key, value: [f"{key}={value}$X" if key != "MONITORING_PTP_STACK"
                                   else f"{key}='{value}$X'"],
               lambda value: f"{value}$X"),
    "multi-line": (lambda key, value: [f'{key}="{value}', '"'], lambda value: f'"{value}<LF>"'),
    # Shown as on the settings screen (C8 rule 7): a backslash named, 200 characters.
    "backslash": (lambda key, value: [f"{key}='{value}\\x'"],
                  lambda value: f"'{value}<backslash>x'"),
    "long": (lambda key, value: [f"{key}='{value}{'x' * 250}'"],
             lambda value: f"'{value}{'x' * 250}"[:200] + "..."),
}
REPLACE = "(replace)"
MV2_PORT_TEXT = ("Adecwatts MV2: its serial port (a CP2102). The TOML must name it as "
                 "{}/serial/by-id/<name>: the container sees it at that path.")


def replacement_line(key: str, shown_value: str) -> str:
    return f"Recorded {key}={shown_value} is not accepted: choose a replacement."


def stack_shown(kind: str) -> str:
    """How a ``kind`` refused stack recording none is shown (a '$' single-quoted)."""
    return {"dollar": "'none$X'"}.get(kind, REFUSED_RECORDS[kind][1]("none"))


# Per records driver: its port key, screens, menu text, links and the Docker command.
PORT_DRIVERS = {
    "adecwatts": ("ADECWATTS_PORT", "mv2_port", MV2_PORT_TEXT, (LINK_1, LINK_2),
                  ("ttyUSB0", "ttyUSB1")),
    "mcp39f": ("MCP39F_PORT", "mcp39f_port", MCP_PORT_TEXT, (MCP_1, MCP_2),
               ("ttyACM0", "ttyACM1")),
}


class TestRefusedRecordedValues:
    """ADR 0019 amendment 5, C9: a recorded ADECWATTS_PORT, MCP39F_PORT or
    MONITORING_PTP_STACK Compose reads otherwise than written (quoted, empty quoted,
    a CR, a ' #comment', a '$', multi-line) is refused by the menu that owns it: its
    line added to the menu's text, a first item (replace) focused that shows the
    menu again; a real choice clears the refusal for the run (a stack's consent
    given; not a bare-metal choice); Esc changes nothing. Without PPS/PTP the
    settings screen names a refused stack."""

    @staticmethod
    def _plug(host: Host, driver: str) -> tuple[Path, list[str]]:
        """``driver``'s TOML and its two ports (by-id paths)."""
        _, _, _, links, ttys = PORT_DRIVERS[driver]
        if driver == "adecwatts":
            return host.toml(), [host.serial(link, tty) for link, tty in zip(links, ttys)]
        return mcp_toml(host), [mcp_port(host, link, tty) for link, tty in zip(links, ttys)]

    @staticmethod
    def _assert_refusing(screen: dict, host: Host, driver: str, shown_value: str) -> None:
        key, _, text_, links, ttys = PORT_DRIVERS[driver]
        assert screen["text"] == "\n\n".join([text_.format(host.probes["DEV_ROOT"]),
                                              replacement_line(key, shown_value)])
        assert (screen["items"], screen["descriptions"], highlighted(screen)) == (
            [REPLACE, *links], ["Choose a replacement", *(f"({tty})" for tty in ttys)], REPLACE)

    @staticmethod
    def _assert_plain(screen: dict, host: Host, driver: str, focus: str) -> None:
        _, _, text_, links, _ = PORT_DRIVERS[driver]
        assert screen["text"] == text_.format(host.probes["DEV_ROOT"])
        assert (screen["items"], highlighted(screen)) == (list(links), focus)

    @pytest.mark.parametrize("kind", list(REFUSED_RECORDS))
    @pytest.mark.parametrize("driver", list(PORT_DRIVERS))
    def test_a_refused_port_asks_for_a_replacement(self, host, driver, kind):
        # The value names the second link: refused, it preselects nothing;
        # Enter on (replace) shows the menu again; the second link chosen.
        host.model(PI4B)
        key, port_menu, _, links, _ = PORT_DRIVERS[driver]
        toml, ports = self._plug(host, driver)
        lines_, shown_ = REFUSED_RECORDS[kind]
        before = recorded_deployment(host, extra=tuple(lines_(key, ports[1])))
        run = run_setup(host, [*to_mv2("docker", driver), menu("existing"), text(str(toml)),
                               enter_menu(), menu(links[1]), yes()])
        assert run.returncode == 0, run.stderr
        prefix = "mv2" if driver == "adecwatts" else "mcp39f"
        assert names(run) == [*TO_MV2_NAMES["docker"], f"{prefix}_action", f"{prefix}_config",
                              port_menu, port_menu, "summary"]
        first, again = screens_named(run, port_menu)
        self._assert_refusing(first, host, driver, shown_(ports[1]))
        assert again == first
        env, cmd = printed_command(run.stdout)
        config = "ADECWATTS_CONFIG" if driver == "adecwatts" else "MCP39F_CONFIG"
        assert (env, cmd) == (sorted([f"DRIVERS={driver}", f"{config}={toml}", f"{key}={ports[1]}",
                                      *passed_settings(host.docker_dir, RECORDED)]),
                              ["bash", str(host.install_docker_sh), "--ptp", "none"])
        assert_nothing_changed(host, before)

    @pytest.mark.parametrize("driver", list(PORT_DRIVERS))
    def test_the_first_link_ends_it_too(self, host, driver):
        # The control of a preselection: the first link chosen, its path passed.
        host.model(PI4B)
        key, port_menu, _, links, _ = PORT_DRIVERS[driver]
        toml, ports = self._plug(host, driver)
        before = recorded_deployment(host, extra=(f"{key}='{ports[1]}'",))
        run = run_setup(host, [*to_mv2("docker", driver), menu("existing"), text(str(toml)),
                               menu(links[0]), no(), enter_menu(), yes()])
        assert run.returncode == 0, run.stderr
        first, back = screens_named(run, port_menu)
        self._assert_refusing(first, host, driver, f"'{ports[1]}'")
        self._assert_plain(back, host, driver, links[0])
        assert f"{key}={ports[0]}" in printed_command(run.stdout)[0]
        assert_nothing_changed(host, before)

    @pytest.mark.parametrize("how", ["esc", "cancel"])
    @pytest.mark.parametrize("driver", list(PORT_DRIVERS))
    def test_back_and_esc_keep_or_end_it(self, host, driver, how):
        # Esc or Cancel on the menu: back to the TOML, the refusal kept. A
        # choice, then Back from the summary: the chosen link focused, no
        # replacement item, no line.
        host.model(PI4B)
        key, port_menu, _, links, _ = PORT_DRIVERS[driver]
        toml, ports = self._plug(host, driver)
        before = recorded_deployment(host, extra=(f'{key}="{ports[1]}"',))
        back = esc("menu") if how == "esc" else cancel("menu")
        to_toml = [menu("existing"), text(str(toml))]
        run = run_setup(host, [*to_mv2("docker", driver), *to_toml, back, *to_toml,
                               menu(links[1]), no(), esc("menu"), *to_toml, enter_menu(), yes()])
        assert run.returncode == 0, run.stderr
        prefix = "mv2" if driver == "adecwatts" else "mcp39f"
        toml_names = [f"{prefix}_action", f"{prefix}_config"]
        assert names(run) == [*TO_MV2_NAMES["docker"], *toml_names, port_menu, *toml_names,
                              port_menu, "summary", port_menu, *toml_names, port_menu, "summary"]
        menus = screens_named(run, port_menu)
        for screen in menus[:2]:
            self._assert_refusing(screen, host, driver, f'"{ports[1]}"')
        for screen in menus[2:]:
            self._assert_plain(screen, host, driver, links[1])
        assert f"{key}={ports[1]}" in printed_command(run.stdout)[0]
        assert_nothing_changed(host, before)

    @pytest.mark.parametrize("driver", list(PORT_DRIVERS))
    def test_only_the_selected_driver_s_menu_refuses(self, host, driver):
        # The other driver's refused port has no effect: the menu plain, the
        # first link highlighted, its key in no command.
        host.model(PI4B)
        key, port_menu, _, links, _ = PORT_DRIVERS[driver]
        other = [name for name in PORT_DRIVERS if name != driver][0]
        other_key = PORT_DRIVERS[other][0]
        toml, ports = self._plug(host, driver)
        before = recorded_deployment(host, extra=(f"{other_key}='{ports[1]}'",))
        run = run_setup(host, [*to_mv2("docker", driver), menu("existing"), text(str(toml)),
                               enter_menu(), yes()])
        assert run.returncode == 0, run.stderr
        (screen,) = screens_named(run, port_menu)
        self._assert_plain(screen, host, driver, links[0])
        env, _ = printed_command(run.stdout)
        assert f"{key}={ports[0]}" in env
        assert not [word for word in env if word.startswith(f"{other_key}=")]
        assert_nothing_changed(host, before)

    @pytest.mark.parametrize("driver", list(PORT_DRIVERS))
    def test_bare_metal_has_no_port_menu(self, host, driver):
        host.model(PI4B)
        key, _, _, _, _ = PORT_DRIVERS[driver]
        toml, ports = self._plug(host, driver)
        before = recorded_deployment(host, extra=(f"{key}='{ports[1]}'",))
        run = run_setup(host, [*to_mv2("bare-metal", driver), menu("existing"), text(str(toml)),
                               yes()])
        assert run.returncode == 0, run.stderr
        prefix = "mv2" if driver == "adecwatts" else "mcp39f"
        assert names(run) == [*TO_MV2_NAMES["bare-metal"], f"{prefix}_action",
                              f"{prefix}_config", "summary"]
        assert not [screen for screen in run.screens if REPLACE in screen.get("items", [])]
        assert_nothing_changed(host, before)

    @pytest.mark.parametrize("driver", list(PORT_DRIVERS))
    def test_a_port_given_at_launch_is_not_recorded(self, host, driver):
        # The environment is no source: nothing refused, nothing preselected.
        host.model(PI4B)
        key, port_menu, _, links, _ = PORT_DRIVERS[driver]
        toml, ports = self._plug(host, driver)
        host.extra[key] = f"'{ports[1]}'"
        run = run_setup(host, [*to_mv2("docker", driver), menu("existing"), text(str(toml)),
                               enter_menu(), yes()])
        assert run.returncode == 0, run.stderr
        (screen,) = screens_named(run, port_menu)
        self._assert_plain(screen, host, driver, links[0])
        assert f"{key}={ports[0]}" in printed_command(run.stdout)[0]
        assert_nothing_changed(host)

    def test_a_refused_value_naming_a_link_exactly_preselects_nothing(self, host):
        # A link whose name holds a '$': the recorded path, unquoted, is that
        # link's by-id path as written, yet Compose would replace the '$'.
        host.model(PI4B)
        toml = host.toml()
        host.serial(LINK_1, "ttyUSB0")
        odd = "usb-Silicon_Labs_CP2102_$X-if00-port0"
        odd_port = host.serial(odd, "ttyUSB1")
        before = recorded_deployment(host, extra=(f"ADECWATTS_PORT={odd_port}",))
        run = run_setup(host, [*to_mv2("docker", "adecwatts"), menu("existing"), text(str(toml)),
                               enter_menu(), menu(LINK_1), yes()])
        assert run.returncode == 0, run.stderr
        first, again = screens_named(run, "mv2_port")
        assert (first["items"][0], sorted(first["items"][1:]), highlighted(first)) == (
            REPLACE, sorted([LINK_1, odd]), REPLACE)
        assert first["text"].split("\n\n")[-1] == replacement_line("ADECWATTS_PORT", odd_port)
        assert again == first
        assert f"ADECWATTS_PORT={host.port(LINK_1)}" in printed_command(run.stdout)[0]
        assert_nothing_changed(host, before)

    @pytest.mark.parametrize("kind", ["plain", "empty"])
    def test_a_clean_recorded_port_is_unchanged(self, host, kind):
        # The controls: a clean value names a link (preselected) or is empty
        # (the first link), no replacement item.
        host.model(PI4B)
        toml, ports = self._plug(host, "adecwatts")
        value = ports[1] if kind == "plain" else ""
        before = recorded_deployment(host, extra=(f"ADECWATTS_PORT={value}",))
        run = run_setup(host, [*to_mv2("docker", "adecwatts"), menu("existing"), text(str(toml)),
                               enter_menu(), yes()])
        assert run.returncode == 0, run.stderr
        (screen,) = screens_named(run, "mv2_port")
        self._assert_plain(screen, host, "adecwatts", LINK_2 if kind == "plain" else LINK_1)
        assert_nothing_changed(host, before)

    @pytest.mark.parametrize("kind", ["glued", "after-a-tab"])
    def test_a_hash_without_a_space_before_it_is_no_comment(self, host, kind):
        # Compose keeps a '#' no space precedes (C8's comment cut): the value
        # reads as written, so it is not refused. Glued inside a link's name:
        # that link preselected; after a tab: a value naming no link (the first).
        host.model(PI4B)
        toml = host.toml()
        host.serial(LINK_1, "ttyUSB0")
        odd = cp2102_link("0002#")
        odd_port = host.serial(odd, "ttyUSB1")
        value = odd_port if kind == "glued" else f"{odd_port}\t#c"
        before = recorded_deployment(host, extra=(f"ADECWATTS_PORT={value}",))
        run = run_setup(host, [*to_mv2("docker", "adecwatts"), menu("existing"), text(str(toml)),
                               enter_menu(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*TO_MV2_NAMES["docker"], "mv2_action", "mv2_config", "mv2_port",
                              "summary"]
        (screen,) = screens_named(run, "mv2_port")
        assert screen["text"] == MV2_PORT_TEXT.format(host.probes["DEV_ROOT"])
        # The odd link listed second: its focus is a preselection.
        assert screen["items"] == [LINK_1, odd]
        focus = odd if kind == "glued" else LINK_1
        assert highlighted(screen) == focus
        assert f"ADECWATTS_PORT={host.port(focus)}" in printed_command(run.stdout)[0]
        assert_nothing_changed(host, before)

    @pytest.mark.parametrize("recorded", ["clean", "none"])
    @pytest.mark.parametrize("driver", list(PORT_DRIVERS))
    def test_without_a_refusal_the_menu_never_loops(self, host, driver, recorded):
        # The item and its loop exist only while refused (rule 1): a link
        # named (replace) is a port like any other, chosen once, passed.
        host.model(PI4B)
        key, port_menu, _, links, _ = PORT_DRIVERS[driver]
        if driver == "adecwatts":
            toml = host.toml()
            first = host.serial(links[0], "ttyUSB0")
            odd = host.serial(REPLACE, "ttyUSB1")
        else:
            toml = mcp_toml(host)
            first = mcp_port(host, links[0], "ttyACM0")
            odd = mcp_port(host, REPLACE, "ttyACM1")
        assert odd == f"{host.probes['DEV_ROOT']}/serial/by-id/{REPLACE}"
        before = (recorded_deployment(host, extra=(f"{key}={first}",)) if recorded == "clean"
                  else None)
        run = run_setup(host, [*to_mv2("docker", driver), menu("existing"), text(str(toml)),
                               menu(REPLACE), yes()])
        assert run.returncode == 0, run.stderr
        prefix = "mv2" if driver == "adecwatts" else "mcp39f"
        assert names(run) == [*TO_MV2_NAMES["docker"], f"{prefix}_action", f"{prefix}_config",
                              port_menu, "summary"]
        (screen,) = screens_named(run, port_menu)
        assert sorted(screen["items"]) == sorted([links[0], REPLACE])
        # The recorded link preselected; none recorded, the first listed.
        assert highlighted(screen) == (links[0] if recorded == "clean" else screen["items"][0])
        assert f"{key}={odd}" in printed_command(run.stdout)[0]
        assert_nothing_changed(host, before)

    # The stack (a CM4, nothing in place: a new install's preselection is
    # container; the stack recorded is none).
    @staticmethod
    def _assert_stack_refusing(screen: dict, choices: list[str], shown_value: str,
                               focus: str = REPLACE) -> None:
        assert screen["text"] == "\n\n".join([PTP_QUESTION,
                                              replacement_line("MONITORING_PTP_STACK",
                                                               shown_value)])
        assert (screen["items"], screen["descriptions"][0], highlighted(screen)) == (
            [REPLACE, *choices], "Choose a replacement", focus)

    @staticmethod
    def _assert_stack_plain(screen: dict, choices: list[str], focus: str) -> None:
        assert (screen["text"], screen["items"], highlighted(screen)) == (PTP_QUESTION, choices,
                                                                         focus)

    @staticmethod
    def _stack_recorded(host: Host, kind: str) -> tuple[dict, list[str]]:
        """A deployment recording a ``kind`` refused stack; its files, and the stacks
        offered on Docker with the PPK2 (probed before)."""
        choices, _ = probed_stacks(host, "docker", "ppk2")
        lines_, _ = REFUSED_RECORDS[kind]
        return recorded_deployment(host, stack=None,
                                   extra=tuple(lines_("MONITORING_PTP_STACK", "none"))), choices

    @pytest.mark.parametrize("kind", list(REFUSED_RECORDS))
    def test_a_refused_stack_asks_for_a_replacement(self, host, kind):
        before, choices = self._stack_recorded(host, kind)
        assert choices[0] == "container" and choices[-1] == "none"
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), enter_menu(),
                               menu("none"), esc("yesno"),   # names: Esc, to the menu
                               enter_menu(), no(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "ptp", "names", "ptp", "names", "summary"]
        first, again, back = screens_named(run, "ptp")
        self._assert_stack_refusing(first, choices, stack_shown(kind))
        assert again == first
        # A choice clears it: Back focuses it, no replacement item.
        self._assert_stack_plain(back, choices, "none")
        # PPS/PTP available: the settings screen names no stack (rule 6 is
        # for its absence), before and after the choice.
        assert [screen["text"] for screen in screens_named(run, "names")] == [
            names_text(host.docker_dir, RECORDED)] * 2
        assert printed_command(run.stdout) == (
            sorted(["DRIVERS=ppk2", *passed_settings(host.docker_dir, RECORDED)]),
            ["bash", str(host.install_docker_sh), "--ptp", "none"])
        assert_nothing_changed(host, before)

    def test_each_menu_ends_only_its_own_refusal(self, host):
        # A CM4 with both records drivers, the stack and both ports refused:
        # the stack chosen leaves both ports refused, the MV2's port chosen
        # leaves the MCP39F's (rule 2: a choice on THAT menu clears it).
        mv2_toml, mv2_ports = self._plug(host, "adecwatts")
        mcp39f_toml, mcp39f_ports = self._plug(host, "mcp39f")
        before = recorded_deployment(host, stack=None, extra=(
            "MONITORING_PTP_STACK='none'", f"ADECWATTS_PORT='{mv2_ports[1]}'",
            f'MCP39F_PORT="{mcp39f_ports[1]}"'))
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2", "adecwatts", "mcp39f"),
                               menu("none"), no(),
                               menu("existing"), text(str(mv2_toml)), enter_menu(), menu(LINK_2),
                               menu("existing"), text(str(mcp39f_toml)), enter_menu(), menu(MCP_2),
                               yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", "mv2_action", "mv2_config", "mv2_port",
                              "mv2_port", "mcp39f_action", "mcp39f_config", "mcp39f_port",
                              "mcp39f_port", "summary"]
        (ptp,) = screens_named(run, "ptp")
        assert ptp["text"].split("\n\n")[-1] == replacement_line("MONITORING_PTP_STACK", "'none'")
        assert (ptp["items"][0], highlighted(ptp)) == (REPLACE, REPLACE)
        assert screens_named(run, "names")[0]["text"] == names_text(host.docker_dir, RECORDED)
        first, again = screens_named(run, "mv2_port")
        self._assert_refusing(first, host, "adecwatts", f"'{mv2_ports[1]}'")
        assert again == first
        first, again = screens_named(run, "mcp39f_port")
        self._assert_refusing(first, host, "mcp39f", f'"{mcp39f_ports[1]}"')
        assert again == first
        assert printed_command(run.stdout) == (
            sorted(["DRIVERS=ppk2,adecwatts,mcp39f", f"ADECWATTS_CONFIG={mv2_toml}",
                    f"ADECWATTS_PORT={mv2_ports[1]}", f"MCP39F_CONFIG={mcp39f_toml}",
                    f"MCP39F_PORT={mcp39f_ports[1]}",
                    *passed_settings(host.docker_dir, RECORDED)]),
            ["bash", str(host.install_docker_sh), "--ptp", "none"])
        assert_nothing_changed(host, before)

    @pytest.mark.parametrize("how", ["esc", "cancel"])
    def test_esc_on_the_stack_menu_keeps_it(self, host, how):
        before, choices = self._stack_recorded(host, "single-quotes")
        back = esc("menu") if how == "esc" else cancel("menu")
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), back,
                               checklist("ppk2"), menu("ptp-container"), no(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "drivers", "ptp", "names", "summary"]
        for screen in screens_named(run, "ptp"):
            self._assert_stack_refusing(screen, choices, "'none'")
        assert printed_command(run.stdout)[1][-2:] == ["--ptp", "ptp-container"]
        assert_nothing_changed(host, before)

    def test_back_from_the_stop_consent_keeps_it(self, host):
        # The host's units in use: container asks the consent; Back from it
        # returns to the menu, the refusal still shown, container focused;
        # none then chosen (no consent) clears it.
        host.extra["STUB_ACTIVE"] = ALL_UNITS
        before, choices = self._stack_recorded(host, "comment")
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("container"),
                               no(),                         # consent: Back
                               menu("none"), esc("yesno"), enter_menu(), no(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "consent", "ptp", "names", "ptp", "names",
                              "summary"]
        first, after_consent, back = screens_named(run, "ptp")
        self._assert_stack_refusing(first, choices, "none #c")
        self._assert_stack_refusing(after_consent, choices, "none #c", focus="container")
        self._assert_stack_plain(back, choices, "none")
        env, cmd = printed_command(run.stdout)
        assert cmd[-2:] == ["--ptp", "none"]
        assert not [word for word in env if word.startswith("STOP_HOST_PTP")]
        assert_nothing_changed(host, before)

    def test_a_consent_not_given_leaves_it_for_the_next_visit(self, host):
        # Back from the consent, then Esc on the menu: the refusal outlives the
        # step (no stack chosen), back from the drivers (replace) focused again.
        host.extra["STUB_ACTIVE"] = ALL_UNITS
        before, choices = self._stack_recorded(host, "empty-double")
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("container"),
                               no(), esc("menu"), checklist("ppk2"), menu("none"), no(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "consent", "ptp", "drivers", "ptp", "names",
                              "summary"]
        first, after_consent, again = screens_named(run, "ptp")
        self._assert_stack_refusing(first, choices, '""')
        self._assert_stack_refusing(after_consent, choices, '""', focus="container")
        self._assert_stack_refusing(again, choices, '""')
        env, cmd = printed_command(run.stdout)
        assert cmd[-2:] == ["--ptp", "none"]
        assert not [word for word in env if word.startswith("STOP_HOST_PTP")]
        assert_nothing_changed(host, before)

    def test_the_consent_given_clears_it(self, host):
        host.extra["STUB_ACTIVE"] = ALL_UNITS
        before, choices = self._stack_recorded(host, "double-quotes")
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("container"),
                               yes(), esc("yesno"), menu("none"), no(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "consent", "names", "ptp", "names", "summary"]
        first, back = screens_named(run, "ptp")
        self._assert_stack_refusing(first, choices, '"none"')
        self._assert_stack_plain(back, choices, "container")
        assert printed_command(run.stdout)[1][-2:] == ["--ptp", "none"]
        assert_nothing_changed(host, before)

    def test_a_bare_metal_choice_does_not_clear_it(self, host):
        # Bare metal's menu neither shows nor ends it; back on Docker it is
        # still there, (replace) focused.
        before, choices = self._stack_recorded(host, "cr")
        bare, _ = probed_stacks(host, "bare-metal", "ppk2")
        run = run_setup(host, [yes(), yes(), menu("bare-metal"), checklist("ppk2"), menu("none"),
                               esc("yesno"),               # the TCP service: Esc
                               esc("menu"), cancel("checklist"), menu("docker"), checklist("ppk2"),
                               menu("none"), no(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "service", "ptp", "drivers", "target",
                              "drivers", "ptp", "names", "summary"]
        menus = screens_named(run, "ptp")
        assert [screen["items"] for screen in menus[:2]] == [bare, bare]
        assert [screen["text"] for screen in menus[:2]] == [PTP_QUESTION, PTP_QUESTION]
        self._assert_stack_refusing(menus[2], choices, "none\r")
        assert printed_command(run.stdout)[1][-2:] == ["--ptp", "none"]
        assert_nothing_changed(host, before)

    @pytest.mark.parametrize("line", [None, "MONITORING_PTP_STACK="], ids=["missing", "empty"])
    def test_a_missing_or_empty_stack_is_no_recording(self, host, line):
        # The host's units in use: host preselected, no replacement item.
        host.extra["STUB_ACTIVE"] = ALL_UNITS
        before = recorded_deployment(host, stack=None, extra=(line,) if line else ())
        choices, default = probed_stacks(host, "docker", "ppk2")
        assert default == "host"
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), enter_menu(),
                               no(), yes()])
        assert run.returncode == 0, run.stderr
        (ptp,) = screens_named(run, "ptp")
        self._assert_stack_plain(ptp, choices, "host")
        assert_nothing_changed(host, before)

    @pytest.mark.parametrize("kind", list(REFUSED_RECORDS))
    def test_without_pps_the_settings_screen_names_it(self, host, kind):
        # A Pi 4B: no stack menu, none forced; the screen's line after the six.
        host.model(PI4B)
        lines_, _ = REFUSED_RECORDS[kind]
        before = recorded_deployment(host, stack=None,
                                     extra=tuple(lines_("MONITORING_PTP_STACK", "none")))
        run = run_setup(host, [*TO_NAMES, no(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "names", "summary"]
        (shown,) = screens_named(run, "names")
        assert shown["text"] == "\n".join([
            "Current Docker settings:", *shown_settings(host.docker_dir, RECORDED), "",
            f"Recorded MONITORING_PTP_STACK={stack_shown(kind)} is not accepted; PPS/PTP is "
            "unavailable here: none.", "", NAMES_QUESTION])
        assert printed_command(run.stdout) == (
            sorted(["DRIVERS=ppk2", *passed_settings(host.docker_dir, RECORDED)]),
            ["bash", str(host.install_docker_sh), "--ptp", "none"])
        assert_nothing_changed(host, before)

    def test_without_pps_a_clean_stack_adds_no_line(self, host):
        host.model(PI4B)
        before = recorded_deployment(host, stack="ptp-container")
        run = run_setup(host, [*TO_NAMES, no(), yes()])
        assert run.returncode == 0, run.stderr
        (shown,) = screens_named(run, "names")
        assert shown["text"] == names_text(host.docker_dir, RECORDED)
        assert_nothing_changed(host, before)


# A deployment directory inside INSTALL_DIR when install.sh runs first with an
# archive: the box of the typed one, the note of the one in place ({} the
# directory, then INSTALL_DIR).
INSIDE_DIR_REFUSAL = ("{}: inside {}, which install.sh, run first, replaces with the archive's tree. "
                      "Choose a directory outside it, and move a deployment that is there.")
INSIDE_DIR_NOTE = ("{} is inside {}, which install.sh, run first, replaces with the archive's tree. "
                   "Move the deployment out of it, then Change the directory.")


class TestDockerPathsInsideTheReplacedTree:
    """ADR 0019: Docker with the host's units to install and an archive runs install.sh
    first, which replaces INSTALL_DIR: a records TOML or a deployment directory
    reached through it is refused, typed or in place. Otherwise the tree stays:
    both are taken. Bare metal's TOMLs are TestTomlTheUnitWouldLose's and
    TestTomlReachedThroughTheTree's. A CM4, a tree in place."""

    @staticmethod
    def _path(host: Host, name: str, link: bool) -> str:
        """``name`` in INSTALL_DIR, through a link outside it with ``link``."""
        if not link:
            return f"{host.install_dir}/{name}"
        (host.root / "alias").symlink_to(host.install_dir, target_is_directory=True)
        return f"{host.root}/alias/{name}"

    @staticmethod
    def _change(*directories: str) -> list:
        """Change on the names screen: the defaults, ``directories`` typed in turn."""
        return [yes(), text("monitoring-service"), text("monitoring-service"), text("monitoring"),
                *[text(directory) for directory in directories],
                text("0.0.0.0:9000"), text("0.0.0.0:9001")]

    @pytest.mark.parametrize(("driver", "link"), [("adecwatts", False), ("mcp39f", True)],
                             ids=["adecwatts", "mcp39f-through-a-link"])
    def test_a_toml_is_refused(self, host, driver, link):
        install_in_place(host, "tree")
        write, action, config, _ = TOML_DRIVERS[driver]
        write(host, "opt/monitoring/meter.toml")
        good = write(host, "keep/good.toml")
        bad = self._path(host, "meter.toml", link)
        before = tree_of(host.install_dir)
        if driver == "adecwatts":
            port, key = host.serial(LINK_1, target="/dev/null"), "ADECWATTS"
        else:
            port, key = mcp_port(host, MCP_1, target="/dev/zero"), "MCP39F"
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist(driver), menu("host"), no(),
                               menu("existing"), text(bad), text(str(good)), menu(Path(port).name),
                               yes()], "--dry-run", *ARCHIVE_ARGS)
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", action, config, "msgbox", config,
                              f"{driver.replace('adecwatts', 'mv2')}_port", "summary"]
        (box,) = screens_named(run, "msgbox")
        assert box["text"] == INSIDE_REFUSAL.format(bad, host.install_dir)
        assert screens_named(run, config)[1]["init"] == bad
        assert printed_commands(run.stdout) == [
            ([f"DRIVERS={driver}"], ["bash", str(host.install_sh), *ARCHIVE_ARGS, "--ptp", "host"]),
            (docker_env(host, f"DRIVERS={driver}", f"{key}_CONFIG={good}", f"{key}_PORT={port}"),
             ["bash", str(host.install_docker_sh), *ARCHIVE_ARGS, "--ptp", "host"])]
        assert_nothing_changed(host, installed=before)

    @pytest.mark.parametrize("link", [False, True], ids=["direct", "through-a-link"])
    def test_a_typed_directory_is_refused(self, host, link):
        before = install_in_place(host, "tree")
        bad, good = self._path(host, "deploy", link), str(host.root / "srv" / "deploy")
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("host"),
                               *self._change(bad, good), yes()], "--dry-run", *ARCHIVE_ARGS)
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", *["input"] * 4, "msgbox",
                              *["input"] * 3, "summary"]
        (box,) = screens_named(run, "msgbox")
        assert box["text"] == INSIDE_DIR_REFUSAL.format(bad, host.install_dir)
        assert screens_named(run, "input")[4]["init"] == bad
        _, (env, _) = printed_commands(run.stdout)
        assert f"MONITORING_DOCKER_DIR={good}" in env
        assert_nothing_changed(host, installed=before)

    @pytest.mark.parametrize(("link", "recorded"), [
        (False, "recorded"), (True, "recorded"), (False, "no-env"), (False, "refused-env"),
    ], ids=["direct", "through-a-link", "no-env", "refused-env"])
    def test_keep_is_refused_for_a_directory_in_place(self, host, link, recorded):
        # The reason on the settings screen, then in Keep's box, after the one
        # of a .env install-docker.sh refuses; the same screen again; Change to a
        # directory outside goes on.
        install_in_place(host, "tree")
        host.docker_dir = Path(self._path(host, "deploy", link))
        env_file = f"{host.docker_dir}/.env"
        values, notes, source_ = DEFAULT_SETTINGS, [], f" from {env_file}"
        if recorded == "recorded":
            values, deployment = RECORDED, recorded_deployment(host, stack="host")
        elif recorded == "refused-env":
            deployment = recorded_env(host, b"A B=1\n")
            notes = [refused_file_line(env_file, 1, INVALID_NAME)]
        else:
            host.docker_dir.mkdir()
            deployment, source_ = {}, ""
        before = tree_of(host.install_dir)
        good = str(host.root / "srv" / "deploy")
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("host"), no(),
                               *self._change(good), yes()], "--dry-run", *ARCHIVE_ARGS)
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", "msgbox", "names", *["input"] * 6,
                              "summary"]
        notes.append(INSIDE_DIR_NOTE.format(host.docker_dir, host.install_dir))
        assert [screen["text"] for screen in screens_named(run, "names")] == ["\n".join([
            "Current Docker settings:", *shown_settings(host.docker_dir, values), "",
            *[line for note in notes for line in (note, "")], NAMES_QUESTION])] * 2
        (box,) = screens_named(run, "msgbox")
        assert box["text"] == "\n".join([f"These settings{source_} are not accepted by the wizard:",
                                         *[f"- {note}" for note in notes], "",
                                         "Choose Change to enter valid values."])
        _, (env, _) = printed_commands(run.stdout)
        assert f"MONITORING_DOCKER_DIR={good}" in env
        assert_nothing_changed(host, deployment, before)

    @pytest.mark.parametrize(("stack", "archive", "active"), [
        ("host", False, False), ("container", True, False), ("host", True, True),
    ], ids=["no-archive", "container-stack", "units-active"])
    def test_both_are_taken_when_install_sh_does_not_replace_the_tree(self, host, stack, archive,
                                                                      active):
        # Keep, back from the TOML's screens, then the same directory typed.
        # Without an archive host is offered over a git checkout only.
        if active:
            host.extra.update(PTP_STATES["units-active"])
        install_in_place(host, "tree" if archive else "git")
        host.docker_dir = host.install_dir / "deploy"
        deployment = recorded_deployment(host, stack="none")
        toml = host.toml("opt/monitoring/bench.toml")
        port = host.serial(LINK_1, target="/dev/null")
        before = tree_of(host.install_dir)
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2", "adecwatts"),
                               menu(stack), no(), cancel("menu"), *self._change(str(host.docker_dir)),
                               menu("existing"), text(str(toml)), menu(LINK_1), yes()],
                        "--dry-run", *(ARCHIVE_ARGS if archive else ()))
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "ptp", "names", "mv2_action", "names", *["input"] * 6,
                              "mv2_action", "mv2_config", "mv2_port", "summary"]
        assert screens_named(run, "names")[0]["text"] == names_text(host.docker_dir, RECORDED)
        env, cmd = printed_commands(run.stdout)[-1]
        assert cmd[:2] == ["bash", str(host.install_docker_sh)]
        assert {f"MONITORING_DOCKER_DIR={host.docker_dir}", f"ADECWATTS_CONFIG={toml}",
                f"ADECWATTS_PORT={port}"} <= set(env)
        assert_nothing_changed(host, deployment, before)


class TestInstallInPlace:
    """What the tree in INSTALL_DIR lets the wizard offer: install.sh neither overwrites a git
    checkout with an archive nor clones over an archive's tree."""

    REFUSALS = {"git-archive": GIT_REFUSAL, "tree-no-archive": TREE_REFUSAL}

    @pytest.mark.parametrize(("install", "linked"), [
        ("git-archive", False), ("git-archive", True), ("tree-no-archive", False),
    ], ids=["git-archive", "worktree-archive", "tree-no-archive"])
    def test_bare_metal_is_not_offered_and_the_note_says_why(self, host, install, linked):
        kind, archive = INSTALLS[install]
        before = install_in_place(host, "worktree" if linked else kind)
        run = run_setup(host, [yes(), yes(), menu("docker"), checklist("ppk2"), menu("container"),
                               no(), yes()], "--dry-run", *(["--archive", archive] if archive else []))
        assert run.returncode == 0, run.stderr
        (target,) = screens_named(run, "target")
        assert target["items"] == ["docker"]
        reason = self.REFUSALS[install].format(host.install_dir)
        assert target["text"].split("\n\n")[1:] == [f"Not offered: bare metal ({reason})."]
        assert_nothing_changed(host, installed=before)

    @pytest.mark.parametrize("install", list(REFUSALS))
    def test_with_docker_not_offered_either_it_ends(self, host, install):
        host.extra["STUB_ARCH"] = "armv7l"
        kind, archive = INSTALLS[install]
        before = install_in_place(host, kind)
        run = run_setup(host, [yes(), yes()], "--dry-run",
                        *(["--archive", archive] if archive else []))
        assert run.returncode == 1, run.stderr
        assert names(run) == ["infobox", "welcome", "hardware", "msgbox"]
        reason = self.REFUSALS[install].format(host.install_dir)
        assert run.screens[-1]["text"] == (f"Nothing can be installed here: {reason}, and Docker is "
                                           "offered on aarch64 and x86_64 only.")
        assert command_lines(run.stdout) == []
        assert_nothing_changed(host, installed=before)


class TestDataEndpointPort:
    """Typed, the data endpoint's port must differ from the control endpoint's: the service
    cannot listen twice on one. A Pi 4B."""

    @pytest.mark.parametrize(("target", "typed"), [
        ("bare-metal", "127.0.0.1:9100"), ("docker", "127.0.0.1:09100"), ("docker", "127.0.0.2:9100"),
    ], ids=["bare-metal", "docker-leading-zero", "docker-other-host"])
    def test_the_control_endpoint_s_port_is_refused(self, host, target, typed):
        host.model(PI4B)
        before = {"bare-metal": [yes()],
                  "docker": [yes(), text("mon-image"), text("mon-test"), text("mon-project"),
                             text("/srv/mon-test")]}[target]
        run = run_setup(host, [yes(), yes(), menu(target), checklist("ppk2"), *before,
                               text("127.0.0.1:9100"), text(typed), text("127.0.0.1:9101"), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run)[-5:] == ["input", "input", "msgbox", "input", "summary"]
        (box,) = screens_named(run, "msgbox")
        assert box["text"] == (f"{typed}: the control endpoint uses this port. Give the data "
                               "endpoint another one.")
        assert screens_named(run, "input")[-1]["init"] == typed
        env, _ = printed_command(run.stdout)
        assert {"MONITORING_CONTROL_ADDR=127.0.0.1:9100",
                "MONITORING_DATA_ADDR=127.0.0.1:9101"} <= set(env)

    def test_esc_after_the_refusal_keeps_the_pair_before(self, host):
        # Esc without a refusal: TestRecordedDockerRuns's. The next Change starts
        # from the pair before too, the data IP following the control's.
        host.model(PI4B)
        before = recorded_deployment(host)
        names_typed = [text("rec-image"), text("rec-container"), text("rec-project"),
                       text(str(host.docker_dir))]
        run = run_setup(host, [*TO_NAMES, yes(), *names_typed, text("0.0.0.0:9001"),
                               text("0.0.0.0:9001"), esc("inputbox"),
                               checklist("ppk2"), yes(), *names_typed, text("192.0.2.5:9100"),
                               esc("inputbox"), checklist("ppk2"), no(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "names", *["input"] * 6, "msgbox", "input",
                              "drivers", "names", *["input"] * 6, "drivers", "names", "summary"]
        assert [screen["text"] for screen in screens_named(run, "names")] == [
            names_text(host.docker_dir, RECORDED)] * 3
        inits = [screen["init"] for screen in screens_named(run, "input")]
        assert inits[4:7] == ["127.0.0.1:9100", "0.0.0.0:9101", "0.0.0.0:9001"]
        assert inits[11:] == ["127.0.0.1:9100", "192.0.2.5:9101"]
        env, _ = printed_command(run.stdout)
        assert {"MONITORING_CONTROL_ADDR=127.0.0.1:9100",
                "MONITORING_DATA_ADDR=127.0.0.1:9101"} <= set(env)
        assert_nothing_changed(host, before)

    def test_keep_takes_the_recorded_endpoints(self, host):
        # Not typed: a deployment in place on one port, two hosts, is kept.
        host.model(PI4B)
        values = {**RECORDED, "Control endpoint": "127.0.0.1:9100", "Data endpoint": "127.0.0.2:9100"}
        before = recorded_deployment(host, values)
        run = run_setup(host, [*TO_NAMES, no(), yes()])
        assert run.returncode == 0, run.stderr
        assert names(run) == [*START_NAMES, "names", "summary"]
        assert screens_named(run, "names")[0]["text"] == names_text(host.docker_dir, values)
        env, _ = printed_command(run.stdout)
        assert {"MONITORING_CONTROL_ADDR=127.0.0.1:9100",
                "MONITORING_DATA_ADDR=127.0.0.2:9100"} <= set(env)
        assert_nothing_changed(host, before)


class TestTcpServiceInstalledAlready:
    """Bare metal: the TCP service question says when its unit is there already, and what each
    answer does to it. A Pi 4B."""

    QUESTION = ("Run the TCP service (the control and data endpoints of the Docker deployment) on "
                "this host, as the systemd unit monitoring-service?")
    INSTALLED = ("The unit is installed already. No keeps its endpoints: restart it afterwards to "
                 "run the new code. Yes replaces them (/etc/default/monitoring-service) with those "
                 "of the next screens and restarts it.")

    def test_the_unit_and_its_file_are_those_install_sh_writes(self):
        result = source('echo "$TCP_SERVICE_UNIT $TCP_SERVICE_ENV"')
        assert result.stdout == ("/etc/systemd/system/monitoring-service.service "
                                 "/etc/default/monitoring-service\n"), result.stderr

    @pytest.mark.parametrize("installed", [False, True], ids=["absent", "installed"])
    def test_the_question(self, host, installed):
        host.model(PI4B)
        if installed:
            host.tcp_unit.write_text("[Service]\n")
        run = run_setup(host, [yes(), yes(), menu("bare-metal"), checklist("ppk2"), no(), yes()])
        assert run.returncode == 0, run.stderr
        (service,) = screens_named(run, "service")
        assert service["text"].split("\n\n") == [self.QUESTION, *([self.INSTALLED] if installed else [])]
        assert printed_command(run.stdout) == (
            ["DRIVERS=ppk2", "INSTALL_SERVICES=0"], ["bash", str(host.install_sh)])


def test_esc_after_an_empty_driver_list_keeps_the_drivers_chosen(host):
    # The PicoScope alone chosen; back on the list, an empty choice, then Esc:
    # nothing was answered, the list shows the PicoScope alone again.
    host.model(PI4B)
    run = run_setup(host, [yes(), yes(), menu("docker"), checklist("picoscope"),
                           esc("yesno"),        # names: Esc, back to the drivers
                           checklist(),         # none ticked: refused
                           esc("checklist"),    # to the target
                           menu("docker"), checklist("picoscope"), no(), yes()])
    assert run.returncode == 0, run.stderr
    assert names(run) == [*START_NAMES, "names", "drivers", "msgbox", "drivers", "target", "drivers",
                          "names", "summary"]
    assert screens_named(run, "msgbox")[0]["text"] == "Select at least one driver."
    chosen = {"ppk2": "OFF", "picoscope": "ON", "adecwatts": "OFF", "mcp39f": "OFF"}
    assert dict(screens_named(run, "drivers")[-1]["items"]) == chosen
