import os
import posixpath
import stat
import tempfile
import json
import subprocess
import shlex
import re
import fcntl
import time
import pymysql
import threading
import logging
from contextlib import contextmanager
from typing import List, Optional
import uuid

from datetime import datetime
from kubernetes import client, config as k8s_config
from kubernetes.stream import stream
from flask import current_app as app
from adapters.bg_img_redis import save_image_metadata, get_image_metadata

DEFAULT_BASE_ETC_TEMPLATE_DIR = os.path.join(os.path.dirname(__file__), "base_etc")

def get_db_connection():
    try:
        app.logger.debug("Creating DB connection")

        conn = pymysql.connect(
            host=os.environ["DB_HOST"],
            port=int(os.getenv("DB_PORT", "3306")),
            user=os.environ["DB_USER"],
            password=os.environ["DB_PASSWORD"],
            database=os.environ["DB_NAME"],
            autocommit=False
        )

        app.logger.debug("DB connection established")
        return conn

    except Exception:
        app.logger.exception("Failed to create DB connection")
        raise

# operation_log 전용 MySQL(log-mysql, operation_state_db) 접속을 위한 함수
def get_log_db_connection(**timeouts):
    """timeouts: pymysql의 connect_timeout/read_timeout/write_timeout. 기본은 제한 없음."""
    try:
        app.logger.debug("Creating log DB connection")

        conn = pymysql.connect(
            host=os.environ["LOG_DB_HOST"],
            port=int(os.getenv("LOG_DB_PORT", "3306")),
            user=os.environ["LOG_DB_USER"],
            password=os.environ["LOG_DB_PASSWORD"],
            database=os.environ["LOG_DB_NAME"],
            autocommit=False,
            **timeouts,
        )

        app.logger.debug("Log DB connection established")
        return conn

    except Exception:
        app.logger.exception("Failed to create log DB connection")
        raise

KUBERNETES_CLIENT_MODES = ("in-cluster", "kubeconfig")


def resolve_kubernetes_client(env=None):
    """Kubernetes 인증 모드와 kubeconfig 경로를 명시적으로 확정한다."""
    env = os.environ if env is None else env
    mode = (env.get("KUBERNETES_CLIENT_MODE") or "").strip()
    if mode not in KUBERNETES_CLIENT_MODES:
        raise SystemExit(
            f"KUBERNETES_CLIENT_MODE must be one of {KUBERNETES_CLIENT_MODES}, got {mode!r}"
        )
    kubeconfig_path = (env.get("KUBECONFIG_PATH") or "").strip()
    if mode == "kubeconfig" and not kubeconfig_path:
        raise SystemExit("KUBECONFIG_PATH is required when KUBERNETES_CLIENT_MODE=kubeconfig")
    return mode, kubeconfig_path


def load_k8s():
    """선택한 인증 방식만 사용한다. in-cluster 실패를 kubeconfig로 우회하지 않는다."""
    mode, kubeconfig_path = resolve_kubernetes_client()
    if mode == "in-cluster":
        logging.getLogger(__name__).debug("Loading in-cluster Kubernetes config")
        k8s_config.load_incluster_config()
        return
    logging.getLogger(__name__).debug("Loading explicit kubeconfig: %s", kubeconfig_path)
    k8s_config.load_kube_config(config_file=kubeconfig_path)


def resolve_k8s_node_name(candidate: Optional[str]) -> Optional[str]:
    """
    WAS/Prometheus 등에서 온 node 이름을 클러스터 Node와 대소문자 무시로 매칭하고,
    반환은 항상 소문자로 정규화한다(운영 노드명이 소문자인 환경 기준).
    """
    if candidate is None:
        return None
    s = str(candidate).strip().lower()
    if not s:
        return None
    load_k8s()
    v1 = client.CoreV1Api()
    try:
        resp = v1.list_node()
    except Exception:
        app.logger.exception("[NODE] list_node failed while resolving %r", s)
        return None
    for n in resp.items or []:
        if n.metadata.name.lower() == s:
            out = n.metadata.name.lower()
            if n.metadata.name != out:
                app.logger.info("[NODE] normalized node name %r -> %r", n.metadata.name, out)
            return out
    app.logger.warning("[NODE] no cluster node matches %r (case-insensitive)", s)
    return None


FARM_NODE_NAME_PATTERN = re.compile(r"^farm(\d+)$", re.IGNORECASE)
NODE_TRAILING_INDEX_PATTERN = re.compile(r"(\d+)$")


def resolve_home_mount_root(target_node: str, template: str | None = None) -> str:
    """클러스터별 노드 마운트 템플릿에서 /home 경로를 만든다.

    ``{node}``는 전체 노드명, ``{index}``는 노드명 끝 숫자다. 새 설정이 없을 때만 기존
    FARM 경로 규칙을 사용해 이전 배포를 호환한다.
    """
    template = os.getenv("HOME_MOUNT_ROOT_TEMPLATE", "") if template is None else template
    if template:
        match = NODE_TRAILING_INDEX_PATTERN.search(target_node or "")
        if "{index}" in template and not match:
            raise ValueError(f"cannot derive node index for home mount path: {target_node!r}")
        try:
            return template.format(node=target_node, index=match.group(1) if match else "")
        except (KeyError, ValueError) as exc:
            raise ValueError(f"invalid HOME_MOUNT_ROOT_TEMPLATE: {template!r}") from exc

    match = FARM_NODE_NAME_PATTERN.match(target_node or "")
    if not match:
        raise ValueError(
            f"HOME_MOUNT_ROOT_TEMPLATE is required for non-FARM node: {target_node!r}")
    return f"/home/tako{match.group(1)}/share/user"


def resolve_farm_home_mount_root(target_node: str) -> str:
    """farm<N> 노드명에서 그 노드 로컬의 NFS 마운트 경로(/home/tako<N>/share/user)를 도출한다.

    각 farm 노드는 처음부터 자기 hostname 번호에 맞는 /home/tako<N>/share에만
    NFS를 마운트해왔다(admin_infra_server의 remount-farm-user-share-krb.sh 참고).
    그런데 코드는 FARM_HOME_MOUNT_ROOT 하나(기본값 /home/tako2/share/user, 즉 farm2의
    경로)를 모든 노드에 그대로 썼던 버그가 있어서, farm2가 아닌 다른 노드(farm1, farm8 등)에
    뜬 Pod는 전부 hostPath가 로컬에 없는 디렉터리를 가리켜 FailedMount로 영원히 Ready가
    안 됐다. 노드 번호를 그대로 따라가도록 고친다.
    """
    return resolve_home_mount_root(target_node)


def is_pod_ready(pod):
    if pod.status.phase != "Running":
        return False
    for cond in (pod.status.conditions or []):
        if cond.type == "Ready" and cond.status == "True":
            return True
    return False


# 이미지 pull 진행 중(ContainerCreating 등)과 실제 실패(ImagePullBackOff 등)를 구분하기 위한 상태 목록
POD_FAILURE_WAITING_REASONS = {
    "ImagePullBackOff", "ErrImagePull", "ErrImageNeverPull", "InvalidImageName",
    "CrashLoopBackOff", "CreateContainerConfigError", "CreateContainerError", "RunContainerError",
}

# waiting_ready 단계 안에서 "이미지 pull 중"과 "컨테이너 기동 중"을 구분해서 보여주기 위한
# k8s 이벤트 reason → (하위 단계, 한국어 메시지) 매핑. FailedMount처럼 재시도는 되지만
# 아직 최종 실패로 확정되진 않은 상태도 여기서 바로 보여줘서, kubectl 없이도 원인을 알 수 있게 한다.
POD_EVENT_STAGE_MAP = {
    "Pulling":      ("pulling_image", "이미지 다운로드 중"),
    "Pulled":       ("starting_container", "이미지 다운로드 완료, 컨테이너 시작 중"),
    "Created":      ("starting_container", "컨테이너 생성됨, 시작 중"),
    "Started":      ("starting_container", "컨테이너 시작됨, 준비 확인 중"),
    "BackOff":      ("starting_container", "컨테이너 재시도 중"),
    "FailedMount":  ("mount_retrying", "볼륨 마운트 재시도 중"),
}


def get_pod_progress_stage(v1, namespace: str, pod_name: str):
    """Pod 이벤트에서 가장 최근의 의미 있는 단계를 (stage, message)로 반환한다.
    이벤트 조회는 진행 상황 표시라는 부가 기능일 뿐이라, 실패하거나 매핑에 없는
    reason이면 조용히 None을 반환하고 호출부는 기존 문구를 그대로 유지한다."""
    try:
        events = v1.list_namespaced_event(
            namespace=namespace,
            field_selector=f"involvedObject.name={pod_name}",
        ).items
    except Exception as e:
        app.logger.warning(f"[POD PROGRESS] failed to list events for {pod_name}, falling back to generic message: {e}")
        return None

    if not events:
        return None

    def event_time(e):
        return e.last_timestamp or e.event_time or e.metadata.creation_timestamp

    # 매핑에 없는 reason(Scheduled, SuccessfulMountVolume 등)이 시간상 더 최근이면
    # 이미 지난 실제 진행 단계를 가려버린다 — 이미지가 노드에 캐시돼 있어 Pulling/Pulled
    # 이벤트 없이 바로 Created/Started로 넘어가는 경우 특히 두드러진다. 매핑된 이벤트
    # 중에서만 가장 최근 것을 고른다.
    mapped_events = [e for e in events if e.reason in POD_EVENT_STAGE_MAP]
    if not mapped_events:
        return None

    latest = max(mapped_events, key=event_time)
    stage, message = POD_EVENT_STAGE_MAP[latest.reason]
    if latest.reason == "FailedMount" and latest.message:
        message = f"{message}: {latest.message.split(':', 1)[0]}"
    return stage, message


