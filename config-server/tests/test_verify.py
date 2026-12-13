"""접근 검증 probe(VERIFY_MODE=full) — 판정 규칙 단위 테스트.
저수준 관찰 도구(_sh, _tcp_check)만 대역으로 바꾸고 판정 로직은 실제로 돈다."""
import os
import subprocess

import pytest

import main
from lifecycle_steps import verify
from main import Phase, StepFailed


@pytest.fixture
def probe_env(monkeypatch, logs):
    """관찰 대역: sh[명령 부분 문자열] = (출력, rc), tcp[(host, port)] = (연결, 배너)."""
    env = {"sh": {}, "tcp": {}}

    def fake_sh(pod, cmd):
        for key, val in env["sh"].items():
            if key in cmd:
                return val
        raise AssertionError(f"대역에 없는 명령: {cmd}")

    monkeypatch.setattr(verify, "_sh", fake_sh)
    monkeypatch.setattr(verify, "_tcp_check",
                        lambda host, port, expect_banner=None: env["tcp"].get((host, int(port)), (False, "no fixture")))
    monkeypatch.setattr(main, "_get_farm_node_info",
                        lambda name: {"name": name, "host": "10.0.0.8", "port": 22})
    monkeypatch.setattr(verify, "log_operation", lambda **kw: logs.append(kw))
    env["status"] = []
    monkeypatch.setattr(main, "set_pod_creation_status", lambda *a, **k: env["status"].append(a))
    env["logs"] = logs
    return env


CTX = {"request_id": "9", "username": "exp-np-001", "pod_name": "ailab-exp-np-001-x", "uid": 50000,
       "node": "farm2", "allocated_ports": [{"usage_purpose": "ssh", "external_port": 32001}]}


def test_uid_probe_passes_on_matching_uid(probe_env):
    probe_env["sh"]["id -u"] = ("50000", 0)
    verify.step_verify_uid(dict(CTX))
    assert probe_env["logs"][-1]["phase"] == Phase.SUCCESS


def test_uid_probe_fails_on_mismatch_with_evidence(probe_env):
    probe_env["sh"]["id -u"] = ("0", 0)          # root로 실행됨 — 계정 권한 아님
    with pytest.raises(StepFailed):
        verify.step_verify_uid(dict(CTX))
    last = probe_env["logs"][-1]
    assert last["phase"] == Phase.FAIL and '"expected_uid": "50000"' in last["error_detail"]


def test_uid_probe_reads_uid_from_passwd_when_account_was_reused(probe_env, monkeypatch):
    """같은 사용자의 두 번째 신청은 계정 단계가 없어 문맥에 uid가 없다(2026-09-15 full 스택 KeyError)."""
    monkeypatch.setattr(main, "read_passwd_lines",
                        lambda: ["exp-np-001:x:50007:50007:t:/home/exp-np-001:/bin/bash"])
    probe_env["sh"]["id -u"] = ("50007", 0)
    ctx = {k: v for k, v in CTX.items() if k != "uid"}
    verify.step_verify_uid(ctx)
    last = probe_env["logs"][-1]
    assert last["phase"] == Phase.SUCCESS and '"expected_uid": "50007"' in last["error_detail"]


def test_uid_probe_fails_with_evidence_when_account_missing(probe_env, monkeypatch):
    monkeypatch.setattr(main, "read_passwd_lines", lambda: [])
    ctx = {k: v for k, v in CTX.items() if k != "uid"}
    with pytest.raises(StepFailed) as ei:
        verify.step_verify_uid(ctx)
    assert "VERIFY_TOOL_FAILED" not in str(ei.value.body)
    assert "계정 대장" in probe_env["logs"][-1]["error_detail"]


def test_krb5_probe_uses_passwd_uid_when_account_was_reused(probe_env, monkeypatch):
    monkeypatch.setattr(main, "read_passwd_lines",
                        lambda: ["exp-np-001:x:50007:50007:t:/home/exp-np-001:/bin/bash"])
    probe_env["sh"]["/run/user/50007/"] = ("", 0)
    ctx = {k: v for k, v in CTX.items() if k != "uid"}
    verify.step_verify_krb5(ctx)
    assert probe_env["logs"][-1]["phase"] == Phase.SUCCESS


