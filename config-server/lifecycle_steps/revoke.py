"""회수 단계 — Service·노드포트·Pod·keytab·계정

main.py에서 얇게 이동한 코드다. main 소속 헬퍼·설정은 테스트가 main.*를 대역으로 바꾸는
계약을 지키기 위해 지연 프록시(_main)로 호출 시점에 바인딩한다.
"""
import base64
import crypt
import json
import os
import re
import subprocess
import time

import requests
import urllib3
from kubernetes import client

from adapters import job_control
from adapters.operation_log import Action, Phase


class _MainProxy:
    def __getattr__(self, name):
        import main
        return getattr(main, name)


_main = _MainProxy()


def step_delete_services(ctx):
    request_id, username, pod_name = ctx["request_id"], ctx["username"], ctx["pod_name"]
    rollback = ctx["rollback"]
    ns = _main.app.config["NAMESPACE"]

    _main.app.logger.info("[DELETE POD] deleting NodePort services")
    _main.log_operation(request_id=request_id, username=username, pod_name=pod_name,
                  resource_type="service", action=Action.DELETE_SERVICE, phase=Phase.START)
    try:
        _main.delete_nodeport_services(pod_name, ns)
        rollback["servicesDeleted"] = True
    except client.exceptions.ApiException as e:
        _main.app.logger.exception("[DELETE POD] service deletion failed")
        _main.log_operation(request_id=request_id, username=username, pod_name=pod_name,
                      resource_type="service", action=Action.DELETE_SERVICE, phase=Phase.FAIL,
                      error_code="NODEPORT_SERVICE_DELETE_FAILED", error_detail=str(e.body))
        raise _main.StepFailed(_main.infra_error(
            "DELETE_NODEPORT_SERVICE",
            "NODEPORT_SERVICE_DELETE_FAILED",
            e.body,
            rollback=rollback,
            pod_name=pod_name,
            **_main.k8s_error_fields(e),
        ), 500)
    except Exception as e:
        _main.app.logger.exception("[DELETE POD] service deletion failed")
        _main.log_operation(request_id=request_id, username=username, pod_name=pod_name,
                      resource_type="service", action=Action.DELETE_SERVICE, phase=_main._fail_phase(e),
                      error_code="NODEPORT_SERVICE_DELETE_FAILED", error_detail=str(e))
        raise _main.StepFailed(_main.infra_error(
            "DELETE_NODEPORT_SERVICE",
            "NODEPORT_SERVICE_DELETE_FAILED",
            str(e),
            rollback=rollback,
            pod_name=pod_name,
        ), 500, cause=e)
    _main.log_operation(request_id=request_id, username=username, pod_name=pod_name,
                  resource_type="service", action=Action.DELETE_SERVICE, phase=Phase.SUCCESS)

def step_release_nodeports(ctx):
    request_id, username, pod_name = ctx["request_id"], ctx["username"], ctx["pod_name"]
    rollback = ctx["rollback"]

    _main.app.logger.info("[DELETE POD] releasing NodePort allocations")
    _main.log_operation(request_id=request_id, username=username, pod_name=pod_name,
                  resource_type="nodeport", action=Action.RELEASE_NODEPORT, phase=Phase.START)
    try:
        _main.release_nodeports(pod_name)
        rollback["nodeportsReleased"] = True
    except Exception as e:
        _main.app.logger.exception("[DELETE POD] nodeport release failed")
        _main.log_operation(request_id=request_id, username=username, pod_name=pod_name,
                      resource_type="nodeport", action=Action.RELEASE_NODEPORT, phase=_main._fail_phase(e),
                      error_code="NODEPORT_RELEASE_FAILED", error_detail=str(e))
        raise _main.StepFailed(_main.infra_error(
            "RELEASE_NODEPORT",
            "NODEPORT_RELEASE_FAILED",
            str(e),
            rollback=rollback,
            pod_name=pod_name,
        ), 500, cause=e)
    _main.log_operation(request_id=request_id, username=username, pod_name=pod_name,
                  resource_type="nodeport", action=Action.RELEASE_NODEPORT, phase=Phase.SUCCESS)