_PULL_DURATION = re.compile(r"in ((?:\d+h)?(?:\d+m)?[\d.]+m?s)")
_IMAGE_SIZE = re.compile(r"Image size: (\d+) bytes")


def _go_duration_seconds(text):
    """쿠버네티스 이벤트의 Go duration 문자열(1m2.345s, 4.2s, 850ms)을 초로 바꾼다."""
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m(?!s))?(?:([\d.]+)(ms|s))?", text or "")
    if not m or not text:
        return None
    h, mnt, num, unit = m.groups()
    seconds = int(h or 0) * 3600 + int(mnt or 0) * 60
    if num:
        seconds += float(num) / (1000 if unit == "ms" else 1)
    return round(seconds, 1)


def summarize_pod_start_events(v1, namespace: str, pod_name: str):
    """컨테이너가 준비되기까지의 이벤트를 화면에 보일 요약으로 만든다.

    이미지를 새로 받았는지(걸린 시간·크기) 노드에 있던 것을 썼는지, 볼륨 마운트·컨테이너 재시작을
    몇 번 했는지만 담는다. 이벤트 메시지 원문(주소·경로가 섞일 수 있음)은 넣지 않는다.
    이벤트 조회 실패는 부가 정보가 없는 것으로 보고 빈 요약을 돌려준다.
    """
    try:
        events = v1.list_namespaced_event(
            namespace=namespace, field_selector=f"involvedObject.name={pod_name}").items or []
    except Exception as e:
        app.logger.warning(f"[POD START SUMMARY] failed to list events for {pod_name}: {e}")
        return {}
    summary = {}
    for e in events:
        message = e.message or ""
        count = e.count or 1
        if e.reason == "Pulled":
            if "already present on machine" in message:
                summary.setdefault("image_source", "cached")
            else:
                summary["image_source"] = "pulled"
                m = _PULL_DURATION.search(message)
                if m:
                    summary["image_pull_seconds"] = _go_duration_seconds(m.group(1))
                size = _IMAGE_SIZE.search(message)
                if size:
                    summary["image_size_mb"] = round(int(size.group(1)) / 1024 / 1024)
        elif e.reason == "FailedMount":
            summary["mount_retries"] = summary.get("mount_retries", 0) + count
        elif e.reason == "BackOff":
            summary["restarts"] = summary.get("restarts", 0) + count
    return summary


def get_pod_failure_reason(pod):
    if pod.status.phase == "Failed":
        # pod.status.reason은 Evicted/NodeAffinity 같은 스케줄러 레벨 사유에만 채워지고,
        # 컨테이너가 그냥 비정상 종료된 경우(가장 흔한 케이스)엔 비어있어 "PodFailed"로만
        # 뭉뚱그려졌다. container_statuses[].state.terminated에 exit code/원인이 있으니
        # 있으면 그걸 우선 사용한다.
        for cs in (pod.status.container_statuses or []):
            terminated = cs.state.terminated
            if terminated:
                detail = terminated.reason or "Error"
                if terminated.exit_code is not None:
                    detail += f" (exit={terminated.exit_code})"
                if terminated.message:
                    detail += f": {terminated.message}"
                return f"PodFailed - {detail}"
        return pod.status.reason or "PodFailed"
    for cs in (pod.status.container_statuses or []):
        waiting = cs.state.waiting
        if waiting and waiting.reason in POD_FAILURE_WAITING_REASONS:
            return f"{waiting.reason}: {waiting.message}"
    return None


# 기존 Pod가 있는지 확인 -> username당 Pod 1개만 유지
def get_existing_pod(namespace, username):
    app.logger.info(f"[POD CHECK] searching existing pod for user={username}")

    load_k8s()

    core_v1 = client.CoreV1Api()
    pods = core_v1.list_namespaced_pod(
        namespace=namespace,
        label_selector=f"username={username}"
    )
    for pod in pods.items:
        app.logger.debug(
            f"[POD CHECK] found pod={pod.metadata.name} phase={pod.status.phase}"
        )

        if pod.status.phase == "Running":
            app.logger.info(f"[POD CHECK] running pod detected: {pod.metadata.name}")
            return pod.metadata.name
    app.logger.info(f"[POD CHECK] no running pod for user={username}")
    return None


# 이미지 entrypoint.sh 의 ensure_supplemental_groups() 와 같은 판정을 한다. 이름과 gid 는 셸 문자열에
# 끼워 넣지 않고 위치 인자로 넘긴다. 이름이 이미 다른 gid 로 있으면 덮어쓰지 않고 실패로 남긴다.
_POD_GROUP_SYNC_SCRIPT = r'''
u="$1"; shift
rc=0
for spec in "$@"; do
    n="${spec%:*}"; g="${spec##*:}"
    cur="$(getent group "$n" | cut -d: -f3)"
    if [ -z "$cur" ]; then
        groupadd -g "$g" "$n" || { rc=1; continue; }
    elif [ "$cur" != "$g" ]; then
        echo "group $n has gid $cur, expected $g" >&2; rc=1; continue
    fi
    usermod -aG "$n" "$u" || rc=1
done
echo "__RC=$rc"
'''
POD_GROUP_SYNC_TIMEOUT_SEC = float(os.getenv("POD_GROUP_SYNC_TIMEOUT_SEC", "15"))


# 떠 있는 Pod 의 /etc/group 에서 보조 그룹 멤버십을 뺀다. 이미 빠져 있거나 그룹이 없으면 할 일이 없다.
# 판정은 /etc/group 의 멤버 목록으로만 한다 — id -nG 는 primary 그룹도 섞여 나온다.
_POD_GROUP_REMOVE_SCRIPT = r'''
u="$1"; shift
rc=0
for n in "$@"; do
    members="$(getent group "$n" | cut -d: -f4)"
    printf '%s\n' "$members" | tr ',' '\n' | grep -qFx "$u" || continue
    gpasswd -d "$u" "$n" >/dev/null || rc=1
done
echo "__RC=$rc"
'''


def _exec_reading_stdin(v1, name, namespace, command, stdin_data):
    """exec 에 stdin_data 를 표준입력으로 넘기고 표준출력을 모아 돌려준다. 인자로 넘기면 Pod 안의
    프로세스 목록(ps)에 값이 보이므로, 비밀번호 해시처럼 드러나면 안 되는 값은 이 경로로 보낸다."""
    resp = stream(
        v1.connect_get_namespaced_pod_exec, name, namespace, command=command,
        stderr=True, stdin=True, stdout=True, tty=False, _preload_content=False,
        _request_timeout=POD_GROUP_SYNC_TIMEOUT_SEC,
    )
    try:
        resp.write_stdin(stdin_data)
        out = []
        deadline = time.monotonic() + POD_GROUP_SYNC_TIMEOUT_SEC
        while resp.is_open() and time.monotonic() < deadline:
            resp.update(timeout=1)
            if resp.peek_stdout():
                out.append(resp.read_stdout())
            if resp.peek_stderr():
                resp.read_stderr()
        return "".join(out)
    finally:
        resp.close()


def _exec_on_running_pods(username: str, script: str, args: list, tag: str, stdin_data: Optional[str] = None) -> dict:
    """사용자의 Running Pod 마다 script 를 root 로 실행한다. 인자는 셸 문자열에 끼우지 않고 위치
    인자로 넘기고, 드러나면 안 되는 값은 stdin_data 로 넘긴다. 부가 효과라 예외를 던지지 않는다 —
    반환: {"synced": [...], "failed": [...]}. Pod 목록부터 못 읽으면 "대상 Pod 없음"과 구분되도록
    "error": "POD_LIST_FAILED" 를 더한다."""
    result = {"synced": [], "failed": []}
    namespace = app.config["NAMESPACE"]
    try:
        load_k8s()
        v1 = client.CoreV1Api()
        pods = v1.list_namespaced_pod(namespace=namespace, label_selector=f"username={username}").items
    except Exception:
        app.logger.exception(f"[{tag}] Pod 목록 조회 실패: user={username}")
        result["error"] = "POD_LIST_FAILED"
        return result

    for pod in pods:
        if pod.status.phase != "Running":
            continue
        name = pod.metadata.name
        command = ["/bin/sh", "-c", script, "decs-group-sync", username, *args]
        try:
            if stdin_data is None:
                out = stream(
                    v1.connect_get_namespaced_pod_exec, name, namespace, command=command,
                    stderr=True, stdin=False, stdout=True, tty=False,
                    _request_timeout=POD_GROUP_SYNC_TIMEOUT_SEC,
                ) or ""
            else:
                out = _exec_reading_stdin(v1, name, namespace, command, stdin_data) or ""
        except Exception:
            app.logger.exception(f"[{tag}] exec 실패: pod={name}")
            result["failed"].append(name)
            continue
        if "__RC=0" in out:
            result["synced"].append(name)
        else:
            app.logger.warning(f"[{tag}] 반영 실패: pod={name} args={args} out={out.strip()}")
            result["failed"].append(name)
    return result