def test_access_probe_records_progress_for_screen(probe_env):
    probe_env["sh"]["id -u"] = ("50000", 0)
    verify.step_verify_uid(dict(CTX))
    stage, message = probe_env["status"][-1][1], probe_env["status"][-1][2]
    assert stage == "verifying" and "접근 확인 중: 계정 권한" in message and "시도 1/" in message


def test_home_io_fails_when_mount_is_local_disk(probe_env):
    """silent split: 왕복은 되는데 홈이 NFS가 아니라 노드 로컬 디스크인 경우."""
    probe_env["sh"]["df -P"] = ("ok\n__SU=0\n__DF\n/dev/sda1 100 0 100 1% /home\n__OWNER\n50000", 0)
    with pytest.raises(StepFailed):
        verify.step_verify_home_io(dict(CTX))
    assert '"mount_src": "/dev/sda1"' in probe_env["logs"][-1]["error_detail"]


def test_home_io_ignores_stderr_line_when_locating_mount_line(probe_env):
    """#52: stderr(su: warning 등)이 stdout에 섞여 앞에 끼어도, __DF 마커 뒤의 df 줄만
    마운트 소스로 본다 — 내용 추측(":" 포함 여부)으로 찾으면 stderr 줄을 df 줄로 오인해
    로컬 디스크인데도 PASS로 오판한다."""
    probe_env["sh"]["df -P"] = (
        "su: warning: cannot change directory to /home/exp-np-001: No such file or directory\n"
        "ok\n__SU=0\n__DF\n/dev/sda1 100 0 100 1% /home\n__OWNER\n50000", 0)
    with pytest.raises(StepFailed):
        verify.step_verify_home_io(dict(CTX))
    assert '"mount_src": "/dev/sda1"' in probe_env["logs"][-1]["error_detail"]


def test_home_io_passes_on_nfs_roundtrip(probe_env):
    probe_env["sh"]["df -P"] = (
        "ok\n__SU=0\n__DF\nnas:/volume1/share/user 100 0 100 1% /home\n__OWNER\n50000", 0)
    verify.step_verify_home_io(dict(CTX))
    assert probe_env["logs"][-1]["phase"] == Phase.SUCCESS


@pytest.mark.parametrize("fail_read", [False, True])
def test_home_io_preserves_existing_file_and_cleans_up(probe_env, monkeypatch, tmp_path, fail_read):
    home = tmp_path / "test home"
    home.mkdir()
    original = home / ".verify-9"
    original.write_bytes(b"existing user data")
    before = original.stat()
    env = dict(os.environ, HOME=str(home))
    if fail_read:
        cat = tmp_path / "cat"
        cat.write_text("#!/bin/sh\nexit 1\n")
        cat.chmod(0o755)
        env["PATH"] = str(tmp_path) + os.pathsep + env["PATH"]

    def run_probe_shell(pod, command):
        # Run the actual user shell in a temporary home; simulate the Pod user and mount.
        setup = """su() { /bin/sh -c "$5"; }
df() { echo 'nas:/test 100 0 100 0% /home'; }
stat() { command stat -c %u "$HOME"; }
"""
        result = subprocess.run(["/bin/sh", "-c", setup + command], env=env, capture_output=True, text=True)
        return result.stdout, result.returncode

    monkeypatch.setattr(verify, "_sh", run_probe_shell)
    if fail_read:
        with pytest.raises(StepFailed):
            verify.step_verify_home_io(dict(CTX))
    else:
        verify.step_verify_home_io(dict(CTX))
    assert list(home.iterdir()) == [original]
    assert original.read_bytes() == b"existing user data"
    assert (original.stat().st_ino, original.stat().st_ctime_ns) == (before.st_ino, before.st_ctime_ns)