def step_delete_pod_k8s(ctx):
    """Pod가 이미 없으면 ctx["already_absent"]를 세우고 성공으로 끝낸다(뒤의 keytab 정리는 건너뜀)."""
    request_id, username, pod_name = ctx["request_id"], ctx["username"], ctx["pod_name"]
    rollback = ctx["rollback"]
    ns = _main.app.config["NAMESPACE"]

    _main.app.logger.info(f"[DELETE POD] deleting pod from namespace={ns}")
    try:
        _main.load_k8s()
        v1 = client.CoreV1Api()
    except Exception as e:
        _main.app.logger.exception("[DELETE POD] k8s client setup failed")
        raise _main.StepFailed(_main.infra_error(
            "DELETE_POD",
            "K8S_CLIENT_SETUP_FAILED",
            str(e),
            rollback=rollback,
            pod_name=pod_name,
        ), 500)

    pod_node_name = None
    try:
        pod = v1.read_namespaced_pod(pod_name, ns)
        if _main.app.config.get("KRB5_REALM"):
            pod_node_name = pod.spec.node_name
        # 구운 이미지로 떠 있던 Pod면 Pod를 지운 뒤 그 이미지도 지운다(step_remove_node_image).
        image = next((c.image for c in (getattr(pod.spec, "containers", None) or [])), None)
        if _main.node_image.is_user_image(image):
            ctx["committed_image"], ctx["committed_image_node"] = image, pod.spec.node_name
        # 홈을 Pod 전용 NFS client 의 마운트로 받은 Pod면 Pod를 지운 뒤 노드에서 그것도 지운다(step_detach_pod_nfs).
        if _main.pod_uses_nfs_client(pod):
            ctx["pod_nfs_node"] = pod.spec.node_name
    except Exception:
        _main.app.logger.warning("[DELETE POD] pod lookup failed, farm·이미지 정리 건너뜀: %s", pod_name, exc_info=True)
    ctx["pod_node_name"] = pod_node_name

    _main.log_operation(request_id=request_id, username=username, pod_name=pod_name,
                  node_name=pod_node_name, resource_type="pod",
                  action=Action.DELETE_POD_K8S, phase=Phase.START)
    try:
        v1.delete_namespaced_pod(pod_name, ns)
        rollback["podDeleteRequested"] = True
        _main.delete_account_secret(v1, ns, pod_name)
    except client.exceptions.ApiException as e:
        if e.status == 404:
            rollback["podDeleted"] = True
            _main.app.logger.info("[DELETE POD] pod already absent: %s", pod_name)
            _main.log_operation(request_id=request_id, username=username, pod_name=pod_name,
                          node_name=pod_node_name, resource_type="pod",
                          action=Action.DELETE_POD_K8S, phase=Phase.SUCCESS,
                          error_detail="pod already absent")
            ctx["already_absent"] = True
            return
        _main.app.logger.exception("[DELETE POD] pod deletion failed")
        _main.log_operation(request_id=request_id, username=username, pod_name=pod_name,
                      node_name=pod_node_name, resource_type="pod",
                      action=Action.DELETE_POD_K8S, phase=Phase.FAIL,
                      error_code="POD_DELETE_FAILED", error_detail=str(e.body))
        raise _main.StepFailed(_main.infra_error(
            "DELETE_POD",
            "POD_DELETE_FAILED",
            e.body,
            rollback=rollback,
            pod_name=pod_name,
            **_main.k8s_error_fields(e),
        ), 500)
    except Exception as e:
        _main.app.logger.exception("[DELETE POD] pod deletion failed")
        _main.log_operation(request_id=request_id, username=username, pod_name=pod_name,
                      node_name=pod_node_name, resource_type="pod",
                      action=Action.DELETE_POD_K8S, phase=_main._fail_phase(e),
                      error_code="POD_DELETE_FAILED", error_detail=str(e))
        raise _main.StepFailed(_main.infra_error(
            "DELETE_POD",
            "POD_DELETE_FAILED",
            str(e),
            rollback=rollback,
            pod_name=pod_name,
        ), 500, cause=e)

    _main.app.logger.info("[DELETE POD] waiting for pod deletion to complete")
    try:
        deleted = _main.wait_for_pod_deleted(v1, pod_name, ns, timeout_sec=60)
    except client.exceptions.ApiException as e:
        _main.app.logger.exception("[DELETE POD] deletion polling failed")
        _main.log_operation(request_id=request_id, username=username, pod_name=pod_name,
                      node_name=pod_node_name, resource_type="pod",
                      action=Action.DELETE_POD_K8S, phase=Phase.FAIL,
                      error_code="POD_DELETE_FAILED", error_detail=str(e.body))
        raise _main.StepFailed(_main.infra_error(
            "DELETE_POD",
            "POD_DELETE_FAILED",
            e.body,
            rollback=rollback,
            pod_name=pod_name,
            **_main.k8s_error_fields(e),
        ), 500)
    except Exception as e:
        _main.app.logger.exception("[DELETE POD] deletion polling failed")
        _main.log_operation(request_id=request_id, username=username, pod_name=pod_name,
                      node_name=pod_node_name, resource_type="pod",
                      action=Action.DELETE_POD_K8S, phase=_main._fail_phase(e),
                      error_code="POD_DELETE_FAILED", error_detail=str(e))
        raise _main.StepFailed(_main.infra_error(
            "DELETE_POD",
            "POD_DELETE_FAILED",
            str(e),
            rollback=rollback,
            pod_name=pod_name,
        ), 500, cause=e)

    if not deleted:
        _main.app.logger.warning("[DELETE POD] pod deletion timed out: %s", pod_name)
        _main.log_operation(request_id=request_id, username=username, pod_name=pod_name,
                      node_name=pod_node_name, resource_type="pod",
                      action=Action.DELETE_POD_K8S, phase=Phase.FAIL,
                      error_code="POD_DELETE_TIMEOUT", error_detail="pod deletion did not complete within timeout")
        raise _main.StepFailed(_main.infra_error(
            "DELETE_POD",
            "POD_DELETE_TIMEOUT",
            "pod deletion did not complete within timeout",
            rollback=rollback,
            pod_name=pod_name,
        ), 500)

    rollback["podDeleted"] = True
    _main.log_operation(request_id=request_id, username=username, pod_name=pod_name,
                  node_name=pod_node_name, resource_type="pod",
                  action=Action.DELETE_POD_K8S, phase=Phase.SUCCESS)
    _main.app.logger.info(f"[DELETE POD] pod deleted successfully: {pod_name}")

