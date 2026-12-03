import importlib.machinery
import importlib.util
import json
import os
import shlex
import shutil
import stat
import subprocess
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
HELPERS = ROOT / "helpers"
CANONICAL_STORAGE_GSS_HELPER_SHA256 = (
    "f10a58410db9adf851bf028c48977a0a17518328385c6be5d7c89fe3c718cca7"
)


def read(name):
    return (HELPERS / name).read_text()


def load_storage_dispatch():
    path = str(HELPERS / "provi-phase7b-storage-dispatch")
    loader = importlib.machinery.SourceFileLoader("phase7b_storage_dispatch", path)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def load_pod_nfs(tmp_path):
    config = tmp_path / "phase7b-lab-pod-nfs.json"
    config.write_text(json.dumps({
        "runRoot": "/run/provi/lab-test",
        "nasHost": "lab-storage.lab.decs.internal",
        "nasExport": "/294t/dcloud/share/user-share",
        "nasNetwork": "100.100.100.0/24",
        "kdcHost": "192.168.1.197",
        "kdcNetwork": "192.168.1.197/32",
        "mountOptions": "vers=4.0,sec=krb5",
    }))
    config.chmod(0o644)
    source = read("delegates/provi-phase7b-lab-pod-nfs").replace(
        'CONFIG_FILE = "/etc/provi/phase7b-lab-pod-nfs.json"',
        f"CONFIG_FILE = {str(config)!r}",
        1,
    )
    source = source.replace("st.st_uid != 0 or", "st.st_uid != os.getuid() or", 1)
    path = tmp_path / "provi-phase7b-lab-pod-nfs.py"
    path.write_text(source)
    loader = importlib.machinery.SourceFileLoader("phase7b_lab_pod_nfs", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_pod_nfs_skips_nmcli_when_networkmanager_is_absent(monkeypatch, tmp_path):
    module = load_pod_nfs(tmp_path)
    calls = []
    system = SimpleNamespace(run=lambda *args, **kwargs: calls.append((args, kwargs)))
    monkeypatch.setattr(module.shutil, "which", lambda command: None)

    module.keep_veth_unmanaged(system, "pvh001")

    assert calls == []


def test_pod_nfs_keeps_existing_nmcli_call_when_present(monkeypatch, tmp_path):
    module = load_pod_nfs(tmp_path)
    calls = []
    system = SimpleNamespace(run=lambda *args, **kwargs: calls.append((args, kwargs)))
    monkeypatch.setattr(module.shutil, "which", lambda command: "/usr/bin/nmcli")

    module.keep_veth_unmanaged(system, "pvh001")

    assert calls == [
        ((["nmcli", "device", "set", "pvh001", "managed", "no"],), {"check": False})
    ]


def test_node_dispatch_is_lab_only_and_allows_all_ten_workers_before_actions():
    source = read("provi-phase7b-node-dispatch")
    assert "lab1|lab2|lab3|lab4|lab5|lab6|lab7|lab8|lab9|lab10" in source
    assert "excluded node" not in source
    assert source.index('case "$node_name"') < source.index('case "$action"')
    assert "lab-node-v1" in source
    assert "nc -z -w 3 192.168.1.197 88" in source
    assert "nc -z -w 3 100.100.100.100 2049" in source
    assert "probe=ok kdc=reachable nfs=reachable" in source
    for action in (
        "check-identity", "deploy", "remove", "list", "nfs-attach",
        "nfs-detach", "nfs-list", "idmap-group-sync", "probe", "audit-runtime",
    ):
        assert action in source
    for forbidden in ("eval ", "bash -c", "sh -c"):
        assert forbidden not in source
    assert "{{.Status}}" not in source
    assert "{{.State.Status}}" in source
    assert "{{.RestartCount}}" in source
    assert ".Config.Env" not in source
    assert ".Config.Labels" not in source


def test_directory_dispatch_has_only_current_config_server_actions():
    source = read("provi-phase7b-directory-dispatch")
    assert "lab-directory-v1" in source
    for action in (
        "create", "await-replicated", "delete", "group-create",
        "group-addmember", "group-removemember", "probe",
    ):
        assert action in source
    assert "eval " not in source


def test_lab_delegates_are_bundled_and_parameterized_not_farm_hardcoded():
    node = read("delegates/provi-phase7b-lab-node-admin")
    directory = read("delegates/provi-phase7b-lab-directory-admin")
    pod_nfs = read("delegates/provi-phase7b-lab-pod-nfs")
    assert '/etc/provi/phase7b-lab-node.env' in node
    assert '/etc/provi/phase7b-lab-directory.env' in directory
    assert 'REALM="$LAB_KRB5_REALM"' in node
    assert 'REALM="$LAB_KRB5_REALM"' in directory
    assert 'host#lab' in node
    assert 'LAB_NODE_HOME_ROOT_TEMPLATE' in node
    assert '"${LAB_NIS_DOMAIN:-}" == lab' in node
    assert '"${LAB_NIS_DOMAIN:-}" == lab' in directory
    assert '/etc/provi/phase7b-lab-pod-nfs.json' in pod_nfs
    assert 'LAB_CONFIG["nasHost"]' in pod_nfs
    assert 'LAB_CONFIG["nasExport"]' in pod_nfs
    assert 'LAB_CONFIG["nasNetwork"]' in pod_nfs
    assert 'LAB_CONFIG["kdcHost"]' in pod_nfs
    assert 'LAB_CONFIG["kdcNetwork"]' in pod_nfs
    assert 'data["nasHost"] != "lab-storage.lab.decs.internal"' in pod_nfs
    assert 'data["kdcHost"] != "192.168.1.197"' in pod_nfs
    assert 'f"{NAS_HOST}:{NAS_EXPORT}"' in pod_nfs
    assert 'mount_options = f"{MOUNT_OPTS},addr={r[\'nas_ip\']}"' in pod_nfs
    assert '"ip", "route", "add", KDC_NET' in pod_nfs
    assert '"-d", KDC_NET, "-o", r["kdc_uplink_if"]' in pod_nfs
    assert '"-d", KDC_NET, "-j", "ACCEPT"' in pod_nfs
    executable = "\n".join(
        line for text in (node, directory, pod_nfs) for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    )
    for farm_literal in ("FARM.DECS.INTERNAL", "nas.farm.decs.internal", "/volume1/share/user"):
        assert farm_literal not in executable


def test_storage_dispatch_executes_no_shell_and_rejects_outside_root(monkeypatch, tmp_path, capsys):
    module = load_storage_dispatch()
    root = tmp_path / "users"
    root.mkdir()
    monkeypatch.setattr(module, "load_config", lambda: (root, "lab"))
    monkeypatch.setattr(module.os, "geteuid", lambda: 0)

    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "lab-storage-v1 probe")
    assert module.main() == 0
    assert capsys.readouterr().out == "probe=ok\n"

    home = root / "alice"
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", f"lab-storage-v1 sudo mkdir -p {home}")
    assert module.main() == 0
    assert home.is_dir()

    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "lab-storage-v1 sudo rm -rf /tmp/outside")
    with pytest.raises(SystemExit) as exc:
        module.main()
    assert exc.value.code == 64


def test_storage_group_query_matches_exact_current_utils_contract(monkeypatch, tmp_path, capsys):
    module = load_storage_dispatch()
    root = tmp_path / "users"
    root.mkdir()
    monkeypatch.setattr(module, "load_config", lambda: (root, "lab"))
    monkeypatch.setattr(module.os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda argv, **kwargs: SimpleNamespace(returncode=0, stdout="1000 70000\n", stderr=""),
    )
    command = 'printf "%s|%s\\n" alice "$(id -G \'lab\\alice\' 2>/dev/null)"'
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "lab-storage-v1 " + command)
    assert module.main() == 0
    assert capsys.readouterr().out == "alice|1000 70000\n"