def test_home_io_fails_when_token_cleanup_fails(probe_env):
    """임시 파일을 정리하지 못하면 왕복 검증도 실패해야 한다."""
    probe_env["sh"]["df -P"] = (
        "ok\n__SU=1\n__DF\nnas:/volume1/share/user 100 0 100 1% /home\n__OWNER\n50000", 0)
    with pytest.raises(StepFailed):
        verify.step_verify_home_io(dict(CTX))
    assert '"roundtrip": false' in probe_env["logs"][-1]["error_detail"]


def test_home_io_names_krb5_as_likely_cause_when_owner_is_nobody(probe_env):
    """실측 사례: sec=krb5 마운트에서 티켓이 없으면 소유자가 nobody(65534)로 보이고 쓰기가 거부된다.
    권한 문제로 오인하지 않도록 근거에 원인 후보를 적는다."""
    probe_env["sh"]["df -P"] = (
        "__SU=1\n__DF\nnas:/volume1/share/user 100 0 100 1% /home\n__OWNER\n65534", 1)
    with pytest.raises(StepFailed):
        verify.step_verify_home_io(dict(CTX))
    detail = probe_env["logs"][-1]["error_detail"]
    assert '"owner_uid": "65534"' in detail and "krb5" in detail


def test_gpu_probe_skips_with_reason_when_not_requested(probe_env):
    ctx = dict(CTX, user_info={"gpu_nodes": []})
    verify.step_verify_gpu(ctx)
    last = probe_env["logs"][-1]
    assert last["phase"] == Phase.SUCCESS and "GPU 미신청" in last["error_detail"]


def _smi(env, *rows):
    """VERIFY_GPU 명령 출력 대역: __ENV 줄 + `uuid, name` 줄들."""
    return "\n".join([f"__ENV={env}", *rows]), 0


def test_gpu_probe_fails_when_fewer_visible_than_requested(probe_env):
    probe_env["sh"]["nvidia-smi"] = _smi("GPU-a", "GPU-a, NVIDIA RTX A6000")
    ctx = dict(CTX, user_info={"gpu_nodes": [{"num_gpu": 2}]})
    with pytest.raises(StepFailed):
        verify.step_verify_gpu(ctx)


def test_gpu_probe_expects_gpu_count_of_placed_node_not_candidate_max(probe_env):
    """후보 FARM2(2)·FARM6(3) 중 FARM2에 배치됐으면 2개면 통과다(2026-09-15 full 스택에서 오판정)."""
    probe_env["sh"]["nvidia-smi"] = _smi("GPU-a,GPU-b", "GPU-a, NVIDIA RTX A5000", "GPU-b, NVIDIA RTX A5000")
    ctx = dict(CTX, node="farm2", user_info={"gpu_nodes": [
        {"node_name": "FARM2", "num_gpu": 2, "gpu_models": ["RTX A5000"]}, {"node_name": "FARM6", "num_gpu": 3}]})
    verify.step_verify_gpu(ctx)
    assert probe_env["logs"][-1]["phase"] == Phase.SUCCESS
    assert '"requested": 2' in probe_env["logs"][-1]["error_detail"]


def test_gpu_probe_fails_when_placed_node_gpus_not_visible(probe_env):
    probe_env["sh"]["nvidia-smi"] = _smi("GPU-a,GPU-b", "GPU-a, NVIDIA RTX A5000", "GPU-b, NVIDIA RTX A5000")
    ctx = dict(CTX, node="farm6", user_info={"gpu_nodes": [
        {"node_name": "FARM2", "num_gpu": 2}, {"node_name": "FARM6", "num_gpu": 3}]})
    with pytest.raises(StepFailed):
        verify.step_verify_gpu(ctx)


