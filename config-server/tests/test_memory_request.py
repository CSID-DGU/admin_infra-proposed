"""노드별 메모리 request — admin_be 가 노드 크기에 맞춰 준 보장량을 Pod 에 넣고, 자리가 없는 노드는 고르지 않는다.

Pod 는 nodeName 으로 바로 노드에 붙어 스케줄러를 거치지 않는다. request 합이 노드 allocatable 을 넘으면 kubelet 이
Pod 를 OutOfmemory 로 바로 Failed 처리하므로, 노드를 고르기 전에 자리를 센다.
"""
from types import SimpleNamespace

import pytest
from kubernetes import client

import main
import utils
from lifecycle_steps import provision
from test_e2e_virtual import env, tick, result, PW  # noqa: F401  (env는 pytest fixture)

GI = 2**30


def _container(mem=None):
    return SimpleNamespace(resources=SimpleNamespace(requests={"memory": mem} if mem else None))


def _pod(*mems, init=()):
    return SimpleNamespace(spec=SimpleNamespace(
        containers=[_container(m) for m in mems],
        init_containers=[_container(m) for m in init] or None,
    ))


class _Api:
    def __init__(self, allocatable, pods):
        self.allocatable, self.pods, self.selectors = allocatable, pods, []

    def read_node(self, name):
        if name not in self.allocatable:
            raise client.exceptions.ApiException(status=404, reason="not found")
        return SimpleNamespace(status=SimpleNamespace(allocatable={"memory": self.allocatable[name]}))

    def list_pod_for_all_namespaces(self, field_selector):
        self.selectors.append(field_selector)
        node = field_selector.split(",")[0].split("=", 1)[1]
        return SimpleNamespace(items=self.pods.get(node, []))


def test_room_is_allocatable_minus_requests_of_unfinished_pods(monkeypatch):
    monkeypatch.setattr(utils, "resolve_k8s_node_name", lambda n: n)
    api = _Api({"lab2": "170Gi", "lab9": "949Gi"}, {
        "lab2": [_pod("32Gi"), _pod("1Gi", "512Mi"), _pod(None)],
        # init 컨테이너가 본 컨테이너 합보다 크면 그 값이 예약량이다.
        "lab9": [_pod("1Gi", init=("4Gi",))],
    })
    room = utils.node_memory_room(["lab2", "lab9", "lab404"], api=api)

    assert room == {"lab2": 170 * GI - 33 * GI - 512 * 2**20, "lab9": 945 * GI}
    assert all("status.phase!=Succeeded,status.phase!=Failed" in s for s in api.selectors)


def _ctx(nodes, gpu_nodes):
    return {"request_id": "71", "username": "tester", "pod_name": "ailab-tester",
            "node_list": list(nodes), "user_info": {"gpu_nodes": gpu_nodes}}


@pytest.fixture
def quiet(monkeypatch):
    logged = []
    monkeypatch.setattr(main, "set_pod_creation_status", lambda *args: None)
    monkeypatch.setattr(main, "log_operation", lambda **kw: logged.append(kw))
    return logged


def test_nodes_without_room_for_their_request_are_dropped(monkeypatch, quiet):
    monkeypatch.setattr(main, "node_memory_room",
                        lambda nodes: {"farm1": 20 * GI, "farm2": 40 * GI, "farm6": 10 * GI})
    ctx = _ctx(["farm1", "farm2", "farm6"], [
        {"node_name": "FARM1", "memory_request": "16384Mi"},   # 16G 필요, 20G 남음 → 남김
        {"node_name": "FARM2", "memory_request": "32768Mi"},   # 32G 필요, 40G 남음 → 남김
        {"node_name": "FARM6", "memory_request": "32768Mi"},   # 32G 필요, 10G 남음 → 뺌
    ])
    with main.app.app_context():
        provision._keep_nodes_with_memory_room(ctx)
    assert ctx["node_list"] == ["farm1", "farm2"]


def test_old_was_reply_without_memory_request_uses_default(monkeypatch, quiet):
    monkeypatch.setattr(main, "node_memory_room", lambda nodes: {"farm1": 2 * GI})
    ctx = _ctx(["farm1"], [{"node_name": "farm1", "memory_limit": "16Gi"}])
    with main.app.app_context():
        assert provision._memory_request_for(ctx["user_info"], "farm1") == main.app.config["DEFAULT_MEM_REQUEST"]
        provision._keep_nodes_with_memory_room(ctx)
    assert ctx["node_list"] == ["farm1"]


def test_all_nodes_full_fails_without_retry(monkeypatch, quiet):
    monkeypatch.setattr(main, "node_memory_room", lambda nodes: {"lab2": 31 * GI})
    ctx = _ctx(["lab2"], [{"node_name": "LAB2", "memory_request": "32768Mi"}])
    with main.app.app_context(), pytest.raises(main.StepFailed) as raised:
        provision._keep_nodes_with_memory_room(ctx)
    assert raised.value.body["error"] == "NODE_MEMORY_FULL"
    assert raised.value.retry is False
    assert quiet[-1]["error_code"] == "NODE_MEMORY_FULL"


def test_room_check_failure_keeps_candidates(monkeypatch, quiet):
    def boom(nodes):
        raise RuntimeError("api down")
    monkeypatch.setattr(main, "node_memory_room", boom)
    ctx = _ctx(["lab2", "lab3"], [])
    with main.app.app_context():
        provision._keep_nodes_with_memory_room(ctx)
    assert ctx["node_list"] == ["lab2", "lab3"]


def _provision(e, rid, gpu_nodes):
    e.was = lambda url: e.Resp(200, {"image": "dguailab/decs:1", "passwd_base64": PW, "gpu_nodes": gpu_nodes})
    e.api.post("/operations/provision", json={"request_id": rid, "username": f"exp-mem{rid}",
                                              "account": {"passwd_base64": PW}})
    tick(e)
    return result(e, "provision", rid)


def _resources(e):
    return e.v1.pods[next(iter(e.v1.pods))].body["spec"]["containers"][0]["resources"]


def test_pod_gets_node_memory_request_and_limit(env):
    res = _provision(env, "171", [{"node_name": "farm2", "num_gpu": 1, "gpu_models": ["RTX A5000"],
                                   "cpu_limit": "16000m", "memory_limit": "235520Mi",
                                   "memory_request": "32768Mi"}])
    assert res["phase"] == "SUCCESS"
    assert _resources(env)["requests"]["memory"] == "32768Mi"
    assert _resources(env)["limits"]["memory"] == "235520Mi"


def test_pod_without_node_memory_request_keeps_default(env):
    res = _provision(env, "172", [{"node_name": "farm2", "num_gpu": 1, "gpu_models": ["RTX A5000"],
                                   "cpu_limit": "4", "memory_limit": "16Gi"}])
    assert res["phase"] == "SUCCESS"
    assert _resources(env)["requests"]["memory"] == main.app.config["DEFAULT_MEM_REQUEST"]