def test_storage_dispatch_rejects_symlink_escape(monkeypatch, tmp_path):
    module = load_storage_dispatch()
    root = tmp_path / "users"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (root / "escape").symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(module, "load_config", lambda: (root, "lab"))
    monkeypatch.setattr(module.os, "geteuid", lambda: 0)
    monkeypatch.setenv(
        "SSH_ORIGINAL_COMMAND",
        f"lab-storage-v1 sudo rm -rf {root / 'escape' / 'victim'}",
    )
    with pytest.raises(SystemExit) as exc:
        module.main()
    assert exc.value.code == 64

    root_link = tmp_path / "users-link"
    root_link.symlink_to(root, target_is_directory=True)
    monkeypatch.setattr(module, "load_config", lambda: (root_link, "lab"))
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "lab-storage-v1 probe")
    with pytest.raises(SystemExit) as exc:
        module.main()
    assert exc.value.code == 64


def test_installer_uses_root_owned_forced_sudo_boundary_and_receipted_rollback():
    install = read("install-phase7b-forced-command.sh")
    rollback = read("rollback-phase7b-forced-command.sh")
    assert 'managed_line="restrict,command=\\"sudo -n ${forced_path}\\"' in install
    assert (
        'managed_line="restrict,from=\\"10.240.0.0/16\\",'
        'command=\\"sudo -n ${forced_path}\\"' in install
    )
    assert "NOPASSWD: %s" in install
    assert 'env_keep += "SSH_ORIGINAL_COMMAND"' in install
    assert "install -o root -g root -m 0440" in install
    assert "install -o root -g root -m 0600" in install
    for key in (
        "dispatcher_sha256", "sudoers_sha256", "delegate_sha256",
        "pod_delegate_sha256", "helper_env_sha256", "pod_config_sha256",
        "storage_gss_helper_sha256",
    ):
        assert key in install
        assert key in rollback
    assert "node:lab1|node:lab2|node:lab3|node:lab4|node:lab5|node:lab6|node:lab7|node:lab8|node:lab9|node:lab10" in install
    assert "node helper installation is forbidden" not in install
    assert "directory:lab-ad1" in install
    assert "directory:lab2" not in install
    assert "visudo -cf" in install
    assert 'phase7b-lab-${ROLE}.env' in install
    assert "cleanup_failed_install" in install
    assert "trap cleanup_failed_install EXIT" in install
    assert "trap 'exit 129' HUP" in install
    assert "trap 'exit 130' INT" in install
    assert "trap 'exit 143' TERM" in install
    assert "CREATED_PATHS" in install
    assert "cp -p -- \"$AUTH_BACKUP\" \"$authorized_keys\"" in install
    assert '/var/lib/provi-phase7b-helper/accounts/${ROLE}/${ACCOUNT}' in install
    assert "dedicated helper account must have a locked non-password credential" in install
    assert "dedicated helper account must not have supplementary groups" in install
    assert "this installer never creates accounts" in install
    assert "LAB delegate already exists; refusing to claim any pre-existing file" in install
    assert '[[ ! -e "$delegate" ||' not in install
    assert "stat -c '%U:%G:%a' -- \"$account_home\"" in install
    assert "stat -c '%U:%G:%a:%h' \"$account_home\"" not in install
    assert "dedicated helper account home must be root:root 0755 with one link" not in install
    assert 'install -d -o root -g root -m 0711 "$ssh_dir"' in install
    assert 'chmod 0644 "$authorized_keys"' in install
    assert "pre-existing .ssh must be root:root 0711" in install
    assert "pre-existing authorized_keys must be root:root 0644 with one link" in install
    assert 'install -o root -g root -m 0644 "$tmp" "$authorized_keys"' in rollback


def test_storage_installer_publishes_exact_gss_helper_without_executing_it():
    install = read("install-phase7b-forced-command.sh")
    upgrade = read("upgrade-phase7b-storage-gss-helper.sh")
    helper = HELPERS / "delegates/decs-nfs-flush-gss"

    assert subprocess.run(
        ["sha256sum", str(helper)], capture_output=True, text=True, check=True
    ).stdout.split()[0] == CANONICAL_STORAGE_GSS_HELPER_SHA256
    assert "STORAGE_GSS_HELPER_SHA256='" + CANONICAL_STORAGE_GSS_HELPER_SHA256 + "'" in install
    assert 'install -o root -g root -m 0755 "$storage_gss_source" "$storage_gss_helper"' in install
    assert 'CREATED_PATHS+=("$storage_gss_helper")' in install
    assert 'storage_gss_helper_sha256=%s' in install
    install_lines = install.splitlines()
    for index, line in enumerate(install_lines):
        if line.lstrip().startswith('"$storage_gss_helper"'):
            assert "printf " in install_lines[index - 1]
    assert 'helper_execution_performed=no' in upgrade
    upgrade_lines = upgrade.splitlines()
    for index, line in enumerate(upgrade_lines):
        if line.lstrip().startswith('"$helper"'):
            assert "printf " in upgrade_lines[index - 1]
    assert 'sudo -n /usr/local/sbin/decs-nfs-flush-gss' not in install + upgrade


def test_storage_install_receipts_and_rollback_removes_exact_gss_helper(tmp_path):
    result, prefix, _ = run_installer_with_disposable_root(tmp_path, "storage")

    assert result.returncode == 0, result.stderr
    helper = prefix / "usr/local/sbin/decs-nfs-flush-gss"
    receipt = prefix / "var/lib/provi-phase7b-helper/storage.receipt"
    assert helper.is_file() and not helper.is_symlink()
    assert stat.S_IMODE(helper.stat().st_mode) == 0o755
    assert subprocess.run(
        ["sha256sum", str(helper)], capture_output=True, text=True, check=True
    ).stdout.split()[0] == CANONICAL_STORAGE_GSS_HELPER_SHA256
    receipt_text = receipt.read_text()
    assert f"storage_gss_helper={helper}\n" in receipt_text
    assert (
        "storage_gss_helper_sha256=" + CANONICAL_STORAGE_GSS_HELPER_SHA256 + "\n"
        in receipt_text
    )

    rolled_back = run_rollback_with_disposable_root(prefix, "storage")
    assert rolled_back.returncode == 0, rolled_back.stderr
    assert not helper.exists()


ROLE_ACCOUNTS = {
    "node": "lab-node-helper",
    "directory": "lab-directory-helper",
    "storage": "lab-storage-helper",
}


def run_phase7b_root_command(command, env):
    if os.geteuid() != 0:
        unshare = shutil.which("unshare")
        if not unshare:
            pytest.skip("behavioral installer test needs root or unshare")
        probe = subprocess.run(
            [unshare, "-Ur", "true"], capture_output=True, text=True
        )
        if probe.returncode != 0:
            pytest.skip("unprivileged user namespaces are unavailable")
        command = [unshare, "-Ur", *command]
    return subprocess.run(command, env=env, text=True, capture_output=True)