def test_gpu_probe_fails_when_extra_gpu_visible_beyond_assigned(probe_env):
    """섞인 노드(LAB5)에서 배정하지 않은 GPU가 더 보이면 수는 충분해도 실패다(이전에는 seen >= want로 통과)."""
    probe_env["sh"]["nvidia-smi"] = _smi(
        "GPU-a1,GPU-a2,GPU-a3",
        "GPU-a1, NVIDIA RTX A6000", "GPU-a2, NVIDIA RTX A6000", "GPU-a3, NVIDIA RTX A6000",
        "GPU-p1, NVIDIA RTX PRO 5000 72GB Blackwell")
    ctx = dict(CTX, node="lab5", user_info={"gpu_nodes": [
        {"node_name": "LAB5", "num_gpu": 3, "gpu_models": ["RTX A6000"]}]})
    with pytest.raises(StepFailed):
        verify.step_verify_gpu(ctx)
    detail = probe_env["logs"][-1]["error_detail"]
    assert '"extra": ["GPU-p1"]' in detail and "PRO 5000" in detail


def test_gpu_probe_fails_when_assigned_list_has_other_model(probe_env):
    """배정 목록 자체에 다른 종류가 섞여도(집합은 같아도) 신청 종류가 아니면 실패다."""
    probe_env["sh"]["nvidia-smi"] = _smi(
        "GPU-a1,GPU-p1", "GPU-a1, NVIDIA RTX A6000", "GPU-p1, NVIDIA RTX PRO 5000 72GB Blackwell")
    ctx = dict(CTX, node="lab5", user_info={"gpu_nodes": [
        {"node_name": "LAB5", "num_gpu": 2, "gpu_models": ["RTX A6000"]}]})
    with pytest.raises(StepFailed):
        verify.step_verify_gpu(ctx)
    assert '"foreign_models": ["NVIDIA RTX PRO 5000 72GB Blackwell"]' in probe_env["logs"][-1]["error_detail"]


def test_gpu_probe_passes_exact_set_of_requested_model(probe_env):
    probe_env["sh"]["nvidia-smi"] = _smi(
        "GPU-p1,GPU-p2,GPU-p3,GPU-p4",
        *[f"GPU-p{i}, NVIDIA RTX PRO 5000 72GB Blackwell" for i in range(1, 5)])
    ctx = dict(CTX, node="lab5", user_info={"gpu_nodes": [
        {"node_name": "LAB5", "num_gpu": 4, "gpu_models": ["RTX PRO 5000 72GB Blackwell"]}]})
    verify.step_verify_gpu(ctx)
    last = probe_env["logs"][-1]
    assert last["phase"] == Phase.SUCCESS and '"missing": []' in last["error_detail"] and '"extra": []' in last["error_detail"]


def test_gpu_probe_counts_only_when_assignment_is_not_uuid_list(probe_env):
    """배정값이 UUID 목록이 아니면(all 등) 집합 비교 없이 수와 종류만 본다."""
    probe_env["sh"]["nvidia-smi"] = _smi("all", "GPU-a, NVIDIA GeForce RTX 3090", "GPU-b, NVIDIA GeForce RTX 3090")
    ctx = dict(CTX, node="farm1", user_info={"gpu_nodes": [
        {"node_name": "FARM1", "num_gpu": 2, "gpu_models": ["RTX 3090"]}]})
    verify.step_verify_gpu(ctx)
    assert probe_env["logs"][-1]["phase"] == Phase.SUCCESS


def test_endpoint_probe_requires_ssh_banner(probe_env):
    probe_env["tcp"][("10.0.0.8", 32001)] = (True, "HTTP/1.1 400")   # 열려 있지만 SSH가 아님
    with pytest.raises(StepFailed):
        verify.step_verify_endpoint(dict(CTX))
    probe_env["tcp"][("10.0.0.8", 32001)] = (True, "SSH-2.0-OpenSSH_8.9")
    verify.step_verify_endpoint(dict(CTX))
    assert probe_env["logs"][-1]["phase"] == Phase.SUCCESS


