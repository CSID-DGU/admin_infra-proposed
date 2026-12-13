from types import SimpleNamespace
from pathlib import Path

import pytest
from kubernetes import client

import main
from lifecycle_steps import migrate, provision


def _node(name, *, ready=True, taints=None):
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name),
        status=SimpleNamespace(conditions=[SimpleNamespace(
            type="Ready", status="True" if ready else "False"
        )]),
        spec=SimpleNamespace(taints=taints or []),
    )


class _NodeApi:
    def __init__(self, nodes):
        self.nodes = nodes
        self.list_calls = 0

    def read_namespaced_pod(self, name, namespace):
        raise client.exceptions.ApiException(status=404, reason="not found")

    def list_node(self):
        self.list_calls += 1
        return SimpleNamespace(items=self.nodes)


def _lab_exclusions(monkeypatch):
    monkeypatch.setattr(main, "CLUSTER_ID", "LAB")
    monkeypatch.setattr(main, "EXCLUDED_PLACEMENT_NODES", frozenset(("lab5", "lab10")))


def _farm_exclusions(monkeypatch):
    monkeypatch.setattr(main, "CLUSTER_ID", "FARM")
    monkeypatch.setattr(main, "EXCLUDED_PLACEMENT_NODES", frozenset())


def test_lab_exclusion_config_is_helm_driven_and_validated():
    # 저장공간·Docker 정리 뒤 코드 변경 없이 helper/exclusion Helm values로 재편입할 수 있다.
    assert main._resolve_excluded_placement_nodes({}, "LAB") == frozenset()
    assert main._resolve_excluded_placement_nodes(
        {"EXCLUDED_PLACEMENT_NODES": "lab5,lab10"}, "LAB"
    ) == frozenset(("lab5", "lab10"))
    with pytest.raises(SystemExit, match="duplicate"):
        main._resolve_excluded_placement_nodes(
            {"EXCLUDED_PLACEMENT_NODES": "lab5,LAB5"}, "LAB"
        )


def test_missing_gpu_nodes_fallback_excludes_lab5_and_lab10(monkeypatch):
    _lab_exclusions(monkeypatch)
    api = _NodeApi([
        _node("lab5"),
        _node("LAB10"),
        _node("lab2"),
        _node("lab3", ready=False),
        _node("lab-mgmt", taints=[SimpleNamespace(
            key="node-role.kubernetes.io/control-plane", effect="NoSchedule"
        )]),
    ])
    monkeypatch.setattr(main, "load_k8s", lambda: None)
    monkeypatch.setattr(provision.client, "CoreV1Api", lambda: api)
    monkeypatch.setattr(main, "generate_pod_name", lambda username: f"ailab-{username}")
    ctx = {"username": "tester", "user_info": {"image": "example:latest"}}

    provision.step_prepare_pod(ctx)

    assert ctx["node_list"] == ["lab2"]
    assert api.list_calls == 1


def test_explicit_excluded_gpu_node_does_not_fallback(monkeypatch):
    _lab_exclusions(monkeypatch)
    api = _NodeApi([_node("lab2")])
    monkeypatch.setattr(main, "load_k8s", lambda: None)
    monkeypatch.setattr(provision.client, "CoreV1Api", lambda: api)
    monkeypatch.setattr(main, "generate_pod_name", lambda username: f"ailab-{username}")
    ctx = {"username": "tester", "user_info": {
        "image": "example:latest",
        "gpu_nodes": [{"node_name": "LAB5"}],
    }}

    with pytest.raises(main.StepFailed) as raised:
        provision.step_prepare_pod(ctx)

    assert raised.value.body["error"] == "PLACEMENT_CANDIDATES_EMPTY"
    assert raised.value.retry is False
    assert api.list_calls == 0


def test_non_array_gpu_nodes_is_rejected_without_cluster_fallback(monkeypatch):
    _lab_exclusions(monkeypatch)
    api = _NodeApi([_node("lab2")])
    monkeypatch.setattr(main, "load_k8s", lambda: None)
    monkeypatch.setattr(provision.client, "CoreV1Api", lambda: api)
    monkeypatch.setattr(main, "generate_pod_name", lambda username: f"ailab-{username}")
    ctx = {"username": "tester", "user_info": {
        "image": "example:latest",
        "gpu_nodes": {"node_name": "lab2"},
    }}

    with pytest.raises(main.StepFailed) as raised:
        provision.step_prepare_pod(ctx)

    assert raised.value.body["error"] == "GPU_NODES_INVALID"
    assert raised.value.status == 422
    assert raised.value.retry is False
    assert api.list_calls == 0


