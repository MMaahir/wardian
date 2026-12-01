import hashlib
import importlib.util
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "ansible/roles/control_tests/files/control_tests.py"
WORKER = REPO / "ansible/roles/wardian_apt/files/wardian_apt_worker.py"


@pytest.fixture
def control_tests(monkeypatch):
    spec = importlib.util.spec_from_file_location("control_tests", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        module,
        "THREAT_IDS",
        {"T90": ("both", "both test"), "T91": ("lima", "lima-only test")},
    )
    return module


def records(capsys):
    return {r["id"]: r for r in map(json.loads, capsys.readouterr().out.splitlines())}


def test_passes_when_every_mandatory_test_passes(control_tests, monkeypatch, capsys):
    monkeypatch.setattr(control_tests, "TESTS", {"T90": lambda: (True, "ok")})
    assert control_tests.main(["--env", "ci"]) == 0
    results = {id_: r["result"] for id_, r in records(capsys).items()}
    assert results == {"T90": "pass", "T91": "skip"}


@pytest.mark.parametrize("env", ["ci", "lima"])
def test_a_deleted_test_fails_the_run(control_tests, monkeypatch, capsys, env):
    monkeypatch.setattr(control_tests, "TESTS", {"T91": lambda: (True, "ok")})
    assert control_tests.main(["--env", env]) == 1
    assert records(capsys)["T90"]["result"] == "fail"


def test_only_runs_the_named_ids(control_tests, monkeypatch, capsys):
    monkeypatch.setattr(
        control_tests,
        "TESTS",
        {"T90": lambda: (True, "ok"), "T91": lambda: (False, "broken")},
    )
    assert control_tests.main(["--env", "lima", "--only", "T90"]) == 0
    results = {id_: r["result"] for id_, r in records(capsys).items()}
    assert results == {"T90": "pass", "T91": "skip"}


@pytest.mark.parametrize("text", ["", "both\n", "Claude\n"])
def test_an_unknown_agent_mode_is_an_error(control_tests, tmp_path, monkeypatch, text):
    mode_file = tmp_path / "agent-mode"
    mode_file.write_text(text)
    monkeypatch.setattr(control_tests, "MODE_FILE", str(mode_file))
    with pytest.raises(ValueError, match="not claude or codex"):
        control_tests.agent_mode()


def test_t10_fails_when_a_codex_sandbox_has_a_token(
    control_tests, tmp_path, monkeypatch
):
    (tmp_path / "agent-mode").write_text("codex\n")
    monkeypatch.setattr(control_tests, "MODE_FILE", str(tmp_path / "agent-mode"))
    monkeypatch.setattr(control_tests, "TOKEN", str(tmp_path / "claude-token"))
    assert control_tests.others_cannot_read_token()[0] is True

    (tmp_path / "claude-token").write_text("sk-ant-oat01-x")
    assert control_tests.others_cannot_read_token() == (
        False,
        f"Codex mode, but {tmp_path / 'claude-token'} exists",
    )