def sync_running_pod_groups(username: str, groups: dict) -> dict:
    """이미 떠 있는 사용자 Pod 의 /etc/group 에 새 보조 그룹을 더한다(admin_infra_server#25).

    Pod 의 /etc/group 은 기동 시 DECS_SUPPLEMENTAL_GROUPS 로 한 번만 채워지므로, 승인 뒤에도
    재생성 전까지 새 그룹이 보이지 않는다. 새로 여는 세션부터 반영되고, 이미 떠 있는 프로세스와
    컨테이너 재시작(Pod 의 env 는 그대로)에는 반영되지 않는다.

    groups: {그룹 이름: gid}. 반환은 _exec_on_running_pods 와 같다."""
    if not groups:
        return {"synced": [], "failed": []}
    specs = [f"{name}:{gid}" for name, gid in sorted(groups.items())]
    return _exec_on_running_pods(username, _POD_GROUP_SYNC_SCRIPT, specs, "POD GROUP SYNC")


def remove_running_pod_groups(username: str, groups: list) -> dict:
    """이미 떠 있는 사용자 Pod 의 /etc/group 에서 보조 그룹 멤버십을 뺀다. 권한 판정은 NAS 가 AD 로
    하므로 이것은 id·ls 표시와 ~/shared 링크 정리(다음 로그인 때)를 맞추는 용도다.

    groups: 그룹 이름 목록. 반환은 _exec_on_running_pods 와 같다."""
    if not groups:
        return {"synced": [], "failed": []}
    return _exec_on_running_pods(username, _POD_GROUP_REMOVE_SCRIPT, sorted(groups), "POD GROUP REMOVE")

# 이미지 entrypoint.sh 가 처음 기동할 때 하는 것과 같은 방식(chpasswd -e)으로 해시를 넣는다. 해시는
# 표준입력 한 줄로 받는다 — 인자로 넘기면 Pod 안의 프로세스 목록에 보인다. 호출 전에 SHA-512 crypt
# 형식으로 검증돼 콜론·줄바꿈이 없다.
_POD_PASSWORD_SYNC_SCRIPT = r'''
u="$1"
IFS= read -r h || { echo "__RC=1"; exit 0; }
if printf '%s:%s\n' "$u" "$h" | chpasswd -e; then echo "__RC=0"; else echo "__RC=1"; fi
'''


def sync_running_pod_password(username: str, passwd_hash: str) -> dict:
    """이미 떠 있는 사용자 Pod 의 /etc/shadow 에 새 로그인 비밀번호 해시를 넣는다.

    Pod 의 비밀번호는 기동 때 계정 Secret(USER_PW_HASH)으로 한 번만 설정되므로, Secret 만 바꾸면
    다음 재생성 전까지 옛 비밀번호가 남는다. 반환은 _exec_on_running_pods 와 같다."""
    return _exec_on_running_pods(username, _POD_PASSWORD_SYNC_SCRIPT, [], "POD PASSWORD SYNC",
                                 stdin_data=passwd_hash + "\n")


def update_account_secrets(username: str, passwd_hash: str) -> list:
    """사용자의 모든 Pod(상태 무관)의 계정 Secret 에서 USER_PW_HASH 를 바꾼다. 멈춘 Pod·다시 만드는 Pod
    (마이그레이션은 옛 Pod 의 Secret 을 이어받는다)도 새 비밀번호로 뜨게 한다. 반환: 바꾼 Secret 이름 목록.

    Secret 은 Pod 를 소유자로 두어 Pod 와 함께 지워지므로, Secret 목록(list 권한 없음) 대신 Pod 목록에서
    이름을 만든다. Secret 이 없는 Pod(만드는 중)는 건너뛴다. 그 밖의 실패는 예외로 던진다 — 같은
    요청을 다시 보내면 이어서 끝난다."""
    from lifecycle_steps.provision import account_secret_name  # provision 이 main 을 거쳐 utils 를 import 한다
    namespace = app.config["NAMESPACE"]
    load_k8s()
    v1 = client.CoreV1Api()
    pods = v1.list_namespaced_pod(namespace=namespace, label_selector=f"username={username}").items
    updated = []
    for pod in pods:
        name = account_secret_name(pod.metadata.name)
        try:
            v1.patch_namespaced_secret(name, namespace, {"stringData": {"USER_PW_HASH": passwd_hash}})
        except client.exceptions.ApiException as e:
            if e.status != 404:
                raise
            continue
        updated.append(name)
    return sorted(updated)


def generate_pod_name(username: str) -> str:
    suffix = uuid.uuid4().hex[:8]
    pod_name = f"ailab-{username}-{suffix}"

    app.logger.debug(f"Generated pod name: {pod_name}")

    return pod_name


def delete_pod_util(pod_name, namespace):

    app.logger.info(f"[POD DELETE] deleting pod={pod_name} namespace={namespace}")

    try:
        load_k8s()
        v1 = client.CoreV1Api()
        # Pod 삭제
        v1.delete_namespaced_pod(pod_name, namespace)

        app.logger.info(f"[POD DELETE] pod deleted: {pod_name}")

    except Exception:
        app.logger.exception(f"[POD DELETE] failed for pod={pod_name}")
        raise


# ============================
#  NodePort Service 관련
# ============================

# 라벨 값 규칙(63자 이내, 영숫자로 시작·끝, 사이에는 - _ . 허용). 용도가 이 규칙에 맞을 때만 라벨로 단다.
_LABEL_VALUE_RE = re.compile(r"^[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?$")
PURPOSE_ANNOTATION = "ailab.dgu/usage-purpose"
# 접속이 차단된 계정의 Service 선택자에 붙이는 조건. 이 라벨은 어떤 Pod 에도 달지 않으므로 조건이 붙은 Service 는
# 넘길 대상이 없어 외부 포트로 온 연결이 거절된다. Service 는 남으므로 외부 포트 배정은 그대로다.
ACCESS_BLOCK_LABEL = "ailab.dgu/access-blocked"
# 이 Service 의 차단·해제를 정한 작업이 등록된 시각(ms). 늦게 다시 실행된 옛 접속 작업이 그 뒤의 결정을 덮지 못하게
# 견주는 값이다(lifecycle_steps/access.py).
ACCESS_DECIDED_AT_ANNOTATION = "ailab.dgu/access-decided-at"


def service_selector(pod_name: str, blocked: bool = False) -> dict:
    """사용자 Pod 의 Service 선택자. blocked 면 대상이 없는 선택자다."""
    selector = {"pod_name": pod_name}
    if blocked:
        selector[ACCESS_BLOCK_LABEL] = "true"
    return selector


def nodeport_service_body(username: str, namespace: str, pod_name: str, port_info: dict, blocked: bool = False,
                          decided_at: int = 0):
    """포트 하나의 NodePort Service 정의.

    이름은 `ailab-<사용자>-<무작위 8자>`다. 용도는 신청자가 자유롭게 적는 글이라(한글·공백·괄호) 이름에 넣으면
    쿠버네티스가 거절하고, 외부 포트는 컨테이너를 다시 만들 때 바뀔 수 있어 이름에 넣지 않는다. 이름으로 찾는
    곳은 없다 — 조회·삭제는 모두 pod_name 라벨로 한다.

    용도 원문은 주석(annotation)에 남기고, 라벨 값 규칙에 맞는 용도(ssh·jupyter 등)만 purpose 라벨로도 단다.
    포트 이름은 서비스마다 포트가 하나라 붙이지 않는다. blocked 면 접속이 차단된 계정의 Service 로 만든다.
    decided_at 은 blocked 를 정한 작업의 등록 시각이다 — 막힌 채로 만들 때만 주석으로 남긴다(열린 Service 에 적힌
    시각은 뒤따르는 차단을 물러나게 한다)."""
    internal_port = port_info["internal_port"]  # Pod 내부 포트
    external_port = port_info["external_port"]  # NodePort
    purpose = str(port_info.get("usage_purpose") or "custom")

    labels = {"app": "ailab-nodeport", "username": username, "pod_name": pod_name}
    if _LABEL_VALUE_RE.match(purpose):
        labels["purpose"] = purpose

    annotations = {PURPOSE_ANNOTATION: purpose}
    if blocked and decided_at:
        annotations[ACCESS_DECIDED_AT_ANNOTATION] = str(decided_at)

    return client.V1Service(
        metadata=client.V1ObjectMeta(
            name=f"ailab-{username}-{uuid.uuid4().hex[:8]}",
            namespace=namespace,
            labels=labels,
            annotations=annotations,
        ),
        spec=client.V1ServiceSpec(
            type="NodePort",
            selector=service_selector(pod_name, blocked),
            ports=[client.V1ServicePort(
                protocol="TCP",
                port=internal_port,
                target_port=internal_port,
                node_port=external_port
            )]
        )
    )