def run_installer_with_disposable_root(
    tmp_path,
    role,
    home_state="valid",
    *,
    prefix=None,
    config_root_state="absent",
    fail_target=None,
    signal_target=None,
    node_nfs_host="lab-storage.lab.decs.internal",
    node_kdc_host="192.168.1.197",
    node_kdc_network="192.168.1.197/32",
):
    account = ROLE_ACCOUNTS[role]
    prefix = prefix or (tmp_path / "install-root")
    home_parent = prefix / "home"
    account_home = home_parent / account
    if not account_home.exists() and not account_home.is_symlink():
        home_parent.mkdir(parents=True, exist_ok=True)
        if home_state == "symlink":
            outside = tmp_path / "outside-home"
            outside.mkdir(exist_ok=True)
            account_home.symlink_to(outside, target_is_directory=True)
        else:
            account_home.mkdir()
            # A normal directory gains one link for every direct child. This
            # makes the regression explicit: a valid home commonly has nlink > 1.
            (account_home / "existing-child").mkdir()
            account_home.chmod(0o700 if home_state == "mode" else 0o755)

    etc_root = prefix / "etc"
    etc_root.mkdir(parents=True, exist_ok=True)
    etc_root.chmod(0o755)
    config_root = etc_root / "provi"
    if config_root_state == "symlink" and not config_root.is_symlink():
        outside_config = tmp_path / "outside-config-root"
        outside_config.mkdir(exist_ok=True)
        config_root.symlink_to(outside_config, target_is_directory=True)

    public_key = tmp_path / "helper.pub"
    public_key.write_text(
        "ssh-ed25519 "
        "AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA "
        "phase7b-test\n"
    )
    env = os.environ.copy()
    env["PHASE7B_INSTALL_ROOT"] = str(prefix)

    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir(exist_ok=True)
    required_by_role = {
        "node": (
            "base64", "flock", "getent", "ip", "iptables", "kinit", "klist",
            "mount", "nc", "nsenter", "rpc.gssd", "ss", "systemctl",
            "systemd-run", "timeout", "umount", "unshare",
        ),
        "directory": ("base64", "dig", "python3", "samba-tool"),
        "storage": ("id", "python3", "stat", "sudo"),
    }
    true_path = shutil.which("true")
    assert true_path
    for command_name in required_by_role[role]:
        if shutil.which(command_name) is None:
            (fake_bin / command_name).symlink_to(true_path)

    if fail_target is not None or signal_target is not None:
        fake_install = fake_bin / "install"
        fake_install.write_text(
            "#!/bin/bash\n"
            "if [[ -n \"${TEST_SIGNAL_TARGET:-}\" && \"${!#}\" == \"$TEST_SIGNAL_TARGET\" ]]; then\n"
            "  kill -HUP \"$PPID\"\n"
            "  sleep 1\n"
            "  exit 98\n"
            "fi\n"
            "if [[ -n \"${TEST_FAIL_TARGET:-}\" && \"${!#}\" == \"$TEST_FAIL_TARGET\" ]]; then\n"
            "  echo 'injected config publication failure' >&2\n"
            "  exit 97\n"
            "fi\n"
            "exec /usr/bin/install \"$@\"\n"
        )
        fake_install.chmod(0o755)
        if fail_target is not None:
            env["TEST_FAIL_TARGET"] = str(fail_target)
        if signal_target is not None:
            env["TEST_SIGNAL_TARGET"] = str(signal_target)

    env["PATH"] = f"{fake_bin}:{env['PATH']}"

    if home_state == "owner":
        fake_stat = fake_bin / "stat"
        fake_stat.write_text(
            "#!/bin/bash\n"
            "if [[ \"${!#}\" == \"$TEST_ACCOUNT_HOME\" && \"${1:-}\" == -c ]]; then\n"
            "  printf '%s\\n' 'nobody:nogroup:755'\n"
            "  exit 0\n"
            "fi\n"
            "exec /usr/bin/stat \"$@\"\n"
        )
        fake_stat.chmod(0o755)
        env["TEST_ACCOUNT_HOME"] = str(account_home)

    command = [
        str(HELPERS / "install-phase7b-forced-command.sh"),
        "--role", role,
        "--account", account,
        "--public-key-file", str(public_key),
    ]
    if role == "storage":
        command += [
            "--storage-root", "/294t/dcloud/share/user-share",
            "--idmap-domain", "lab",
        ]
    elif role == "directory":
        command += ["--realm", "LAB.DECS.INTERNAL", "--idmap-domain", "lab"]
    else:
        command += [
            "--realm", "LAB.DECS.INTERNAL",
            "--idmap-domain", "lab",
            "--home-root-template", "/home/tako{index}/share/user-share",
            "--nas-host", node_nfs_host,
            "--nas-export", "/294t/dcloud/share/user-share",
            "--nas-network", "100.100.100.0/24",
            "--kdc-host", node_kdc_host,
            "--kdc-network", node_kdc_network,
            "--pod-mount-root", "/run/provi/lab-nfs",
        ]
    result = run_phase7b_root_command(command, env)
    return result, prefix, account_home


def run_rollback_with_disposable_root(prefix, role):
    env = os.environ.copy()
    env["PHASE7B_INSTALL_ROOT"] = str(prefix)
    command = [str(HELPERS / "rollback-phase7b-forced-command.sh"), role]
    return run_phase7b_root_command(command, env)


def test_node_installer_binds_fqdn_mount_identity_and_separate_kdc_route(tmp_path):
    result, prefix, _ = run_installer_with_disposable_root(tmp_path, "node")

    assert result.returncode == 0, result.stderr
    config = json.loads(
        (prefix / "etc/provi/phase7b-lab-pod-nfs.json").read_text()
    )
    assert config == {
        "runRoot": "/run/provi/lab-nfs",
        # These three legacy schema names are retained for installed-helper
        # compatibility; the value is the NFS/Storage server identity.
        "nasHost": "lab-storage.lab.decs.internal",
        "nasExport": "/294t/dcloud/share/user-share",
        "nasNetwork": "100.100.100.0/24",
        "kdcHost": "192.168.1.197",
        "kdcNetwork": "192.168.1.197/32",
        "mountOptions": (
            "rw,hard,vers=4.0,sec=krb5,proto=tcp,rsize=131072,"
            "wsize=131072,timeo=600,retrans=2,nconnect=1"
        ),
    }


@pytest.mark.parametrize(
    ("overrides", "expected_error"),
    [
        ({"node_nfs_host": "100.100.100.100"}, "canonical NFS mount FQDN"),
        ({"node_kdc_host": "192.168.1.196"}, "safe NFS/KDC networks"),
        ({"node_kdc_network": "192.168.1.0/24"}, "safe NFS/KDC networks"),
    ],
)
def test_node_installer_rejects_literal_mount_identity_or_broad_kdc_route(
    tmp_path, overrides, expected_error
):
    result, prefix, _ = run_installer_with_disposable_root(
        tmp_path, "node", **overrides
    )

    assert result.returncode != 0
    assert expected_error in result.stderr
    assert not (prefix / "etc/provi/phase7b-lab-pod-nfs.json").exists()


def make_storage_install_legacy_and_run_gss_upgrade(prefix):
    """Model the deployed pre-helper receipt without changing unrelated bytes."""
    receipt = prefix / "var/lib/provi-phase7b-helper/storage.receipt"
    helper = prefix / "usr/local/sbin/decs-nfs-flush-gss"
    helper.unlink()
    legacy = "".join(
        line for line in receipt.read_text().splitlines(keepends=True)
        if not line.startswith("storage_gss_helper=")
        and not line.startswith("storage_gss_helper_sha256=")
    )
    receipt.write_text(legacy)
    receipt.chmod(0o600)
    env = os.environ.copy()
    env["PHASE7B_INSTALL_ROOT"] = str(prefix)
    command = [str(HELPERS / "upgrade-phase7b-storage-gss-helper.sh")]
    return run_phase7b_root_command(command, env)