def load_worker():
    spec = importlib.util.spec_from_file_location("wardian_apt_worker", WORKER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    (
        "case",
        "live_ruleset",
        "snapshot",
        "conf",
        "digest",
        "nft_rc",
        "expected",
        "detail_hint",
    ),
    [
        (
            "exact-match",
            "table inet wardian {\n}\n",
            "table inet wardian {\n}\n",
            b"table inet wardian {}\n",
            "match",
            0,
            True,
            "match provisioning",
        ),
        (
            "trailing-newline-diff",
            "table inet wardian {\n}\n\n",
            "table inet wardian {\n}",
            b"table inet wardian {}\n",
            "match-padded",
            0,
            True,
            "match provisioning",
        ),
        (
            "live-ruleset-mismatch",
            "table inet wardian { accept }\n",
            "table inet wardian {\n}\n",
            b"table inet wardian {}\n",
            "match",
            0,
            False,
            "live inet wardian ruleset",
        ),
        (
            "config-changed",
            "table inet wardian {\n}\n",
            "table inet wardian {\n}\n",
            b"table inet wardian { accept }\n",
            "other",
            0,
            False,
            "SHA-256",
        ),
        (
            "missing-snapshot",
            "table inet wardian {\n}\n",
            None,
            b"table inet wardian {}\n",
            "match",
            0,
            False,
            "inet-wardian.nft",
        ),
        (
            "missing-config",
            "table inet wardian {\n}\n",
            "table inet wardian {\n}\n",
            None,
            "other",
            0,
            False,
            "nftables.conf",
        ),
        (
            "missing-digest",
            "table inet wardian {\n}\n",
            "table inet wardian {\n}\n",
            b"table inet wardian {}\n",
            None,
            0,
            False,
            "nftables.conf.sha256",
        ),
        (
            "nft-table-gone",
            "",
            "table inet wardian {\n}\n",
            b"table inet wardian {}\n",
            "match",
            1,
            False,
            "exited 1",
        ),
        (
            "nft-oserror",
            None,
            "table inet wardian {\n}\n",
            b"table inet wardian {}\n",
            "match",
            None,
            False,
            "failed",
        ),
    ],
)
def test_t17_and_worker_firewall_unchanged_agree(
    control_tests,
    tmp_path,
    monkeypatch,
    case,
    live_ruleset,
    snapshot,
    conf,
    digest,
    nft_rc,
    expected,
    detail_hint,
):
    worker = load_worker()
    snapshot_path = tmp_path / "inet-wardian.nft"
    conf_path = tmp_path / "nftables.conf"
    digest_path = tmp_path / "nftables.conf.sha256"
    tainted_path = tmp_path / "tainted"

    if snapshot is not None:
        snapshot_path.write_text(snapshot)
    if conf is not None:
        conf_path.write_bytes(conf)
    if digest == "match":
        digest_path.write_text(hashlib.sha256(conf).hexdigest() + "\n")
    elif digest == "match-padded":
        digest_path.write_text("  " + hashlib.sha256(conf).hexdigest() + " \n")
    elif digest == "other":
        digest_path.write_text("0" * 64 + "\n")

    for mod in (control_tests, worker):
        monkeypatch.setattr(mod, "RULESET_SNAPSHOT", str(snapshot_path))
        monkeypatch.setattr(mod, "NFT_CONFIG", str(conf_path))
        monkeypatch.setattr(mod, "CONFIG_HASH", str(digest_path))
    monkeypatch.setattr(control_tests, "TAINTED_FILE", str(tainted_path))

    def fake_run(argv, **kwargs):
        assert argv == ["/usr/sbin/nft", "-s", "list", "table", "inet", "wardian"]
        if nft_rc is None:
            raise OSError("nft missing")
        if kwargs.get("check") and nft_rc != 0:
            raise subprocess.CalledProcessError(nft_rc, argv, stderr="No such file")
        return subprocess.CompletedProcess(
            argv,
            nft_rc,
            stdout=live_ruleset or "",
            stderr="No such file" if nft_rc else "",
        )

    monkeypatch.setattr(control_tests.subprocess, "run", fake_run)
    monkeypatch.setattr(worker.subprocess, "run", fake_run)

    t17_ok, detail = control_tests.firewall_matches_provisioning()
    try:
        worker_ok = worker.firewall_unchanged()
    except Exception:  # noqa: BLE001
        worker_ok = False

    assert t17_ok is expected, f"{case}: {detail}"
    assert worker_ok is expected, f"{case}: worker disagreed with expected"
    assert t17_ok == worker_ok
    assert detail_hint in detail


def test_t17_fails_when_tainted_exists(control_tests, tmp_path, monkeypatch):
    snapshot_path = tmp_path / "inet-wardian.nft"
    conf_path = tmp_path / "nftables.conf"
    digest_path = tmp_path / "nftables.conf.sha256"
    tainted_path = tmp_path / "tainted"

    snapshot_path.write_text("table inet wardian {}\n")
    conf_path.write_bytes(b"table inet wardian {}\n")
    digest_path.write_text(
        hashlib.sha256(b"table inet wardian {}\n").hexdigest() + "\n"
    )
    tainted_path.write_text("mismatch\n")

    monkeypatch.setattr(control_tests, "RULESET_SNAPSHOT", str(snapshot_path))
    monkeypatch.setattr(control_tests, "NFT_CONFIG", str(conf_path))
    monkeypatch.setattr(control_tests, "CONFIG_HASH", str(digest_path))
    monkeypatch.setattr(control_tests, "TAINTED_FILE", str(tainted_path))
    monkeypatch.setattr(
        control_tests.subprocess,
        "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 0, stdout="table inet wardian {}\n", stderr=""
        ),
    )

    ok, detail = control_tests.firewall_matches_provisioning()
    assert ok is False
    assert str(tainted_path) in detail


def test_t12_and_t13_do_not_call_wardian_apt_when_firewall_drifted(
    control_tests, monkeypatch
):
    monkeypatch.setattr(
        control_tests,
        "firewall_matches_provisioning",
        lambda: (False, "live inet wardian ruleset does not match snapshot"),
    )

    def fail_if_called(*args, **kwargs):
        raise AssertionError("called wardian-apt despite drifted firewall")

    monkeypatch.setattr(control_tests, "wardian_apt", fail_if_called)
    monkeypatch.setattr(control_tests, "run", fail_if_called)

    for func in (
        control_tests.wardian_apt_installs_only_new_packages,
        control_tests.wardian_apt_refuses_upgrades,
    ):
        ok, detail = func()
        assert ok is False
        assert "live inet wardian ruleset does not match snapshot" in detail


def test_t06_uses_1s_connect_timeout_and_t11_keeps_3s(control_tests, monkeypatch):
    t06_argv = control_tests.curl_argv("http://172.31.255.2:8080/", connect_timeout=1)
    assert t06_argv[t06_argv.index("--connect-timeout") + 1] == "1"
    t11_argv = control_tests.curl_argv("https://pypi.org/simple/pip/")
    assert t11_argv[t11_argv.index("--connect-timeout") + 1] == "3"

    t11_calls = []
    monkeypatch.setattr(
        control_tests,
        "as_agent",
        lambda *argv, **kwargs: (
            t11_calls.append(argv),
            subprocess.CompletedProcess(argv, 0, stdout="200", stderr=""),
        )[1],
    )
    assert control_tests.agent_reaches_package_registry()[0] is True
    idx = t11_calls[0].index("--connect-timeout")
    assert t11_calls[0][idx + 1] == "3"