def create_nodeport_services(username: str, namespace: str, pod_name: str, extra_ports: List[dict],
                             blocked: bool = False, decided_at: int = 0, *, owner_uid=None):
    """
    사용자 Pod용 NodePort Service 생성 (여러 포트 지원)

    같은 Pod에 다시 부르기 전에는 delete_nodeport_services로 앞선 것을 지운다(작업 재시도의 사전 정리가 한다) —
    이름이 매번 달라 덮어쓰지 않고, 같은 외부 포트의 서비스가 남아 있으면 쿠버네티스가 거절한다.

    Args:
        username: 사용자명
        namespace: k8s 네임스페이스
        extra_ports: [{"internal_port": 8888, "external_port": 10001, "usage_purpose": "jupyter"}, ...]
        blocked: 접속이 차단된 계정이면 True — 대상이 없는 선택자로 만든다
    """
    app.logger.info(
        f"[SERVICE CREATE] username={username} pod={pod_name} ports={extra_ports}"
    )

    load_k8s()
    v1 = client.CoreV1Api()

    retained = set()
    if owner_uid:
        from lifecycle_steps.pod_resume import hold
        wanted = {(p["internal_port"], p["external_port"]) for p in extra_ports}
        for svc in v1.list_namespaced_service(namespace, label_selector=f"pod_name={pod_name}").items:
            labels = svc.metadata.labels or {}
            refs = svc.metadata.owner_references or []
            ports = svc.spec.ports or []
            if (labels.get("app") != "ailab-nodeport" or labels.get("username") != username
                    or len(refs) != 1 or refs[0].kind != "Pod" or refs[0].name != pod_name or refs[0].uid != owner_uid
                    or svc.spec.type != "NodePort" or svc.spec.selector not in (service_selector(pod_name), service_selector(pod_name, True))
                    or len(ports) != 1 or ports[0].protocol != "TCP" or ports[0].target_port != ports[0].port
                    or (ports[0].port, ports[0].node_port) not in wanted):
                hold("POD_SERVICE_OWNERSHIP_CONFLICT", pod_name)
            retained.add((ports[0].port, ports[0].node_port))

    for port_info in extra_ports:
        service_body = nodeport_service_body(username, namespace, pod_name, port_info, blocked, decided_at)
        if owner_uid:
            if (port_info["internal_port"], port_info["external_port"]) in retained:
                continue
            service_body.metadata.owner_references = [
                client.V1OwnerReference(api_version="v1", kind="Pod", name=pod_name, uid=owner_uid)]
        service_name = service_body.metadata.name
        try:
            v1.create_namespaced_service(namespace, service_body)
            app.logger.info(
                f"[SERVICE CREATE] created {service_name} "
                f"{port_info['internal_port']}->{port_info['external_port']}"
            )
        except Exception:
            app.logger.exception(f"[SERVICE CREATE] failed for {service_name}")
            raise


def delete_nodeport_services(pod_name: str, namespace: str):
    """사용자 Pod 삭제 시 관련 NodePort Service도 모두 삭제"""
    app.logger.info(f"[SERVICE DELETE] pod={pod_name}")
    load_k8s()
    v1 = client.CoreV1Api()

    try:
        # username 라벨로 모든 관련 Service 조회
        services = v1.list_namespaced_service(
            namespace=namespace,
            label_selector=f"pod_name={pod_name},app=ailab-nodeport"
        )

        app.logger.debug(
            f"[SERVICE DELETE] {len(services.items)} services found"
        )

        for svc in services.items:
            v1.delete_namespaced_service(svc.metadata.name, namespace)
            app.logger.info(
                f"[SERVICE DELETE] deleted service {svc.metadata.name}"
            )
    except Exception as e:
        app.logger.exception(f"[SERVICE DELETE] failed for pod {pod_name}: {e}")
        raise


# ============================
#  Docker / Image 관련
# ============================

def load_user_image(username: str, base_image: str) -> str:
    """
    NFS에 tar가 있으면 docker load 실행, 성공 시 user-{username}:latest 사용
    """
    image_dir = app.config.get("IMAGE_STORE_DIR", "/image-store/images")
    docker_bin = app.config.get("DOCKER_BIN", "/usr/bin/docker")
    tar_path = os.path.join(image_dir, f"user-{username}.tar")

    if not os.path.exists(tar_path):
        app.logger.info(f"[{username}] no saved image → base image")
        save_image_metadata(username, status="base_used", path=tar_path)
        return base_image

    try:
        subprocess.run([docker_bin, "load", "-i", tar_path], check=True)
        app.logger.info(f"[{username}] image loaded from {tar_path}")
        save_image_metadata(username, status="loaded", path=tar_path)
        return f"user-{username}:latest"
    except Exception as e:
        app.logger.exception(f"[{username}] docker load failed")
        save_image_metadata(username, status="load_failed", path=tar_path)
        return base_image

def commit_and_save_user_image(username, pod_name, namespace):
    """
    User Pod 내부에서 save_image.sh 실행
    """
    load_k8s()
    v1 = client.CoreV1Api()

    try:
        app.logger.info(f"[{username}] exec save_image.sh in pod {pod_name}")

        stream(
            v1.connect_get_namespaced_pod_exec,
            pod_name,
            namespace,
            command=["/usr/local/bin/save_image.sh"],
            stderr=True,
            stdin=False,
            stdout=True,
            tty=False,
        )

        # 성공했다고 가정 (실패 시 stream에서 예외 발생)
        save_image_metadata(
            username=username,
            status="success",
            version=int(datetime.utcnow().timestamp())
        )

        return True

    except Exception as e:
        app.logger.exception(f"[{username}] image save failed")
        save_image_metadata(username, status="error")
        return False


# ============================
#  Group / Volume 관련
# ============================
# ---- File lock helpers ----
def _local_lockfile_path(nfs_path: str) -> str:
    """NFS 경로에 대응하는 로컬(/tmp) 락 파일 경로를 반환한다.
    NFS 위에서는 flock/lockf 모두 NFS lockd 의존으로 불안정하므로,
    락 자체는 로컬 파일시스템에서 수행한다."""
    safe = nfs_path.replace("/", "_")
    return f"/tmp/cssh_lock{safe}"


_thread_locks_guard = threading.Lock()
_thread_locks = {}


def _thread_lock_for_path(path: str):
    lock_path = _local_lockfile_path(path)
    with _thread_locks_guard:
        if lock_path not in _thread_locks:
            _thread_locks[lock_path] = threading.RLock()
        return _thread_locks[lock_path]


class LockedFile:
    """Context manager for file locks using a local(/tmp) lock file.
    NFS 마운트 위의 파일을 안전하게 읽고 쓰기 위해 락은 로컬 파일로 관리한다."""
    def __init__(self, path: str, mode: str):
        self.path = path
        self.mode = mode
        self.f = None
        self._lock_f = None
        self._thread_lock = None

    def __enter__(self):
        lock_type = fcntl.LOCK_SH if "r" in self.mode and "+" not in self.mode and "w" not in self.mode and "a" not in self.mode else fcntl.LOCK_EX
        self._thread_lock = _thread_lock_for_path(self.path)
        self._thread_lock.acquire()
        try:
            self._lock_f = open(_local_lockfile_path(self.path), "a+")
            fcntl.lockf(self._lock_f.fileno(), lock_type)
            self.f = open(self.path, self.mode)
            return self.f
        except Exception:
            if self._lock_f:
                try:
                    fcntl.lockf(self._lock_f.fileno(), fcntl.LOCK_UN)
                finally:
                    self._lock_f.close()
                    self._lock_f = None
            self._thread_lock.release()
            self._thread_lock = None
            raise

    def __exit__(self, exc_type, exc, tb):
        try:
            if self.f:
                self.f.close()
        finally:
            try:
                if self._lock_f:
                    fcntl.lockf(self._lock_f.fileno(), fcntl.LOCK_UN)
                    self._lock_f.close()
            finally:
                if self._thread_lock:
                    self._thread_lock.release()

# ---- 원장(passwd/group/shadow) 교차 Pod 잠금 ----
# 원장은 NFS(/kube_share)에 있고 API 서버·제어기·크론잡이 서로 다른 Pod에서 고친다. LockedFile의
# 로컬(/tmp) 락은 같은 Pod 안에서만 통하므로, 원장 전체를 하나의 MySQL 이름 잠금으로 묶어
# 읽기부터 쓰기까지를 Pod 사이에서도 직렬화한다. 같은 스레드가 겹쳐 잡으면 바깥 한 번만 잡는다.
LEDGER_LOCK_NAME = "cssh-ledger"
LEDGER_LOCK_TIMEOUT_SEC = int(os.getenv("LEDGER_LOCK_TIMEOUT_SEC", "30"))
_ledger_local = threading.local()
# LEDGER_LOCK_BACKEND=local(시험용)에서 쓰는 프로세스 안 잠금.
_ledger_process_lock = threading.Lock()
_ledger_log = logging.getLogger(__name__)


class LedgerLockTimeout(RuntimeError):
    pass


def _ledger_lock_connection():
    return pymysql.connect(
        host=os.environ["DB_HOST"],
        port=int(os.getenv("DB_PORT", "3306")),
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        database=os.environ["DB_NAME"],
        autocommit=True,
        connect_timeout=5,
        read_timeout=LEDGER_LOCK_TIMEOUT_SEC + 10,
    )


