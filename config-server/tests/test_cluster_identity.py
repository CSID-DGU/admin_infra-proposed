import pytest
import types

import main
import utils


def test_cluster_id_is_required_and_validated():
    with pytest.raises(SystemExit, match="required"):
        main._resolve_cluster_id({})
    with pytest.raises(SystemExit, match="lowercase DNS label"):
        main._resolve_cluster_id({"CLUSTER_ID": "LAB_1"})
    with pytest.raises(SystemExit, match="farm or lab"):
        main._resolve_cluster_id({"CLUSTER_ID": "test"})
    assert main._resolve_cluster_id({"CLUSTER_ID": "lab"}) == "LAB"


def test_generic_environment_wins_and_farm_name_is_fallback_only_for_farm(monkeypatch):
    monkeypatch.setattr(main, "CLUSTER_ID", "FARM")
    monkeypatch.setenv("FARM_SSH_USER", "legacy")
    monkeypatch.delenv("INFRA_SSH_USER", raising=False)
    assert main._env_with_farm_fallback("INFRA_SSH_USER", "FARM_SSH_USER") == "legacy"

    monkeypatch.setenv("INFRA_SSH_USER", "generic")
    assert main._env_with_farm_fallback("INFRA_SSH_USER", "FARM_SSH_USER") == "generic"


def test_lab_never_reads_farm_environment_or_runtime_fallback(monkeypatch):
    monkeypatch.setattr(main, "CLUSTER_ID", "LAB")
    monkeypatch.setenv("FARM_SSH_USER", "farm-secret-user")
    monkeypatch.delenv("INFRA_SSH_USER", raising=False)
    assert main._env_with_farm_fallback(
        "INFRA_SSH_USER", "FARM_SSH_USER", "lab-default"
    ) == "lab-default"

    monkeypatch.setitem(main.app.config, "INFRA_SSH_USER", "")
    monkeypatch.setitem(main.app.config, "FARM_SSH_USER", "farm-secret-user")
    assert main._infra_setting("SSH_USER") is None

    monkeypatch.setenv("INFRA_SSH_USER", "lab-user")
    assert main._env_with_farm_fallback("INFRA_SSH_USER", "FARM_SSH_USER") == "lab-user"


def test_home_mount_template_supports_each_cluster_without_farm_name_assumption():
    assert utils.resolve_home_mount_root("lab8", "/srv/{node}/home") == "/srv/lab8/home"
    assert utils.resolve_home_mount_root("lab8", "/srv/lab-{index}/home") == "/srv/lab-8/home"


def test_legacy_farm_home_mount_rule_remains_as_fallback():
    assert utils.resolve_home_mount_root("farm6", "") == "/home/tako6/share/user"
    with pytest.raises(ValueError, match="HOME_MOUNT_ROOT_TEMPLATE is required"):
        utils.resolve_home_mount_root("lab6", "")


def test_health_exposes_config_identity(api):
    body = api.get("/health").get_json()
    assert body["cluster_id"] == main.CLUSTER_ID
    assert body["status"] == "OK"


def test_lab_remote_helper_profiles_are_explicit_and_farm_wire_format_stays_compatible(monkeypatch):
    monkeypatch.setitem(main.app.config, "INFRA_SSH_COMMAND_PROFILE", "lab-node-v1")
    assert main._profiled_remote_command("SSH_COMMAND_PROFILE", "nfs-list") == \
        "lab-node-v1 nfs-list"

    monkeypatch.setitem(main.app.config, "INFRA_SSH_COMMAND_PROFILE", "")
    assert main._profiled_remote_command("SSH_COMMAND_PROFILE", "nfs-list") == "nfs-list"

    monkeypatch.setitem(main.app.config, "INFRA_SSH_COMMAND_PROFILE", "bad profile;id")
    with pytest.raises(RuntimeError, match="invalid remote command profile"):
        main._profiled_remote_command("SSH_COMMAND_PROFILE", "nfs-list")


def test_nas_helper_profile_and_idmap_domain_are_not_farm_hardcoded(monkeypatch):
    calls = []

    class Channel:
        status_event = types.SimpleNamespace(wait=lambda _timeout: True)

        @staticmethod
        def recv_exit_status():
            return 0

    stream = types.SimpleNamespace(channel=Channel())
    ssh = types.SimpleNamespace(
        exec_command=lambda command: calls.append(command) or (None, stream, object())
    )
    monkeypatch.setenv("NAS_SSH_COMMAND_PROFILE", "lab-storage-v1")
    utils._ssh_exec(ssh, "test -d /294t/dcloud/share/user-share", 3)
    assert calls == ["lab-storage-v1 test -d /294t/dcloud/share/user-share"]

    assert utils._nas_idmap_domain({"NAS_IDMAP_DOMAIN": "lab"}) == "lab"
    with pytest.raises(RuntimeError, match="invalid NAS_IDMAP_DOMAIN"):
        utils._nas_idmap_domain({"NAS_IDMAP_DOMAIN": "FARM\\user"})


def test_lab_pod_nfs_root_must_be_distinct_from_farm(monkeypatch):
    monkeypatch.setattr(main, "CLUSTER_ID", "LAB")
    assert main._resolve_pod_nfs_mount_root({
        "POD_NFS_MOUNT_ROOT": "/run/provi/lab-nfs"
    }) == "/run/provi/lab-nfs"
    with pytest.raises(SystemExit, match="dedicated"):
        main._resolve_pod_nfs_mount_root({"POD_NFS_MOUNT_ROOT": "/run/provi/nfs"})


def test_lab_pod_nfs_path_matches_the_lab_node_helper_mounts_subdirectory(monkeypatch):
    monkeypatch.setattr(main, "CLUSTER_ID", "LAB")
    monkeypatch.setattr(main, "POD_NFS_MOUNT_ROOT", "/run/provi/lab-nfs")
    monkeypatch.setitem(main.app.config, "NAMESPACE", "ailab-operation")

    assert main.pod_nfs_path("phase7b-canary-123") == \
        "/run/provi/lab-nfs/mounts/ailab-operation/phase7b-canary-123"


def test_farm_pod_nfs_path_remains_wire_compatible(monkeypatch):
    monkeypatch.setattr(main, "CLUSTER_ID", "FARM")
    monkeypatch.setattr(main, "POD_NFS_MOUNT_ROOT", "/run/provi/nfs")
    monkeypatch.setitem(main.app.config, "NAMESPACE", "ailab-operation")

    assert main.pod_nfs_path("ailab-exp-1") == \
        "/run/provi/nfs/ailab-operation/ailab-exp-1"
