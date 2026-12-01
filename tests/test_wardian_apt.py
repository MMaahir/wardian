import importlib.util
import subprocess
from pathlib import Path

import pytest

FILES = Path(__file__).resolve().parents[1] / "ansible/roles/wardian_apt/files"


def load(name):
    spec = importlib.util.spec_from_file_location(name, FILES / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def wardian_apt():
    return load("wardian_apt")


@pytest.fixture
def worker(tmp_path, monkeypatch):
    module = load("wardian_apt_worker")
    monkeypatch.setattr(module, "TAINTED", str(tmp_path / "tainted"))
    monkeypatch.setattr(module, "APT_PENDING", str(tmp_path / "apt-pending"))
    return module


@pytest.mark.parametrize(
    "name", ["jq", "libstdc++6", "libc6-dev", "python3.13", "r-base"]
)
def test_accepts_package_names(wardian_apt, name):
    assert wardian_apt.refused_names([name]) == []


@pytest.mark.parametrize(
    "name",
    [
        "-y",
        "--reinstall",
        "-oAPT::Get::Assume-Yes=1",
        "/tmp/jq.deb",  # noqa: S108 - an argument the wrapper must refuse
        "./jq.deb",
        "../jq",
        "jq+",
        "jq-",
        "g++",
        "jq=1.7",
        "jq/resolute",
        "JQ",
        "j",
        "",
        "jq\n",
    ],
)
def test_refuses_anything_else(wardian_apt, name):
    assert wardian_apt.refused_names(["jq", name]) == [name]


def test_refuses_before_running_anything(wardian_apt, monkeypatch, capsys):
    monkeypatch.setattr(wardian_apt.os, "geteuid", lambda: 0)

    def refuse(*args, **kwargs):
        raise AssertionError("ran a subprocess")

    monkeypatch.setattr(wardian_apt.subprocess, "run", refuse)
    assert wardian_apt.main(["--reinstall", "jq"]) == 2
    assert "'--reinstall'" in capsys.readouterr().err


SIMULATION = """\
NOTE: This is only a simulation!
Reading package lists...
The following NEW packages will be installed:
  jq libjq1 libonig5
Inst libonig5 (6.9.10-1 Ubuntu:26.04/resolute [arm64])
Inst libjq1 (1.8.1-1 Ubuntu:26.04/resolute [arm64])
Inst jq (1.8.1-1 Ubuntu:26.04/resolute [arm64])
Conf libonig5 (6.9.10-1 Ubuntu:26.04/resolute [arm64])
Conf libjq1 (1.8.1-1 Ubuntu:26.04/resolute [arm64])
Conf jq (1.8.1-1 Ubuntu:26.04/resolute [arm64])
"""


def test_new_packages_change_nothing_installed(worker):
    assert worker.changes_to_installed(SIMULATION) == []


@pytest.mark.parametrize(
    "line",
    [
        "Inst libc6 [2.42-1] (2.42-2 Ubuntu:26.04/resolute-updates [arm64])",
        "Inst jq [1.8.1-1] (1.8.1-1 Ubuntu:26.04/resolute [arm64])",
        "Remv libfoo1 [1.0-1]",
        "Purg libfoo1 [1.0-1]",
    ],
)
def test_upgrades_reinstalls_and_removals_are_changes(worker, line):
    assert worker.changes_to_installed(SIMULATION + line + "\n") == [line]


class BrokenStderr:
    def write(self, text):
        raise BrokenPipeError

    def flush(self):
        raise BrokenPipeError


@pytest.mark.parametrize("unchanged", [lambda: False, lambda: 1 / 0])
def test_powers_off_even_when_stderr_is_broken(worker, monkeypatch, unchanged):
    calls = []
    monkeypatch.setattr(worker, "firewall_unchanged", unchanged)
    monkeypatch.setattr(worker.sys, "stderr", BrokenStderr())

    def systemctl(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(worker.subprocess, "run", systemctl)
    assert worker.check_firewall() is False
    assert calls == [["/usr/bin/systemctl", "poweroff", "--force"]]


def test_poweroff_falls_back_to_double_force(worker, monkeypatch):
    calls = []

    def systemctl(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0 if len(calls) == 2 else 1)

    monkeypatch.setattr(worker.subprocess, "run", systemctl)
    assert worker.power_off() is True
    assert calls == [
        ["/usr/bin/systemctl", "poweroff", "--force"],
        ["/usr/bin/systemctl", "poweroff", "--force", "--force"],
    ]


def test_poweroff_reports_failure(worker, monkeypatch):
    monkeypatch.setattr(
        worker.subprocess,
        "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 1),
    )
    assert worker.power_off() is False


def test_poweroff_tries_again_when_systemctl_cannot_start(worker, monkeypatch):
    calls = []

    def systemctl(argv, **kwargs):
        calls.append(argv)
        if len(calls) == 1:
            raise OSError("no systemctl")
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(worker.subprocess, "run", systemctl)
    assert worker.power_off() is True
    assert len(calls) == 2


def test_waits_for_the_status_file(wardian_apt, tmp_path, monkeypatch):
    status = tmp_path / "status"
    polls = []

    def is_active(argv, **kwargs):
        polls.append(argv)
        if len(polls) == 2:
            status.write_text("3\n")
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(wardian_apt.subprocess, "run", is_active)
    monkeypatch.setattr(wardian_apt.time, "sleep", lambda seconds: None)
    assert wardian_apt.wait_for("wardian-apt-x", str(status)) == 3


def test_a_worker_that_stops_without_a_status_fails(wardian_apt, tmp_path, monkeypatch):
    monkeypatch.setattr(
        wardian_apt.subprocess,
        "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 3),
    )
    assert wardian_apt.wait_for("wardian-apt-x", str(tmp_path / "status")) == 1


def test_write_and_remove_marker_fsync_file_and_dir(worker, tmp_path, monkeypatch):
    fsynced = []
    real_fsync = worker.os.fsync

    def record_fsync(fd):
        fsynced.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(worker.os, "fsync", record_fsync)
    marker = tmp_path / "apt-pending"
    worker.write_marker(str(marker), "jq\n")
    assert marker.read_text() == "jq\n"
    # Once for the file fd, once for the parent directory fd.
    assert len(fsynced) == 2

    worker.remove_marker(str(marker))
    assert not marker.exists()
    # One more fsync for the parent directory after unlink.
    assert len(fsynced) == 3

    # Removing a missing marker is a no-op.
    worker.remove_marker(str(marker))
    assert len(fsynced) == 3


def test_check_firewall_writes_tainted_before_poweroff(worker, tmp_path, monkeypatch):
    tainted = tmp_path / "tainted"
    monkeypatch.setattr(worker, "TAINTED", str(tainted))
    monkeypatch.setattr(worker, "firewall_unchanged", lambda: False)
    seen_tainted_at_poweroff = []

    def fake_power_off():
        seen_tainted_at_poweroff.append(tainted.exists())
        return True

    monkeypatch.setattr(worker, "power_off", fake_power_off)
    assert worker.check_firewall() is False
    assert seen_tainted_at_poweroff == [True]
    assert "snapshot" in tainted.read_text()


def test_check_firewall_powers_off_even_if_tainted_write_fails(worker, monkeypatch):
    monkeypatch.setattr(worker, "firewall_unchanged", lambda: False)
    monkeypatch.setattr(
        worker,
        "write_marker",
        lambda path, content="", exclusive=False: (_ for _ in ()).throw(
            OSError("rofs")
        ),
    )
    powered = []
    monkeypatch.setattr(worker, "power_off", lambda: (powered.append(True), True)[1])
    assert worker.check_firewall() is False
    assert powered == [True]


def test_worker_writes_and_clears_apt_pending_around_install(
    worker, tmp_path, monkeypatch
):
    state = tmp_path / "state"
    state.mkdir()
    pending = state / "apt-pending"
    tainted = state / "tainted"
    lock = tmp_path / "lock"
    status = tmp_path / "status"

    monkeypatch.setattr(worker, "APT_PENDING", str(pending))
    monkeypatch.setattr(worker, "TAINTED", str(tainted))
    monkeypatch.setattr(worker, "LOCK", str(lock))
    monkeypatch.setattr(worker, "firewall_unchanged", lambda: True)
    monkeypatch.setattr(worker.os, "chdir", lambda path: None)

    saw_pending_during_install = []

    def fake_apt_get(*args, capture=False):
        if args[0] == "update":
            assert not pending.exists()
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        if args[0] == "-s":
            assert not pending.exists()
            return subprocess.CompletedProcess(args, 0, stdout=SIMULATION, stderr="")
        if args[0] == "install":
            saw_pending_during_install.append(pending.exists())
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected apt_get: {args}")

    monkeypatch.setattr(worker, "apt_get", fake_apt_get)

    assert worker.main([str(status), "jq"]) == 0
    assert saw_pending_during_install == [True]
    assert not pending.exists()
    assert not tainted.exists()
    assert status.read_text() == "0\n"


def test_worker_keeps_apt_pending_and_writes_tainted_on_firewall_mismatch(
    worker, tmp_path, monkeypatch
):
    state = tmp_path / "state"
    state.mkdir()
    pending = state / "apt-pending"
    tainted = state / "tainted"
    lock = tmp_path / "lock"
    status = tmp_path / "status"

    monkeypatch.setattr(worker, "APT_PENDING", str(pending))
    monkeypatch.setattr(worker, "TAINTED", str(tainted))
    monkeypatch.setattr(worker, "LOCK", str(lock))
    monkeypatch.setattr(worker, "firewall_unchanged", lambda: False)
    monkeypatch.setattr(worker, "power_off", lambda: True)
    monkeypatch.setattr(worker.os, "chdir", lambda path: None)

    def fake_apt_get(*args, capture=False):
        if args[0] == "-s":
            return subprocess.CompletedProcess(args, 0, stdout=SIMULATION, stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(worker, "apt_get", fake_apt_get)

    assert worker.main([str(status), "jq"]) == 4
    assert pending.exists()
    assert tainted.exists()
    assert status.read_text() == "4\n"


def test_worker_refuses_when_apt_pending_already_exists(worker, tmp_path, monkeypatch):
    pending = tmp_path / "apt-pending"
    pending.write_text("earlier\n")
    lock = tmp_path / "lock"
    status = tmp_path / "status"

    monkeypatch.setattr(worker, "APT_PENDING", str(pending))
    monkeypatch.setattr(worker, "LOCK", str(lock))
    monkeypatch.setattr(worker, "firewall_unchanged", lambda: True)
    monkeypatch.setattr(worker.os, "chdir", lambda path: None)

    def fake_apt_get(*args, capture=False):
        if args[0] == "install":
            raise AssertionError("ran apt-get install despite existing apt-pending")
        if args[0] == "-s":
            return subprocess.CompletedProcess(args, 0, stdout=SIMULATION, stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(worker, "apt_get", fake_apt_get)

    assert worker.main([str(status), "jq"]) == 1
    assert pending.read_text() == "earlier\n"


def test_worker_keeps_apt_pending_when_install_killed_by_signal(
    worker, tmp_path, monkeypatch
):
    pending = tmp_path / "apt-pending"
    lock = tmp_path / "lock"
    status = tmp_path / "status"

    monkeypatch.setattr(worker, "APT_PENDING", str(pending))
    monkeypatch.setattr(worker, "LOCK", str(lock))
    monkeypatch.setattr(worker, "firewall_unchanged", lambda: True)
    monkeypatch.setattr(worker.os, "chdir", lambda path: None)

    def fake_apt_get(*args, capture=False):
        if args[0] == "-s":
            return subprocess.CompletedProcess(args, 0, stdout=SIMULATION, stderr="")
        if args[0] == "install":
            return subprocess.CompletedProcess(args, -9, stdout="", stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(worker, "apt_get", fake_apt_get)

    assert worker.main([str(status), "jq"]) == -9
    assert pending.exists()