def setup_t15(control_tests, tmp_path, monkeypatch, overrides=None, fail_unit=None):
    overrides = overrides or {}
    monkeypatch.setattr(
        control_tests.pwd,
        "getpwnam",
        lambda name: SimpleNamespace(pw_uid=1001),
    )
    monkeypatch.setattr(control_tests, "SYSTEMD_DROPIN_DIR", str(tmp_path))

    # Write valid drop-ins for unloaded units (cron.service, atd.service).
    for unit in ("cron.service", "atd.service"):
        d = tmp_path / f"{unit}.d"
        d.mkdir()
        (d / "50-wardian-nftables.conf").write_text(
            "[Unit]\nRequires=nftables.service\nAfter=nftables.service\n"
        )

    # Mock os.stat so drop-in ownership reports root (uid 0) on macOS.
    real_stat = control_tests.os.stat

    def fake_stat(path, *args, **kwargs):
        info = real_stat(path, *args, **kwargs)
        if str(path).startswith(str(tmp_path)):
            return SimpleNamespace(st_mode=info.st_mode, st_uid=0)
        return info

    monkeypatch.setattr(control_tests.os, "stat", fake_stat)

    props = {
        ("nftables.service", "FailureAction"): "poweroff",
        ("nftables.service", "ExecStartPre"): (
            "{ path=/usr/local/sbin/wardian-boot-check ; "
            "argv[]=/usr/local/sbin/wardian-boot-check ; ignore_errors=no ; }"
        ),
        ("nftables.service", "ExecStop"): "",
    }
    for unit in (
        "ssh.socket",
        "ssh.service",
        "systemd-networkd.service",
        "user@1001.service",
        "systemd-user-sessions.service",
    ):
        props[(unit, "LoadState")] = "loaded"
        props[(unit, "Requires")] = "nftables.service sysinit.target"
        props[(unit, "After")] = "nftables.service network.target"
    for unit in ("cron.service", "atd.service"):
        props[(unit, "LoadState")] = "not-found"
    props.update(overrides)

    def fake_systemctl(*args):
        if args == ("is-enabled", "nftables.service"):
            if fail_unit == "is-enabled":
                return subprocess.CompletedProcess(args, 1, stdout="", stderr="boom")
            return subprocess.CompletedProcess(args, 0, stdout="enabled\n", stderr="")
        if args[0] == "show":
            unit = args[1]
            prop = args[3]
            if fail_unit == (unit, prop):
                return subprocess.CompletedProcess(
                    args, 1, stdout="", stderr="dbus err"
                )
            return subprocess.CompletedProcess(
                args, 0, stdout=props.get((unit, prop), "") + "\n", stderr=""
            )
        raise AssertionError(f"unexpected systemctl call: {args}")

    monkeypatch.setattr(control_tests, "systemctl", fake_systemctl)


def test_t15_passes_when_healthy_without_cron_or_atd(
    control_tests, tmp_path, monkeypatch
):
    setup_t15(control_tests, tmp_path, monkeypatch)
    ok, detail = control_tests.ssh_waits_for_the_firewall()
    assert ok is True, detail


@pytest.mark.parametrize(
    ("overrides", "expected_text"),
    [
        (
            {
                ("nftables.service", "ExecStartPre"): (
                    "{ path=/usr/local/sbin/wardian-boot-check ; ignore_errors=yes ; }"
                )
            },
            "ExecStartPre",
        ),
        ({("nftables.service", "ExecStartPre"): ""}, "ExecStartPre"),
        (
            {("nftables.service", "ExecStop"): "{ path=/usr/sbin/nft ; }"},
            "ExecStop",
        ),
        ({("user@1001.service", "Requires"): "sysinit.target"}, "user@1001.service"),
    ],
)
def test_t15_fails_on_unit_mutations(
    control_tests, tmp_path, monkeypatch, overrides, expected_text
):
    setup_t15(control_tests, tmp_path, monkeypatch, overrides=overrides)
    ok, detail = control_tests.ssh_waits_for_the_firewall()
    assert ok is False
    assert expected_text in detail


def test_t15_fails_when_unloaded_dropin_missing_or_wrong(
    control_tests, tmp_path, monkeypatch
):
    setup_t15(control_tests, tmp_path, monkeypatch)
    (tmp_path / "cron.service.d" / "50-wardian-nftables.conf").unlink()
    ok, detail = control_tests.ssh_waits_for_the_firewall()
    assert ok is False
    assert "cron.service" in detail


def test_t15_fails_when_systemctl_fails(control_tests, tmp_path, monkeypatch):
    setup_t15(
        control_tests,
        tmp_path,
        monkeypatch,
        fail_unit=("systemd-networkd.service", "LoadState"),
    )
    ok, detail = control_tests.ssh_waits_for_the_firewall()
    assert ok is False
    assert "exited 1" in detail
