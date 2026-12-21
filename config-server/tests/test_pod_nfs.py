import pytest
from kubernetes.client.exceptions import ApiException

import main
from adapters import pod_nfs
from test_e2e_virtual import PW, env, result, tick  # noqa: F401 (env는 pytest fixture)


@pytest.fixture
def training(env, monkeypatch):
    monkeypatch.setitem(main.app.config, "NAMESPACE", "ailab-full")
    monkeypatch.setitem(main.app.config, "FARM_NODES", [{"name": "farm8", "host": "test-farm", "port": 22}])
    monkeypatch.setattr(main, "VERIFY_MODE", "noprobe")  # 실제 SSH 접근 시험 단계는 가상 E2E 밖이다.
    monkeypatch.setattr(main, "delete_pod_util", env.v1.delete_namespaced_pod)
    env.was = lambda url: env.Resp(200, {
        "image": "dguailab/decs:1",
        "passwd_base64": PW,
        "gpu_nodes": [{"node_name": "farm8", "num_gpu": 1, "gpu_models": ["RTX A5000"]}],
    })
    read_pod = env.v1.read_namespaced_pod
    create_pod = env.v1.create_namespaced_pod

    def create(namespace, body, **kwargs):
        env.calls.append(("create", body["metadata"]["name"]))
        return create_pod(namespace, body)

    def ssh(host, port, command):
        action, _, name = command.split()
        if action == "nfs-remove":
            assert name not in env.v1.pods
        env.calls.append((action, name))
        return ""

    monkeypatch.setattr(env.v1, "read_namespaced_pod", lambda name, ns, **kw: read_pod(name, ns))
    monkeypatch.setattr(env.v1, "create_namespaced_pod", create)
    monkeypatch.setattr(main, "_farm_ssh", ssh)
    return env


def test_create_recreate_and_delete_use_one_home_mount_per_pod(training):
    e = training
    user = "exp-fu-nfs"
    assert e.api.post("/operations/provision", json={
        "request_id": "301", "username": user, "account": {"passwd_base64": PW},
    }).status_code == 202
    tick(e)
    old_pod = result(e, "provision", "301")["result"]["pod_name"]

    assert e.api.post("/operations/migrate", json={
        "request_id": "301", "username": user, "pod_name": old_pod, "recreate": True, "keep_changes": False,
    }).status_code == 202
    tick(e)
    new_pod = result(e, "migrate", "301")["result"]["pod_name"]
    assert new_pod != old_pod
    volumes = e.v1.pods[new_pod].body["spec"]["volumes"]
    assert next(v["hostPath"] for v in volumes if v["name"] == "nfs-home") == {
        "path": f"/run/trn-pod-nfs/trn-ailab-full/trn-{new_pod}/trn-home", "type": "Directory",
    }

    assert e.api.post("/operations/revoke", json={
        "request_id": "301", "username": user, "pod_name": new_pod,
    }).status_code == 202
    tick(e)
    assert result(e, "revoke", "301")["phase"] == "SUCCESS"
    assert [call for call in e.calls if call[0] in {"nfs-prepare", "create", "nfs-remove"}] == [
        ("nfs-prepare", old_pod), ("create", old_pod),
        ("nfs-prepare", new_pod), ("create", new_pod),
        ("nfs-remove", old_pod), ("nfs-remove", new_pod),
    ]


def test_orphan_cleanup_requires_confirmed_pod_absence(training, monkeypatch):
    missing = "ailab-exp-fu-nfs-00000001"
    active = "ailab-exp-fu-nfs-00000002"
    unknown = "ailab-exp-fu-nfs-00000003"
    commands = []

    def ssh(host, port, command):
        commands.append(command)
        return f"{missing}\n{active}\n{unknown}\n" if command.startswith("nfs-list ") else ""

    def read_pod(name, namespace, **kwargs):
        if name == active:
            return object()
        raise ApiException(status=404 if name == missing else 503)

    monkeypatch.setattr(main, "_farm_ssh", ssh)
    monkeypatch.setattr(training.v1, "read_namespaced_pod", read_pod)

    pod_nfs.reconcile_orphans()

    assert commands == ["nfs-list ailab-full", f"nfs-prune ailab-full {missing}"]


def test_failed_pod_creation_releases_prepared_mount(training, monkeypatch):
    e = training

    def reject_pod(namespace, body, **kwargs):
        raise ApiException(status=422, reason="invalid Pod")

    monkeypatch.setattr(e.v1, "create_namespaced_pod", reject_pod)
    assert e.api.post("/operations/provision", json={
        "request_id": "302", "username": "exp-fu-nfs", "account": {"passwd_base64": PW},
    }).status_code == 202
    tick(e)

    prepared = [pod for action, pod in e.calls if action == "nfs-prepare"]
    removed = [pod for action, pod in e.calls if action == "nfs-remove"]
    assert prepared and prepared == removed
    assert not e.v1.pods


@pytest.mark.parametrize("old_pod_deleted", [True, False], ids=["nfs-remove-failed", "pod-still-terminating"])
def test_recreate_cleanup_requires_deletion_and_attempts_each_resource(training, monkeypatch, old_pod_deleted):
    e = training
    user = "exp-fu-nfs-recreate"
    assert e.api.post("/operations/provision", json={
        "request_id": "303", "username": user, "account": {"passwd_base64": PW},
    }).status_code == 202
    tick(e)
    old_pod = result(e, "provision", "303")["result"]["pod_name"]
    old_image = main.node_image.ref_for("ailab-full", old_pod)
    e.v1.pods[old_pod].spec.containers[0].image = old_image

    cleanup_calls = []

    def remove_nfs(node, pod):
        cleanup_calls.append(("nfs", node, pod))
        raise TimeoutError("NFS unmount timed out")

    def cleanup_keytab(ctx):
        cleanup_calls.append(("keytab", ctx["pod_node_name"], ctx["pod_name"]))

    monkeypatch.setattr(pod_nfs, "remove", remove_nfs)
    monkeypatch.setattr(main, "remove_node_image_quietly",
                        lambda node, image: cleanup_calls.append(("image", node, image)))
    monkeypatch.setattr(main, "step_cleanup_pod_node_krb5", cleanup_keytab)
    if not old_pod_deleted:
        monkeypatch.setattr(main, "delete_pod_util", lambda *args: None)
        monkeypatch.setattr(main, "wait_for_pod_deleted", lambda *args: False)

    assert e.api.post("/operations/migrate", json={
        "request_id": "303", "username": user, "pod_name": old_pod, "recreate": True, "keep_changes": False,
    }).status_code == 202
    tick(e)

    migrated = result(e, "migrate", "303")
    assert migrated["phase"] == "SUCCESS"
    assert migrated["result"]["old_pod_cleanup"] == "failed"
    assert migrated["result"]["pod_name"] in e.v1.pods
    if old_pod_deleted:
        assert cleanup_calls == [
            ("nfs", "farm8", old_pod), ("image", "farm8", old_image), ("keytab", "farm8", old_pod),
        ]
    else:
        assert not cleanup_calls
        assert f"{old_pod}-account" in e.v1.secrets