def step_detach_pod_nfs(ctx):
    """지운 Pod가 홈을 Pod 전용 NFS client 의 마운트로 받았으면 그 노드에서 NFS client 를 지운다.

    keytab 정리보다 먼저 한다 — 노드는 마운트를 해제하면서 남은 요청을 사용자 티켓으로 보낸다.
    지우지 못해도(노드가 "아직 사용 중"이라고 답하거나 접속 실패) 작업은 계속한다. Pod는 이미 지웠고,
    남은 것은 krb5-reconcile(reconcile_pod_nfs)이 다시 지운다."""
    node = ctx.get("pod_nfs_node")
    if not node:
        return
    ctx["rollback"]["podNfs"] = _main.release_pod_nfs(
        node, ctx["pod_name"], request_id=ctx["request_id"], username=ctx["username"])


def step_cleanup_pod_node_krb5(ctx):
    """지운 Pod가 있던 노드에서 keytab을 정리한다.

    같은 사용자의 다른 Pod가 그 노드에 남아 있으면 지우지 않는다. keytab을 지우면 호스트의
    티켓 갱신 타이머까지 사라져, 살아있는 Pod의 TGT가 만료된 뒤 되살아나지 않는다. 그러면
    sec=krb5로 마운트된 홈이 nobody로 매핑되어 사용자가 자기 홈에 접근하지 못한다.
    계정 회수(step_check_account_revocable)에 있는 보류 규칙과 같은 이유이며, 여기서는
    노드 단위로 본다 — 다른 노드의 Pod는 이 노드의 keytab이 필요 없다."""
    if ctx.get("already_absent"):
        return
    username, pod_node_name = ctx["username"], ctx.get("pod_node_name")
    if not (_main.app.config.get("KRB5_REALM") and pod_node_name):
        return

    try:
        _main.load_k8s()
        pods = client.CoreV1Api().list_namespaced_pod(
            _main.app.config["NAMESPACE"], label_selector=f"username={username}").items
        others = [p.metadata.name for p in pods
                  if p.metadata.name != ctx.get("pod_name")
                  and getattr(p.spec, "node_name", None) == pod_node_name]
    except Exception as e:
        # 남은 Pod를 확인하지 못하면 지우지 않는다. 잘못 지우면 살아있는 사용자의 접근이 끊기고,
        # 남겨 두면 재조정 잡이 고아 후보로 보고한다 — 실패 방향을 안전한 쪽으로 고정한다.
        _main.app.logger.warning(f"[DELETE POD] 남은 Pod 확인 실패로 keytab 정리 보류: {username} @ {pod_node_name} — {e}")
        return

    if others:
        _main.app.logger.info(
            f"[DELETE POD] {username}의 Pod {len(others)}개가 {pod_node_name}에 남아 있어 keytab을 유지한다")
        return

    try:
        _main._remove_krb5_from_farm(username, pod_node_name)
    except Exception as e:
        _main.app.logger.warning(f"[DELETE POD] farm 정리 실패, 재조정 잡에 위임: {username} ← {pod_node_name} — {e}")
        _main._record_krb5_cleanup_pending(username, pod_node_name)