def test_legacy_storage_upgrade_is_no_clobber_receipted_and_rollback_safe(tmp_path):
    installed, prefix, _ = run_installer_with_disposable_root(tmp_path, "storage")
    assert installed.returncode == 0, installed.stderr

    upgraded = make_storage_install_legacy_and_run_gss_upgrade(prefix)
    assert upgraded.returncode == 0, upgraded.stderr
    assert "PHASE7B_STORAGE_GSS_HELPER_UPGRADE=success" in upgraded.stdout
    assert "helper_execution_performed=no" in upgraded.stdout

    helper = prefix / "usr/local/sbin/decs-nfs-flush-gss"
    receipt = prefix / "var/lib/provi-phase7b-helper/storage-gss-helper.receipt"
    assert helper.is_file() and not helper.is_symlink()
    assert stat.S_IMODE(helper.stat().st_mode) == 0o755
    assert receipt.is_file() and not receipt.is_symlink()
    assert stat.S_IMODE(receipt.stat().st_mode) == 0o400
    assert subprocess.run(
        ["sha256sum", str(helper)], capture_output=True, text=True, check=True
    ).stdout.split()[0] == CANONICAL_STORAGE_GSS_HELPER_SHA256
    assert "helper_execution_performed=no\n" in receipt.read_text()

    before_helper = helper.read_bytes()
    before_receipt = receipt.read_bytes()
    duplicate_env = os.environ.copy()
    duplicate_env["PHASE7B_INSTALL_ROOT"] = str(prefix)
    duplicate = run_phase7b_root_command(
        [str(HELPERS / "upgrade-phase7b-storage-gss-helper.sh")], duplicate_env
    )
    assert duplicate.returncode != 0
    assert helper.read_bytes() == before_helper
    assert receipt.read_bytes() == before_receipt

    rolled_back = run_rollback_with_disposable_root(prefix, "storage")
    assert rolled_back.returncode == 0, rolled_back.stderr
    assert not helper.exists()
    assert not receipt.exists()


@pytest.mark.parametrize("changed", ("dispatcher", "config"))
def test_legacy_storage_upgrade_fails_closed_on_existing_boundary_drift(
    tmp_path, changed
):
    installed, prefix, _ = run_installer_with_disposable_root(tmp_path, "storage")
    assert installed.returncode == 0, installed.stderr
    helper = prefix / "usr/local/sbin/decs-nfs-flush-gss"
    helper.unlink()
    receipt = prefix / "var/lib/provi-phase7b-helper/storage.receipt"
    receipt.write_text("".join(
        line for line in receipt.read_text().splitlines(keepends=True)
        if not line.startswith("storage_gss_helper=")
        and not line.startswith("storage_gss_helper_sha256=")
    ))
    receipt.chmod(0o600)
    target = (
        prefix / "usr/local/sbin/provi-phase7b-storage-dispatch"
        if changed == "dispatcher"
        else prefix / "etc/provi/phase7b-storage-helper.json"
    )
    target.write_bytes(target.read_bytes() + b"\n")

    env = os.environ.copy()
    env["PHASE7B_INSTALL_ROOT"] = str(prefix)
    result = run_phase7b_root_command(
        [str(HELPERS / "upgrade-phase7b-storage-gss-helper.sh")], env
    )
    assert result.returncode != 0
    assert "changed" in result.stderr
    assert not helper.exists()
    assert not (prefix / "var/lib/provi-phase7b-helper/storage-gss-helper.receipt").exists()


def assert_non_owner_read_only_authorization_path(account_home, role):
    ssh_dir = account_home / ".ssh"
    authorized_keys = ssh_dir / "authorized_keys"
    ssh_mode = stat.S_IMODE(ssh_dir.stat().st_mode)
    key_mode = stat.S_IMODE(authorized_keys.stat().st_mode)

    assert ssh_mode == 0o711
    assert key_mode == 0o644
    # A non-owner can traverse the root-owned directory and read the public
    # authorization line, but cannot list the directory or alter either path.
    assert ssh_mode & stat.S_IXOTH
    assert not ssh_mode & (stat.S_IROTH | stat.S_IWOTH | stat.S_IWGRP)
    assert key_mode & stat.S_IROTH
    assert not key_mode & (stat.S_IWGRP | stat.S_IWOTH)
    assert f"provi-phase7b-{role}" in authorized_keys.read_text()


@pytest.mark.parametrize("role", ("node", "directory", "storage"))
def test_only_directory_authorized_key_is_restricted_to_config_pod_cidr(tmp_path, role):
    result, _, account_home = run_installer_with_disposable_root(tmp_path, role)

    assert result.returncode == 0, result.stderr
    managed_line = (account_home / ".ssh/authorized_keys").read_text().strip()
    if role == "directory":
        assert managed_line.startswith(
            'restrict,from="10.240.0.0/16",command="sudo -n '
            '/usr/local/sbin/provi-phase7b-directory-dispatch" '
        )
    else:
        assert managed_line.startswith(
            f'restrict,command="sudo -n /usr/local/sbin/provi-phase7b-{role}-dispatch" '
        )
        assert 'from=' not in managed_line


@pytest.mark.parametrize("role", ("node", "directory", "storage"))
def test_installed_authorization_path_is_non_owner_readable_but_not_writable(
    tmp_path, role
):
    result, _, account_home = run_installer_with_disposable_root(tmp_path, role)

    assert result.returncode == 0, result.stderr
    assert_non_owner_read_only_authorization_path(account_home, role)


@pytest.mark.parametrize("role", ("node", "directory", "storage"))
def test_install_rollback_and_same_input_retry_preserve_authorization_modes(
    tmp_path, role
):
    prefix = tmp_path / "install-root"
    first, prefix, account_home = run_installer_with_disposable_root(
        tmp_path, role, prefix=prefix
    )
    assert first.returncode == 0, first.stderr
    assert_non_owner_read_only_authorization_path(account_home, role)
    authorized_keys = account_home / ".ssh/authorized_keys"
    installed_content = authorized_keys.read_text()

    duplicate, _, _ = run_installer_with_disposable_root(
        tmp_path, role, prefix=prefix
    )
    assert duplicate.returncode != 0
    assert "receipt already exists" in duplicate.stderr
    assert authorized_keys.read_text() == installed_content
    assert_non_owner_read_only_authorization_path(account_home, role)

    rolled_back = run_rollback_with_disposable_root(prefix, role)
    assert rolled_back.returncode == 0, rolled_back.stderr
    assert "PHASE7B_HELPER_ROLLBACK=success" in rolled_back.stdout
    assert stat.S_IMODE((account_home / ".ssh").stat().st_mode) == 0o711
    assert stat.S_IMODE(authorized_keys.stat().st_mode) == 0o644
    assert authorized_keys.read_text() == ""
    assert authorized_keys.stat().st_mode & stat.S_IROTH
    assert not authorized_keys.stat().st_mode & (stat.S_IWGRP | stat.S_IWOTH)

    duplicate_rollback = run_rollback_with_disposable_root(prefix, role)
    assert duplicate_rollback.returncode != 0
    assert "exact install receipt is absent" in duplicate_rollback.stderr
    assert stat.S_IMODE(authorized_keys.stat().st_mode) == 0o644

    retried, _, _ = run_installer_with_disposable_root(
        tmp_path, role, prefix=prefix
    )
    assert retried.returncode == 0, retried.stderr
    managed_lines = [
        line for line in authorized_keys.read_text().splitlines()
        if line.endswith(f" provi-phase7b-{role}")
    ]
    assert len(managed_lines) == 1
    assert_non_owner_read_only_authorization_path(account_home, role)


def run_storage_installer_with_disposable_root(tmp_path, home_state):
    result, _, account_home = run_installer_with_disposable_root(
        tmp_path, "storage", home_state
    )
    return result, account_home


def test_installer_accepts_valid_account_home_with_normal_directory_link_count(tmp_path):
    result, account_home = run_storage_installer_with_disposable_root(tmp_path, "valid")

    assert account_home.stat().st_nlink >= 3
    assert result.returncode == 0, result.stderr
    assert "PHASE7B_HELPER_INSTALL=success" in result.stdout


