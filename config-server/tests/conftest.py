from contextlib import contextmanager
import itertools
import os
import pathlib
import sys
import types

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
# 대부분의 기존 단위 시험은 운영(FARM) 동작을 검증한다. LAB의 account-global 작업 차단은
# test_cluster_operation_guard에서 CLUSTER_ID를 명시적으로 바꿔 별도로 검증한다.
os.environ.setdefault("CLUSTER_ID", "farm")
os.environ.setdefault("KUBERNETES_CLIENT_MODE", "in-cluster")

import main  # noqa: E402


@pytest.fixture(autouse=True)
def api_auth_off(monkeypatch):
    """토큰 검사는 test_api_token에서 따로 본다. 나머지 시험은 라우트 동작만 보므로 로컬 개발처럼 검사를 끈다."""
    monkeypatch.setattr(main, "API_AUTH_DISABLED", True)


@pytest.fixture(autouse=True)
def provision_journal(monkeypatch):
    """A new journal per unit test. The actual lock/SQL adapter has isolated integration coverage."""
    starts = {}
    @contextmanager
    def guard(cluster, request_id):
        yield None, starts.get((cluster, str(request_id)))
    monkeypatch.setattr(main, "locked_provision_start", guard)
    original_load = main.load_job_input
    monkeypatch.setattr(main, "load_job_input", lambda action, key:
                        None if action == main.Action.PROVISION.value else original_load(action, key))
    return starts


@pytest.fixture(autouse=True)
def local_ledger_lock(monkeypatch):
    """원장 잠금은 운영에서 MySQL 이름 잠금이다. 시험에는 DB가 없으므로 프로세스 안 잠금으로 돌린다."""
    monkeypatch.setenv("LEDGER_LOCK_BACKEND", "local")


@pytest.fixture(autouse=True)
def pod_group_sync(monkeypatch):
    """떠 있는 Pod 에 들어가는 exec 를 막는다(로컬 kubeconfig 가 실제 클러스터를 가리킬 수 있다).
    반환: (username, {그룹: gid}) 호출 목록"""
    calls = []
    monkeypatch.setattr(main, "sync_running_pod_groups",
                        lambda u, g: calls.append((u, g)) or {"synced": [], "failed": []})
    return calls


@pytest.fixture(autouse=True)
def pod_group_remove(monkeypatch):
    """pod_group_sync 와 같은 이유로 제거 쪽 exec 도 막는다. 반환: (username, [그룹]) 호출 목록"""
    calls = []
    monkeypatch.setattr(main, "remove_running_pod_groups",
                        lambda u, g: calls.append((u, g)) or {"synced": [], "failed": []})
    return calls


@pytest.fixture(autouse=True)
def pod_password_sync(monkeypatch):
    """비밀번호 교체도 Secret·Pod 에 닿으므로 막는다. 반환: ("secrets"|"pods", username, 해시) 호출 목록"""
    calls = []
    monkeypatch.setattr(main, "update_account_secrets",
                        lambda u, h: calls.append(("secrets", u, h)) or [])
    monkeypatch.setattr(main, "sync_running_pod_password",
                        lambda u, h: calls.append(("pods", u, h)) or {"synced": [], "failed": []})
    return calls


@pytest.fixture(autouse=True)
def pod_nfs_node(monkeypatch):
    """Kerberos 를 쓰면 사용자 Pod 는 항상 Pod 별 독립 NFS client 를 쓰므로, Kerberos 를 켠 시험에서 Pod 를 만들고 지우면 노드에
    nfs-attach·nfs-detach 를 보낸다. 노드에 나가지 않도록 노드가 곧바로 성공한 것으로 답한다. 노드와 주고받는 내용과
    busy·실패 같은 답은 test_pod_nfs_client 에서 따로 본다(그 파일은 이 대역을 실제 함수로 되돌린다).
    반환: (노드, 명령) 목록"""
    calls = []

    def answer(node_name, command):
        calls.append((node_name, command))
        words = command.split()
        if words[0] == "nfs-attach":
            return {"nfs_state": "ready", "path": main.pod_nfs_path(words[4]), "slot": "0", "reused": "0"}
        if words[0] == "nfs-detach":
            return {"nfs_state": "removed"}
        raise AssertionError(f"알 수 없는 노드 명령: {command}")
    monkeypatch.setattr(main, "_pod_nfs_call", answer)
    return calls


@pytest.fixture(autouse=True)
def nas_groups_ready(monkeypatch):
    """새 계정의 보조 그룹을 NAS 에 조회하며 기다리는 일을 막는다(NAS 에 SSH 로 나가고 첫 조회 전에 10초를 쉰다).
    NAS 가 바로 답한 것으로 돌린다. 대기 자체는 test_await_nas_groups 에서 따로 본다.
    반환: (username, [gid]) 호출 목록"""
    calls = []
    monkeypatch.setattr(main, "_wait_nas_groups", lambda u, gids: calls.append((u, list(gids))) or 1)
    return calls