def _new_delete_rollback():
    return {
        "servicesDeleted": False,
        "nodeportsReleased": False,
        "podDeleteRequested": False,
        "podDeleted": False,
    }

def step_remove_node_image(ctx):
    """회수한 Pod가 쓰던 구운 이미지를 노드에서 지운다. 지우지 않으면 회수된 사용자의 변경분이 노드 디스크에 남는다."""
    if ctx.get("committed_image"):
        _main.remove_node_image_quietly(ctx["committed_image_node"], ctx["committed_image"])


POD_DELETE_STEPS = [
    step_delete_services,
    step_release_nodeports,
    step_delete_pod_k8s,
    step_detach_pod_nfs,
    step_remove_node_image,
    step_cleanup_pod_node_krb5,
]

def step_check_account_revocable(ctx):
    """계정 회수 전 확인. baseline admin_be가 계정 삭제를 보류하는 두 조건과 같다.
    ① keytab을 지울 farm 노드를 모르면 보류한다. 모르는 채로 지우면 모든 farm 노드를 훑어 같은 이름의
       무관한 계정까지 건드릴 수 있다.
    ② 같은 사용자의 컨테이너가 남아 있으면 보류한다. 같은 작업에서 지운 Pod는 제외한다."""
    username = ctx["username"]
    if _main.app.config.get("KRB5_REALM") and not (ctx.get("node_name") or ctx.get("pod_node_name")):
        _main.app.logger.warning(f"[ACCOUNTS] {username}의 farm 노드를 알 수 없어 계정 회수를 보류")
        raise _main.StepFailed(_main.infra_error(
            "DELETE_ACCOUNT", "ACCOUNT_NODE_UNKNOWN",
            f"farm node of {username!r} is unknown; pass node_name",
        ), 409)
    _main.load_k8s()
    pods = client.CoreV1Api().list_namespaced_pod(
        _main.app.config["NAMESPACE"], label_selector=f"username={username}").items
    remaining = [p.metadata.name for p in pods if p.metadata.name != ctx.get("pod_name")]
    if remaining:
        _main.app.logger.warning(f"[ACCOUNTS] {username}의 컨테이너 {len(remaining)}개가 남아 있어 계정 회수를 보류")
        raise _main.StepFailed(_main.infra_error(
            "DELETE_ACCOUNT", "ACCOUNT_IN_USE",
            f"{len(remaining)} other pod(s) of {username!r} still use this account",
        ), 409)

