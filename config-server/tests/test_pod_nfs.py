"""Pod별 NFS client: 노드에 보내는 명령, Pod 설정에 들어가는 경로, 실패·재시작·청소 때 누가 지우는지를 본다."""
import types

import pytest
from kubernetes.client.exceptions import ApiException

import main
import reconcile_krb5
from lifecycle_steps import pod_nfs
from test_e2e_virtual import env, full, tick, result, PW  # noqa: F401  (env·full은 pytest fixture)
from test_migrate_job import NODES, _provisioned

NS = main.app.config["NAMESPACE"]
REAL_CREATE, REAL_DELETE = pod_nfs.create_pod_nfs, pod_nfs.delete_pod_nfs


@pytest.fixture
def ssh(monkeypatch):
    """노드 SSH 대역. answers[명령의 첫 단어] 가 예외면 던지고, 아니면 출력으로 돌려준다."""
    state = types.SimpleNamespace(sent=[], answers={})

    def fake(host, port, command, stdin_data=""):
        state.sent.append((host, command))
        answer = state.answers.get(command.split()[0], "")
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(main, "_farm_ssh", fake)
    monkeypatch.setattr(main, "create_pod_nfs", REAL_CREATE)
    monkeypatch.setattr(main, "delete_pod_nfs", REAL_DELETE)
    monkeypatch.setitem(main.app.config, "FARM_NODES", [{"name": "farm7", "host": "h7", "port": "8087"}])
    monkeypatch.setitem(main.app.config, "KRB5_REALM", "FARM.TEST")
    with main.app.app_context():
        yield state


def test_create_sends_owner_and_returns_home(ssh):
    ssh.answers["nfs-create"] = "잡음\nhome=/run/trn-pod-nfs/ailab-u-1/home\n"
    assert main.create_pod_nfs("ailab-u-1", "farm7") == "/run/trn-pod-nfs/ailab-u-1/home"
    assert ssh.sent == [("h7", f"nfs-create ailab-u-1 {NS}")]


def test_create_without_path_is_an_error(ssh):
    ssh.answers["nfs-create"] = "unknown action"
    with pytest.raises(RuntimeError, match="해석하지 못함"):
        main.create_pod_nfs("ailab-u-1", "farm7")


def test_quiet_delete_never_raises(ssh):
    ssh.answers["nfs-delete"] = RuntimeError("still in use by a pod")
    assert main.delete_pod_nfs_quietly("ailab-u-1", "farm7") is False
    assert main.delete_pod_nfs_quietly("ailab-u-1", None) is False
    assert len(ssh.sent) == 1   # 노드를 모르면 보내지 않는다


# ---------- 생성 ----------

def test_pod_home_uses_its_own_mount(env, monkeypatch, pod_nfs_calls):
    bodies, real = [], env.v1.create_namespaced_pod
    monkeypatch.setattr(env.v1, "create_namespaced_pod",
                        lambda namespace, body: bodies.append(body) or real(namespace=namespace, body=body))
    pod = _provisioned(env, monkeypatch, rid="2000", user="exp-np-nfs")
    home = next(v for v in bodies[0]["spec"]["volumes"] if v["name"] == "nfs-home")
    assert home["hostPath"] == {"path": f"/run/trn-pod-nfs/{pod}/home", "type": "Directory"}
    assert pod_nfs_calls == [("create", pod, "farm2")]


def test_create_failure_makes_no_pod_and_is_cleaned_up(env, monkeypatch, pod_nfs_calls):
    """응답을 못 받았어도 노드에는 만들어졌을 수 있으므로 지우기를 보낸다."""
    def fail(pod, node):
        raise RuntimeError("mount failed")
    monkeypatch.setattr(main, "create_pod_nfs", fail)
    env.api.post("/operations/provision", json={"request_id": "2001", "username": "exp-np-nfs1",
                                                "account": {"passwd_base64": PW}})
    tick(env)
    assert result(env, "provision", "2001")["phase"] != "SUCCESS" and not env.v1.pods
    assert pod_nfs_calls and all(c[0] == "delete" for c in pod_nfs_calls)
    codes = env.db.execute("SELECT DISTINCT error_code FROM operation_log WHERE request_id = '2001'"
                           " AND action = 'MOUNT_VOLUME' AND phase != 'START'").fetchall()
    assert [c[0] for c in codes] == ["POD_NFS_CREATE_FAILED"]


