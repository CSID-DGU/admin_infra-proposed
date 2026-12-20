"""Training-node NFS preparation and recovery over the existing forced SSH command."""

import json
import os
import re
import time

from kubernetes import client


POD_RE = re.compile(r"ailab-exp-(np|fu)-[a-z0-9_-]{1,24}-[0-9a-f]{8}")
USER_RE = re.compile(r"exp-(?:np|fu)-[a-z0-9_-]{1,24}")
STACKS = {"ailab-noprobe": "np", "ailab-full": "fu"}
ORPHAN_GRACE_SECONDS = 900


def _main():
    import main
    return main


def assigned_node():
    """This assignment branch defaults to its author's assigned node."""
    app = _main().app
    if app.config["NAMESPACE"] not in STACKS:
        return None
    node = os.getenv("POD_NFS_TRAINING_NODE", "farm6").lower()
    if node not in {"farm2", "farm6", "farm7", "farm8"}:
        raise ValueError("invalid training NFS node")
    return node


def training_pod(pod):
    match = POD_RE.fullmatch(pod or "")
    return bool(match and match.group(1) == STACKS.get(_main().app.config["NAMESPACE"]))


def applies(node, pod):
    return bool(node and assigned_node() == node.lower() and training_pod(pod))


def mount_path(pod):
    if not training_pod(pod):
        raise ValueError("invalid training Pod name")
    return f"/mnt/trn-pod-nfs/trn-{pod}/trn-home"


def _request(node, command):
    main = _main()
    info = main._get_farm_node_info(node)
    return json.loads(main._farm_ssh(info["host"], info["port"], command))


def prepare(node, pod, username, uid):
    if not applies(node, pod) or not USER_RE.fullmatch(username):
        raise ValueError("invalid training NFS preparation target")
    if pod.rsplit("-", 1)[0] != f"ailab-{username}" or not 1 <= int(uid) <= 2147483647:
        raise ValueError("Pod, username and UID do not match")
    result = _request(node, f"pod-nfs-prepare {pod} {username} {int(uid)}")
    if result.get("pod") != pod or result.get("mount") != mount_path(pod):
        raise RuntimeError("invalid training NFS preparation response")
    return result["mount"]


def _wait_absent(v1, pod, namespace, timeout):
    deadline = time.monotonic() + timeout
    while True:
        try:
            v1.read_namespaced_pod(pod, namespace)
        except client.exceptions.ApiException as error:
            if error.status == 404:
                return True
            raise
        if time.monotonic() >= deadline:
            return False
        time.sleep(1)


def remove_if_absent(node, pod, *, wait_seconds=0, generation=None):
    """Delete only our recorded resources and only after K8s confirms absence.

    When an old Pod is already absent and its node is unknown, the lookup is
    limited to this branch's assigned node. The node helper returns success
    for a missing journal without creating any Pod resources.
    """
    node = node or assigned_node()
    if not applies(node, pod):
        return None
    main = _main()
    namespace = main.app.config["NAMESPACE"]
    main.load_k8s()
    if not _wait_absent(client.CoreV1Api(), pod, namespace, wait_seconds):
        return False
    if generation and not re.fullmatch(r"[0-9a-f]{32}", generation):
        raise ValueError("invalid NFS journal generation")
    command = f"pod-nfs-remove {pod}" + (f" {generation}" if generation else "")
    result = _request(node, command)
    if result.get("pod") != pod or result.get("status") not in {"removed", "changed"}:
        raise RuntimeError("invalid training NFS removal response")
    return result["status"] == "removed"


def reconcile():
    """Recover abandoned preparations and failed removals on our own node.

    The journal generation fences a stale cleanup against a later preparation.
    Retain any Pod referenced by a job checkpoint, even if its lease expired:
    the controller may still resume it. The grace period covers a job's first
    checkpoint and delayed create requests. A live/terminating Pod is retained.
    """
    node = assigned_node()
    if not node:
        return
    main = _main()
    records = _request(node, "pod-nfs-list")
    conn = main.get_log_db_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT saved_ctx FROM job_control")
            jobs = [json.loads(row[0]) if isinstance(row[0], (str, bytes, bytearray)) else row[0]
                    for row in cursor.fetchall()]
    finally:
        conn.close()
    active = {name for job in jobs if job for name in (job.get("pod_name"), job.get("old_pod_name")) if name}
    for record in records:
        pod = record["pod"]
        if not training_pod(pod) or pod in active or time.time() - record["updated"] < ORPHAN_GRACE_SECONDS:
            continue
        try:
            if remove_if_absent(node, pod, generation=record["generation"]):
                main.app.logger.info("[POD NFS] recovered orphan %s on %s", pod, node)
        except Exception:
            main.app.logger.exception("[POD NFS] cleanup retry pending for %s on %s", pod, node)