@pytest.fixture
def logs(monkeypatch):
    """log_operation 호출을 DB 대신 목록에 모은다."""
    records = []
    monkeypatch.setattr(main, "log_operation", lambda **kw: records.append(kw))
    return records


@pytest.fixture
def pod_status(monkeypatch):
    """Redis 진행 상황 기록 대역. set_pod_creation_status 호출 인자를 모은다."""
    calls = []
    monkeypatch.setattr(main, "set_pod_creation_status", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(main, "get_pod_creation_status", lambda *a, **k: None)
    return calls


@pytest.fixture
def api():
    return main.app.test_client()


@pytest.fixture(autouse=True)
def lease_env(monkeypatch):
    """재시도 지연 제거 + lease 저장소 메모리 대역. 실제 SQL은 test_job_control_sql.py에서 검증한다.
    반환 dict: job_id -> {"owner","alive","done","ctx"}. alive=False면 만료된 lease로 취급한다."""
    from adapters import job_control
    monkeypatch.setattr(main, "RETRY_DELAY_SEC", 0)
    # macOS에서 *.svc.cluster.local이 mDNS로 풀려 실제 Redis 접속이 수십 초 멈춘다 — 부가 저장은 무시
    monkeypatch.setattr(main, "save_job_result", lambda a, r, d: None)
    monkeypatch.setattr(main, "load_job_result", lambda a, r: None)
    # 끝 행 조회는 기본적으로 "없음" — 재선택 판정을 보는 시험만 대역을 바꿔 끼운다.
    monkeypatch.setattr(main, "job_end_exists", lambda a, r, j: False)
    rows = {}

    def claim(job_id, request_id, action, owner=None, ttl_sec=None):
        owner = owner or job_control.OWNER
        row = rows.get(job_id)
        if row is not None and row["owner"] != owner and row.get("alive", True):
            return None
        if row is None:
            row = rows[job_id] = {"owner": owner, "alive": True, "done": [], "ctx": {}}
        else:
            row.update(owner=owner, alive=True)
        return list(row["done"]), dict(row["ctx"])

    def record_step(job_id, done_steps, saved_ctx, owner=None, timeouts=None):
        row = rows.get(job_id)
        if row is None or row["owner"] != (owner or job_control.OWNER):
            raise job_control.LeaseLost(str(job_id))
        row.update(done=list(done_steps), ctx=dict(saved_ctx))

    monkeypatch.setattr(job_control, "claim", claim)
    monkeypatch.setattr(job_control, "record_step", record_step)
    monkeypatch.setattr(job_control, "release", lambda job_id, owner=None: rows.pop(job_id, None))
    monkeypatch.setattr(job_control, "renew", lambda ids, owner=None, ttl_sec=None: len(ids))
    return rows


@pytest.fixture
def group_job(monkeypatch, api):
    """그룹 작업을 등록하고 제어기가 하듯 끝까지 실행한다. 반환: run(op, mode="baseline", **본문 필드).

    결과의 status 는 등록 응답 코드다. 등록이 거절되면(202 아님) error 는 응답의 error 이고 작업은 돌지 않는다.
    등록되면 phase·error 는 작업 끝 행, gid·pods 는 작업 결과다. mode 는 실행 방식(baseline 은 재시도 없음)."""
    store, rows, results, numbers = {}, [], {}, itertools.count(1)

    def save(action, key, job):
        if (action, key) in store:
            return False
        store[(action, key)] = {"state": "queued", "job": job}
        return True

    def log(**row):
        rows.append(row)
        return len(rows)

    monkeypatch.setattr(main, "save_job_input", save)
    monkeypatch.setattr(main, "load_job_input", lambda a, k: store.get((a, k)))
    monkeypatch.setattr(main, "mark_job_running", lambda a, k: store[(a, k)].update(state="running"))
    monkeypatch.setattr(main, "delete_job_input", lambda a, k: store.pop((a, k), None))
    monkeypatch.setattr(main, "save_job_result", lambda a, k, result: results.update({k: result}))
    monkeypatch.setattr(main, "log_operation", log)

    def run(op, mode="baseline", **fields):
        monkeypatch.setattr(main, "VERIFY_MODE", mode)
        number = next(numbers)
        response = api.post("/operations/group", json={"request_id": number, "op": op, **fields})
        if response.status_code != 202:
            return types.SimpleNamespace(status=response.status_code, phase=None,
                                         error=response.get_json().get("error"), gid=None, pods=None)
        key = f"group-op-{number}"
        with main.app.app_context():
            main.run_job("group", key, fields.get("username") or fields["name"])
        end = [r for r in rows if r["request_id"] == key and r["action"] == main.Action.CHANGE_GROUP][-1]
        result = results.get(key) or {}
        return types.SimpleNamespace(status=202, phase=end["phase"].value, error=end.get("error_code"),
                                     gid=result.get("gid"), pods=result.get("pods"))
    run.rows = rows
    return run
