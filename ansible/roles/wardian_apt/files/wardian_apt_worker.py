"""The wardian-apt worker: installs packages, then checks the firewall.

/usr/local/sbin/wardian-apt checks the package names, then starts this file
as its own transient systemd service:

    python3 -I wardian-apt-worker <status file> <package>...

As a systemd service it runs outside sudo and the caller's session, so no
signal the caller sends through sudo can end it before the firewall check,
and its output goes to a root-only file, not to anything the caller can
block. It writes its exit code to the status file as its last step.

It installs a package only if the transaction adds packages and changes none
that are installed. Afterwards, whether the install worked or not, it checks
the firewall against the snapshot provisioning took, and powers the sandbox
off if it changed. Root owns this file. Standard library only.
"""

import fcntl
import hashlib
import os
import re
import subprocess
import sys

# Every apt-get call gets this environment and nothing else.
ENV = {
    "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
    "HOME": "/root",
    "LC_ALL": "C.UTF-8",
    "DEBIAN_FRONTEND": "noninteractive",
}
# Pattern-Only: a name is a package name, never a regular expression that
# apt-get would match against the archive when no package has that name.
APT_GET = [
    "/usr/bin/apt-get",
    "-o", "DPkg::Lock::Timeout=120",
    "-o", "APT::Cmd::Pattern-Only=true",
]  # fmt: skip
# /run is root's, so agent can't create or replace the lock file.
LOCK = "/run/wardian-apt.lock"
# The nftables role writes CONFIG_HASH; wardian_apt writes RULESET_SNAPSHOT.
RULESET_SNAPSHOT = "/var/lib/wardian/inet-wardian.nft"
CONFIG_HASH = "/var/lib/wardian/nftables.conf.sha256"
NFT_CONFIG = "/etc/nftables.conf"
APT_PENDING = "/var/lib/wardian/apt-pending"
TAINTED = "/var/lib/wardian/tainted"
# In `apt-get -s` output, an Inst line with the installed version in brackets
# upgrades, downgrades or reinstalls a package. Remv and Purg remove one.
CHANGES_INSTALLED = re.compile(r"Inst \S+ \[|Remv |Purg ")
RECREATE_HINT = (
    "Fetch the agent's work and recreate the sandbox to change installed packages."
)


def say(message):
    """Print to stderr, which is the service's log file. A failed write is ignored."""
    try:
        print(message, file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def changes_to_installed(simulation):
    """The lines of `apt-get -s install` output that change an installed package."""
    return [line for line in simulation.splitlines() if CHANGES_INSTALLED.match(line)]


def apt_get(*args, capture=False):
    return subprocess.run(
        [*APT_GET, *args],
        stdin=subprocess.DEVNULL,
        capture_output=capture,
        check=False,
        text=True,
        env=ENV,
    )


def firewall_unchanged():
    ruleset = subprocess.run(
        ["/usr/sbin/nft", "-s", "list", "table", "inet", "wardian"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        text=True,
        env=ENV,
    ).stdout
    with open(RULESET_SNAPSHOT) as f:
        snapshot = f.read()
    with open(NFT_CONFIG, "rb") as f:
        config_hash = hashlib.sha256(f.read()).hexdigest()
    with open(CONFIG_HASH) as f:
        expected_hash = f.read().strip()
    return (
        ruleset.rstrip("\n") == snapshot.rstrip("\n") and config_hash == expected_hash
    )


def fsync_dir(path):
    """Fsync a directory so file creations and removals survive forced poweroff."""
    dir_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def write_marker(path, content="", exclusive=False):
    """Write a marker file and fsync both the file and its directory."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW
    flags |= os.O_EXCL if exclusive else os.O_TRUNC
    fd = os.open(path, flags, 0o644)
    try:
        data = content.encode()
        while data:
            written = os.write(fd, data)
            data = data[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    fsync_dir(os.path.dirname(path))


def remove_marker(path):
    """Remove a marker file and fsync its directory."""
    try:
        os.unlink(path)
    except FileNotFoundError:
        return
    fsync_dir(os.path.dirname(path))


def check_firewall():
    """Power the sandbox off unless the firewall matches the snapshot."""
    try:
        if firewall_unchanged():
            return True
        reason = "the firewall no longer matches its snapshot"
    except Exception as exc:  # noqa: BLE001 - any failure to check is a mismatch
        reason = f"can't check the firewall: {exc!r}"
    try:
        write_marker(TAINTED, f"{reason}\n")
    except Exception as exc:  # noqa: BLE001 - power off even if marking fails
        say(f"wardian-apt: can't write {TAINTED}: {exc!r}")
    if power_off():
        say(f"wardian-apt: {reason}. Powering off.")
    else:
        say(f"wardian-apt: {reason}, and the poweroff failed. Delete the sandbox.")
    return False


def power_off():
    """Return True once systemd has accepted a poweroff.

    A plain `systemctl poweroff` goes through logind, which refuses it while
    anyone holds a block inhibitor, root included. --force asks systemd's
    manager directly, past logind. --force --force, the fallback, calls
    reboot(2) itself to power off.
    """
    for force in (["--force"], ["--force", "--force"]):
        try:
            result = subprocess.run(
                ["/usr/bin/systemctl", "poweroff", *force],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                env=ENV,
            )
        except OSError:
            continue
        if result.returncode == 0:
            return True
    return False


def install(names):
    """Update, simulate, then install. Return (exit_code, apt_pending_written)."""
    if apt_get("update").returncode != 0:
        say("wardian-apt: apt-get update failed")
        return 1, False
    simulation = apt_get(
        "-s", "install", "--no-install-recommends", "--", *names, capture=True
    )
    if simulation.returncode != 0:
        say((simulation.stdout + simulation.stderr).rstrip("\n"))
        return 1, False
    changes = changes_to_installed(simulation.stdout)
    if changes:
        say(
            "wardian-apt: refusing: this would change installed packages:\n  "
            + "\n  ".join(changes)
            + f"\n{RECREATE_HINT}"
        )
        return 3, False
    try:
        write_marker(APT_PENDING, " ".join(names) + "\n", exclusive=True)
    except FileExistsError:
        say(
            f"wardian-apt: refusing: {APT_PENDING} already exists "
            f"(a previous install did not finish). {RECREATE_HINT}"
        )
        return 1, False
    except OSError as exc:
        say(f"wardian-apt: can't write {APT_PENDING}: {exc!r}")
        return 1, False
    return (
        apt_get(
            "install", "-y", "--no-remove", "--no-install-recommends",
            "-o", "Dpkg::Options::=--force-confold",
            "--", *names,
        ).returncode,
        True,
    )  # fmt: skip


def main(argv):
    status_file, *names = argv
    os.chdir("/")
    os.umask(0o022)
    fd = os.open(LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    pending_written = False
    try:
        code, pending_written = install(names)
    finally:
        firewall_ok = check_firewall()
    # Keep apt-pending if apt-get install was killed by a signal (code < 0).
    if firewall_ok and pending_written and code >= 0:
        remove_marker(APT_PENDING)
    code = code if firewall_ok else 4
    # Written then renamed, so the front end never reads a partial file.
    with open(f"{status_file}.tmp", "w") as f:
        f.write(f"{code}\n")
    os.rename(f"{status_file}.tmp", status_file)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