def _acquire_ledger_lock():
    """잠금을 잡고 풀 때 쓸 연결을 돌려준다. 못 잡으면 잠금 없이 진행하지 않고 예외를 던진다."""
    if os.getenv("LEDGER_LOCK_BACKEND", "mysql") == "local":
        if not _ledger_process_lock.acquire(timeout=LEDGER_LOCK_TIMEOUT_SEC):
            raise LedgerLockTimeout(f"ledger lock not acquired within {LEDGER_LOCK_TIMEOUT_SEC}s")
        return None
    conn = _ledger_lock_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT GET_LOCK(%s, %s)", (LEDGER_LOCK_NAME, LEDGER_LOCK_TIMEOUT_SEC))
            (got,) = cur.fetchone()
    except Exception:
        conn.close()
        raise
    if got != 1:
        conn.close()
        raise LedgerLockTimeout(f"ledger lock not acquired within {LEDGER_LOCK_TIMEOUT_SEC}s")
    return conn


def _release_ledger_lock(conn) -> None:
    if conn is None:
        _ledger_process_lock.release()
        return
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT RELEASE_LOCK(%s)", (LEDGER_LOCK_NAME,))
    except Exception:
        # 연결을 닫으면 MySQL이 잠금을 풀어 주므로 해제 실패는 기록만 한다.
        _ledger_log.exception("ledger lock release failed; closing connection releases it")
    finally:
        conn.close()


@contextmanager
def ledger_lock():
    depth = getattr(_ledger_local, "depth", 0)
    if depth:
        _ledger_local.depth = depth + 1
        try:
            yield
        finally:
            _ledger_local.depth -= 1
        return
    conn = _acquire_ledger_lock()
    _ledger_local.depth = 1
    try:
        yield
    finally:
        _ledger_local.depth = 0
        _release_ledger_lock(conn)

# ---- Ensure base etc layout ----

def ensure_dir(path: str) -> None:
    if not os.path.isdir(path):
        os.makedirs(path, exist_ok=True)


def ensure_file(path: str) -> None:
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    if not os.path.exists(path):
        with open(path, "a"):
            pass


def replace_file_atomically(path: str, content: str) -> None:
    """path 의 내용을 content 로 통째로 바꾼다. 같은 디렉터리의 임시 파일에 다 쓰고 디스크에 내린 뒤
    os.replace 로 바꿔 끼우므로, 쓰는 도중 프로세스가 죽거나 NFS 가 끊겨도 path 에는 옛 내용이나 새 내용
    하나만 온전히 남는다. 제자리에서 덮어쓰면(seek·write·truncate) 그 사이에 죽을 때 줄이 잘린 파일이 남는다.

    권한과 소유자는 기존 파일 것을 잇는다(없던 파일은 0644). 임시 파일 이름은 호출마다 다르다 — 이름을
    고정하면 겹친 두 쓰기가 같은 임시 파일을 서로 덮어쓴다."""
    try:
        before = os.stat(path)
    except FileNotFoundError:
        before = None
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=os.path.basename(path) + ".tmp.")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(content)
            f.flush()
            os.fchmod(f.fileno(), stat.S_IMODE(before.st_mode) if before else 0o644)
            created = os.fstat(f.fileno())
            if before and (before.st_uid, before.st_gid) != (created.st_uid, created.st_gid):
                os.fchown(f.fileno(), before.st_uid, before.st_gid)
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except FileNotFoundError:
            pass
        raise


def _has_content(path: str) -> bool:
    try:
        return os.path.getsize(path) > 0
    except OSError:
        return False


def ensure_seeded_file(path: str, template_name: str) -> None:
    """빈 파일이면 템플릿으로 채운다. 원장을 읽고 쓸 때마다 불리므로 내용이 있으면 잠금 없이 바로 돌아간다.

    채우는 쪽은 원장 잠금 안에서 다시 확인한다 — 로컬(/tmp) 락은 같은 Pod 안에서만 통해서, 새 스택 첫 기동 때
    다른 Pod 가 방금 쓴 원장을 템플릿으로 덮어쓸 수 있다. 잠금 순서는 다른 원장 쓰기와 같다(원장 잠금 → 로컬 락)."""
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)

    if _has_content(path):
        return

    template_dir = app.config.get("BASE_ETC_TEMPLATE_DIR", DEFAULT_BASE_ETC_TEMPLATE_DIR)
    template_path = os.path.join(template_dir, template_name)

    with ledger_lock(), _thread_lock_for_path(path):
        with open(_local_lockfile_path(path), "a+") as lock_f:
            fcntl.lockf(lock_f.fileno(), fcntl.LOCK_EX)
            try:
                with open(path, "a+", encoding="utf-8") as f:
                    f.seek(0, os.SEEK_END)
                    if f.tell() > 0:
                        return

                    if not os.path.exists(template_path):
                        app.logger.warning("[ETC INIT] template missing for %s: %s", path, template_path)
                        return

                    with open(template_path, "r", encoding="utf-8") as tf:
                        content = tf.read()

                    replace_file_atomically(path, content)
                    app.logger.info("[ETC INIT] seeded %s from %s", path, template_path)
            finally:
                fcntl.lockf(lock_f.fileno(), fcntl.LOCK_UN)

def ensure_etc_layout() -> None:
    ensure_dir(app.config["BASE_ETC_DIR"])
    ensure_dir(app.config["SUDOERS_DIR"])
    ensure_seeded_file(app.config["PASSWD_PATH"], "passwd")
    ensure_seeded_file(app.config["GROUP_PATH"], "group")
    ensure_seeded_file(app.config["SHADOW_PATH"], "shadow")
    ensure_seeded_file(app.config["BASH_LOGOUT_PATH"], "bash.bash_logout")
    ensure_seeded_file(app.config["BASHRC_PATH"], "bashrc")

# ---- 발급한 uid/gid 최댓값 ----
# 원장에서 줄이 지워져도(계정 삭제·롤백) NAS 파일·백업·AD에는 그 번호가 남는다. 원장 최댓값 + 1만 보면
# 맨 끝 번호가 지워진 뒤 같은 번호를 다른 사람에게 다시 줘 옛 파일이 새 주인에게 열린다(proposed#177).
# 한 번 준 번호를 다시 주지 않도록 종류별 발급 최댓값을 원장 옆에 따로 남긴다. 원장 잠금 안에서 읽고 쓴다.
ISSUED_ID_KINDS = ("uid", "shared_gid")


class IssuedIdRecordCorrupt(RuntimeError):
    pass


def _read_issued_id_record() -> dict:
    path = app.config["ISSUED_ID_MAX_PATH"]
    try:
        with open(path, "r") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        # 0으로 되돌리면 재사용이 다시 열린다 — 추측하지 않고 발급을 멈춘다.
        raise IssuedIdRecordCorrupt(f"issued id record unreadable: {path}: {e}") from e
    if not isinstance(data, dict) or not all(
            isinstance(data.get(k, 0), int) and not isinstance(data.get(k, 0), bool) for k in ISSUED_ID_KINDS):
        raise IssuedIdRecordCorrupt(f"issued id record malformed: {path}")
    return data


def read_issued_id_max(kind: str) -> int:
    """kind 로 지금까지 발급한 가장 큰 번호. 기록이 없으면 0."""
    if kind not in ISSUED_ID_KINDS:
        raise ValueError(f"unknown id kind: {kind}")
    with ledger_lock():
        return _read_issued_id_record().get(kind, 0)


def record_issued_id(kind: str, value: int) -> None:
    """value 가 기존 최댓값보다 크면 올린다. 원장에 줄을 쓰기 전에 불러, 중간에 죽어도 번호가 버려질 뿐
    다시 나가지는 않게 한다."""
    if kind not in ISSUED_ID_KINDS:
        raise ValueError(f"unknown id kind: {kind}")
    path = app.config["ISSUED_ID_MAX_PATH"]
    with ledger_lock():
        data = _read_issued_id_record()
        if value <= data.get(kind, 0):
            return
        data[kind] = int(value)
        replace_file_atomically(path, json.dumps(data, sort_keys=True) + "\n")

# ---- /etc/passwd & /etc/group parsing ----
PASSWD_FIELDS = ["name","passwd","uid","gid","gecos","home","shell"]
GROUP_FIELDS = ["name","passwd","gid","members"]

_passwd_line_re = re.compile(r"^(?P<name>[^:]+):(?P<passwd>[^:]*):(?P<uid>\d+):(?P<gid>\d+):(?P<gecos>[^:]*):(?P<home>[^:]*):(?P<shell>[^\n]*)$")
_group_line_re  = re.compile(r"^(?P<name>[^:]+):(?P<passwd>[^:]*):(?P<gid>\d+):(?P<members>[^\n]*)$")


def read_passwd_lines() -> List[str]:
    ensure_etc_layout()
    with ledger_lock(), LockedFile(app.config["PASSWD_PATH"], "r") as f:
        return f.read().splitlines()


def write_passwd_lines(lines: List[str]) -> None:
    ensure_etc_layout()
    with ledger_lock(), LockedFile(app.config["PASSWD_PATH"], "r+") as f:
        content = "\n".join(lines) + "\n" if lines and not lines[-1].endswith("\n") else "\n".join(lines)
        replace_file_atomically(app.config["PASSWD_PATH"], content)


def read_group_lines() -> List[str]:
    ensure_etc_layout()
    with ledger_lock(), LockedFile(app.config["GROUP_PATH"], "r") as f:
        return f.read().splitlines()