def test_farm_explicit_empty_gpu_nodes_preserves_ready_worker_fallback(monkeypatch):
    _farm_exclusions(monkeypatch)
    api = _NodeApi([_node("farm1"), _node("farm2", ready=False)])
    monkeypatch.setattr(main, "load_k8s", lambda: None)
    monkeypatch.setattr(provision.client, "CoreV1Api", lambda: api)
    monkeypatch.setattr(main, "generate_pod_name", lambda username: f"ailab-{username}")
    ctx = {"username": "tester", "user_info": {
        "image": "example:latest",
        "gpu_nodes": [],
    }}

    provision.step_prepare_pod(ctx)

    assert ctx["node_list"] == ["farm1"]
    assert api.list_calls == 1


def test_selector_cannot_inject_node_outside_approved_candidates(monkeypatch):
    _lab_exclusions(monkeypatch)
    monkeypatch.setattr(main, "set_pod_creation_status", lambda *args: None)
    monkeypatch.setattr(main, "log_operation", lambda **kwargs: None)
    monkeypatch.setattr(main, "select_best_node_from_prometheus",
                        lambda nodes, url, timeout: "lab3")
    ctx = {
        "request_id": "41",
        "username": "tester",
        "pod_name": "ailab-tester",
        "node_list": ["lab2"],
    }

    with pytest.raises(main.StepFailed) as raised:
        provision.step_select_node(ctx)

    assert raised.value.body["error"] == "SELECTED_NODE_NOT_CANDIDATE"
    assert raised.value.retry is False


def test_final_pod_spec_node_injection_is_rejected_before_kubernetes_write(monkeypatch):
    _lab_exclusions(monkeypatch)
    cleanup = []
    monkeypatch.setattr(main, "set_pod_creation_status", lambda *args: None)
    monkeypatch.setattr(main, "_cleanup_create_failure",
                        lambda *args, **kwargs: cleanup.append((args, kwargs)) or {})
    ctx = {
        "request_id": "42",
        "username": "tester",
        "pod_name": "ailab-tester",
        "node": "lab2",
        "user_info": {},
        "pod_spec": {"spec": {"nodeName": "lab10"}},
    }

    with pytest.raises(main.StepFailed) as raised:
        provision.step_create_pod_k8s(ctx)

    assert raised.value.body["error"] == "PLACEMENT_NODE_EXCLUDED"
    assert raised.value.retry is False
    assert cleanup


def test_migration_explicit_excluded_candidate_is_rejected(monkeypatch):
    _lab_exclusions(monkeypatch)
    monkeypatch.setattr(main, "set_pod_creation_status", lambda *args: None)
    monkeypatch.setattr(main, "log_operation", lambda **kwargs: None)
    monkeypatch.setattr(main, "resolve_k8s_node_name", lambda name: str(name).lower())
    ctx = {
        "request_id": "43",
        "username": "tester",
        "nodes": ["LAB5"],
    }

    with pytest.raises(main.StepFailed) as raised:
        migrate.step_migrate_select_target(ctx)

    assert raised.value.body["error"] == "PLACEMENT_NODE_EXCLUDED"
    assert raised.value.status == 422


def test_chart_shared_runtime_env_carries_excluded_nodes():
    helpers = Path(main.__file__).parent / "Chart" / "templates" / "_helpers.tpl"
    source = helpers.read_text(encoding="utf-8")
    assert '- name: EXCLUDED_PLACEMENT_NODES\n  value: {{ join "," .Values.phase7b.excludedNodes | quote }}' in source


def test_current_lab_profile_manages_all_ten_workers():
    values = Path(main.__file__).parent / "Chart" / "fixtures" / "values-lab-phase7b.yaml"
    source = values.read_text(encoding="utf-8")
    assert "excludedNodes: []" in source
    for index in range(1, 11):
        assert f"name: lab{index}," in source