def _remove_account_leftovers(username):
    """passwd에는 없는데 남은 계정 흔적(shadow 줄, 개인 그룹 줄, 그룹 멤버십)을 지우고 지운 것 목록을 돌려준다.
    계정 삭제가 passwd를 쓴 뒤 멈추면 생긴다. 공용 그룹은 멤버만 빼고 줄은 남긴다(#180). 호출자가 원장 잠금을 쥔다."""
    removed = []
    primary_gids = {u["gid"] for line in _main.read_passwd_lines() if (u := _main.parse_passwd_line(line))}
    sh_lines = _main.read_shadow_lines()
    sh_new = [l for l in sh_lines if (_main.parse_shadow_line(l) or {}).get("name") != username]
    if len(sh_new) != len(sh_lines):
        _main.write_shadow_lines(sh_new)
        removed.append("shadow")
    g_lines = _main.read_group_lines()
    g_new, changed = [], False
    for gl in g_lines:
        rec = _main.parse_group_line(gl)
        if not rec:
            g_new.append(gl)
            continue
        if username in rec["members"]:
            rec["members"] = [m for m in rec["members"] if m != username]
            removed.append(f"member:{rec['name']}")
            changed = True
        # passwd 줄이 없어 gid를 모르므로 개인 그룹은 사용자명과 같은 이름으로 찾는다. 공용 그룹 이름은
        # 계정명과 겹칠 수 없다(#152·#199).
        if rec["name"] == username and not rec["members"] and rec["gid"] not in primary_gids and rec["gid"] < _main.SHARED_GID_MIN:
            removed.append(f"group:{rec['name']}")
            changed = True
            continue
        g_new.append(_main.format_group_entry(rec))
    if changed:
        _main.write_group_lines(g_new)
    return removed