def write_group_lines(lines: List[str]) -> None:
    ensure_etc_layout()
    with ledger_lock(), LockedFile(app.config["GROUP_PATH"], "r+") as f:
        content = "\n".join(lines) + "\n" if lines and not lines[-1].endswith("\n") else "\n".join(lines)
        replace_file_atomically(app.config["GROUP_PATH"], content)


def parse_passwd_line(line: str) -> Optional[dict]:
    m = _passwd_line_re.match(line)
    if not m:
        return None
    d = m.groupdict()
    d["uid"] = int(d["uid"]) if d["uid"].isdigit() else d["uid"]
    d["gid"] = int(d["gid"]) if d["gid"].isdigit() else d["gid"]
    return d


# 원장 파일을 한 줄씩 읽을 때(str.splitlines) 줄을 끊는 문자 전부. \n 만 막으면   같은 문자로도
# 줄이 갈라져, 칸 값 하나로 다른 계정 줄을 끼워 넣을 수 있다.
_LEDGER_LINE_BREAKS = frozenset("\n\r\v\f\x1c\x1d\x1e\x85  ")


def _ledger_field(value, field: str) -> str:
    """원장 한 칸에 들어갈 값. 칸 구분자(:)나 줄바꿈이 섞이면 줄 모양이 깨지므로 쓰기 전에 거절한다."""
    text = "" if value is None else str(value)
    if ":" in text or any(ch in _LEDGER_LINE_BREAKS for ch in text):
        raise ValueError(f"ledger field {field!r} contains ':' or a line break: {text!r}")
    return text


def format_passwd_entry(d: dict) -> str:
    name = _ledger_field(d["name"], "name")
    passwd = _ledger_field(d.get("passwd", "x"), "passwd")
    gecos = _ledger_field(d.get("gecos", ""), "gecos")
    home = _ledger_field(d.get("home", ""), "home")
    shell = _ledger_field(d.get("shell", ""), "shell")
    return f"{name}:{passwd}:{int(d['uid'])}:{int(d['gid'])}:{gecos}:{home}:{shell}"


def parse_group_line(line: str) -> Optional[dict]:
    m = _group_line_re.match(line)
    if not m:
        return None
    d = m.groupdict()
    d["gid"] = int(d["gid"]) if d["gid"].isdigit() else d["gid"]
    d["members"] = [x for x in d["members"].split(",") if x]
    return d


def format_group_entry(d: dict) -> str:
    members = ",".join(_ledger_field(m, "members") for m in d.get("members", []))
    return f"{_ledger_field(d['name'], 'name')}:{_ledger_field(d.get('passwd', 'x'), 'passwd')}:{int(d['gid'])}:{members}"

# ---- /etc/shadow parsing ----
_shadow_line_re = re.compile(r"^(?P<name>[^:]+):(?P<passwd>[^:]*):(?P<lastchg>\d*):(?P<min>\d*):(?P<max>\d*):(?P<warn>\d*):(?P<inactive>\d*):(?P<expire>\d*):(?P<flag>[^\n:]*)$")


def read_shadow_lines() -> List[str]:
    ensure_etc_layout()
    with ledger_lock(), LockedFile(app.config["SHADOW_PATH"], "r") as f:
        return f.read().splitlines()


def write_shadow_lines(lines: List[str]) -> None:
    ensure_etc_layout()
    with ledger_lock(), LockedFile(app.config["SHADOW_PATH"], "r+") as f:
        content = "\n".join(lines) + "\n" if lines and not lines[-1].endswith("\n") else "\n".join(lines)
        replace_file_atomically(app.config["SHADOW_PATH"], content)


def parse_shadow_line(line: str) -> Optional[dict]:
    m = _shadow_line_re.match(line)
    if not m:
        return None
    d = m.groupdict()
    # Convert numeric fields if present
    for k in ["lastchg", "min", "max", "warn", "inactive", "expire"]:
        if d.get(k):
            try:
                d[k] = int(d[k])
            except ValueError:
                pass
    return d


def format_shadow_entry(d: dict) -> str:
    # Fill defaults similar to Debian/Ubuntu: min=0, max=99999, warn=7
    return (
        f"{_ledger_field(d['name'], 'name')}:{_ledger_field(d['passwd'], 'passwd')}:"
        f"{_ledger_field(d.get('lastchg', 0), 'lastchg')}:"
        f"{_ledger_field(d.get('min', 0), 'min')}:{_ledger_field(d.get('max', 99999), 'max')}:"
        f"{_ledger_field(d.get('warn', 7), 'warn')}:"
        f"{_ledger_field(d.get('inactive', ''), 'inactive')}:{_ledger_field(d.get('expire', ''), 'expire')}:"
        f"{_ledger_field(d.get('flag', ''), 'flag')}"
    )


_VALID_USERNAME_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")


def ensure_sudoers_dir():
    ensure_etc_layout()


def ensure_sudoers_file(sudoers_dir: str, username: str, policy: str) -> str:
    if not _VALID_USERNAME_RE.fullmatch(username):
        raise ValueError(f"invalid username for sudoers: {username!r}")

    os.makedirs(sudoers_dir, exist_ok=True)
    target = os.path.join(sudoers_dir, username)
    lockfile = target + ".lock"

    wanted = policy if policy.endswith("\n") else policy + "\n"
    with LockedFile(lockfile, "a+") as _:
        # 내용이 같을 때만 그대로 둔다. 파일이 있다는 것만으로 건너뛰면 정책 문구를 바꿔 배포해도
        # 이미 계정이 있는 사용자에게는 옛 정책이 계속 남는다.
        if _read_text_or_none(target) == wanted:
            return target
        # 임시 파일 이름은 호출마다 다르게 한다. 이 잠금은 Pod 안에서만 통하고 pid 는 Pod 끼리 겹칠 수 있어,
        # 이름을 pid 로 고정하면 다른 Pod 의 쓰기와 같은 임시 파일을 덮어쓴다.
        fd, tmp = tempfile.mkstemp(dir=sudoers_dir, prefix=f".{username}.tmp.")
        try:
            with os.fdopen(fd, "w") as tf:
                tf.write(wanted)
                os.fchmod(tf.fileno(), 0o440)
            os.replace(tmp, target)
        except BaseException:
            try:
                os.remove(tmp)
            except FileNotFoundError:
                pass
            raise
    return target


def _read_text_or_none(path: str) -> Optional[str]:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except (FileNotFoundError, UnicodeDecodeError):
        return None


# TCP 연결에만 거는 한도다. 연결된 뒤의 명령 실행(홈 생성·조회)에는 걸리지 않는다 — paramiko 는 이 값을
# connect() 에만 쓰고, 연결 뒤에는 소켓 시간 제한을 자기 값으로 바꾼다(명령 실행 한도는 아래에 따로 둔다). 한도가 없으면 NAS 가 응답하지 않을 때
# OS 기본값(약 130초)까지 기다려, 재시도 4번에 9분이 걸렸다(E2E F03 실측). farm·AD SSH 의 ConnectTimeout 과 같다.
NAS_SSH_CONNECT_TIMEOUT_SEC = float(os.getenv("NAS_SSH_CONNECT_TIMEOUT_SEC", "10"))


# 명령 하나가 끝나기를 기다리는 한도다. 한도가 없으면 NAS 가 연결만 받아 두고 응답하지 않을 때 끝없이 기다려
# 작업을 맡은 제어기가 그 작업을 쥔 채 멈춘다. 홈 삭제는 홈 크기만큼 걸리므로 한도를 따로 길게 둔다.
NAS_SSH_COMMAND_TIMEOUT_SEC = float(os.getenv("NAS_SSH_COMMAND_TIMEOUT_SEC", "120"))
NAS_SSH_DELETE_TIMEOUT_SEC = float(os.getenv("NAS_SSH_DELETE_TIMEOUT_SEC", "3600"))
NAS_SSH_SIZE_TIMEOUT_SEC = float(os.getenv("NAS_SSH_SIZE_TIMEOUT_SEC", "600"))


class NasCommandTimeout(RuntimeError):
    """NAS 명령이 한도 안에 끝나지 않은 경우. 명령이 NAS 에서 끝났는지는 알 수 없다."""


def ssh_host_key_check_disabled() -> bool:
    """호스트 키를 아직 수집하지 못한 환경에서만 켠다. 켜면 상대 서버를 확인하지 않고 접속한다."""
    return os.getenv("SSH_HOST_KEY_CHECK_DISABLED", "").lower() == "true"


def _nas_ssh_client():
    import paramiko
    ssh = paramiko.SSHClient()
    # 배포 때 수집한 호스트 키만 믿는다(모르는 키면 접속 거절). 파일이 없어도 받아들이지 않는다 —
    # 확인 없이 붙으면 중간에 끼어든 서버가 홈 생성·삭제 명령을 받아 간다.
    known_hosts = os.environ.get("SSH_KNOWN_HOSTS_FILE", "/etc/ssh-known-hosts/known_hosts")
    if os.path.isfile(known_hosts) and os.path.getsize(known_hosts) > 0:
        ssh.load_host_keys(known_hosts)
        ssh.set_missing_host_key_policy(paramiko.RejectPolicy())
    elif ssh_host_key_check_disabled():
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    else:
        ssh.set_missing_host_key_policy(paramiko.RejectPolicy())
    ssh.connect(
        hostname=os.environ["NAS_SSH_HOST"],
        port=int(os.environ.get("NAS_SSH_PORT", "22")),
        username=os.environ["NAS_SSH_USER"],
        key_filename=os.environ["NAS_SSH_KEY_PATH"],
        timeout=NAS_SSH_CONNECT_TIMEOUT_SEC,
    )
    return ssh


