"""과제용 노드 스크립트와 Pod의 /home hostPath를 연결한다."""

import re

from kubernetes import client


TRAINING_NAMESPACE = "ailab-full"
TRAINING_NODE = "farm8"
POD_NAME_RE = re.compile(r"ailab-[a-z_][a-z0-9_-]{0,31}-[0-9a-f]{8}")


def enabled_on(node_name: str | None) -> bool:
    from main import app

    return (
        app.config["NAMESPACE"] == TRAINING_NAMESPACE
        and bool(app.config.get("KRB5_REALM"))
        and bool(node_name)
        and node_name.split(".", 1)[0].lower() == TRAINING_NODE
    )


def home_path(pod_name: str) -> str:
    if not POD_NAME_RE.fullmatch(pod_name):
        raise ValueError(f"invalid training Pod name: {pod_name!r}")
    return f"/run/trn-pod-nfs/trn-{TRAINING_NAMESPACE}/trn-{pod_name}/trn-home"


def prepare(node_name: str, pod_name: str) -> None:
    from main import _farm_ssh, _get_farm_node_info

    home_path(pod_name)
    node = _get_farm_node_info(node_name)
    _farm_ssh(node["host"], node["port"], f"nfs-prepare {TRAINING_NAMESPACE} {pod_name}")


def remove(node_name: str, pod_name: str) -> None:
    from main import _farm_ssh, _get_farm_node_info

    home_path(pod_name)
    node = _get_farm_node_info(node_name)
    _farm_ssh(node["host"], node["port"], f"nfs-remove {TRAINING_NAMESPACE} {pod_name}")


def pod_is_absent(v1, pod_name: str) -> bool:
    try:
        v1.read_namespaced_pod(pod_name, TRAINING_NAMESPACE, _request_timeout=(5, 10))
    except client.exceptions.ApiException as e:
        if e.status == 404:
            return True
        raise
    return False


def wait_until_pod_deleted(v1, pod_name: str) -> None:
    from main import wait_for_pod_deleted

    # Pod가 watch를 걸기 전에 사라졌다면 목록에 DELETED 이벤트가 오지 않는다.
    if pod_is_absent(v1, pod_name) or wait_for_pod_deleted(v1, pod_name, TRAINING_NAMESPACE):
        return
    if not pod_is_absent(v1, pod_name):
        raise RuntimeError(f"Pod deletion not confirmed: {pod_name}")


def remove_after_pod_deleted(v1, node_name: str, pod_name: str) -> None:
    wait_until_pod_deleted(v1, pod_name)
    remove(node_name, pod_name)


def reconcile_orphans() -> None:
    from main import _farm_ssh, app, load_k8s

    node = next((node for node in app.config["FARM_NODES"] if enabled_on(node["name"])), None)
    if node is None:
        return
    try:
        candidates = _farm_ssh(node["host"], node["port"], f"nfs-list {TRAINING_NAMESPACE}").splitlines()
        if not candidates:
            return
        load_k8s()
        v1 = client.CoreV1Api()
    except Exception:
        app.logger.warning("[POD NFS] 고아 마운트 확인 실패", exc_info=True)
        return
    for pod_name in candidates:
        if not POD_NAME_RE.fullmatch(pod_name):
            continue
        try:
            # Kubernetes 조회 오류에서는 보류한다. 노드에서도 잠금 안에서 유예 시간을 다시 확인한다.
            if pod_is_absent(v1, pod_name):
                _farm_ssh(node["host"], node["port"], f"nfs-prune {TRAINING_NAMESPACE} {pod_name}")
        except Exception:
            app.logger.warning("[POD NFS] 고아 마운트 정리 보류: %s", pod_name, exc_info=True)
