"""Pod 전용 NFS 마운트 요청이 정한 형식대로 노드에 전달되는지 확인한다."""
import pytest

import main
from test_e2e_virtual import env, tick, result, rows, PW  # noqa: F401  (env는 pytest fixture)
from test_recreate_job import _provisioned, _images, _recreate

POD = "ailab-exp-np-a-abc123"
PATH = f"/var/lib/trn-pod-nfs/{POD}"


@pytest.fixture
def calls(monkeypatch):
    monkeypatch.setattr(main, "_get_farm_node_info", lambda name: {"name": name, "host": "h", "port": "22"})
    return []


def fake_ssh(calls, answer):
    return lambda host, port, cmd, stdin_data="": calls.append(cmd) or answer


def test_up_returns_mount_path(calls, monkeypatch):
    monkeypatch.setattr(main, "_farm_ssh", fake_ssh(calls, f"mount_path={PATH}\n"))
    with main.app.app_context():
        assert main._pod_nfs_up(POD, "farm2") == PATH
    assert calls == [f"pod-nfs-up {POD}"]


@pytest.mark.parametrize("answer", ["", "unknown action", "mount_path=", "mount_path=/etc"])
def test_up_rejects_unexpected_answer(calls, monkeypatch, answer):
    monkeypatch.setattr(main, "_farm_ssh", fake_ssh(calls, answer))
    with main.app.app_context(), pytest.raises(RuntimeError):
        main._pod_nfs_up(POD, "farm2")


def test_down_sends_pod_name(calls, monkeypatch):
    monkeypatch.setattr(main, "_farm_ssh", fake_ssh(calls, ""))
    with main.app.app_context():
        main._pod_nfs_down(POD, "farm2")
    assert calls == [f"pod-nfs-down {POD}"]


def _downs(e):
    return [c[1] for c in e.calls if c[0] == "nfs_down"]


def _provision(e, rid):
    e.api.post("/operations/provision", json={"request_id": rid, "username": "exp-np-nfs",
                                              "account": {"passwd_base64": PW}})
    tick(e)
    return result(e, "provision", rid)


def test_revoke_releases_mount_before_keytab(env):
    e = env
    pod = _provision(e, "301")["result"]["pod_name"]
    assert _downs(e) == []
    e.api.post("/operations/revoke", json={"request_id": "301", "username": "exp-np-nfs", "pod_name": pod})
    tick(e)
    assert result(e, "revoke", "301")["phase"] == "SUCCESS", rows(e, "301")
    assert _downs(e) == [(pod, "farm2")]
    names = [c[0] for c in e.calls]
    assert names.index("nfs_down") < names.index("krb5_remove")


def test_recreate_releases_only_the_old_pod(env, monkeypatch):
    e = env
    old = _provisioned(e, monkeypatch, "302", "exp-np-nfs")
    _images(e, monkeypatch)
    new = _recreate(e, "302", "exp-np-nfs", old, keep_changes=False)["result"]["pod_name"]
    assert new != old and _downs(e) == [(old, "farm2")]
    # 새 Pod가 같은 노드에서 티켓을 쓰므로 keytab은 남는다
    assert not [c for c in e.calls if c[0] == "krb5_remove"]


def test_failed_up_is_released(env, monkeypatch):
    e = env
    asked = []

    def fail(pod, node):
        asked.append((pod, node))
        raise RuntimeError("error_step=mount")
    monkeypatch.setattr(main, "_pod_nfs_up", fail)
    assert _provision(e, "303")["phase"] != "SUCCESS"
    assert e.v1.pods == {} and asked and _downs(e) == asked


def test_failure_after_mount_is_released(env, monkeypatch):
    e = env

    def fail(*a, **k):
        raise RuntimeError("service")
    monkeypatch.setattr(main, "create_nodeport_services", fail)
    assert _provision(e, "304")["phase"] != "SUCCESS"
    ups = [c[1] for c in e.calls if c[0] == "nfs_up"]
    assert e.v1.pods == {} and ups and _downs(e) == ups


def test_mount_is_kept_while_pod_exists(env, monkeypatch):
    e = env
    pod = _provision(e, "305")["result"]["pod_name"]
    monkeypatch.setattr(main, "POD_GONE_WAIT_SEC", 0)
    assert main._release_pod_nfs(pod, "farm2") is False
    assert _downs(e) == []


def test_revoke_succeeds_even_if_release_fails(env, monkeypatch):
    e = env
    pod = _provision(e, "306")["result"]["pod_name"]

    def fail(*a):
        raise RuntimeError("umount")
    monkeypatch.setattr(main, "_pod_nfs_down", fail)
    e.api.post("/operations/revoke", json={"request_id": "306", "username": "exp-np-nfs", "pod_name": pod})
    tick(e)
    assert result(e, "revoke", "306")["phase"] == "SUCCESS"
