"""Pod별 NFS client — 노드에 만들고 지우고, 남은 것을 청소한다.

config-server는 Pod 안에서 돌아 노드에 마운트할 수 없다. 노드 스크립트(admin_infra_server의 trn-pod-nfs)에
SSH로 Pod 이름을 넘기면, 노드가 그 Pod만 쓰는 NFS client와 마운트를 만들고 경로를 돌려준다.

- 이름을 사용자가 아니라 Pod 단위로 짓는다. 재시작은 새 Pod를 먼저 만들고 기존 Pod를 나중에 지우므로, 같은
  사용자의 두 Pod가 한 노드에 잠시 함께 있다.
- 만들기는 Pod 생성 전에, 지우기는 Pod가 완전히 사라진 뒤에 한다. 컨테이너가 쓰는 중이면 노드가 거절한다.
- 지우기가 실패해도 작업을 실패시키지 않는다. 노드에 남은 목록 자체가 할 일 목록이라 따로 기록하지 않고,
  30분 크론(reconcile_krb5.py)이 목록을 읽어 Pod가 없는 것을 지운다.
"""
import time

from kubernetes import client


class _MainProxy:
    def __getattr__(self, name):
        import main
        return getattr(main, name)


_main = _MainProxy()

# Pod를 지운 뒤 컨테이너가 끝날 때까지 기다리는 한도. 기본 종료 유예(30초)보다 길게 둔다.
POD_GONE_WAIT_SEC = 60
# 만든 지 이만큼 지나지 않은 것은 청소하지 않는다. NFS client는 Pod보다 먼저 만들어지므로, 생성 중인 Pod의
# 것을 주인 없는 것으로 보고 지우지 않게 한다. 둘 사이는 보통 몇 초다.
ORPHAN_MIN_AGE_SEC = 600


def _ssh(node_name, command):
    node = _main._get_farm_node_info(node_name)
    return _main._farm_ssh(node["host"], node["port"], command)


def create_pod_nfs(pod_name, node_name):
    """그 노드에 Pod 전용 NFS client를 만들고, Pod의 /home에 연결할 노드 경로를 돌려준다. 다시 불러도 안전하다."""
    out = _ssh(node_name, f"nfs-create {pod_name} {_main.app.config['NAMESPACE']}")
    home = next((line[len("home="):].strip() for line in out.splitlines() if line.startswith("home=")), "")
    if not home.startswith("/"):
        raise RuntimeError(f"nfs-create 응답을 해석하지 못함: {out.strip()[-200:]!r}")
    _main.app.logger.info(f"[POD NFS] 생성: {pod_name} @ {node_name} → {home}")
    return home


def delete_pod_nfs(pod_name, node_name):
    """그 노드에서 Pod 전용 NFS client를 지운다. 이미 없으면 성공이다."""
    _ssh(node_name, f"nfs-delete {pod_name}")
    _main.app.logger.info(f"[POD NFS] 삭제: {pod_name} ← {node_name}")


def delete_pod_nfs_quietly(pod_name, node_name):
    """지우지 못해도 경고만 남긴다(재조정 잡이 다시 지운다). 반환: 지웠으면 True."""
    if not (_main.app.config.get("KRB5_REALM") and node_name):
        return False
    try:
        _main.delete_pod_nfs(pod_name, node_name)
        return True
    except Exception as e:
        # ssh -v 출력이 길어 끝부분만 남긴다.
        _main.app.logger.warning(
            f"[POD NFS] 삭제 실패, 재조정 잡에 위임: {pod_name} ← {node_name} — {str(e)[-500:]}")
        return False


def wait_pod_gone(v1, pod_name, namespace, timeout_sec=POD_GONE_WAIT_SEC):
    """Pod가 조회되지 않을 때까지 기다린다. watch로 삭제 이벤트를 기다리면 이미 사라진 Pod에서 한도까지 멈추므로
    직접 조회한다. 반환: 한도 안에 사라졌으면 True."""
    deadline = time.monotonic() + timeout_sec
    while True:
        try:
            v1.read_namespaced_pod(pod_name, namespace)
        except client.exceptions.ApiException as e:
            if e.status == 404:
                return True
            raise
        if time.monotonic() >= deadline:
            return False
        time.sleep(1)