@pytest.mark.parametrize(
    ("home_state", "expected_error"),
    [
        ("mode", "must be owned by root:root with mode 0755"),
        ("owner", "must be owned by root:root with mode 0755"),
        ("symlink", "must be a non-symlink directory"),
    ],
)
def test_installer_rejects_unsafe_account_home_metadata(
    tmp_path, home_state, expected_error
):
    result, _ = run_storage_installer_with_disposable_root(tmp_path, home_state)

    assert result.returncode != 0
    assert expected_error in result.stderr


@pytest.mark.parametrize(
    ("role", "expected_configs"),
    [
        ("node", ("phase7b-lab-node.env", "phase7b-lab-pod-nfs.json")),
        ("directory", ("phase7b-lab-directory.env",)),
        ("storage", ("phase7b-storage-helper.json",)),
    ],
)
def test_installer_creates_common_config_root_for_every_role(
    tmp_path, role, expected_configs
):
    result, prefix, _ = run_installer_with_disposable_root(tmp_path, role)

    assert result.returncode == 0, result.stderr
    assert "PHASE7B_HELPER_INSTALL=success" in result.stdout
    config_root = prefix / "etc/provi"
    assert config_root.is_dir() and not config_root.is_symlink()
    assert config_root.stat().st_mode & 0o777 == 0o755
    for name in expected_configs:
        assert (config_root / name).is_file()
    assert (prefix / f"var/lib/provi-phase7b-helper/{role}.receipt").is_file()


@pytest.mark.parametrize("role", ("node", "directory", "storage"))
def test_installer_rejects_a_symlink_common_config_root_without_escape(tmp_path, role):
    result, prefix, account_home = run_installer_with_disposable_root(
        tmp_path, role, config_root_state="symlink"
    )

    assert result.returncode != 0
    assert "config root must be a non-symlink directory" in result.stderr
    assert not any((tmp_path / "outside-config-root").iterdir())
    assert not (prefix / f"usr/local/sbin/provi-phase7b-{role}-dispatch").exists()
    assert not (account_home / ".ssh").exists()


def test_node_config_publish_failure_rolls_back_then_exact_retry_succeeds(tmp_path):
    prefix = tmp_path / "install-root"
    fail_target = prefix / "etc/provi/phase7b-lab-node.env"
    failed, prefix, account_home = run_installer_with_disposable_root(
        tmp_path, "node", prefix=prefix, fail_target=fail_target
    )

    assert failed.returncode == 97
    assert "injected config publication failure" in failed.stderr
    assert not (prefix / "etc/provi").exists()
    assert not (prefix / "usr/local/sbin/provi-phase7b-node-dispatch").exists()
    assert not (prefix / "usr/local/sbin/provi-phase7b-lab-node-admin").exists()
    assert not (prefix / "usr/local/sbin/provi-phase7b-lab-pod-nfs").exists()
    assert not (prefix / "etc/sudoers.d/provi-phase7b-node-lab-node-helper").exists()
    assert not (prefix / "var/lib/provi-phase7b-helper/node.receipt").exists()
    assert not (account_home / ".ssh").exists()

    retried, _, _ = run_installer_with_disposable_root(
        tmp_path, "node", prefix=prefix
    )
    assert retried.returncode == 0, retried.stderr
    assert "PHASE7B_HELPER_INSTALL=success" in retried.stdout
    assert (prefix / "etc/provi/phase7b-lab-node.env").is_file()
    assert (prefix / "etc/provi/phase7b-lab-pod-nfs.json").is_file()
    assert (prefix / "var/lib/provi-phase7b-helper/node.receipt").is_file()


def test_installer_hup_routes_through_exit_rollback(tmp_path):
    prefix = tmp_path / "install-root"
    signal_target = prefix / "etc/provi/phase7b-lab-node.env"
    interrupted, prefix, account_home = run_installer_with_disposable_root(
        tmp_path, "node", prefix=prefix, signal_target=signal_target
    )

    assert interrupted.returncode == 129, interrupted.stderr
    assert not (prefix / "etc/provi").exists()
    assert not (prefix / "usr/local/sbin/provi-phase7b-node-dispatch").exists()
    assert not (prefix / "usr/local/sbin/provi-phase7b-lab-node-admin").exists()
    assert not (prefix / "usr/local/sbin/provi-phase7b-lab-pod-nfs").exists()
    assert not (prefix / "etc/sudoers.d/provi-phase7b-node-lab-node-helper").exists()
    assert not (prefix / "var/lib/provi-phase7b-helper/node.receipt").exists()
    assert not (account_home / ".ssh").exists()


def test_helper_dependencies_are_required_only_by_the_actions_that_use_them():
    install = read("install-phase7b-forced-command.sh")
    node = read("delegates/provi-phase7b-lab-node-admin")
    directory = read("delegates/provi-phase7b-lab-directory-admin")

    # Neither command is used by the directory delegate, and testparm is only
    # needed by the node delegate's idmap-group-sync action on Samba members.
    assert "ldbsearch" not in install
    assert "ldbsearch" not in directory
    assert "testparm" not in install
    assert "SMB_CONF=/etc/samba/smb.conf" in node
    assert '[[ ! -e "$SMB_CONF" && ! -L "$SMB_CONF" ]]' in node
    assert "default_domain=No" in node
    assert 'testparm_path="$(command -v testparm 2>/dev/null || true)"' in node
    assert '[[ "$testparm_path" == /* && -f "$testparm_path" && -x "$testparm_path" ]]' in node
    assert (
        'if ! default_domain="$("$testparm_path" -s '
        "--parameter-name='winbind use default domain' \"$SMB_CONF\" 2>/dev/null)\"; then"
        in node
    )

    idmap_block = node.split("  idmap-group-sync)", 1)[1]
    idmap_block = idmap_block.split("    # 운영, 실험 스택", 1)[0]
    assert 'case "$default_domain" in' in idmap_block
    assert "Yes) ;;" in idmap_block
    assert 'No) echo "idmap_group_state=skipped"; exit 0 ;;' in idmap_block
    assert "cannot parse 'winbind use default domain'" in idmap_block
    assert "cannot read 'winbind use default domain'" in idmap_block
    assert "install" not in idmap_block


def test_directory_helper_resolves_samdb_from_loaded_samba_private_dir():
    directory = read("delegates/provi-phase7b-lab-directory-admin")

    assert "/var/lib/samba/private/sam.ldb" not in directory
    assert directory.count("lp.private_path('sam.ldb')") == 5