def test_pod_create_failure_removes_nfs_after_pod_is_gone(monkeypatch, pod_nfs_calls):
    order = []

    class V1:
        polls = 0

        def read_namespaced_pod_log(self, *a, **k):
            return ""

        def delete_namespaced_pod(self, name, ns):
            order.append("pod delete")

        def read_namespaced_pod(self, name, ns):
            V1.polls += 1
            if V1.polls < 3:
                return object()
            order.append("pod gone")
            raise ApiException(status=404)
    monkeypatch.setattr(pod_nfs.time, "sleep", lambda s: None)
    monkeypatch.setattr(main, "release_nodeports", lambda p: None)
    monkeypatch.setattr("lifecycle_steps.provision.delete_account_secret", lambda *a: None)
    monkeypatch.setitem(main.app.config, "KRB5_REALM", "FARM.TEST")
    monkeypatch.setattr(main, "delete_pod_nfs", lambda p, n: order.append(f"nfs delete {n}"))
    with main.app.app_context():
        main._cleanup_create_failure("ailab-u-1", V1(), node="farm7")
    assert order == ["pod delete", "pod gone", "nfs delete farm7"]


# ---------- 재시작·회수 ----------

def test_recreate_on_same_node_keeps_new_and_removes_old(env, monkeypatch, pod_nfs_calls):
    old = _provisioned(env, monkeypatch, rid="2002", user="exp-np-nfs2")
    env.api.post("/operations/migrate", json={"request_id": "2002", "username": "exp-np-nfs2", "pod_name": old,
                                              "nodes": ["farm2"], "recreate": True, "keep_changes": False})
    tick(env)
    new = result(env, "migrate", "2002")["result"]["pod_name"]
    assert new != old
    assert pod_nfs_calls == [("create", old, "farm2"), ("create", new, "farm2"), ("delete", old, "farm2")]


def test_revoke_removes_nfs_even_if_user_has_another_pod(env, monkeypatch, pod_nfs_calls):
    """keytab은 같은 사용자의 다른 Pod가 있으면 남기지만 NFS client는 Pod마다 따로라 지운다."""
    pod = _provisioned(env, monkeypatch, rid="2003", user="exp-np-nfs3")
    env.api.post("/operations/provision", json={"request_id": "2004", "username": "exp-np-nfs3"})
    tick(env)
    other = result(env, "provision", "2004")["result"]["pod_name"]
    env.calls.clear()
    env.api.post("/operations/revoke", json={"request_id": "2003", "username": "exp-np-nfs3", "pod_name": pod})
    tick(env)
    assert ("delete", pod, "farm2") in pod_nfs_calls and ("delete", other, "farm2") not in pod_nfs_calls
    assert not [c for c in env.calls if c[0] == "krb5_remove"]


def test_nfs_is_removed_before_keytab():
    names = [s.__name__ for s in main.POD_DELETE_STEPS]
    assert names.index("step_delete_pod_k8s") < names.index("step_delete_pod_nfs") \
        < names.index("step_cleanup_pod_node_krb5")


# ---------- 남은 것 청소 ----------

def _listing(*rows):
    return "".join(f"pod={p} owner={o} age={a} slot=0 mounted=yes\n" for p, o, a in rows)


def _pods(monkeypatch, existing=(), status=404):
    class V1:
        def read_namespaced_pod(self, name, ns):
            if name in existing:
                return object()
            raise ApiException(status=status)
    monkeypatch.setattr(main, "load_k8s", lambda: None)
    monkeypatch.setattr(main.client, "CoreV1Api", V1)


def test_orphan_is_removed_and_the_rest_is_kept(ssh, monkeypatch):
    _pods(monkeypatch, existing=["alive"])
    ssh.answers["nfs-list"] = "경고 한 줄\n" + _listing(
        ("orphan", NS, 9999), ("alive", NS, 9999), ("just-made", NS, 5), ("other-stack", "someone-else", 9999),
        ("test-a", "manual", 9999))
    reconcile_krb5.reconcile_pod_nfs_orphans()
    assert [c for _, c in ssh.sent] == ["nfs-list", "nfs-delete orphan"]


def test_nothing_is_removed_when_pod_lookup_fails(ssh, monkeypatch):
    _pods(monkeypatch, status=500)
    ssh.answers["nfs-list"] = _listing(("orphan", NS, 9999))
    reconcile_krb5.reconcile_pod_nfs_orphans()
    assert [c for _, c in ssh.sent] == ["nfs-list"]


def test_unreachable_node_does_not_stop_others(ssh, monkeypatch):
    _pods(monkeypatch)
    monkeypatch.setitem(main.app.config, "FARM_NODES", [{"name": "farm1", "host": "h1", "port": "1"},
                                                        {"name": "farm7", "host": "h7", "port": "2"}])
    real = main._farm_ssh

    def flaky(host, port, command, stdin_data=""):
        if host == "h1":
            raise RuntimeError("Permission denied")
        return real(host, port, command)
    monkeypatch.setattr(main, "_farm_ssh", flaky)
    ssh.answers["nfs-list"] = _listing(("orphan", NS, 9999))
    reconcile_krb5.reconcile_pod_nfs_orphans()
    assert ("h7", "nfs-delete orphan") in ssh.sent