def _ssh_exec(ssh, cmd: str, timeout: float):
    """명령을 실행하고 (종료코드, 표준출력, 표준오류)를 돌려준다. 한도 안에 끝나지 않으면 채널을 닫고 멈춘다."""
    profile = os.environ.get("NAS_SSH_COMMAND_PROFILE", "").strip()
    if profile and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", profile):
        raise RuntimeError("invalid NAS_SSH_COMMAND_PROFILE")
    remote_command = f"{profile} {cmd}" if profile else cmd
    _, stdout, stderr = ssh.exec_command(remote_command)
    channel = stdout.channel
    if not channel.status_event.wait(timeout):
        channel.close()
        raise NasCommandTimeout(f"NAS SSH command did not finish in {timeout:g}s: {cmd}")
    return channel.recv_exit_status(), stdout, stderr


def _ssh_run(ssh, cmd: str, timeout: float = NAS_SSH_COMMAND_TIMEOUT_SEC) -> None:
    exit_code, _, stderr = _ssh_exec(ssh, cmd, timeout)
    if exit_code != 0:
        raise RuntimeError(
            f"NAS SSH command failed (exit {exit_code}): {cmd}\n"
            f"{stderr.read().decode(errors='replace')}"
        )


def _ssh_capture(ssh, cmd: str) -> tuple:
    """실패를 예외로 올리지 않고 (종료코드, 표준출력)을 그대로 돌려준다. 대상이 없을 때의
    0이 아닌 종료코드를 정상 흐름으로 다뤄야 하는 조회에 쓴다."""
    exit_code, stdout, _ = _ssh_exec(ssh, cmd, NAS_SSH_COMMAND_TIMEOUT_SEC)
    return exit_code, stdout.read().decode(errors="replace").strip()


class HomeOwnerUnknown(RuntimeError):
    """홈은 있는데 소유자를 읽지 못한 경우. NAS 일시 장애로 보고 재시도한다."""


class HomeOwnerMismatch(RuntimeError):
    """이미 있는 홈의 소유자가 배정하려는 uid 와 달라서 덮어쓰지 않고 멈춘 경우."""


TEAM_DIR_PREFIX = "_g_"


def _user_home_path(username: str) -> str:
    """홈 경로를 만들기 전에 이름부터 검증한다. 이 경로는 원격 셸 명령에 그대로 들어가고 그중 하나는
    되돌릴 수 없는 삭제다 — 이름에 공백이나 셸 특수문자가 섞이면 의도하지 않은 대상을 지울 수 있다.
    이름은 admin_be가 만들고 내부 토큰으로 보호되지만, 지우는 쪽에 방어를 두는 편이 맞다."""
    if not _VALID_USERNAME_RE.fullmatch(username):
        raise ValueError(f"invalid username for home directory: {username!r}")
    # 예전 팀 디렉터리(/home/_g_<팀>)가 같은 자리에 남아 있다. 이 접두어는 홈으로 쓰지 않는다 — 지우는 경로가 팀 데이터를 지운다.
    if username.startswith(TEAM_DIR_PREFIX):
        raise ValueError(f"username uses the reserved team directory prefix: {username!r}")
    return f"{os.environ['NFS_USER_SHARE_PATH']}/{username}"


def _home_owner_uid(ssh, quoted_path: str):
    code, result = _ssh_capture(ssh, f"sudo -n /usr/local/sbin/decs-prepare-home provi stat {quoted_path} 0 0")
    if code == 0 and result == "missing":
        return None
    fields = result.split()
    if code == 0 and len(fields) == 3 and fields[0] == "present" and fields[1].isdigit() and fields[2].isdigit():
        return int(fields[1])
    raise HomeOwnerUnknown(f"cannot read home identity {quoted_path}: exit {code} {result!r}")


def user_home_owner_uid(username: str):
    """NAS 에 남은 이 사용자 홈의 소유자 uid. 홈이 없으면 None, NAS 접속 실패는 예외로 올린다."""
    with _nas_ssh_client() as ssh:
        return _home_owner_uid(ssh, shlex.quote(_user_home_path(username)))


def home_root_is_reachable() -> bool:
    """홈들이 놓이는 NAS 경로가 보이는지. 이 경로가 안 보이면 "홈이 없다"는 조회 결과를 믿을 수 없다."""
    root = shlex.quote(os.environ["NFS_USER_SHARE_PATH"])
    with _nas_ssh_client() as ssh:
        code, _ = _ssh_capture(ssh, f"test -d {root}")
    return code == 0


def other_homes_owned_by(uid: int, username: str, *, require_complete=False) -> list:
    """username 말고 uid 소유인 홈 이름들. #201 이전에는 지워진 번호가 다른 사람에게 다시 나갔으므로,
    그 사람들도 회수돼 원장에 없으면 홈 소유자만이 번호를 나눠 쓴 흔적이다."""
    root = shlex.quote(os.environ["NFS_USER_SHARE_PATH"])
    with _nas_ssh_client() as ssh:
        code, out = _ssh_capture(ssh, f"stat -c '%u %n' {root}/*")
    rows = [line.split(" ", 1) for line in out.splitlines() if " " in line]
    if require_complete and (code or not rows or len(rows) != len(out.splitlines()) or
                             any(not owner.isdecimal() for owner, _ in rows)):
        raise RuntimeError("incomplete NAS home owner listing")
    if code != 0 and not rows:
        raise RuntimeError(f"cannot list home owners under {root}: exit {code}")
    return sorted(posixpath.basename(path) for owner, path in rows
                  if owner == str(int(uid)) and posixpath.basename(path) != username)


def create_user_home_directory(username: str, uid: int, gid: int, *, must_exist=False) -> bool:
    path = _user_home_path(username)
    action = "verify" if must_exist else "ensure"
    command = shlex.join(["sudo", "-n", "/usr/local/sbin/decs-prepare-home", "provi", action,
                          path, str(int(uid)), str(int(gid))])
    with _nas_ssh_client() as ssh:
        code, result = _ssh_capture(ssh, command)
    if code == 10:
        raise HomeOwnerMismatch(f"{username}: {result}")
    if code or result not in ({"existing"} if must_exist else {"existing", "created"}):
        raise HomeOwnerUnknown(f"cannot {action} home {path}: exit {code} {result!r}")
    return result == "created"


NAS_GSS_FLUSH_COMMAND = "sudo -n /usr/local/sbin/decs-nfs-flush-gss"
# NAS admin 의 NOPASSWD 는 chown/chmod/mkdir/rm 과 전용 스크립트뿐이라 `sudo du` 는 비밀번호를 묻고 실패한다.
# 홈은 711 이라 admin 이 직접 읽을 수도 없다. 이름 하나만 받아 홈 한 곳의 `du -sb` 만 하는 스크립트를 둔다
# (config-server/nas/decs-home-size, 설치는 README). 스크립트가 없으면 크기는 None 으로 남는다.
NAS_HOME_SIZE_COMMAND = "/usr/local/sbin/decs-home-size"


def _nas_idmap_domain(env=None) -> str:
    env = os.environ if env is None else env
    domain = (env.get("NAS_IDMAP_DOMAIN") or "FARM").strip()
    # 도메인은 원격 id 인자의 접두어로 들어간다. 셸 인용과 별개로 구분자 자체를
    # 값에 허용하면 다른 principal 형식을 만들 수 있어 보수적인 AD NetBIOS 집합만 받는다.
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", domain):
        raise RuntimeError("invalid NAS_IDMAP_DOMAIN")
    return domain


def nas_shared_gids_for_users(usernames, gid_min: int, gid_max) -> dict:
    """NAS 가 지금 각 사용자의 보조 그룹으로 보고 있는 공용 대역 gid 들.

    NFS 그룹 판정은 NAS 가 winbind 로 직접 한다(티켓 PAC 은 쓰이지 않는다 — 2026-09-22 실측,
    #153). 그래서 "NAS 가 아직 모르는가"를 판정할 수 있는 곳도 NAS 뿐이다.

    이름이 AD 에 없으면(레거시 계정 등) `id` 가 실패한다. 그런 사용자는 결과에서 빠지므로
    호출자가 "모름"과 "그룹 없음"을 구분할 수 있다. 유닉스 이름 규칙에 맞지 않는 이름도
    NAS 에 묻지 않고 같은 식으로 뺀다."""
    names = sorted(u for u in usernames if _VALID_USERNAME_RE.fullmatch(u))
    if not names:
        return {}
    out = {}
    idmap_domain = _nas_idmap_domain()
    with _nas_ssh_client() as ssh:
        # 한 세션 안에서 한 번에 묻는다. 사용자 수만큼 SSH 를 새로 열면 재조정 한 번이 분 단위가 된다.
        # 이름은 NAS 셸로 가는 문자열이라 두 자리 모두 인용한다(큰따옴표 안에 그대로 넣으면 $(...)가 실행된다).
        script = "\n".join(
            'printf "%%s|%%s\\n" %s "$(id -G %s 2>/dev/null)"' % (
                shlex.quote(u), shlex.quote(idmap_domain + "\\" + u)
            )
            for u in names
        )
        _, text = _ssh_capture(ssh, script)
    for line in text.splitlines():
        name, _, gids = line.partition("|")
        gids = gids.strip()
        if not gids:
            continue          # id 실패 — AD 에 없는 이름. "그룹 없음"과 구분해 빼 둔다.
        out[name] = {int(g) for g in gids.split()
                     if g.isdigit() and gid_min <= int(g) and (gid_max is None or int(g) <= gid_max)}
    return out


