import json

import pytest
from kubernetes import client

import main
from adapters import pod_nfs


POD = "ailab-exp-np-mincheol-a7304048"
USER = "exp-np-mincheol"
PATH = f"/mnt/trn-pod-nfs/trn-{POD}/trn-home"


@pytest.fixture
def training(monkeypatch):
    monkeypatch.setitem(main.app.config, "NAMESPACE", "ailab-noprobe")
    monkeypatch.setenv("POD_NFS_TRAINING_NODE", "farm6")
    monkeypatch.setattr(main, "load_k8s", lambda: None)
    monkeypatch.setattr(main, "_get_farm_node_info", lambda _: {"host": "farm6", "port": 8086})


def test_prepare_validates_returned_mount(training, monkeypatch):
    calls = []
    monkeypatch.setattr(main, "_farm_ssh", lambda h, p, c: calls.append(c) or
                        json.dumps({"pod": POD, "mount": PATH}))
    assert pod_nfs.prepare("farm6", POD, USER, 50143) == PATH
    assert calls == [f"pod-nfs-prepare {POD} {USER} 50143"]
    monkeypatch.setattr(main, "_farm_ssh", lambda *_: json.dumps({"pod": POD, "mount": "/home/tako6/share/user"}))
    with pytest.raises(RuntimeError):
        pod_nfs.prepare("farm6", POD, USER, 50143)


def test_live_pod_is_never_unmounted(training, monkeypatch):
    class Api:
        def read_namespaced_pod(self, *_):
            return object()
    monkeypatch.setattr(client, "CoreV1Api", Api)
    monkeypatch.setattr(main, "_farm_ssh", lambda *_: pytest.fail("live Pod must not be removed"))
    assert pod_nfs.remove_if_absent("farm6", POD) is False


def test_absent_pod_is_removed_only_on_assigned_node(training, monkeypatch):
    class Api:
        def read_namespaced_pod(self, *_):
            raise client.exceptions.ApiException(status=404)
    calls = []
    monkeypatch.setattr(client, "CoreV1Api", Api)
    monkeypatch.setattr(main, "_farm_ssh", lambda h, p, c: calls.append(c) or
                        json.dumps({"pod": POD, "status": "removed"}))
    assert pod_nfs.remove_if_absent("farm2", POD) is None
    assert pod_nfs.remove_if_absent(None, POD) is True
    generation = "a" * 32
    assert pod_nfs.remove_if_absent("farm6", POD, generation=generation) is True
    assert calls == [f"pod-nfs-remove {POD}", f"pod-nfs-remove {POD} {generation}"]


def test_prepare_step_changes_only_home_volume(training, monkeypatch, logs):
    monkeypatch.setitem(main.app.config, "KRB5_REALM", "FARM.DECS.INTERNAL")
    monkeypatch.setattr(pod_nfs, "prepare", lambda node, pod, username, uid: PATH)
    volumes = [
        {"name": "nfs-home", "hostPath": {"path": "/old", "type": "Directory"}},
        {"name": "krb5-ccache", "hostPath": {"path": "/run/user/50143"}},
    ]
    ctx = {"request_id": 1, "username": USER, "pod_name": POD, "node": "farm6",
           "pod_spec": {"spec": {"containers": [{"name": "shell", "env": [
               {"name": "TARGET_UID", "value": "50143"}]}], "volumes": volumes}}}
    main.step_prepare_pod_nfs(ctx)
    assert ctx["nfs_prepared"] is True
    assert volumes[0]["hostPath"] == {"path": PATH, "type": "Directory"}
    assert volumes[1]["hostPath"] == {"path": "/run/user/50143"}