def test_endpoint_probe_waits_for_nodeport_then_passes(probe_env, monkeypatch):
    """Service를 만든 직후 거절되던 포트가 잠시 뒤 열리면 같은 시험 안에서 통과한다(작업 재시도 없음)."""
    answers = iter([(False, "[Errno 111] Connection refused"), (False, "[Errno 111] Connection refused"),
                    (True, "SSH-2.0-OpenSSH_8.9")])
    monkeypatch.setattr(verify, "_tcp_check", lambda host, port, expect_banner=None: next(answers))
    monkeypatch.setattr(verify.time, "sleep", lambda s: None)
    verify.step_verify_endpoint(dict(CTX))
    last = probe_env["logs"][-1]
    assert last["phase"] == Phase.SUCCESS and '"tries": 3' in last["error_detail"]
    assert [l["phase"] for l in probe_env["logs"]].count(Phase.FAIL) == 0


def test_endpoint_probe_gives_up_after_wait(probe_env, monkeypatch):
    clock = iter(range(0, 1000, 5))
    monkeypatch.setattr(verify.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(verify.time, "sleep", lambda s: None)
    monkeypatch.setattr(verify, "VERIFY_ENDPOINT_WAIT_SEC", 20)
    with pytest.raises(StepFailed):
        verify.step_verify_endpoint(dict(CTX))   # 대역에 없는 포트 → 계속 거절
    assert probe_env["logs"][-1]["phase"] == Phase.FAIL


def test_endpoint_probe_does_not_wait_when_connected_but_not_ssh(probe_env, monkeypatch):
    calls = []
    monkeypatch.setattr(verify, "_tcp_check", lambda host, port, expect_banner=None: calls.append(1) or (True, "HTTP/1.1 400"))
    with pytest.raises(StepFailed):
        verify.step_verify_endpoint(dict(CTX))
    assert len(calls) == 1


def test_probe_tool_error_records_unknown_and_raises(probe_env, monkeypatch):
    import subprocess
    def boom(pod, cmd):
        raise subprocess.TimeoutExpired("exec", 20)
    monkeypatch.setattr(verify, "_sh", boom)
    with pytest.raises(StepFailed) as ei:
        verify.step_verify_uid(dict(CTX))
    assert ei.value.unknown                      # 실행 여부 불명으로 분류
    assert probe_env["logs"][-1]["error_code"] == "VERIFY_TOOL_FAILED"


# ---------- 회수 차단 판정 ----------

class _FakeV1:
    def __init__(self, pod_absent=True, services=0):
        self._absent, self._services = pod_absent, services

    def read_namespaced_pod(self, name, ns):
        from kubernetes.client.exceptions import ApiException
        if self._absent:
            raise ApiException(status=404, reason="Not Found")
        return object()

    def list_namespaced_service(self, ns, label_selector=None):
        import types
        return types.SimpleNamespace(items=[object()] * self._services)


@pytest.fixture
def revoke_env(probe_env, monkeypatch):
    state = {"v1": _FakeV1(), "db_rows": 0, "reassigned": []}
    ctx = main.app.app_context(); ctx.push()
    monkeypatch.setitem(main.app.config, "NAMESPACE", "test-ns")

    class Cur:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def execute(self, sql, params=()): pass
        def fetchone(self): return (state["db_rows"],)
        def fetchall(self): return [(p,) for p in state["reassigned"]]

    class Conn:
        def cursor(self): return Cur()
        def close(self): pass

    monkeypatch.setattr(verify, "get_db_connection", lambda: Conn())
    monkeypatch.setattr(verify, "load_k8s", lambda: None)
    monkeypatch.setattr(verify.client, "CoreV1Api", lambda: state["v1"])
    state.update(probe_env)
    yield state
    ctx.pop()


RCTX = {"request_id": "9", "username": "exp-np-001", "pod_name": "ailab-exp-np-001-x",
        "verify_ports": [32001], "verify_node": "farm2"}


def test_revoked_pass_needs_absence_AND_live_path_AND_closed_ports(revoke_env):
    revoke_env["tcp"][("10.0.0.8", 22)] = (True, "")        # 경로 생존 증명
    revoke_env["tcp"][("10.0.0.8", 32001)] = (False, "refused")
    verify.step_verify_revoked(dict(RCTX))
    assert revoke_env["logs"][-1]["phase"] == Phase.SUCCESS


def test_revoked_connection_failure_alone_is_not_evidence(revoke_env):
    """경로 생존이 증명되지 않으면 포트가 안 열려도 차단 성공으로 기록하지 않는다(논문 §5.1)."""
    revoke_env["tcp"][("10.0.0.8", 22)] = (False, "network down")
    revoke_env["tcp"][("10.0.0.8", 32001)] = (False, "refused")
    with pytest.raises(StepFailed):
        verify.step_verify_revoked(dict(RCTX))
    assert "판정 불능" in revoke_env["logs"][-1]["error_detail"]


def test_revoked_fails_when_port_still_open(revoke_env):
    revoke_env["tcp"][("10.0.0.8", 22)] = (True, "")
    revoke_env["tcp"][("10.0.0.8", 32001)] = (True, "SSH-2.0")
    with pytest.raises(StepFailed):
        verify.step_verify_revoked(dict(RCTX))
    assert '"open_ports": [32001]' in revoke_env["logs"][-1]["error_detail"]


def test_revoked_ignores_port_reassigned_to_another_pod(revoke_env):
    """반납한 포트를 다른 Pod가 곧바로 배정받아 열어 둔 것은 회수 실패가 아니다."""
    revoke_env["reassigned"] = [32001]
    revoke_env["tcp"][("10.0.0.8", 22)] = (True, "")
    revoke_env["tcp"][("10.0.0.8", 32001)] = (True, "SSH-2.0")
    verify.step_verify_revoked(dict(RCTX))
    assert revoke_env["logs"][-1]["phase"] == Phase.SUCCESS
    assert '"reassigned_ports": [32001]' in revoke_env["logs"][-1]["error_detail"]


def test_revoked_still_checks_ports_not_reassigned(revoke_env):
    revoke_env["reassigned"] = [32001]
    revoke_env["tcp"][("10.0.0.8", 22)] = (True, "")
    revoke_env["tcp"][("10.0.0.8", 32001)] = (True, "SSH-2.0")
    revoke_env["tcp"][("10.0.0.8", 32002)] = (True, "")
    with pytest.raises(StepFailed):
        verify.step_verify_revoked({**RCTX, "verify_ports": [32001, 32002]})
    assert '"open_ports": [32002]' in revoke_env["logs"][-1]["error_detail"]


def test_revoked_fails_when_pod_still_exists(revoke_env):
    revoke_env["v1"] = _FakeV1(pod_absent=False)
    revoke_env["tcp"][("10.0.0.8", 22)] = (True, "")
    revoke_env["tcp"][("10.0.0.8", 32001)] = (False, "refused")
    with pytest.raises(StepFailed):
        verify.step_verify_revoked(dict(RCTX))


# ---------- 조건 분기 ----------

def test_krb5_probe_runs_before_home_io(monkeypatch):
    """홈은 sec=krb5로 마운트되므로 티켓이 원인, 홈 쓰기 실패가 증상이다 — 원인을 먼저 본다."""
    names = [s.__name__ for s in verify.VERIFY_ACCESS_STEPS]
    assert names.index("step_verify_krb5") < names.index("step_verify_home_io")


def test_full_mode_appends_verify_steps(monkeypatch):
    monkeypatch.setattr(main, "VERIFY_MODE", "full")
    steps = main._job_steps("provision", {"username": "u"})
    assert steps[-5:] == verify.VERIFY_ACCESS_STEPS
    rsteps = main._job_steps("revoke", {"pod_name": "p", "delete_account": True})
    assert rsteps[0] is verify.step_capture_access_targets
    assert rsteps[-2] is verify.step_verify_revoked and rsteps[-1] is verify.step_verify_account_revoked


def test_noprobe_mode_is_unchanged(monkeypatch):
    monkeypatch.setattr(main, "VERIFY_MODE", "noprobe")
    assert main._job_steps("provision", {"username": "u"}) == [main.step_restore_missing_home] + main.POD_CREATE_STEPS
    assert main._job_steps("revoke", {"pod_name": "p"}) == main.POD_DELETE_STEPS