def nas_flush_gss_cache() -> None:
    """NAS 의 GSS 컨텍스트 캐시를 비워 클라이언트가 컨텍스트를 다시 맺게 한다.

    NAS 는 컨텍스트를 맺을 때 그룹 목록을 한 번 풀어 auth.rpcsec.context 에 고정하고,
    컨텍스트 수명(= 티켓 수명 24h) 동안 다시 조회하지 않는다. 이걸 비우지 않으면 AD 를
    고쳐도 이미 떠 있는 Pod 에 최대 하루 반영되지 않는다(#153).

    비우는 파일이 0600 root 라 NAS 에 전용 스크립트를 두고 NOPASSWD 로 연다
    (admin_infra_server kerberos-nfs/script/nas/decs-nfs-flush-gss). chmod 로 잠깐 열었다
    닫는 우회는 그 사이 NAS 로컬 사용자 누구나 쓸 수 있어 쓰지 않는다."""
    app.logger.info("[NAS SSH] flushing GSS context cache")
    with _nas_ssh_client() as ssh:
        _ssh_run(ssh, NAS_GSS_FLUSH_COMMAND)


def user_home_size_bytes(username: str):
    """지우기 직전 홈 폴더 크기(바이트). 삭제 기록용이라 재지 못하면 None 을 돌려주고 예외는 올리지 않는다 —
    크기를 못 쟀다고 삭제를 막지 않는다."""
    try:
        _user_home_path(username)  # 이름 검증(예약 접두어 포함)을 NAS 에 보내기 전에 통과시킨다
        with _nas_ssh_client() as ssh:
            exit_code, stdout, _ = _ssh_exec(
                ssh, f"sudo -n {NAS_HOME_SIZE_COMMAND} {shlex.quote(username)}", NAS_SSH_SIZE_TIMEOUT_SEC)
            head = stdout.read().decode(errors="replace").split("\t", 1)[0].strip()
        return int(head) if exit_code == 0 and head.isdigit() else None
    except Exception as e:
        app.logger.warning(f"[NAS SSH] 홈 크기 측정 실패(삭제는 계속): {username} — {e}")
        return None


def delete_user_home_directory(username: str) -> None:
    path = _user_home_path(username)
    app.logger.info(f"[NAS SSH] deleting home dir {path}")
    with _nas_ssh_client() as ssh:
        _ssh_run(ssh, f"sudo rm -rf {shlex.quote(path)}", timeout=NAS_SSH_DELETE_TIMEOUT_SEC)


def get_node_gpu_score(node: str, prom_url: str, timeout: float) -> float:
    """
    GPU 사용량 score
    - 낮을수록 여유 있음
    """
    import requests

    query = f"""
    (
      (avg(DCGM_FI_DEV_GPU_UTIL{{Hostname="{node}"}}) or vector(0)) +
      ((avg(DCGM_FI_DEV_FB_USED{{Hostname="{node}"}}) or vector(0)) / 1024) +
      ((avg(DCGM_FI_DEV_GPU_TEMP{{Hostname="{node}"}}) or vector(0)) / 100)
    )
    """

    try:
        resp = requests.get(
            f"{prom_url}/api/v1/query",
            params={"query": query},
            timeout=timeout
        )
        resp.raise_for_status()
        result = resp.json()["data"]["result"]
        if not result:
            return float("inf")
        return float(result[0]["value"][1])
    except Exception as e:
        app.logger.warning(f"[GPU SCORE] failed for node={node}: {e}")
        return float("inf")


# 같은 GPU라도 DB에 적힌 이름("RTX 3090")과 드라이버가 알려 주는 이름("NVIDIA GeForce RTX 3090")은
# 제조사·제품군 표기만 다르다. 이 낱말을 빼고 남은 낱말 순서가 같으면 같은 종류로 본다.
# "RTX 3090"과 "RTX 3090 Ti"처럼 낱말이 하나라도 다르면 다른 종류다.
_GPU_MODEL_NOISE_TOKENS = frozenset({"NVIDIA", "GEFORCE", "GENERATION"})


def normalize_gpu_model(name: str) -> tuple:
    tokens = re.split(r"[^0-9A-Z]+", (name or "").upper())
    return tuple(t for t in tokens if t and t not in _GPU_MODEL_NOISE_TOKENS)


def list_node_gpus(node: str, prom_url: str, timeout: float) -> List[tuple]:
    """노드에 꽂힌 GPU를 (UUID, 모델명) 목록으로 돌려준다. 노드마다 떠 있는 DCGM exporter 지표를 읽는다.
    조회가 실패하면 예외를 그대로 올린다 — 빈 목록으로 삼키면 호출 쪽이 GPU가 없는 것과 구분하지 못한다."""
    import requests

    response = requests.get(
        f"{prom_url}/api/v1/query",
        params={"query": f'DCGM_FI_DEV_GPU_UTIL{{Hostname="{node}"}}'},
        timeout=timeout,
    )
    response.raise_for_status()
    by_uuid = {}
    for series in response.json()["data"]["result"]:
        labels = series.get("metric") or {}
        gpu_uuid = labels.get("UUID")
        if gpu_uuid:
            by_uuid[gpu_uuid] = (int(labels.get("gpu") or 0), labels.get("modelName") or "")
    return [(gpu_uuid, model) for gpu_uuid, (_, model) in sorted(by_uuid.items(), key=lambda kv: kv[1][0])]


def _pod_memory_request_bytes(pod) -> int:
    """kubelet 이 Pod 를 받을 때 보는 메모리 예약량. 컨테이너 합과 init 컨테이너 최댓값 중 큰 쪽이다."""
    from kubernetes.utils import parse_quantity

    def request_of(container):
        requests = (container.resources.requests or {}) if container.resources else {}
        value = requests.get("memory")
        return int(parse_quantity(value)) if value else 0

    spec = pod.spec
    main_sum = sum(request_of(c) for c in (spec.containers or []))
    init_max = max((request_of(c) for c in (spec.init_containers or [])), default=0)
    return max(main_sum, init_max)


def node_memory_room(node_names: List[str], api=None) -> dict:
    """노드마다 아직 예약되지 않은 메모리(byte)를 돌려준다.

    Pod 는 nodeName 으로 바로 노드에 붙어서 스케줄러를 거치지 않는다. 노드의 allocatable 보다 request 합이
    커지면 kubelet 이 그 Pod 를 OutOfmemory 로 바로 Failed 처리한다. 그래서 노드를 고르기 전에 여기서 자리를 센다.
    k8s 에서 노드를 못 찾으면 그 노드는 결과에서 빠진다.
    """
    from kubernetes.utils import parse_quantity

    if api is None:
        load_k8s()
        api = client.CoreV1Api()
    room = {}
    for name in node_names:
        canonical = resolve_k8s_node_name(name) or name
        try:
            node = api.read_node(canonical)
        except client.exceptions.ApiException as e:
            if e.status == 404:
                continue
            raise
        allocatable = int(parse_quantity((node.status.allocatable or {}).get("memory", "0")))
        pods = api.list_pod_for_all_namespaces(
            field_selector=f"spec.nodeName={canonical},status.phase!=Succeeded,status.phase!=Failed"
        ).items
        room[name] = allocatable - sum(_pod_memory_request_bytes(p) for p in pods)
    return room


def select_best_node_from_prometheus(node_list: List[str], prom_url: str, timeout: float):
    """Select the best node from a list based on Prometheus metrics

    Args:
        node_list: List of node names to evaluate
        prom_url: Prometheus server URL
        timeout: Request timeout in seconds

    Returns:
        str: Name of the best node, or None if all queries fail
    """
    import requests

    best_node = None
    best_score = float("inf")

    app.logger.debug(f"Starting Prometheus node selection for nodes: {node_list}")

    for node in node_list:
        query = f"""
        (
          (avg(DCGM_FI_DEV_GPU_UTIL{{Hostname="{node}"}}) or vector(0)) +
          ((avg(DCGM_FI_DEV_FB_USED{{Hostname="{node}"}}) or vector(0)) / 1024) +
          ((avg(DCGM_FI_DEV_GPU_TEMP{{Hostname="{node}"}}) or vector(0)) / 100)
        )
        """
        try:
            app.logger.debug(f"Querying Prometheus for node {node}")
            response = requests.get(f"{prom_url}/api/v1/query", params={"query": query}, timeout=timeout)
            prom_result = response.json()
            value = float(prom_result["data"]["result"][0]["value"][1])
            app.logger.debug(f"Node {node} score: {value}")
        except Exception as e:
            app.logger.debug(f"Failed to query node {node}: {e}")
            value = float("inf")

        if value < best_score:
            best_score = value
            best_node = node

    app.logger.debug(f"Best node selected: {best_node} with score: {best_score}")
    return best_node