def _query_deletion_evidence(conn, username):
    """이 사용자의 마지막 계정 생성 이후, 계정 파일을 실제로 고친 계정 삭제 기록 하나(id, request_id, phase, error_code)."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COALESCE(MAX(id), 0) FROM operation_log WHERE username = %s AND action = %s"
            " AND resource_type = %s AND phase = %s",
            (username, Action.CREATE_ACCOUNT.value, "account", Phase.SUCCESS.value))
        created = cur.fetchone()[0] or 0
        cur.execute(
            "SELECT id, request_id, phase, error_code FROM operation_log WHERE username = %s AND action = %s"
            " AND resource_type = %s AND id > %s AND ((phase = %s AND (error_detail IS NULL OR error_detail NOT LIKE %s))"
            " OR error_code = %s) ORDER BY id DESC LIMIT 1",
            (username, Action.DELETE_ACCOUNT.value, "account", created, Phase.SUCCESS.value,
             "%already_absent%", "ACCOUNT_FILE_WRITE_FAILED"))
        return cur.fetchone()


class _EvidenceLookupFailed(Exception):
    """삭제 기록 조회 자체가 실패함(DB 연결 끊김·시간 초과 등) — "증거 없음"과 다르다. 증거가 없다는
    확정 판정이 아니라 "지금은 모른다"는 뜻이므로, 호출자가 재시도해야 한다(#213 후속)."""


def _account_deletion_evidence(username):
    """계정이 없는 것이 "누가 지웠기 때문"임을 보이는 작업 기록. 없으면 None, 조회 자체가 실패하면
    _EvidenceLookupFailed를 던진다(둘을 구분해야 조회 실패를 "증거 없음"으로 오인하지 않는다, #213 후속).

    계정 파일에 없다는 사실만으로는 회수됐다고 믿지 않는다 — 계정 파일이 비었거나 잘못 읽혔거나, 애초에
    없던 사용자를 회수하라는 요청일 수 있다. 계정 파일과 다른 정보원(작업 기록)에서, 이 사용자의 마지막
    계정 생성(CREATE_ACCOUNT SUCCESS, 없으면 처음부터) 이후에 계정 파일을 실제로 고친 삭제가 있었는지 본다.
    - DELETE_ACCOUNT SUCCESS(이미 없음으로 넘긴 것은 제외 — 증거 없는 "없음"이 서로를 증거로 삼지 않게)
    - ACCOUNT_FILE_WRITE_FAILED(passwd부터 쓰다가 멈춘 삭제 — 응답 끊김·반쪽 삭제)
    운영에서 넘어온 옛 계정처럼 생성 기록이 없어도 첫 삭제가 기록을 남기므로 두 번째 노드부터는 증거가 있다.
    계정 파일을 쓴 뒤 기록을 남기기 전에 제어기가 죽은 삭제는 증거가 없어 기존처럼 실패로 남는다."""
    # 계정 파일 잠금 안에서 부르므로 로그 DB가 멈춰도 계정 작업 전체가 멈추지 않게 시간 제한을 둔다.
    try:
        conn = _main.get_log_db_connection(**job_control.CHECKPOINT_DB_TIMEOUTS)
    except Exception as e:
        raise _EvidenceLookupFailed(username) from e
    try:
        row = _query_deletion_evidence(conn, username)
    except Exception as e:
        raise _EvidenceLookupFailed(username) from e
    finally:
        conn.close()
    if row is None:
        return None
    log_id, request_id, phase, error_code = row
    return {"log_id": log_id, "request_id": str(request_id), "phase": phase, "error_code": error_code}


def step_delete_account(ctx):
    request_id, username, node_name = ctx["request_id"], ctx["username"], ctx.get("node_name")

    _main.log_operation(request_id=request_id, username=username, node_name=node_name,
                  resource_type="account", action=Action.DELETE_ACCOUNT, phase=Phase.START)

    # 읽기부터 세 파일 쓰기까지를 원장 잠금 하나로 묶는다 — 그 사이 다른 Pod가 원장을 고치면
    # 이 단계가 쓰는 옛 내용이 그 기록을 덮어쓴다.
    with _main.ledger_lock():
        # Remove from /etc/passwd
        lines = _main.read_passwd_lines()
        new_lines = []
        removed_user = None
        for line in lines:
            rec = _main.parse_passwd_line(line)
            if rec and rec["name"] == username:
                removed_user = rec
                continue
            new_lines.append(line)
        if removed_user is None:
            evidence = None
            if ctx.get("account_absent_is_goal"):
                try:
                    evidence = _account_deletion_evidence(username)
                except _EvidenceLookupFailed as e:
                    # 조회 자체가 실패했을 뿐 "증거 없음"이 확정된 게 아니다(#213 후속) — 5xx로 올려
                    # 기존 재시도(최대 STEP_MAX_ATTEMPTS)를 타게 한다. 다 써도 안 되면 DEGRADED로
                    # 넘어가 자원을 임의로 결론짓지 않는다.
                    raise _main.StepFailed({"error": "EVIDENCE_LOOKUP_FAILED"}, 503, cause=e) from e
            if evidence is not None:
                # 목표 상태(계정 없음)에 이미 도달했다(#213). 노드마다 등록되는 계정 회수의 두 번째부터,
                # 또는 삭제는 끝났는데 응답이 끊긴 재시도에서 생긴다. 실패로 끝내면 뒤의 Kerberos 정리
                # (그 노드 keytab)와 회수 확인이 빠지므로, 반쯤 지워진 흔적만 치우고 성공으로 넘긴다.
                # 실제로 지운 경우와 섞이지 않게 error_detail에 already_absent와 지운 기록을 남긴다.
                leftovers = _remove_account_leftovers(username)
                _main.log_operation(request_id=request_id, username=username, node_name=node_name,
                              resource_type="account", action=Action.DELETE_ACCOUNT, phase=Phase.SUCCESS,
                              error_detail=json.dumps({"already_absent": True, "deleted_by": evidence,
                                                       "leftovers_removed": leftovers}))
                return
            if ctx.get("account_absent_is_goal"):
                # 계정이 없는데 지운 증거도 없다(계정 파일 손상, 없던 사용자, 또는 지운 뒤 기록을 남기기
                # 전에 제어기가 죽은 경우) — 회수 완료로 믿지 않는다. baseline의 USER_NOT_FOUND와 같은
                # 코드를 쓰면 admin_be(OperationJobService.isAccountAlreadyAbsent)가 이것도 무조건 회수
                # 완료로 읽어 #213이 남긴 구분이 무력해진다(#213 후속) — noprobe·full 전용 코드로 갈린다.
                _main.app.logger.warning(
                    f"[ACCOUNTS] {username}이(가) 계정 파일에 없지만 지운 기록이 없어 회수 완료로 보지 않음")
                _main.log_operation(request_id=request_id, username=username, node_name=node_name,
                              resource_type="account", action=Action.DELETE_ACCOUNT, phase=Phase.FAIL,
                              error_code="ACCOUNT_ABSENT_UNVERIFIED",
                              error_detail=f"user {username!r} not present in passwd and no deletion evidence found")
                raise _main.StepFailed({"error": "ACCOUNT_ABSENT_UNVERIFIED"}, 404)
            # baseline(운영 재현)과 작업 보상 경로: 404로 돌려준다. 운영 admin_be는 404를 "이미 삭제됨"으로
            # 처리한다. 지표를 뽑을 때 실제 삭제 실패와 섞이지 않도록 error_code로 구분한다.
            _main.log_operation(request_id=request_id, username=username, node_name=node_name,
                          resource_type="account", action=Action.DELETE_ACCOUNT, phase=Phase.FAIL,
                          error_code="USER_NOT_FOUND",
                          error_detail=f"user {username!r} not present in passwd")
            raise _main.StepFailed({"error": "user not found"}, 404)
        # passwd/shadow/group 세 파일을 지워야 계정 제거가 끝난다. 중간에 실패하면 계정이
        # 반만 지워진 채 남으므로, 그 사실이 이력에 남도록 묶어서 감싼다.
        try:
            _main.write_passwd_lines(new_lines)

            # Remove from /shadow
            sh_lines = _main.read_shadow_lines()
            sh_new = []
            for sl in sh_lines:
                srec = _main.parse_shadow_line(sl)
                if srec and srec["name"] == username:
                    continue
                sh_new.append(sl)
            _main.write_shadow_lines(sh_new)

            # 모든 그룹의 멤버 목록에서 사용자를 빼고, 비게 된 개인(primary) 그룹만 지운다.
            # 공용 그룹은 멤버가 0명이어도 남긴다 — AD 그룹·admin_be 행은 그대로라
            # 줄만 지우면 승인이 GROUP_NOT_FOUND 로 실패하고 빈 gid 가 다른 그룹에 다시 배정된다(#180).
            # 공용 그룹 삭제는 명시적 그룹 삭제 경로의 몫이다(#177).
            used_primary_gids = {u["gid"] for line in new_lines if (u := _main.parse_passwd_line(line))}
            g_lines = _main.read_group_lines()
            g_new = []
            for gl in g_lines:
                grec = _main.parse_group_line(gl)
                if not grec:
                    g_new.append(gl)
                    continue

                if username in grec.get("members", []):
                    grec["members"] = [m for m in grec["members"] if m != username]

                is_primary_group = grec.get("gid") == removed_user.get("gid")
                if is_primary_group and not grec.get("members") and grec["gid"] not in used_primary_gids and grec["gid"] < _main.SHARED_GID_MIN:
                    continue

                g_new.append(_main.format_group_entry(grec))

            _main.write_group_lines(g_new)
        except Exception as e:
            _main.log_operation(request_id=request_id, username=username, node_name=node_name,
                          resource_type="account", action=Action.DELETE_ACCOUNT, phase=Phase.FAIL,
                          error_code="ACCOUNT_FILE_WRITE_FAILED", error_detail=str(e))
            raise

        # 삭제 기록은 잠금 안에서 남긴다(#213). 노드별 계정 회수가 동시에 돌 때, 이 잠금을 이어받은 다른
        # 노드의 작업은 계정이 없음을 보고 이 기록을 지운 증거로 찾는다 — 잠금 밖에서 남기면 그 사이에
        # 조회해 증거를 못 찾고 실패한다.
        # 잠금을 쥔 채 쓰므로 시간 제한을 둔다(#213 후속) — 로그 DB가 멈추면 이 기록만 못 남기고 잠금은
        # 풀려야, 계정 생성·비밀번호 교체·그룹 변경 등 잠금을 기다리는 다른 작업 전체가 물리지 않는다.
        # 기록이 실패하면 다음 노드는 증거를 못 찾아 위 _EvidenceLookupFailed 재시도 경로를 탄다.
        _main.log_operation(request_id=request_id, username=username, node_name=node_name,
                      resource_type="account", action=Action.DELETE_ACCOUNT, phase=Phase.SUCCESS,
                      timeouts=job_control.CHECKPOINT_DB_TIMEOUTS)

def step_remove_krb5(ctx):
    """keytab을 지울 노드: 호출자가 준 node_name, 없으면 같은 작업에서 지운 Pod가 떠 있던 노드."""
    request_id, username = ctx["request_id"], ctx["username"]
    node_name = ctx.get("node_name") or ctx.get("pod_node_name")

    if not _main.app.config.get("KRB5_REALM"):
        return
    _main.log_operation(request_id=request_id, username=username, node_name=node_name,
                  resource_type="kerberos", action=Action.REMOVE_KRB5, phase=Phase.START)
    try:
        _main._delete_krb5_principal_and_secret(username)
    except Exception as e:
        _main.log_operation(request_id=request_id, username=username, node_name=node_name,
                      resource_type="kerberos", action=Action.REMOVE_KRB5, phase=_main._fail_phase(e),
                      error_code="KRB5_PRINCIPAL_DELETE_FAILED", error_detail=str(e))
        raise
    if node_name:
        try:
            _main._remove_krb5_from_farm(username, node_name)
            _main.log_operation(request_id=request_id, username=username, node_name=node_name,
                          resource_type="kerberos", action=Action.REMOVE_KRB5, phase=Phase.SUCCESS)
        except Exception as e:
            _main.app.logger.warning(f"[KRB5] farm 정리 실패, 재조정 잡에 위임: {node_name} — {e}")
            # principal은 지웠지만 노드의 keytab이 남았다. 재조정 잡이 나중에 치우므로
            # 응답은 성공이지만, 이 시점의 접근 경로는 아직 살아있다 — 회수 완료로
            # 기록됐는데 접근이 남는 경우가 정확히 여기서 나온다.
            _main.log_operation(request_id=request_id, username=username, node_name=node_name,
                          resource_type="kerberos", action=Action.REMOVE_KRB5, phase=_main._fail_phase(e),
                          error_code="KRB5_FARM_CLEANUP_FAILED", error_detail=str(e))
            _main._record_krb5_cleanup_pending(username, node_name)
    else:
        _main.app.logger.warning(
            f"[ACCOUNTS] node_name 없이 사용자 삭제 요청됨 — 설정된 모든 farm 노드를 훑음: {username} "
            "(무관한 farm의 동일 이름 레거시 계정을 건드릴 수 있음, 호출자가 node_name을 넘기도록 수정 필요)"
        )
        _main._remove_krb5_from_all_farms(username)
        _main.log_operation(request_id=request_id, username=username,
                      resource_type="kerberos", action=Action.REMOVE_KRB5, phase=Phase.SUCCESS)
