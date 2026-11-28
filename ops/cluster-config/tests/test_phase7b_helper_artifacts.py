import importlib.machinery
import importlib.util
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
HELPERS = ROOT / "helpers"


def read(name):
    return (HELPERS / name).read_text()


def load_storage_dispatch():
    path = str(HELPERS / "provi-phase7b-storage-dispatch")
    loader = importlib.machinery.SourceFileLoader("phase7b_storage_dispatch", path)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_node_dispatch_is_lab_only_and_excludes_lab5_lab10_before_actions():
    source = read("provi-phase7b-node-dispatch")
    assert "lab1|lab2|lab3|lab4|lab6|lab7|lab8|lab9" in source
    assert "lab5|lab10" in source
    assert source.index('case "$node_name"') < source.index('case "$action"')
    assert "lab-node-v1" in source
    assert "nc -z -w 3 100.100.100.102 88" in source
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
    assert "NOPASSWD: %s" in install
    assert 'env_keep += "SSH_ORIGINAL_COMMAND"' in install
    assert "install -o root -g root -m 0440" in install
    assert "install -o root -g root -m 0600" in install
    for key in (
        "dispatcher_sha256", "sudoers_sha256", "delegate_sha256",
        "pod_delegate_sha256", "helper_env_sha256", "pod_config_sha256",
    ):
        assert key in install
        assert key in rollback
    assert "node:lab5|node:lab10" in install
    assert "directory:lab2" in install
    assert "visudo -cf" in install
    assert 'phase7b-lab-${ROLE}.env' in install
    assert "cleanup_failed_install" in install
    assert "trap cleanup_failed_install EXIT" in install
    assert "CREATED_PATHS" in install
    assert "cp -p -- \"$AUTH_BACKUP\" \"$authorized_keys\"" in install
    assert '/var/lib/provi-phase7b-helper/accounts/${ROLE}/${ACCOUNT}' in install
    assert "dedicated helper account must have a locked non-password credential" in install
    assert "dedicated helper account must not have supplementary groups" in install
    assert "this installer never creates accounts" in install
    assert "LAB delegate already exists; refusing to claim any pre-existing file" in install
    assert '[[ ! -e "$delegate" ||' not in install


def test_exact_lab_storage_and_idmap_contract_is_consistent():
    install = read("install-phase7b-forced-command.sh")
    storage = read("provi-phase7b-storage-dispatch")
    readme = read("README.md")
    for text in (install, storage, readme):
        assert "/294t/dcloud/share/user-share" in text
        assert "lab" in text
    assert "100.100.100.100" in install
    assert "100.100.100.100" in readme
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
    combined = read("install-phase7b-forced-command.sh") + read("rollback-phase7b-forced-command.sh")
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