def delete_pod_nfs_after_pod(v1, pod_name, node_name):
    """삭제를 요청한 Pod가 사라지길 기다렸다가 NFS client를 지운다. 한도 안에 사라지지 않아도 지우기를 한 번 시도한다 —
    아직 쓰는 중이면 노드가 거절하고, 재조정 잡이 나중에 지운다. 반환: 지웠으면 True."""
    if not (_main.app.config.get("KRB5_REALM") and node_name):
        return False
    try:
        if not _main.wait_pod_gone(v1, pod_name, _main.app.config["NAMESPACE"]):
            _main.app.logger.warning(f"[POD NFS] Pod가 아직 남아 있음: {pod_name}")
    except Exception:
        _main.app.logger.warning(f"[POD NFS] Pod 삭제 확인 실패: {pod_name}", exc_info=True)
    return _main.delete_pod_nfs_quietly(pod_name, node_name)


def step_delete_pod_nfs(ctx):
    """회수 단계. Pod 삭제 단계가 Pod가 사라진 것을 확인한 뒤에 온다.

    keytab 정리 단계에 합치지 않는다 — 그 단계는 같은 사용자의 다른 Pod가 남아 있으면 건너뛰지만, NFS client는
    Pod마다 따로라 항상 지워야 한다. 또 이 단계가 keytab 정리보다 먼저 와야 마운트를 풀 때까지 티켓이 있다."""
    _main.delete_pod_nfs_quietly(ctx["pod_name"], ctx.get("pod_node_name"))


def _parse_list(out):
    for line in out.splitlines():
        fields = dict(part.split("=", 1) for part in line.split() if "=" in part)
        if {"pod", "owner", "age"} <= fields.keys() and fields["age"].isdigit():
            yield fields["pod"], fields["owner"], int(fields["age"])


def reconcile_pod_nfs_orphans():
    """Pod가 없는데 노드에 남은 NFS client를 지운다(30분 크론).

    회수·생성 작업이 중간에 멈췄거나, 지우기가 실패했거나, Pod가 작업을 거치지 않고 사라진 경우가 여기로 온다.
    다른 스택(네임스페이스)이 만든 것은 이 스택에서 Pod가 보이지 않을 뿐 쓰는 중일 수 있으므로 건드리지 않는다."""
    if not _main.app.config.get("KRB5_REALM"):
        return
    namespace = _main.app.config["NAMESPACE"]
    for node in _main.app.config["FARM_NODES"]:
        name = node["name"]
        try:
            entries = list(_parse_list(_ssh(name, "nfs-list")))
        except Exception as e:
            _main.app.logger.warning(f"[POD NFS RECONCILE] {name} 목록 조회 실패: {str(e)[-500:]}")
            continue
        for pod_name, owner, age in entries:
            if owner != namespace or age < ORPHAN_MIN_AGE_SEC:
                continue
            try:
                _main.load_k8s()
                client.CoreV1Api().read_namespaced_pod(pod_name, namespace)
                continue  # Pod가 있다
            except client.exceptions.ApiException as e:
                if e.status != 404:
                    _main.app.logger.warning(f"[POD NFS RECONCILE] Pod 확인 실패로 보류: {pod_name} @ {name} — {e.status}")
                    continue
            except Exception as e:
                _main.app.logger.warning(f"[POD NFS RECONCILE] Pod 확인 실패로 보류: {pod_name} @ {name} — {e}")
                continue
            if _main.delete_pod_nfs_quietly(pod_name, name):
                _main.app.logger.info(f"[POD NFS RECONCILE] 남은 NFS client 정리: {pod_name} ← {name}")
