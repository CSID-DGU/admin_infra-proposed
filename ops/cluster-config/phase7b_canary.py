"""LAB Phase 7-B의 단 한 번 lifecycle canary transaction.

이 파일은 canary revision의 Config Server API Pod 안에서 stdin으로 실행된다. 실제
token/password를 출력하지 않고, 예약된 계정 하나를 생성 실패(USER_CONFIG_NOT_FOUND)
지점까지 보낸 뒤 동일 계정의 Kerberos keytab과 Pod 전용 NFS attach/readiness/detach
경로를 한 번 통과하고 LAB 전용 cleanup node로 회수한다. lab5/lab10은 호출하지 않는다.
"""

import base64
import os
import secrets
import sys
import time

import requests


BASE = "http://127.0.0.1:8000"
NAME = os.environ["PHASE7B_CANARY_USERNAME"]
CLEANUP_NODE = os.environ["PHASE7B_CANARY_CLEANUP_NODE"]
RID = int(os.environ["PHASE7B_CANARY_REQUEST_ID"])

if not NAME.startswith("lab-canary-"):
    raise SystemExit("reserved LAB canary username is required")
if CLEANUP_NODE in {"lab5", "lab10"}:
    raise SystemExit("lab5/lab10 cannot be used by the activation canary")

api = requests.Session()
api.headers.update({
    "X-Internal-Token": os.environ["CONFIG_API_TOKEN"],
    "X-Cluster-Id": "LAB",
    "X-Activation-Canary-Token": os.environ["CONFIG_API_CANARY_TOKEN"],
})


def account_exists():
    try:
        with open("/kube_share/passwd", encoding="utf-8") as ledger:
            return any(line.split(":", 1)[0] == NAME for line in ledger)
    except FileNotFoundError:
        return False


def account_uid():
    with open("/kube_share/passwd", encoding="utf-8") as ledger:
        for line in ledger:
            fields = line.rstrip("\n").split(":")
            if len(fields) >= 3 and fields[0] == NAME:
                return int(fields[2])
    raise RuntimeError("canary account UID is absent")


def exercise_nfs_lifecycle():
    """Use the same internal functions as real Pod provisioning without creating a Pod."""
    import main

    pod_name = f"phase7b-canary-{RID}"
    attach_attempted = False
    with main.app.app_context():
        uid = account_uid()
        main._deploy_krb5_to_farm(NAME, uid, CLEANUP_NODE)
        try:
            # nfs-attach가 노드에서 마운트를 만든 뒤 경로 계약 검증에서 실패할 수도 있다. 호출을 시작했다면
            # 반환 여부와 관계없이 exact pod 이름으로 detach하여 부분 attach를 남기지 않는다.
            attach_attempted = True
            path = main._attach_pod_nfs(NAME, uid, CLEANUP_NODE, pod_name)
            expected = main.pod_nfs_path(pod_name)
            if path != expected:
                raise RuntimeError("canary NFS attach returned an unexpected path")
        finally:
            if attach_attempted:
                answer = main._detach_pod_nfs(CLEANUP_NODE, pod_name, wait_sec=60)
                if answer.get("nfs_state") not in {"removed", "absent"}:
                    raise RuntimeError("canary NFS detach did not finish cleanly")
            main._remove_krb5_from_farm(NAME, CLEANUP_NODE)


def wait_until(predicate, timeout=180):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(1)
    return None


def operation_finished(kind, request_id):
    response = api.get(f"{BASE}/operations/{kind}/{request_id}", timeout=10)
    response.raise_for_status()
    body = response.json()
    return body if body.get("phase") in {"SUCCESS", "FAIL", "UNKNOWN"} else None


def canary_password_base64():
    """Return a random password in the UTF-8 form required by ProvisionAccount."""
    plaintext = secrets.token_urlsafe(18)
    return base64.b64encode(plaintext.encode("utf-8")).decode("ascii")


def revoke(request_id):
    response = api.post(f"{BASE}/operations/revoke", timeout=30, json={
        "request_id": str(request_id),
        "username": NAME,
        "node_name": CLEANUP_NODE,
        "delete_account": True,
    })
    if response.status_code not in (200, 202, 409):
        raise RuntimeError(f"canary revoke registration failed: HTTP {response.status_code}")
    result = wait_until(lambda: operation_finished("revoke", request_id), timeout=180)
    if not result:
        raise RuntimeError("canary revoke did not reach a terminal state")
    if result.get("phase") != "SUCCESS":
        raise RuntimeError("canary revoke did not complete successfully")
    if not wait_until(lambda: not account_exists(), timeout=60):
        raise RuntimeError("canary account remains after revoke")


def delete_reserved_home():
    import main
    with main.app.app_context():
        main.delete_user_home_directory(NAME)


if account_exists():
    raise SystemExit("reserved canary account already exists; inspect it instead of overwriting")

provision_started = False
try:
    response = api.post(f"{BASE}/operations/provision", timeout=30, json={
        "request_id": str(RID),
        "username": NAME,
        "account": {
            "passwd_base64": canary_password_base64(),
        },
    })
    if response.status_code != 202:
        raise RuntimeError(f"canary provision registration failed: HTTP {response.status_code}")
    provision_started = True
    result = wait_until(lambda: operation_finished("provision", RID), timeout=240)
    if not result:
        raise RuntimeError("canary provision did not reach a terminal state")
    if result.get("phase") != "FAIL" or result.get("error_code") != "USER_CONFIG_NOT_FOUND":
        raise RuntimeError(
            "canary did not stop at the reviewed USER_CONFIG_NOT_FOUND boundary"
        )
    if not account_exists():
        raise RuntimeError("canary did not exercise the account lifecycle writer")
    exercise_nfs_lifecycle()
    revoke(RID + 1)
    delete_reserved_home()
    print("PHASE7B_CANARY_NFS=ready-detached")
    print("PHASE7B_CANARY_RESULT=success")
except Exception as exc:
    # 복구도 정확히 같은 예약 계정과 LAB cleanup node만 대상으로 한다.
    if provision_started or account_exists():
        try:
            revoke(RID + 2)
            delete_reserved_home()
        except Exception as cleanup_exc:
            print(f"PHASE7B_CANARY_CLEANUP=failed:{type(cleanup_exc).__name__}", file=sys.stderr)
    print(f"PHASE7B_CANARY_RESULT=failed:{type(exc).__name__}", file=sys.stderr)
    raise SystemExit(1) from exc