def run_idmap_group_sync(tmp_path, *, smb_conf, testparm_output=None, testparm_rc=0):
    """Execute the delegate's exact idmap action body against disposable paths."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    flock = shutil.which("flock")
    assert flock, "behavioral delegate tests require flock"
    (fake_bin / "flock").symlink_to(flock)

    idmapd = tmp_path / "idmapd.conf"
    original_idmapd = "[General]\nDomain = localdomain\n\n[Static]\n"
    idmapd.write_text(original_idmapd)
    smb = tmp_path / "smb.conf"
    if smb_conf:
        smb.write_text("[global]\nwinbind use default domain = yes\n")

    if testparm_output is not None:
        testparm = fake_bin / "testparm"
        testparm.write_text(
            "#!/bin/bash\n"
            f"printf '%s\\n' \"$@\" > {shlex.quote(str(tmp_path / 'testparm.args'))}\n"
            "printf '%s' \"$FAKE_TESTPARM_OUTPUT\"\n"
            "exit \"$FAKE_TESTPARM_RC\"\n"
        )
        testparm.chmod(0o755)

    node = read("delegates/provi-phase7b-lab-node-admin")
    action = node.split("  idmap-group-sync)", 1)[1]
    action = action.split("\n    ;;\n  *)", 1)[0]
    action = textwrap.dedent(action)
    assert action.count("IDMAPD_CONF=/etc/idmapd.conf") == 1
    assert action.count("SMB_CONF=/etc/samba/smb.conf") == 1
    assert action.count("exec 9>/run/lock/ailab-idmapd.lock") == 1
    action = action.replace(
        "IDMAPD_CONF=/etc/idmapd.conf",
        f"IDMAPD_CONF={shlex.quote(str(idmapd))}",
        1,
    ).replace(
        "SMB_CONF=/etc/samba/smb.conf",
        f"SMB_CONF={shlex.quote(str(smb))}",
        1,
    ).replace(
        "exec 9>/run/lock/ailab-idmapd.lock",
        f"exec 9>{shlex.quote(str(tmp_path / 'idmapd.lock'))}",
        1,
    )
    script = "set -euo pipefail\nLAB_NIS_DOMAIN=lab\n" + action
    env = {
        "PATH": str(fake_bin),
        "FAKE_TESTPARM_OUTPUT": testparm_output or "",
        "FAKE_TESTPARM_RC": str(testparm_rc),
    }
    result = subprocess.run(
        ["/bin/bash", "-c", script], input="", env=env, text=True, capture_output=True
    )
    args_path = tmp_path / "testparm.args"
    parser_args = args_path.read_text().splitlines() if args_path.exists() else None
    return result, idmapd.read_text(), original_idmapd, parser_args


def test_idmap_group_sync_skips_without_samba_config_or_testparm(tmp_path):
    result, idmapd, original, parser_args = run_idmap_group_sync(
        tmp_path, smb_conf=False
    )

    assert result.returncode == 0
    assert result.stdout == "idmap_group_state=skipped\n"
    assert parser_args is None
    assert idmapd == original


@pytest.mark.parametrize(
    ("testparm_output", "expected_stdout"),
    [("Yes\n", ""), ("No\n", "idmap_group_state=skipped\n")],
)
def test_idmap_group_sync_parses_the_exact_present_samba_config(
    tmp_path, testparm_output, expected_stdout
):
    result, idmapd, original, parser_args = run_idmap_group_sync(
        tmp_path, smb_conf=True, testparm_output=testparm_output
    )

    assert result.returncode == 0
    assert result.stdout == expected_stdout
    assert parser_args == [
        "-s",
        "--parameter-name=winbind use default domain",
        str(tmp_path / "smb.conf"),
    ]
    assert idmapd == original


@pytest.mark.parametrize(
    ("testparm_output", "testparm_rc", "expected_error"),
    [
        (None, 0, "testparm is unavailable"),
        ("Yes\n", 23, "cannot parse 'winbind use default domain'"),
        ("yes\n", 0, "cannot read 'winbind use default domain': yes"),
    ],
)
def test_idmap_group_sync_fails_closed_without_changing_idmapd(
    tmp_path, testparm_output, testparm_rc, expected_error
):
    result, idmapd, original, parser_args = run_idmap_group_sync(
        tmp_path,
        smb_conf=True,
        testparm_output=testparm_output,
        testparm_rc=testparm_rc,
    )

    assert result.returncode != 0
    assert expected_error in result.stderr
    assert idmapd == original
    if testparm_output is None:
        assert parser_args is None
    else:
        assert parser_args == [
            "-s",
            "--parameter-name=winbind use default domain",
            str(tmp_path / "smb.conf"),
        ]


def test_exact_lab_storage_and_idmap_contract_is_consistent():
    install = read("install-phase7b-forced-command.sh")
    storage = read("provi-phase7b-storage-dispatch")
    readme = read("README.md")
    for text in (install, storage, readme):
        assert "/294t/dcloud/share/user-share" in text
        assert "lab" in text
    assert "lab-storage.lab.decs.internal" in install
    assert "lab-storage.lab.decs.internal" in readme
    assert "100.100.100.100" in readme
    assert "192.168.1.197/32" in install
    assert "192.168.1.197/32" in readme
    assert "/294t/lab/users" not in readme
    assert "--idmap-domain LAB" not in readme
    assert 'root != Path("/294t/dcloud/share/user-share")' in storage
    assert 'domain != "lab"' in storage
    assert "O_NOFOLLOW" in storage
    assert "dir_fd=" in storage
    assert "open_root_fd" in storage
    assert 'run(["sudo", "-n", "mkdir"' not in storage
    assert 'run(["sudo", "-n", "chown"' not in storage
    assert 'run(["sudo", "-n", "chmod"' not in storage
    assert 'run(["sudo", "-n", "rm"' not in storage
    assert "/home/tako{index}/share/user-share" in install


def test_storage_mutations_are_fd_relative_and_do_not_spawn_pathname_sudo(
    monkeypatch, tmp_path
):
    module = load_storage_dispatch()
    root = tmp_path / "users"
    root.mkdir()
    target = root / "alice"
    monkeypatch.setattr(module, "load_config", lambda: (root, "lab"))
    monkeypatch.setattr(module.os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        module,
        "run",
        lambda *args, **kwargs: pytest.fail("pathname mutation must not spawn a process"),
    )

    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", f"lab-storage-v1 sudo mkdir -p {target}")
    assert module.main() == 0
    assert target.is_dir()

    chowns = []
    monkeypatch.setattr(module.os, "fchown", lambda fd, uid, gid: chowns.append((uid, gid)))
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", f"lab-storage-v1 sudo chown 20001:20001 {target}")
    assert module.main() == 0
    assert chowns == [(20001, 20001)]

    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", f"lab-storage-v1 sudo chmod 711 {target}")
    assert module.main() == 0
    assert target.stat().st_mode & 0o777 == 0o711

    (target / "file").write_text("owned")
    outside = tmp_path / "outside"
    outside.mkdir()
    (target / "link").symlink_to(outside, target_is_directory=True)
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", f"lab-storage-v1 sudo rm -rf {target}")
    assert module.main() == 0
    assert not target.exists()
    assert outside.is_dir()


def test_storage_mutation_stays_on_open_root_if_configured_path_is_swapped(tmp_path):
    module = load_storage_dispatch()
    root = tmp_path / "users"
    root.mkdir()
    original_home = root / "alice"
    original_home.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_home = outside / "alice"
    outside_home.mkdir()

    root_fd = module.open_root_fd(root)
    moved = tmp_path / "users-opened"
    root.rename(moved)
    root.symlink_to(outside, target_is_directory=True)
    try:
        module.chmod_home(root_fd, "alice")
    finally:
        os.close(root_fd)

    assert (moved / "alice").stat().st_mode & 0o777 == 0o711
    assert outside_home.stat().st_mode & 0o777 != 0o711


def test_storage_mutation_refuses_a_symlink_home_target(monkeypatch, tmp_path):
    module = load_storage_dispatch()
    root = tmp_path / "users"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    target = root / "alice"
    target.symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(module, "load_config", lambda: (root, "lab"))
    monkeypatch.setattr(module.os, "geteuid", lambda: 0)
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", f"lab-storage-v1 sudo chmod 711 {target}")
    with pytest.raises(SystemExit) as exc:
        module.main()
    assert exc.value.code == 64


def test_install_and_rollback_do_not_touch_runtime_services_mounts_or_containers():
    combined = (
        read("install-phase7b-forced-command.sh")
        + read("upgrade-phase7b-storage-gss-helper.sh")
        + read("rollback-phase7b-forced-command.sh")
    )
    for forbidden in (
        "docker stop", "docker restart", "docker rm", "systemctl restart",
        "systemctl stop", "systemctl start", "\nmount ", "\numount ",
        "decs-lab-nfs-client",
    ):
        assert forbidden not in combined


@pytest.mark.parametrize(
    "script",
    [
        "provi-phase7b-node-dispatch",
        "provi-phase7b-directory-dispatch",
        "install-phase7b-forced-command.sh",
        "upgrade-phase7b-storage-gss-helper.sh",
        "rollback-phase7b-forced-command.sh",
        "delegates/provi-phase7b-lab-node-admin",
        "delegates/provi-phase7b-lab-directory-admin",
    ],
)
def test_shell_artifact_parses(script):
    subprocess.run(["bash", "-n", str(HELPERS / script)], check=True)


@pytest.mark.parametrize(
    "script",
    ["provi-phase7b-storage-dispatch", "delegates/provi-phase7b-lab-pod-nfs"],
)
def test_python_artifact_compiles(script):
    subprocess.run(["python3", "-m", "py_compile", str(HELPERS / script)], check=True)


def test_home_preparation_dispatch_limits_profile_root_and_arguments(monkeypatch, tmp_path):
    module = load_storage_dispatch()
    monkeypatch.setattr(module, "load_config", lambda: (tmp_path, "lab"))
    monkeypatch.setattr(module.os, "geteuid", lambda: 0)
    calls = []
    monkeypatch.setattr(module, "run", lambda argv: calls.append(argv) or 0)
    helper = "/usr/local/sbin/decs-prepare-home"
    args = [helper, "provi", "verify", str(tmp_path / "alice"), "11001", "11002"]
    def dispatch(argv):
        monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "lab-storage-v1 sudo -n " + shlex.join(argv))
        return module.main()
    assert dispatch(args) == 0
    for field, value in [(1, "uidctl"), (2, "delete"), (3, "/outside/alice"), (4, "-1")]:
        invalid = args.copy()
        invalid[field] = value
        with pytest.raises(SystemExit):
            dispatch(invalid)
    assert calls == [args]


@pytest.mark.parametrize("node_name", ["lab1", "lab5", "lab10"])
def test_lab_node_dispatch_validates_both_ids_before_calling_delegate(node_name, tmp_path):
    delegate = tmp_path / "delegate"
    delegate.write_text('#!/bin/bash\nprintf "%s" "$SSH_ORIGINAL_COMMAND"\n')
    delegate.chmod(0o755)
    script = read("provi-phase7b-node-dispatch").replace("/bin/hostname -s", f"printf {node_name}").replace(
        "/usr/local/sbin/provi-phase7b-lab-node-admin", str(delegate))
    def call(args):
        return subprocess.run(["bash", "-c", script], env={**os.environ,"SSH_ORIGINAL_COMMAND":"lab-node-v1 "+args}, capture_output=True, text=True)
    for args in ("check-identity alice 10104 10103", "deploy alice 10104 10103",
                 "check-identity alice 21006 21005", "deploy alice 21006 21005", "deploy alice 21006"):
        result = call(args)
        assert result.returncode == 0 and result.stdout == args
    for args in ("deploy alice 21006 0", "deploy alice 21006 65534", "check-identity alice 21006 11000",
                 "deploy alice 10104", "deploy alice 010104", "deploy alice 10104 21005", "deploy alice 21006 21005 extra"):
        assert call(args).returncode != 0


def test_lab_node_dispatch_rejects_noncanonical_worker_before_action():
    script = read("provi-phase7b-node-dispatch").replace(
        "/bin/hostname -s", "printf lab11"
    )
    result = subprocess.run(
        ["bash", "-c", script],
        env={**os.environ, "SSH_ORIGINAL_COMMAND": "lab-node-v1 probe"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 64
    assert "unreviewed LAB node identity: lab11" in result.stderr


@pytest.mark.parametrize("case,ok", [("matching", True), ("uidctl_pair", True), ("foreign_uid_group", False), ("missing", False), ("changed_gid", False),
                                     ("shared_primary", False), ("group_alias", False), ("protected", False),
                                     ("replaced_after_export", False)])
def test_directory_legacy_reader_checks_unique_unix_identity_before_export(case, ok, tmp_path):
    helper = read("delegates/provi-phase7b-lab-directory-admin")
    config = tmp_path / "config"
    config.write_text("LAB_KRB5_REALM=LAB.TEST\nLAB_NIS_DOMAIN=lab\n")
    helper = helper.replace("CONFIG=/etc/provi/phase7b-lab-directory.env", f"CONFIG={config}")
    helper = helper.replace('$(stat -c \'%U:%G:%a:%h\' "$CONFIG")', "root:root:644:1")
    # Exercise the actual delegate and embedded read-only query using test LDAP and samba-tool processes.
    package = tmp_path / "samba"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "auth.py").write_text("def system_session(): return None\n")
    (package / "param.py").write_text(
        "class LoadParm:\n"
        "    def load_default(self): pass\n"
        "    def private_path(self, name):\n"
        "        assert name == 'sam.ldb'\n"
        "        return '/test/active-private/sam.ldb'\n"
    )
    (package / "samdb.py").write_text(textwrap.dedent("""
        import os
        class SamDB:
            def __init__(self, **kwargs):
                assert kwargs['url'] == '/test/active-private/sam.ldb'
            def search(self, expression, attrs):
                case = os.environ['TEST_CASE']
                if 'objectClass=user' in expression:
                    assert all(v in expression for v in ('uidNumber=10104', 'gidNumber=10103', 'sAMAccountName=alice'))
                    user = {'sAMAccountName':[b'alice'], 'uidNumber':[b'10104'], 'gidNumber':[b'10103'],
                            'userAccountControl':[b'512'], 'objectGUID':[b'u' * 16]}
                    if case == 'replaced_after_export' and os.path.exists(os.environ['CALLS']):
                        user['objectGUID'] = [b'x' * 16]
                    if case == 'missing': return []
                    if case == 'protected': user['adminCount'] = [b'1']
                    if case == 'changed_gid': user['gidNumber'] = [b'10109']
                    if case == 'shared_primary': return [user, dict(user, sAMAccountName=[b'other'], uidNumber=[b'10999'])]
                    return [user]
                assert 'gidNumber=10103' in expression
                group = {'sAMAccountName':[b'aliceg'], 'gidNumber':[b'10103'], 'objectGUID':[b'g' * 16]}
                if case in ('uidctl_pair', 'foreign_uid_group'):
                    extra = {'sAMAccountName':[b'alice_gid'], 'gidNumber':[b'10104'], 'objectGUID':[b'p' * 16]}
                    if case == 'foreign_uid_group': extra['member'] = [b'CN=other,DC=lab']
                    return [group, extra]
                return [group, group] if case == 'group_alias' else [group]
    """))
    samba = tmp_path / "samba-tool"
    log = tmp_path / "calls"
    samba.write_text('#!/bin/sh\necho "$1 $2" >> "$CALLS"\n'
                     '[ "$1" = domain ] && [ "$2" = exportkeytab ] || exit 91\n'
                     'printf dummy > "$3"\n')
    samba.chmod(0o755)
    env = dict(os.environ, PYTHONPATH=str(tmp_path), PATH=f"{tmp_path}:{os.environ['PATH']}",
               TEST_CASE=case, CALLS=str(log))
    def call(command):
        return subprocess.run(["bash", "-c", helper], env=dict(env, SSH_ORIGINAL_COMMAND=command),
                              text=True, capture_output=True)
    for command in ("verify-existing", "export-existing"):
        result = call(f"{command} alice 10104 10103 aliceg")
        assert (result.returncode == 0) == (ok or (case == "replaced_after_export" and command == "verify-existing")), result.stderr
        if result.returncode:
            assert not result.stdout
    assert (log.read_text().splitlines() if log.exists() else []) == (["domain exportkeytab"] if ok or case == "replaced_after_export" else [])
    for command in ("prepare alice 10104 10103", "create alice 10104 10103", "group-create aliceg 10103"):
        assert call(command).returncode != 0
    assert (log.read_text().splitlines() if log.exists() else []) == (["domain exportkeytab"] if ok or case == "replaced_after_export" else [])


@pytest.mark.parametrize(
    ("case", "allowed", "error"),
    [
        ("managed", True, None),
        ("absent", True, None),
        ("protected", False, "protected account"),
        ("service", False, "service account"),
        ("disabled", False, "disabled account"),
        ("machine", False, "machine or domain-controller"),
        ("dc", False, "machine or domain-controller"),
        ("legacy", False, "legacy or unmanaged Unix identity"),
        ("missing_uid", False, "legacy or unmanaged Unix identity"),
        ("missing_marker", False, "managed markers"),
        ("no_private_group", False, "unique managed private group"),
    ],
)
def test_directory_delete_only_removes_ordinary_managed_users(
    case, allowed, error, tmp_path
):
    helper = read("delegates/provi-phase7b-lab-directory-admin")
    config = tmp_path / "config"
    config.write_text("LAB_KRB5_REALM=LAB.TEST\nLAB_NIS_DOMAIN=lab\n")
    helper = helper.replace(
        "CONFIG=/etc/provi/phase7b-lab-directory.env", f"CONFIG={config}"
    ).replace('$(stat -c \'%U:%G:%a:%h\' "$CONFIG")', "root:root:644:1")
    package = tmp_path / "samba"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "auth.py").write_text("def system_session(): return None\n")
    (package / "param.py").write_text(
        "class LoadParm:\n"
        "    def load_default(self): pass\n"
        "    def private_path(self, name):\n"
        "        assert name == 'sam.ldb'\n"
        "        return '/test/active-private/sam.ldb'\n"
    )
    (tmp_path / "ldb.py").write_text("SCOPE_SUBTREE = 2\n")
    (package / "samdb.py").write_text(textwrap.dedent("""
        import os

        class Row(dict):
            dn = 'CN=alice,DC=lab,DC=test'

        class SamDB:
            def __init__(self, **kwargs):
                assert kwargs['url'] == '/test/active-private/sam.ldb'
                self.log = os.environ['DELETE_LOG']
            def _record(self, value):
                with open(self.log, 'a') as stream:
                    stream.write(value + '\\n')
            def transaction_start(self): self._record('start')
            def transaction_commit(self): self._record('commit')
            def transaction_cancel(self): self._record('cancel')
            def domain_dn(self): return 'DC=lab,DC=test'
            def search(self, **kwargs):
                assert kwargs['base'] == 'DC=lab,DC=test'
                assert kwargs['scope'] == 2
                case = os.environ['TEST_CASE']
                expression = kwargs['expression']
                if expression == '(&(objectClass=user)(sAMAccountName=alice))':
                    if case == 'absent':
                        return []
                    row = Row(
                        sAMAccountName=[b'alice'], sAMAccountType=[b'805306368'],
                        objectClass=[b'top', b'person', b'organizationalPerson', b'user'],
                        uidNumber=[b'21001'], gidNumber=[b'21001'],
                        userAccountControl=[b'512'], unixHomeDirectory=[b'/home/alice'],
                        loginShell=[b'/bin/bash'], msSFU30Name=[b'alice'],
                        msSFU30NisDomain=[b'lab'])
                    if case == 'protected': row['adminCount'] = [b'1']
                    if case == 'service': row['servicePrincipalName'] = [b'HTTP/lab.test']
                    if case == 'disabled': row['userAccountControl'] = [b'514']
                    if case == 'machine':
                        row['sAMAccountType'] = [b'805306369']
                        row['objectClass'].append(b'computer')
                        row['userAccountControl'] = [b'4096']
                    if case == 'dc':
                        row['sAMAccountType'] = [b'805306369']
                        row['objectClass'].append(b'computer')
                        row['userAccountControl'] = [b'8192']
                    if case == 'legacy':
                        row['uidNumber'], row['gidNumber'] = [b'10104'], [b'10103']
                    if case == 'missing_uid': row.pop('uidNumber')
                    if case == 'missing_marker': row.pop('msSFU30Name')
                    return [row]
                assert expression == ('(&(objectClass=group)(|(sAMAccountName=alice_gid)'
                                      '(gidNumber=21001)))')
                if case == 'no_private_group':
                    return []
                return [Row(
                    sAMAccountName=[b'alice_gid'], gidNumber=[b'21001'],
                    msSFU30Name=[b'alice_gid'], msSFU30NisDomain=[b'lab'],
                    member=[b'CN=alice,DC=lab,DC=test'])]
            def delete(self, dn):
                assert dn == 'CN=alice,DC=lab,DC=test'
                self._record('delete')
    """))
    log = tmp_path / "delete-log"
    result = subprocess.run(
        ["bash", "-c", helper],
        env={
            **os.environ,
            "PYTHONPATH": str(tmp_path),
            "TEST_CASE": case,
            "DELETE_LOG": str(log),
            "SSH_ORIGINAL_COMMAND": "delete alice",
        },
        text=True,
        capture_output=True,
    )
    calls = log.read_text().splitlines()
    if allowed:
        assert result.returncode == 0, result.stderr
        assert result.stdout == "decs_ad_identity_deleted username=alice\n"
        assert calls == (
            ["start", "commit"]
            if case == "absent"
            else ["start", "delete", "commit"]
        )
    else:
        assert result.returncode != 0
        assert error in result.stderr
        assert calls == ["start", "cancel"]


@pytest.mark.parametrize("case,ready", [("matching", True), ("uid_reverse", False), ("group", False),
                                        ("home_owner", False), ("symlink", False), ("local_mount", False)])
def test_node_refuses_keytab_write_until_legacy_owner_matches(case, ready, tmp_path):
    helper = read("delegates/provi-phase7b-lab-node-admin")
    config = tmp_path / "config"
    root = tmp_path / "homes4"
    root.mkdir()
    home = root / "alice"
    if case == "symlink":
        home.symlink_to(root)
    else:
        home.mkdir()
    config.write_text(f"LAB_KRB5_REALM=LAB.TEST\nLAB_NIS_DOMAIN=lab\nLAB_NODE_HOME_ROOT_TEMPLATE='{tmp_path}/homes{{index}}'\n")
    helper = helper.replace("CONFIG=/etc/provi/phase7b-lab-node.env", f"CONFIG={config}").replace(
        '$(stat -c \'%U:%G:%a:%h\' "$CONFIG")', "root:root:644:1")
    log = tmp_path / "install-log"
    commands = {
        "hostname": "echo lab4",
        "findmnt": '[ "$TEST_CASE" = local_mount ] && echo ext4 || echo nfs4',
        "getent": """if [ "$1" = group ]; then
            test "$TEST_CASE" != group || exit 2
            echo 'aliceg:x:10103:'
        elif [ "$TEST_CASE" = uid_reverse ] && [ "$2" = 10104 ]; then
            echo 'other:x:10104:10103::/home/other:/bin/bash'
        else
            echo 'alice:x:10104:10103::/home/alice:/bin/bash'
        fi""",
        "stat": 'if [ "$1" = -c ] && [ "$2" = %u ]; then [ "$TEST_CASE" = home_owner ] && echo 10109 || echo 10104; else exec /usr/bin/stat "$@"; fi',
        "install": 'echo called >> "$INSTALL_LOG"; exit 91',
        "nfsidmap": "exit 1",
    }
    for name, script in commands.items():
        executable = tmp_path / name
        executable.write_text(f"#!/bin/sh\n{script}\n")
        executable.chmod(0o755)
    def call(action):
        env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}", TEST_CASE=case, INSTALL_LOG=str(log),
                   SSH_ORIGINAL_COMMAND=f"{action} alice 10104 10103")
        return subprocess.run(["bash", "-c", helper], env=env, capture_output=True, text=True)
    probe = call("check-identity")
    assert probe.returncode == 0, probe.stderr
    assert (probe.stdout.strip() == "identity_state=ready") == ready
    assert call("deploy").returncode != 0
    assert log.exists() == ready
