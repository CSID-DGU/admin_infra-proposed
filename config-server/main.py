from flask import Flask, request, jsonify, Blueprint, g
from uuid import uuid4
import fcntl
import re
import time
from typing import List, Optional
from kubernetes import client, watch
import pymysql
from redis.exceptions import RedisError
import os
import requests
import urllib3
import logging, sys

from flasgger import Swagger

from dotenv import load_dotenv
load_dotenv()

_CLUSTER_ID_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def _resolve_cluster_id(env=None):
    """배포 대상 클러스터를 식별한다. 묵시적 FARM 기본값은 두 릴리스를 섞을 수 있어 허용하지 않는다."""
    env = os.environ if env is None else env
    configured_id = (env.get("CLUSTER_ID") or "").strip()
    if not configured_id:
        raise SystemExit("CLUSTER_ID is required")
    if not _CLUSTER_ID_PATTERN.fullmatch(configured_id):
        raise SystemExit(f"CLUSTER_ID must be a lowercase DNS label, got {configured_id!r}")
    if configured_id not in ("farm", "lab"):
        raise SystemExit(f"CLUSTER_ID must be farm or lab, got {configured_id!r}")
    # Helm value와 Kubernetes label은 farm/lab 소문자로 유지한다. Admin BE의
    # ResourceGroup.serverName 및 내부 API 계약은 FARM/LAB 대문자를 정본으로 쓰므로,
    # 프로세스가 헤더와 JSON에 노출하는 런타임 식별자만 여기서 정규화한다.
    return configured_id.upper()


def _env_with_farm_fallback(name: str, legacy_name: str, default: str = "") -> str:
    """새 INFRA_* 이름을 우선하고 FARM 런타임에서만 기존 FARM_* 이름을 읽는다."""
    value = os.getenv(name)
    if value:
        return value
    if CLUSTER_ID == "FARM":
        return os.getenv(legacy_name, default)
    return default


CLUSTER_ID = _resolve_cluster_id()

_PLACEMENT_NODE_PATTERN = re.compile(
    r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$"
)
def _resolve_excluded_placement_nodes(env=None, cluster_id=None):
    """새 Pod를 놓을 수 없는 노드를 기동 시점에 고정한다.

    노드 이름은 비밀값이 아니므로 Helm의 ``phase7b.excludedNodes``가 유일한 정본이다.
    저장공간·Docker 정리가 끝난 노드를 다시 편입할 때 코드를 되돌리지 않고 관련 Helm values만 바꿀 수 있다.
    중복과 잘못된 이름은 설정 오타로 보고 기동 전에 거절한다.
    """
    env = os.environ if env is None else env
    # cluster_id 인자는 설정 parser 단위 테스트와 호출 계약을 명시하는 데 쓴다. 실제 제외 목록은
    # cluster별 Helm release가 주입하므로 여기서 특정 LAB 노드를 코드에 하드코딩하지 않는다.
    cluster_id = CLUSTER_ID if cluster_id is None else str(cluster_id).strip().upper()
    if cluster_id not in {"FARM", "LAB"}:
        raise SystemExit(f"unsupported cluster_id for placement exclusions: {cluster_id!r}")
    raw = env.get("EXCLUDED_PLACEMENT_NODES", "")
    values = [value.strip().lower() for value in raw.split(",") if value.strip()]
    if len(values) != len(set(values)):
        raise SystemExit("EXCLUDED_PLACEMENT_NODES contains duplicate node names")
    invalid = [value for value in values if not _PLACEMENT_NODE_PATTERN.fullmatch(value)]
    if invalid:
        raise SystemExit(f"EXCLUDED_PLACEMENT_NODES contains invalid node names: {invalid!r}")
    return frozenset(values)


EXCLUDED_PLACEMENT_NODES = _resolve_excluded_placement_nodes()


def normalize_placement_node(node_name):
    node_name = str(node_name or "").strip().lower()
    return node_name if node_name and _PLACEMENT_NODE_PATTERN.fullmatch(node_name) else None


def is_placement_node_allowed(node_name):
    node_name = normalize_placement_node(node_name)
    return node_name is not None and node_name not in EXCLUDED_PLACEMENT_NODES


def require_placement_node(node_name):
    node_name = normalize_placement_node(node_name)
    if node_name is None:
        raise ValueError(f"invalid kubernetes placement node: {node_name!r}")
    if node_name in EXCLUDED_PLACEMENT_NODES:
        raise ValueError(f"kubernetes placement node is excluded: {node_name}")
    return node_name

import base64
import hmac
import json
import subprocess
from datetime import datetime

from error import infra_error, k8s_error_fields
from request_models import (validate_body, check_values, swagger_definitions, ProvisionRequest, RevokeRequest,
                            DeletePodRequest, MigrateRequest, GroupJobRequest,
                            PasswordChangeRequest, PasswordTransactionRequest, HomeDeleteRequest, PortChangeRequest, AccessChangeRequest,
                            SHA512_CRYPT_RE)
from adapters.pod_status import (
    set_pod_creation_status, get_pod_creation_status,
    save_job_input, load_job_input, mark_job_running, mark_job_done, delete_job_input,
    save_job_result, load_job_result,
)
from adapters.operation_log import (Action, Phase, log_operation, current_job_id,
                                    current_attempt, write_failure_count)

from adapters import job_control
from adapters import node_image
from adapters.job_control import LeaseLost
from lifecycle_steps import verify

from utils import (
    get_db_connection, get_log_db_connection, is_pod_ready, get_pod_failure_reason, get_pod_progress_stage, summarize_pod_start_events,
    get_existing_pod, generate_pod_name, delete_pod_util,
    LockedFile, ledger_lock, get_node_gpu_score,
    read_issued_id_max, record_issued_id,
    ensure_etc_layout, ensure_sudoers_file, replace_file_atomically,
    ssh_host_key_check_disabled,
    read_passwd_lines, write_passwd_lines,
    read_group_lines, write_group_lines,
    read_shadow_lines, write_shadow_lines,
    parse_passwd_line, format_passwd_entry,
    parse_group_line, format_group_entry,
    parse_shadow_line, format_shadow_entry,
    create_user_home_directory,
    user_home_owner_uid,
    home_root_is_reachable,
    other_homes_owned_by,
    delete_user_home_directory,
    user_home_size_bytes,
    HomeOwnerMismatch,
    sync_running_pod_groups,
    remove_running_pod_groups,
    sync_running_pod_password,
    update_account_secrets,
    select_best_node_from_prometheus,
    node_memory_room,
    list_node_gpus,
    normalize_gpu_model,
    resolve_k8s_node_name,
    resolve_home_mount_root,
    resolve_kubernetes_client as _resolve_kubernetes_client,
    load_k8s,
    load_user_image,
    commit_and_save_user_image,
    create_nodeport_services,
    delete_nodeport_services,
    nas_shared_gids_for_users,
)

KUBERNETES_CLIENT_MODE, KUBECONFIG_PATH = _resolve_kubernetes_client()
KUBERNETES_CLIENT_VALIDATE_AT_STARTUP = (
    os.getenv("KUBERNETES_CLIENT_VALIDATE_AT_STARTUP", "").strip().lower() == "true"
)

app = Flask(__name__)

# 로그 설정 — Flask가 app.logger에 붙여 둔 기본 출력(stderr)을 떼고 하나만 쓴다. 둘 다 두면 모든 로그가 두 줄씩 찍힌다.
from flask.logging import default_handler  # noqa: E402
app.logger.removeHandler(default_handler)
handler = logging.StreamHandler(sys.stdout)
handler.setLevel(logging.DEBUG)


class _ClusterLogFilter(logging.Filter):
    def filter(self, record):
        record.cluster_id = CLUSTER_ID
        return True


handler.addFilter(_ClusterLogFilter())
formatter = logging.Formatter("[%(asctime)s] %(levelname)s cluster=%(cluster_id)s in %(module)s: %(message)s")
handler.setFormatter(formatter)
app.logger.addHandler(handler)
app.logger.setLevel(logging.DEBUG)


# ---- Global app configuration ----
BASE_ETC_DIR = "/kube_share"

# 같은 코드를 다른 네임스페이스에 한 벌 더 띄울 때(제안 시스템 실험 스택 등) 운영과 겹치면 안
# 되는 값들. 기본값은 운영의 현재 동작과 같다.
# admin_be 주소 — Pod 생성 시 사용자 설정 조회(WAS)와 내부 알림 중계가 모두 여기로 간다.
ADMIN_BE_INTERNAL_URL = os.getenv("ADMIN_BE_INTERNAL_URL", "http://admin-prod.default").rstrip("/")
# UID/GID 대역 — AD uidNumber와 NAS 홈 소유권은 스택이 달라도 공유되므로 대역이 겹치면 안 된다.
UID_MIN = int(os.getenv("UID_MIN", "20000"))
UID_MAX = int(os.getenv("UID_MAX", "0")) or None
# 공용(팀) 그룹 gid 대역 — 개인 그룹은 gid=uid라 uid 대역을 쓴다. 두 할당기가 같은 대역을 나눠
# 쓰면 공용 그룹이 다음 uid 번호를 선점해 그 계정의 primary 그룹이 남의 팀 그룹이 된다(#148).
# 대역을 떼면 충돌이 구조적으로 생기지 않는다. AD·NAS를 스택끼리 공유하므로 여기도 스택별로 나눈다.
SHARED_GID_MIN = int(os.getenv("SHARED_GID_MIN", "70000"))
SHARED_GID_MAX = int(os.getenv("SHARED_GID_MAX", "0")) or None
# 사용자 Pod NodePort 대역 — 클러스터 전체에서 공유되므로 스택끼리 같은 순간 같은 포트를 고르지 않게 나눈다.
NODEPORT_MIN = int(os.getenv("NODEPORT_MIN", "30000"))
NODEPORT_MAX = int(os.getenv("NODEPORT_MAX", "32767"))
# 대역 안이지만 사용자 Pod에 주지 않는 포트(쉼표 구분). LAB은 공인 9000번대를 노드로 그대로 넘기므로 노드가 이미 쓰는
# 9099·9100·9400처럼 호스트·모니터링 포트와 같은 번호를 피한다.
NODEPORT_RESERVED = frozenset(int(p) for p in os.getenv("NODEPORT_RESERVED", "").replace(" ", "").split(",") if p)
# Pod마다 SSH·Jupyter·신청 포트 외에 더 여는 여유 포트 수. 여유 포트는 컨테이너 안 번호가 외부 번호와 같아서
# 사용자가 안에서 그 번호로 서비스를 열면 그대로 밖에서 닿는다. 안내 메일에는 적지 않는다(usage_purpose "spare").
SPARE_PORTS_PER_POD = int(os.getenv("SPARE_PORTS_PER_POD", "0"))
# 노드별 대역 "lab1=9000-9099,lab2=9100-9199". LAB 방화벽은 공인 포트를 노드마다 100개씩 그 노드로 넘기므로
# Pod가 놓인 노드의 대역에서 주어야 그 노드만 살아 있으면 접속된다. 적지 않은 노드는 NODEPORT_MIN~MAX를 쓴다.


def _parse_nodeport_ranges(raw):
    ranges = {}
    for item in (raw or "").replace(" ", "").split(","):
        if not item:
            continue
        node, span = item.split("=", 1)
        lo, hi = (int(x) for x in span.split("-", 1))
        if lo > hi:
            raise ValueError(f"NODEPORT_NODE_RANGES: {item} has min > max")
        ranges[node.lower()] = (lo, hi)
    return ranges


NODEPORT_NODE_RANGES = _parse_nodeport_ranges(os.getenv("NODEPORT_NODE_RANGES", ""))


def nodeport_range_for(node_name):
    return NODEPORT_NODE_RANGES.get((node_name or "").lower(), (NODEPORT_MIN, NODEPORT_MAX))
SPARE_PORT_PURPOSE = "spare"
# 실행 방식(baseline | noprobe | full). 세 방식은 같은 제어기·같은 단계 함수를 쓰고 이 값 하나로만 갈린다.
# baseline: 재시도·결과 확인·이어하기 없이 운영과 같은 뒷정리 후 종료 / noprobe: 복구 기능 /
# full: noprobe + 실제 접근 시험. 이름은 RUN_MODE 가 정본이고 VERIFY_MODE 는 기존 배포 호환용 별칭이다.
# 허용 밖의 값(대문자 FULL, 오타)이 조용히 다른 방식으로 돌면 비교 결과가 틀어지므로 기동 시점에 즉시 죽는다.
_ALLOWED_RUN_MODES = ("baseline", "noprobe", "full")


def _resolve_run_mode(env=None):
    env = os.environ if env is None else env
    mode = env.get("RUN_MODE") or env.get("VERIFY_MODE") or "noprobe"
    if mode not in _ALLOWED_RUN_MODES:
        raise SystemExit(f"RUN_MODE must be one of {_ALLOWED_RUN_MODES}, got {mode!r}")
    return mode


VERIFY_MODE = _resolve_run_mode()


def _resolve_api_read_only(env=None):
    """API 쓰기 차단은 명시적인 true/false만 받는다.

    오타를 false로 접으면 LAB 부트스트랩 배포가 쓰기 API를 열 수 있으므로 프로세스를
    시작하지 않는다. 값이 없을 때 false인 것은 기존 FARM 런타임 호환을 위한 기본값이다.
    """
    env = os.environ if env is None else env
    raw = (env.get("CONFIG_API_READ_ONLY") or "false").strip().lower()
    if raw not in ("true", "false"):
        raise SystemExit(f"CONFIG_API_READ_ONLY must be true or false, got {raw!r}")
    return raw == "true"


API_READ_ONLY = _resolve_api_read_only()


def _resolve_api_maintenance(env=None):
    """FARM controlled deployment의 임시 쓰기 차단도 엄격한 boolean만 받는다."""
    env = os.environ if env is None else env
    raw = (env.get("CONFIG_API_MAINTENANCE") or "false").strip().lower()
    if raw not in ("true", "false"):
        raise SystemExit(f"CONFIG_API_MAINTENANCE must be true or false, got {raw!r}")
    return raw == "true"


API_MAINTENANCE = _resolve_api_maintenance()


def _resolve_api_canary_only(env=None):
    """Phase 7-B에서 명시적인 canary header 하나만 쓰기를 열도록 한다."""
    env = os.environ if env is None else env
    raw = (env.get("CONFIG_API_CANARY_ONLY") or "false").strip().lower()
    if raw not in ("true", "false"):
        raise SystemExit(f"CONFIG_API_CANARY_ONLY must be true or false, got {raw!r}")
    enabled = raw == "true"
    token = env.get("CONFIG_API_CANARY_TOKEN", "")
    if enabled and not token:
        raise SystemExit("CONFIG_API_CANARY_TOKEN is required when CONFIG_API_CANARY_ONLY=true")
    return enabled


API_CANARY_ONLY = _resolve_api_canary_only()
API_CANARY_TOKEN = os.getenv("CONFIG_API_CANARY_TOKEN", "")
# 실험 스택은 AD·Kerberos, NAS 홈, farm keytab을 운영과 같이 쓰고 이것들은 이름으로 식별된다.
# 접두어를 주면 그 접두어로 시작하지 않는 이름은 받지 않아, 운영 계정을 덮어쓰거나 지우지 못하게 한다.
# 비워 두면(운영) 제한 없음.
ACCOUNT_PREFIX = os.getenv("ACCOUNT_PREFIX", "")


# 내부 API 토큰. config-server에는 사용자 인증이 없으므로 admin_be만 부르도록 공유 토큰을 요구한다.
# 상태 확인(kubelet probe)만 토큰 없이 연다. 진행 상황 조회는 admin_be가 토큰을 붙여 부르고, API 문서는
# 경로와 요청 형식이 그대로 드러나므로 토큰을 가진 쪽에만 보여 준다(Service가 NodePort라 노드 밖에서도 닿는다).
# 토큰이 비어 있으면 나머지 요청을 모두 거절한다. Secret이 빠진 채 배포되면 계정·Pod API가 통째로
# 열리던 것을 막기 위해서다. 로컬 개발에서만 CONFIG_API_AUTH_DISABLED=true로 검사를 끈다.
API_TOKEN = os.getenv("CONFIG_API_TOKEN", "")
API_AUTH_DISABLED = os.getenv("CONFIG_API_AUTH_DISABLED", "").lower() == "true"
if not API_TOKEN and not API_AUTH_DISABLED:
    app.logger.error("[AUTH] CONFIG_API_TOKEN이 비어 있어 공개 경로 외 요청을 모두 거절합니다")
_TOKEN_FREE_GET = re.compile(r"^/health$")


def admin_be_headers():
    """admin_be의 내부 전용 API(/api/requests/config/**, /api/internal/**)도 같은 토큰으로 호출자를 확인한다."""
    headers = {"X-Cluster-Id": CLUSTER_ID}
    if API_TOKEN:
        headers["X-Internal-Token"] = API_TOKEN
    return headers


@app.before_request
def _require_api_token():
    if API_AUTH_DISABLED:
        return None
    if request.method == "GET" and _TOKEN_FREE_GET.match(request.path):
        return None
    if not API_TOKEN:
        app.logger.error(f"[AUTH] 내부 API 토큰 미설정으로 거절: {request.method} {request.path}")
        return jsonify(infra_error("AUTHENTICATE", "API_TOKEN_NOT_CONFIGURED", "서버에 내부 API 토큰이 설정되지 않았습니다")), 503
    # 헤더 값과 토큰을 바이트로 맞춰 비교한다. 문자열끼리 비교하면 헤더에 비ASCII 문자가 섞였을 때
    # 예외가 나서 401 대신 500이 나갔다 — 바깥에서 쉽게 유발할 수 있는 경로다.
    sent = request.headers.get("X-Internal-Token", "").encode("utf-8", "surrogateescape")
    if not hmac.compare_digest(sent, API_TOKEN.encode("utf-8")):
        app.logger.warning(f"[AUTH] 내부 API 토큰 없음 또는 불일치: {request.method} {request.path}")
        return jsonify(infra_error("AUTHENTICATE", "UNAUTHORIZED", "내부 API 토큰이 없거나 틀립니다")), 401
    sent_cluster = request.headers.get("X-Cluster-Id", "")
    if sent_cluster != CLUSTER_ID:
        app.logger.warning("[AUTH] 클러스터 식별자 불일치: expected=%s actual=%r path=%s",
                           CLUSTER_ID, sent_cluster, request.path)
        return jsonify(infra_error(
            "AUTHENTICATE", "CLUSTER_ID_MISMATCH",
            f"요청 대상 클러스터 식별자가 {CLUSTER_ID!r}와 일치하지 않습니다")), 409
    return None


@app.before_request
def _reject_mutating_request_in_read_only_mode():
    """LAB API 부트스트랩 동안 HTTP 쓰기 진입점을 구조적으로 닫는다.

    인증 검사 뒤에 등록해 인증되지 않은 호출자에게 운영 모드를 먼저 노출하지 않는다.
    GET/HEAD/OPTIONS는 health, 작업 상태 및 API 문서 조회를 위해 유지한다.
    """
    if not API_READ_ONLY or request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return None
    app.logger.warning("[READ_ONLY] 쓰기 요청 거절: cluster=%s method=%s path=%s",
                       CLUSTER_ID, request.method, request.path)
    response = jsonify(infra_error(
        "CHECK_API_MODE", "CONFIG_API_READ_ONLY",
        "이 Config Server는 읽기 전용 부트스트랩 모드입니다",
    ))
    response.status_code = 403
    response.headers["X-Config-Read-Only"] = "true"
    return response


@app.before_request
def _reject_mutating_request_in_maintenance_mode():
    """FARM chart/image 검증 중 새 작업이 들어와 rollback과 충돌하지 않게 한다."""
    if not API_MAINTENANCE or request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return None
    app.logger.warning("[MAINTENANCE] 쓰기 요청 거절: cluster=%s method=%s path=%s",
                       CLUSTER_ID, request.method, request.path)
    response = jsonify(infra_error(
        "CHECK_API_MODE", "CONFIG_API_MAINTENANCE",
        "이 Config Server는 배포 검증을 위한 maintenance 모드입니다",
    ))
    response.status_code = 503
    response.headers["Retry-After"] = "30"
    response.headers["X-Config-Maintenance"] = "true"
    return response


@app.before_request
def _require_phase7b_canary_token_for_mutations():
    """Canary revision에서는 일반 Admin BE 토큰만으로 쓰기를 열지 않는다.

    활성화 workflow가 가진 별도 일회성 Secret header가 일치하는 요청만 통과시켜,
    canary 검증 중 기존 Admin BE가 LAB 쓰기를 조기에 시작하지 못하게 한다.
    """
    if not API_CANARY_ONLY or request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return None
    sent = request.headers.get("X-Activation-Canary-Token", "").encode(
        "utf-8", "surrogateescape"
    )
    if not hmac.compare_digest(sent, API_CANARY_TOKEN.encode("utf-8")):
        app.logger.warning("[CANARY_ONLY] canary header 없음 또는 불일치: path=%s", request.path)
        response = jsonify(infra_error(
            "CHECK_API_MODE", "CONFIG_API_CANARY_ONLY",
            "Phase 7-B canary 검증 요청만 허용됩니다",
        ))
        response.status_code = 403
        response.headers["X-Config-Canary-Only"] = "true"
        return response
    return None


@app.before_request
def _enforce_account_prefix():
    if not ACCOUNT_PREFIX or request.method not in ("POST", "PUT", "DELETE"):
        return None
    names = []
    if request.view_args and "username" in request.view_args:
        names.append(request.view_args["username"])
    body = request.get_json(silent=True)
    if isinstance(body, dict):
        if request.path in ("/operations/migrate", "/operations/provision", "/operations/provision/existing-home", "/operations/revoke",
                            "/operations/password", "/operations/home", "/operations/port",
                            "/operations/access"):
            names.append(body.get("username"))
        if request.path == "/operations/group":
            names.append(body.get("username"))
            members = body.get("members")
            names.extend(members if isinstance(members, list) else [])
        if request.path == "/operations/revoke" and str(body.get("pod_name") or "").startswith("ailab-"):
            names.append(_pod_username(body["pod_name"]))
    bad = [n for n in names if n is not None and not str(n).startswith(ACCOUNT_PREFIX)]
    if bad:
        app.logger.warning(f"[PREFIX] 접두어 없는 계정 거절: {bad} ({request.method} {request.path})")
        return jsonify(infra_error("CHECK_ACCOUNT_PREFIX", "ACCOUNT_PREFIX_MISMATCH",
                                   f"이 환경은 '{ACCOUNT_PREFIX}'로 시작하는 계정만 다룹니다")), 403
    return None
app.config.from_mapping({
    "CLUSTER_ID": CLUSTER_ID,
    "EXCLUDED_PLACEMENT_NODES": EXCLUDED_PLACEMENT_NODES,
    # Namespace
    # 사용자 Pod·Service·keytab 시크릿을 만들고 지우는 네임스페이스. 차트가 config.namespace를 넣어 준다.
    "NAMESPACE": os.getenv("NAMESPACE", "ailab-infra"),

    # External endpoints & timeouts
    "PROM_URL": os.getenv("PROMETHEUS_URL", "http://monitoring-kube-prometheus-prometheus.monitoring:9090"),
    "WAS_URL_TEMPLATE": ADMIN_BE_INTERNAL_URL + "/api/requests/config/{username}",
    "HTTP_TIMEOUT_SEC": 3.0,
    # 타임아웃 체인은 안쪽 레이어가 바깥쪽보다 항상 짧아야 한다 (그래야 바깥쪽이
    # 포기하기 전에 안쪽이 먼저 정상적으로 응답을 만들 기회를 가진다):
    #   config-server(여기, 500s) < admin_be podWebClient(550s)
    #     < nginx/ingress-nginx(570s) < 프론트(600s, "10분"으로 표시)
    # 여기서 max_wait를 다 채운 뒤에도 실패 정리(Pod 삭제/nodeport 해제/krb5 정리)
    # 시간이 추가로 필요해서, admin_be와의 버퍼(50s)를 남겨둔다.
    "POD_READY_MAX_WAIT_SEC": 500,

    # Default resources
    "DEFAULT_CPU_REQUEST": "1000m",
    "DEFAULT_MEM_REQUEST": "1024Mi",
    "DEFAULT_CPU_LIMIT":  "1000m",
    "DEFAULT_MEM_LIMIT":  "1024Mi",
    # ephemeral-storage request가 없으면(예전 상태) kubelet이 노드 디스크 압박 시 그 Pod의
    # 실제 사용량과 무관하게 "request 대비 초과 사용"으로 잡아 무조건 축출 1순위로 삼는다 —
    # 노드가 꽉 찬 진짜 원인(오래된 이미지 등)과 무관한 Pod가 대신 죽는 문제가 있었다.
    # request를 걸어두면 그만큼은 이 Pod 몫으로 확보되고, 축출 판단도 실제 사용량 기준으로
    # 공평해진다. limit은 한 Pod가 노드 디스크를 독점하지 못하게 막는 안전장치다.
    "DEFAULT_EPHEMERAL_STORAGE_REQUEST": "5Gi",
    "DEFAULT_EPHEMERAL_STORAGE_LIMIT": "50Gi",
    # 사용자 컨테이너에 붙일 우선순위 등급. 노드 디스크가 쪼들릴 때 축출 순서를 뒤로 미룬다.
    # 설치 스크립트가 같은 이름으로 만든다. 등급이 없는 클러스터에서는 비워 두면 붙이지 않는다.
    "POD_PRIORITY_CLASS": os.getenv("POD_PRIORITY_CLASS", "ailab-user-workload"),

    # 노드 로컬 이미지(adapters/node_image.py) — 같은 노드에서 Pod를 다시 만들 때 컨테이너 변경분을 굽는다.
    # 도우미 Pod는 config-server와 같은 이미지를 쓴다(차트가 넣어 준다). 비어 있으면 굽기를 요청한 작업은 실패한다.
    "IMAGE_HELPER_IMAGE": os.getenv("IMAGE_HELPER_IMAGE", ""),
    "CONTAINERD_SOCKET": os.getenv("CONTAINERD_SOCKET", "/run/containerd/containerd.sock"),
    # 변경분 굽기 제한. 홈 밖 디스크 한도(DEFAULT_EPHEMERAL_STORAGE_LIMIT 50Gi)를 다 채운 쓰기 계층도 구울 수 있게
    # 잡는다 — 28G가 15분 남짓 걸렸다(2026-12-13 LAB duong). 이 값을 바꾸면 웹 화면의 재시작 대기(admin_fe
    # migrationResult.js, 35분)와 admin_be의 MIGRATING 멈춤 판정(scheduler.migrating-stale-threshold-minutes, 40분)도
    # 그보다 길게 맞춘다.
    "IMAGE_HELPER_TIMEOUT_SEC": int(os.getenv("IMAGE_HELPER_TIMEOUT_SEC", "1800")),
    "IMAGE_FREEZE_WAIT_SEC": int(os.getenv("IMAGE_FREEZE_WAIT_SEC", "60")),
    # 구운 변경분의 누적 상한(압축 기준). 구우면 컨테이너의 임시 저장 사용량이 이미지로 옮겨 가 한도가
    # 0부터 다시 시작하므로, 상한이 없으면 재생성을 반복해 DEFAULT_EPHEMERAL_STORAGE_LIMIT을 넘겨 쌓을 수 있다.
    "USER_IMAGE_MAX_ADDED_BYTES": int(os.getenv("USER_IMAGE_MAX_ADDED_BYTES", str(50 * 1024 ** 3))),

    # NFS
    "NFS_USER_SHARE_PATH": os.getenv("NFS_USER_SHARE_PATH", "/volume1/share/user"),

    # Kerberos (비어있으면 비활성)
    "KRB5_REALM":           os.getenv("KRB5_REALM", ""),

    # 클러스터 노드 keytab/timer 자동 배포용 SSH. FARM_*는 기존 배포 호환용 fallback이다.
    "INFRA_SSH_USER": _env_with_farm_fallback("INFRA_SSH_USER", "FARM_SSH_USER"),
    "INFRA_SSH_KEY_PATH": _env_with_farm_fallback("INFRA_SSH_KEY_PATH", "FARM_SSH_KEY_PATH"),
    "INFRA_SSH_COMMAND_PROFILE": os.getenv("INFRA_SSH_COMMAND_PROFILE", "").strip(),
    "INFRA_NODES": json.loads(_env_with_farm_fallback("INFRA_NODES_JSON", "FARM_NODES_JSON", "[]")),

    # AD 계정 생성/삭제용 SSH. DC는 클러스터별 values가 독립적으로 지정한다.
    "INFRA_AD_SSH_USER": _env_with_farm_fallback("INFRA_AD_SSH_USER", "FARM_AD_SSH_USER"),
    "INFRA_AD_SSH_KEY_PATH": _env_with_farm_fallback("INFRA_AD_SSH_KEY_PATH", "FARM_AD_SSH_KEY_PATH"),
    "INFRA_AD_SSH_COMMAND_PROFILE": os.getenv("INFRA_AD_SSH_COMMAND_PROFILE", "").strip(),
    "INFRA_AD_DC_NODES": json.loads(_env_with_farm_fallback(
        "INFRA_AD_DC_NODES_JSON", "FARM_AD_DC_NODES_JSON", "[]")),

    # GPU 유실 점검(check_gpu_pods.py)이 admin_be 내부 API(/api/internal/slack/notify)로
    # 보낼 때 지정할 Slack webhook URL. 비어있으면 알림을 스킵하고 로그만 남긴다.
    "INFRA_SLACK_WEBHOOK_URL": os.getenv("INFRA_SLACK_WEBHOOK_URL", ""),
    "ADMIN_BE_INTERNAL_URL":   ADMIN_BE_INTERNAL_URL,

    # image store
    "IMAGE_STORE_DIR": "/image-store/images",

    "NVIDIA_AUX_DEVICES": [
        "nvidiactl", "nvidia-uvm", "nvidia-uvm-tools", "nvidia-modeset"
    ],
    "BASE_ETC_DIR": BASE_ETC_DIR,
    "SUDO_ALLOWED_COMMANDS": [
        cmd.strip() for cmd in os.getenv("SUDO_ALLOWED_COMMANDS", "").split(",") if cmd.strip()
    ],
    "PASSWD_PATH": BASE_ETC_DIR + "/passwd",
    "GROUP_PATH": BASE_ETC_DIR + "/group",
    "SHADOW_PATH": BASE_ETC_DIR + "/shadow",
    "SUDOERS_DIR": BASE_ETC_DIR + "/sudoers.d",
    "BASH_LOGOUT_PATH": BASE_ETC_DIR + "/bash.bash_logout",
    "BASHRC_PATH": BASE_ETC_DIR + "/bashrc",
    "ISSUED_ID_MAX_PATH": BASE_ETC_DIR + "/issued_id_max.json",
})

# 기존 시험·운영 확장 코드가 읽는 키도 같은 객체를 가리키게 유지한다. 새 코드는 INFRA_*를 사용한다.
app.config.update({
    "FARM_SSH_USER": app.config["INFRA_SSH_USER"],
    "FARM_SSH_KEY_PATH": app.config["INFRA_SSH_KEY_PATH"],
    "FARM_NODES": app.config["INFRA_NODES"],
    "FARM_AD_SSH_USER": app.config["INFRA_AD_SSH_USER"],
    "FARM_AD_SSH_KEY_PATH": app.config["INFRA_AD_SSH_KEY_PATH"],
    "FARM_AD_DC_NODES": app.config["INFRA_AD_DC_NODES"],
})
app.logger.info("[CONFIG] config-server identity initialized: cluster_id=%s namespace=%s",
                CLUSTER_ID, app.config["NAMESPACE"])


def _infra_setting(name: str):
    """새 INFRA_* 설정을 읽되 FARM 런타임에서만 기존 FARM_* 키를 호환용으로 사용한다."""
    value = app.config.get(f"INFRA_{name}")
    if value not in (None, "", []):
        return value
    if CLUSTER_ID == "FARM":
        return app.config.get(f"FARM_{name}")
    return None


def _infra_nodes() -> list:
    return _infra_setting("NODES") or []


_REMOTE_COMMAND_PROFILE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


def _profiled_remote_command(profile_name: str, remote_command: str) -> str:
    """forced-command helper가 LAB/FARM 요청 계약을 혼동하지 않게 profile을 앞에 붙인다.

    기존 FARM은 profile이 비어 있어 wire format이 바뀌지 않는다. LAB은 chart가 세 개의
    전용 profile을 강제하고, 런타임에서도 임의의 셸 fragment가 profile 자리에 오지 못하게
    DNS-label 형태만 허용한다.
    """
    profile = (_infra_setting(profile_name) or "").strip()
    if not profile:
        return remote_command
    if not _REMOTE_COMMAND_PROFILE_RE.fullmatch(profile):
        raise RuntimeError(f"invalid remote command profile for INFRA_{profile_name}")
    return f"{profile} {remote_command}"


@app.route("/health", methods=["GET"])
def health():
    """
    서버 상태 확인 API

    ---
    tags:
    - System

    summary: 서버 상태 확인

    responses:

      200:
        description: 서버 정상. run_mode 는 실행 중인 조건.
        schema:
          type: object
          example: {"status": "OK", "run_mode": "noprobe", "cluster_id": "FARM"}
    """
    # 이 응답은 준비 상태 점검(5초)이 읽는다. 그래서 이 프로세스가 요청을 받을 수 있는지만 답하고
    # 바깥 자원은 건드리지 않는다. 예전에는 작업 이력 기록 실패 건수를 Redis에서 함께 읽었는데,
    # Redis가 사라지자 그 조회가 17초씩 걸려 준비 상태 점검이 계속 실패했고, 설치가 대기 한도
    # 10분을 채우고 중단됐다. 부가 정보는 /health/details 로 옮겼다.
    return jsonify(status="OK", run_mode=VERIFY_MODE, cluster_id=CLUSTER_ID,
                   read_only=API_READ_ONLY, maintenance=API_MAINTENANCE,
                   canary_only=API_CANARY_ONLY), 200


@app.route("/health/details", methods=["GET"])
def health_details():
    """
    서버 상태 + 운영 참고 값

    ---
    tags:
    - System

    summary: 서버 상태와 작업 이력 기록 실패 누적 건수

    responses:

      200:
        description: oplog_write_failures 는 작업 이력 기록 실패 누적 건수
          (조회 불능이면 null — 0 과 구분).
        schema:
          type: object
          example: {"status": "OK", "run_mode": "noprobe", "cluster_id": "FARM", "oplog_write_failures": 0}
    """
    # 부가 저장소를 조회하므로 저장소가 멈추면 이 경로도 함께 느려진다. 준비 상태 점검에는 쓰지 않는다.
    return jsonify(status="OK", run_mode=VERIFY_MODE, cluster_id=CLUSTER_ID,
                   read_only=API_READ_ONLY, maintenance=API_MAINTENANCE,
                   canary_only=API_CANARY_ONLY,
                   oplog_write_failures=write_failure_count()), 200

def wait_for_pod_deleted(v1, pod_name, namespace, timeout_sec=60):
    """
    delete_namespaced_pod() 이후 실제 파드 삭제 완료를 watch 이벤트로 확인한다.
    """
    w = watch.Watch()
    field_selector = f"metadata.name={pod_name}"
    try:
        for event in w.stream(
            v1.list_namespaced_pod,
            namespace=namespace,
            field_selector=field_selector,
            timeout_seconds=timeout_sec,
        ):
            if event.get("type") == "DELETED":
                return True
        return False
    finally:
        w.stop()


class PodSpecBuildError(Exception):
    def __init__(self, message, progress=None):
        super().__init__(message)
        self.progress = progress or {}

# ////////////////////// 단계 실행 (v2.0) //////////////////////
# 생성·회수 흐름을 단계 함수로 나눈다. 제어기(controller.py)가 작업마다 단계 함수를 차례로 부른다.
# 남아 있는 동기 경로(/delete-pod)도 같은 단계 함수를 요청 안에서 끝까지 실행한다.

def node_image_settings():
    return node_image.HelperSettings(
        namespace=app.config["NAMESPACE"], image=app.config["IMAGE_HELPER_IMAGE"],
        socket=app.config["CONTAINERD_SOCKET"], timeout_sec=app.config["IMAGE_HELPER_TIMEOUT_SEC"],
        freeze_wait_sec=app.config["IMAGE_FREEZE_WAIT_SEC"])


def remove_node_image_quietly(node, ref):
    """구운 이미지를 지운다. 남아도 노드의 이미지 자동 정리가 치우므로, 지우지 못해도 작업 결과는 바꾸지 않는다."""
    try:
        node_image.remove(node_image_settings(), node, ref)
    except Exception:
        app.logger.warning(f"[IMAGE] 이미지 삭제 실패 — 노드 자동 정리에 맡김: node={node} ref={ref}", exc_info=True)


class StepFailed(Exception):
    """단계가 실패로 끝남. body·status는 동기 엔드포인트가 그대로 돌려주는 응답이다."""

    def __init__(self, body, status, cause=None, retry=True, restart_from=None):
        super().__init__(body.get("error") if isinstance(body, dict) else str(body))
        self.body = body
        self.status = status
        # 요청은 나갔지만 응답을 못 받아 실제로 실행됐는지 알 수 없는 실패인지(UNKNOWN)
        self.unknown = _is_unknown_result(cause)
        # 다시 해 봐야 같은 결과인 실패. 단계가 자기 자원을 이미 정리했다면 재시도는 그 자원을
        # 못 찾아 실패하고, 그 오류가 처음 원인을 덮어쓴다.
        self.retry = retry
        # 단계가 앞 단계의 자원까지 정리하고 실패했을 때, 다시 시작해야 할 단계 이름.
        # 같은 단계만 다시 돌리면 정리된 자원(계정·포트 배정)을 전제로 실행돼 기록이 어긋난다.
        self.restart_from = restart_from


def _is_unknown_result(e) -> bool:
    """요청은 나갔는데 응답을 못 받은 경우(read timeout, 원격 명령 timeout). 실제로 실행됐는지
    알 수 없으므로 FAIL과 구분해 UNKNOWN으로 기록한다. 연결 자체가 안 된 경우(connect timeout,
    연결 거부)는 요청이 나가지 않았으므로 FAIL이다. 감싼 예외는 __cause__를 따라가 확인한다."""
    depth = 0
    while e is not None and depth < 10:
        if isinstance(e, (requests.exceptions.ReadTimeout, subprocess.TimeoutExpired,
                          urllib3.exceptions.ReadTimeoutError)):
            return True
        e = e.reason if isinstance(e, urllib3.exceptions.MaxRetryError) else e.__cause__
        depth += 1
    return False


def _fail_phase(e):
    return Phase.UNKNOWN if _is_unknown_result(e) else Phase.FAIL


# ////////////////////// 포트 할당 //////////////////////

# reconcile 쓰로틀: 마지막 실행 시각(Unix timestamp). 앱 시작 시 0으로 초기화.
_last_reconcile_ts: float = 0.0
# 최소 실행 간격(초). k8s·DB 조회 부하를 줄이는 용도다. 프로세스마다 따로 세므로
# in-flight pod 보호 수단이 아니다(그건 아래 _NODEPORT_STALE_GRACE_SEC).
_RECONCILE_INTERVAL_SEC: int = 300
# 배정 행을 stale로 볼 최소 나이(초). 행 삽입 → Service 생성 사이에 Pod 준비 대기
# (POD_READY_MAX_WAIT_SEC=500)가 끼므로 그보다 넉넉히 길어야 한다.
_NODEPORT_STALE_GRACE_SEC: int = 900



    


# ---------- Pod 생성 단계 (v2.0) ----------
# 순서: 사용자 설정 조회 → Pod 이름·후보 노드 → 노드 선택 → Pod spec(NodePort 할당·keytab 배포)
#       → k8s Pod 생성 → Ready 대기 → Service 생성



@app.route("/requests/<request_id>/status", methods=["GET"])
def get_pod_status(request_id):
    """
    신청(request) 단위 Pod 생성 진행 상황 조회

    생성 작업은 이미지 pull 등으로 오래(최대 POD_READY_MAX_WAIT_SEC초) 걸릴 수 있어, 작업이 끝나기 전에
    진행 상황만 가볍게 조회하기 위한 엔드포인트. 한 사용자가 Pod를 여러 개 동시에 생성할 수 있어
    username이 아니라 request_id로 조회한다(생성 작업을 등록할 때 넘긴 request_id와 같은 값).

    stage는 다음 순서로 진행되며, 최종 상태는 ready 또는 failed다:
      - unknown            : 생성 이력 없음 (생성 작업을 등록한 적 없음)
      - started             : 요청 접수
      - selecting_node      : GPU 노드 선택 중 (Prometheus 스코어링)
      - building_pod_spec   : pod spec 생성 시작 (바로 아래 두 단계로 넘어가는 과도 상태)
      - allocating_nodeport : NodePort 할당 중
      - deploying_krb5      : farm 노드에 krb5 keytab 배포 중 (KRB5_REALM 설정 시에만 거침)
      - creating_pod        : k8s에 pod 생성 요청 중
      - pulling_image       : 이미지 다운로드 중 (보통 가장 오래 걸리는 단계. 진입 시 기본값이며,
                                    k8s 이벤트를 아직 못 받았을 때도 이 상태로 노출된다)
      - starting_container  : 이미지 준비 완료, 컨테이너 생성/시작 중
      - mount_retrying      : 볼륨 마운트 재시도 중 (아직 최종 실패는 아님)
      - creating_services   : NodePort Service 생성 중
      - ready               : 컨테이너 생성 완료 (성공, 최종 상태)
      - failed              : 실패 (최종 상태. message에는 "krb5 배포 실패" 같은 카테고리만 담기며,
                                    보안상 상세 예외/k8s 에러 원문은 노출하지 않는다 — 상세 원인은 서버 로그 참조)

    ---
    tags:
    - Pod

    summary: Pod 생성 진행 상황 조회

    parameters:
      - in: path
        name: request_id
        required: true
        type: string

    responses:
      200:
        description: 진행 상황 조회 성공
        schema:
          type: object
          properties:
            request_id:
              type: string
            stage:
              type: string
              enum:
                - unknown
                - started
                - selecting_node
                - building_pod_spec
                - allocating_nodeport
                - deploying_krb5
                - creating_pod
                - pulling_image
                - starting_container
                - mount_retrying
                - creating_services
                - ready
                - failed
            message:
              type: string
              description: 사람이 읽는 짧은 요약. failed 상태여도 상세 예외/에러 원문은 담지 않음
            updated_at:
              type: string
              description: ISO8601 UTC (unknown일 때는 없음)
      500:
        description: 서버 내부 오류
    """
    try:
        status = get_pod_creation_status(request_id)
    except Exception as e:
        app.logger.exception("[POD STATUS] lookup failed")
        return jsonify(infra_error(
            "GET_POD_STATUS",
            "POD_STATUS_LOOKUP_FAILED",
            str(e),
        )), 500

    if status is None:
        return jsonify({"request_id": request_id, "stage": "unknown", "message": "생성 이력 없음"}), 200

    return jsonify({"request_id": request_id, **status}), 200



# //////////////////////// Pod 삭제 //////////////////////

# ---------- Pod 회수 단계 (v2.0) ----------
# 순서: NodePort Service 삭제 → NodePort 반환 → k8s Pod 삭제 → 그 Pod 전용 NFS client 정리 → 그 노드의 keytab 정리



@app.route("/pods/<pod_name>", methods=["DELETE"])
def delete_pod(pod_name):
    """
    고아 Pod 삭제 API

    신청 기록이 없는 사용자 Pod를 지우고 딸린 자원을 정리한다. 신청이 있는 Pod는 회수 작업
    (POST /operations/revoke)으로 지운다.
    - NodePort Service
    - NodePort DB allocation
    - Kubernetes Pod
    ---
    tags:
    - Pod
    parameters:
      - {in: path, name: pod_name, required: true, type: string}
      - {in: query, name: request_id, required: false, type: string, description: 이 Pod를 만든 신청 번호}
    responses:
      200:
        description: 삭제됨(이미 없던 Pod는 already_absent)
      400:
        description: 잘못된 Pod 이름
      500:
        description: 삭제 실패
    """
    body, error = check_values(DeletePodRequest, {"pod_name": pod_name, "request_id": request.args.get("request_id")})
    if error is not None:
        return error
    pod_name = body.pod_name
    app.logger.info(f"[DELETE POD] request received - pod_name={pod_name}")
    rollback = _new_delete_rollback()

    try:
        username = _pod_username(pod_name)
        # admin_be는 이 Pod를 만든 신청 PK를 request_id로 보낸다. 대응하는 신청이 없는
        # 고아 Pod 정리처럼 값이 없는 호출은 이 삭제 호출 하나만을 묶는 임시 키로 기록한다.
        request_id = body.request_id or f"{username}-DELETE-{datetime.now().strftime('%Y%m%d%H%M%S%f')[:-3]}"

        app.logger.info(f"[DELETE POD] parsed username={username}")
        ctx = {"request_id": request_id, "username": username, "pod_name": pod_name, "rollback": rollback}
        try:
            for step in POD_DELETE_STEPS:
                step(ctx)
        except StepFailed as e:
            return jsonify(e.body), e.status

        if ctx.get("already_absent"):
            return jsonify({
                "status": "deleted",
                "pod_name": pod_name,
                "already_absent": True,
                "progress": rollback,
            }), 200

        return jsonify({
            "status": "deleted",
            "pod_name": pod_name,
            "progress": rollback,
        }), 200

    except Exception as e:
        app.logger.exception("[DELETE POD] deletion failed")
        return jsonify(infra_error(
            "DELETE_POD",
            "DELETE_POD_FAILED",
            str(e),
            rollback=rollback,
            pod_name=pod_name,
        )), 500


def _pod_username(pod_name: str) -> str:
    """ailab-<username>-<suffix> 형식의 Pod 이름에서 username을 꺼낸다."""
    return pod_name[len("ailab-"):].rsplit("-", 1)[0]


# ---- SSH 호스트 키 ----
# farm·AD·NAS 접속은 배포 때 수집한 호스트 키(known_hosts, Secret)로 상대 서버를 확인한다. 확인하지 않으면
# 중간에 끼어든 서버가 keytab(deploy 입력)이나 계정 명령을 받아 갈 수 있다. 파일이 없으면 접속을 거절한다 —
# 수집 전 환경에서만 SSH_HOST_KEY_CHECK_DISABLED=true로 확인을 끈다.
SSH_KNOWN_HOSTS_FILE = os.getenv("SSH_KNOWN_HOSTS_FILE", "/etc/ssh-known-hosts/known_hosts")


def _known_hosts_available() -> bool:
    return os.path.isfile(SSH_KNOWN_HOSTS_FILE) and os.path.getsize(SSH_KNOWN_HOSTS_FILE) > 0


def _ssh_host_key_options() -> list:
    if not _known_hosts_available():
        if ssh_host_key_check_disabled():
            app.logger.warning(f"[SSH] 호스트 키 확인이 꺼져 있어 상대 서버를 확인하지 않음: {SSH_KNOWN_HOSTS_FILE}")
            return ["-o", "StrictHostKeyChecking=no"]
        # 파일이 없는 채로 확인을 켜 두면 ssh가 모르는 호스트로 보고 접속을 거절한다.
        app.logger.error(f"[SSH] 호스트 키 파일이 없어 접속을 거절함: {SSH_KNOWN_HOSTS_FILE}")
    return ["-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={SSH_KNOWN_HOSTS_FILE}"]


# ---- Kerberos AD helpers ----

# ssh 가 원격 명령이 아니라 자기 문제(연결·인증·호스트 키)로 끝낼 때 쓰는 코드.
# 그 외의 0 아닌 코드는 원격 명령이 돌려준 값이다.
SSH_TRANSPORT_ERROR = 255


def _farm_ad_ssh(remote_command: str, stdin_data: str = "", timeout: float = 30) -> str:
    """전용 서비스 계정으로 AD DC에 접속한다. forced-command가 걸려 있어 remote_command는
    그대로 실행되지 않고 원격 스크립트가 참고하는 값으로만 쓰인다.
    DC 하나가 실패하면 다음 DC로 넘어간다."""
    nodes = _infra_setting("AD_DC_NODES") or []
    if not nodes:
        raise RuntimeError("INFRA_AD_DC_NODES가 설정되지 않음")
    last_error: Exception | None = None
    for node in nodes:
        cmd = ["ssh",
               "-i", _infra_setting("AD_SSH_KEY_PATH"),
               *_ssh_host_key_options(),
               "-o", "BatchMode=yes",
               "-o", "ConnectTimeout=10",
               "-p", str(node["port"]),
               f"{_infra_setting('AD_SSH_USER')}@{node['host']}",
               _profiled_remote_command("AD_SSH_COMMAND_PROFILE", remote_command)]
        try:
            result = subprocess.run(cmd, input=stdin_data, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as e:
            last_error = e
            app.logger.warning(f"[FARM AD SSH] {node['name']} 타임아웃")
            continue
        if result.returncode == SSH_TRANSPORT_ERROR:
            # ssh 가 자기 문제(연결·인증·호스트 키)로 실패한 경우다. 이 DC 만의 사정이므로
            # 다음 DC 로 넘어간다.
            last_error = RuntimeError(f"AD DC 접속 실패 ({node['name']}): {result.stderr.strip()}")
            app.logger.warning(f"[FARM AD SSH] {node['name']} 접속 실패: {result.stderr.strip()}")
            continue
        if result.returncode != 0:
            # 원격 스크립트가 요청을 평가해서 거절했다. DC 들은 같은 samdb 를 복제하므로
            # 다른 DC 도 같은 판단을 한다 — 넘어가 봐야 왕복만 늘고, 마지막 DC 의 메시지가
            # 진짜 이유를 덮어쓴다(#146 에서 실측으로 드러났다). 즉시 실패시킨다.
            raise RuntimeError(f"AD DC 거절 ({node['name']}): {result.stderr.strip()}")
        return result.stdout
    raise last_error or RuntimeError("모든 AD DC 접속 실패")


def _legacy_lab_id(number):
    return 10000 <= number < 20000


def _create_krb5_principal_and_secret(username: str, uid: int, gid: int, *, request_id: str, legacy_group=None) -> bool:
    if CLUSTER_ID == "LAB" and any(_legacy_lab_id(i) for i in (uid, gid)):
        if not legacy_group or not all(_legacy_lab_id(i) for i in (uid, gid)):
            raise ValueError("legacy LAB keytabs require a verified existing private group")
        command = f"export-existing {username} {uid} {gid} {legacy_group}"
    else:
        command = f"prepare {username} {uid} {gid}"
    reply = _farm_ad_ssh(command).strip()
    origin, _, keytab_b64 = reply.partition(" ")
    if origin not in ({"existing"} if legacy_group else {"created", "existing"}) or not keytab_b64:
        raise RuntimeError(f"invalid AD prepare response for {username}")
    load_k8s()  # 계정 CRUD 경로는 load_k8s()를 안 거쳐 k8s 기본값 localhost:80으로 붙음 → in-cluster config 보장
    v1 = client.CoreV1Api()
    secret = client.V1Secret(
        metadata=client.V1ObjectMeta(
            name=f"krb5-keytab-{username}",
            annotations={"provi/request-id": str(request_id), "provi/uid": str(uid), "provi/gid": str(gid)},
            namespace=app.config["NAMESPACE"],
        ),
        data={"krb5.keytab": keytab_b64},
    )
    try:
        v1.create_namespaced_secret(namespace=app.config["NAMESPACE"], body=secret)
    except client.exceptions.ApiException as error:
        if error.status != 409:
            raise
        previous = v1.read_namespaced_secret(secret.metadata.name, app.config["NAMESPACE"])
        previous_data = (previous.data or {}).get("krb5.keytab")
        annotations = previous.metadata.annotations or {}
        if previous_data == keytab_b64:
            return False
        if previous_data and all(annotations.get(k) == v for k, v in secret.metadata.annotations.items()):
            # This request published the Secret before losing its reply. Preserve metadata
            # and guard the update against replacement between the read and patch.
            v1.patch_namespaced_secret(secret.metadata.name, app.config["NAMESPACE"], {
                "metadata": {"resourceVersion": previous.metadata.resource_version}, "data": secret.data,
            })
            return False
        raise RuntimeError(f"existing keytab Secret conflicts with request for {username}") from error
    return origin == "created"


# DC 스크립트는 최대 45초 기다리고 마지막 조회에 15초를 더 쓸 수 있다. 그보다 먼저 끊으면 다음 DC 에서
# 같은 대기를 처음부터 다시 한다.
AD_REPLICATION_SSH_TIMEOUT_SEC = 75


def _await_ad_replicated(username: str, uid: int) -> None:
    """도메인의 모든 DC가 이 사용자를 uid로 돌려줄 때까지 기다린다. 읽기만 한다."""
    _farm_ad_ssh(f"await-replicated {username} {int(uid)}", timeout=AD_REPLICATION_SSH_TIMEOUT_SEC)


def _delete_krb5_principal_and_secret(username: str) -> None:
    try:
        _farm_ad_ssh(f"delete {username}")
    except Exception as e:
        app.logger.warning(f"[KRB5] AD 계정 삭제 실패 (무시): {e}")
    load_k8s()  # 계정 CRUD 경로 in-cluster config 보장 (create와 동일 구멍)
    v1 = client.CoreV1Api()
    try:
        v1.delete_namespaced_secret(
            name=f"krb5-keytab-{username}",
            namespace=app.config["NAMESPACE"],
        )
    except client.exceptions.ApiException as e:
        if e.status != 404:
            raise


def _ad_enabled() -> bool:
    """AD 연동이 꺼진 환경(KRB5_REALM 미설정)에서는 그룹도 AD 에 올리지 않는다."""
    return bool(app.config.get("KRB5_REALM"))


def _create_ad_group(name: str, gid: int) -> None:
    """공용 그룹을 AD 에 만든다. 홈이 sec=krb5 라 그룹 권한은 NAS 가 AD 를 보고 판정하므로,
    AD 에 없는 그룹은 파일에만 있고 실제로는 없는 것과 같다(#146). 원격 스크립트가 멱등이라
    이미 있으면 gid 만 맞춘다."""
    if not _ad_enabled():
        return
    _farm_ad_ssh(f"group-create {name} {int(gid)}")


def _add_ad_group_member(groupname: str, username: str) -> None:
    """AD 그룹에 사용자를 넣는다. 이미 멤버면 아무 일도 하지 않는다.

    주의: 이것만으로는 이미 떠 있는 Pod 에 반영되지 않는다. NAS 는 GSS 컨텍스트를 맺을
    때 winbind 로 그룹을 풀어 auth.rpcsec.context 에 고정하고, 컨텍스트 수명(= 티켓 수명
    24h) 동안 다시 보지 않는다. 반영하려면 NAS 에서 그 캐시를 비워야 한다(#153). 티켓
    PAC 은 쓰이지 않으므로 클라이언트에서 kinit 을 다시 해도 소용없다 — 2026-09-22 실측."""
    if not _ad_enabled():
        return
    _farm_ad_ssh(f"group-addmember {groupname} {username}")


def _remove_ad_group_member(groupname: str, username: str) -> None:
    """AD 그룹에서 사용자를 뺀다. 이미 빠져 있으면 아무 일도 하지 않는다. 떠 있는 Pod 에 반영되는
    시점은 _add_ad_group_member 와 같다 — NAS 캐시를 비워야 한다."""
    if not _ad_enabled():
        return
    _farm_ad_ssh(f"group-removemember {groupname} {username}")


def _set_group_membership(groupnames, username: str, member: bool) -> None:
    """group 파일에서 username의 멤버십을 더하거나 뺀다. AD 호출 동안 원장 잠금을 쥐지 않도록
    호출자가 앞서 읽은 내용을 쓰지 않고 잠금 안에서 다시 읽어, 그 사이 다른 Pod가 쓴 줄을 덮어쓰지 않는다."""
    names = set(groupnames)
    with ledger_lock():
        lines = read_group_lines()
        out, changed = [], False
        for gl in lines:
            rec = parse_group_line(gl)
            if rec and rec["name"] in names:
                current = rec.get("members", [])
                wanted = sorted(set(current) | {username}) if member else [m for m in current if m != username]
                if wanted != current:
                    rec["members"] = wanted
                    gl, changed = format_group_entry(rec), True
            out.append(gl)
        if changed:
            write_group_lines(out)


def _get_farm_node_info(node_name: str) -> dict:
    for node in _infra_nodes():
        if node["name"] == node_name:
            return node
    raise ValueError(f"unknown farm node: {node_name!r}")


INFRA_SSH_TIMEOUT_SEC = float(_env_with_farm_fallback("INFRA_SSH_TIMEOUT_SEC", "FARM_SSH_TIMEOUT_SEC", "150"))
FARM_SSH_TIMEOUT_SEC = INFRA_SSH_TIMEOUT_SEC


def _farm_ssh(host: str, port: str, remote_command: str, stdin_data: str = "") -> str:
    """전용 서비스 계정으로 접속한다. 계정 쪽에 forced-command가 걸려 있어
    remote_command는 그대로 실행되지 않고 원격 스크립트가 참고하는 값으로만 쓰인다.
    간헐적으로 최초 접속만 타임아웃되고 곧바로 재시도하면 성공하는 현상이 있었다 —
    이 farm 환경엔 Kerberos(KRB5_REALM)가 있어 OpenSSH 클라이언트가 기본적으로
    GSSAPI(Kerberos) 인증을 먼저 시도한 뒤 실패해야 키 인증으로 폴백하는데, 이 계정은
    처음부터 -i 키 인증만 쓰므로 그 GSSAPI 협상 자체가 불필요한 지연 요인이었다.
    명시적으로 꺼서 재시도에 의존하지 않고 매번 빠르게 붙도록 한다."""
    cmd = ["ssh",
           "-v",
           "-i", _infra_setting("SSH_KEY_PATH"),
           *_ssh_host_key_options(),
           "-o", "BatchMode=yes",
           "-o", "GSSAPIAuthentication=no",
           "-o", "ConnectTimeout=10",
           "-p", str(port),
           f"{_infra_setting('SSH_USER')}@{host}",
           _profiled_remote_command("SSH_COMMAND_PROFILE", remote_command)]

    result = None
    last_error = None
    for attempt in range(2):
        app.logger.info(f"[INFRA SSH:{CLUSTER_ID}] {host}:{port} 접속 시도 {attempt+1}/2")
        start = time.monotonic()
        try:
            # 원격 ailab-krb5-admin 스크립트는 systemd 호출을 최대 120초까지 기다린다(노드에
            # 로그인이 생기면 소리 서버가 블루투스를 기다리는 동안 systemd 본체가 최대 90초
            # 멈출 수 있다). 클라이언트가 그보다 먼저 끊으면 원격은 계속 일하는데 우리만
            # 재시도해 같은 대기를 두 번 겪는다. 원격 한도보다 넉넉한 150초로 둔다.
            result = subprocess.run(
                cmd, input=stdin_data, capture_output=True, text=True, timeout=INFRA_SSH_TIMEOUT_SEC,
            )
            app.logger.info(f"[INFRA SSH:{CLUSTER_ID}] {host}:{port} 접속 성공, {time.monotonic() - start:.1f}초 소요")
            break
        except subprocess.TimeoutExpired as e:
            last_error = e
            # -v로 캡처된 ssh 자체의 디버그 트레이스를 그대로 남긴다. 어느 단계(TCP 연결/
            # 배너 교환/키 교환/인증)에서 멈췄는지 이 로그만으로 바로 알 수 있어야,
            # 다음에 같은 증상이 재발했을 때 원인 후보를 추론이 아니라 로그로 확인할 수 있다.
            trace = (e.stderr or "").strip()
            app.logger.warning(
                f"[INFRA SSH:{CLUSTER_ID}] {host}:{port} 타임아웃, 재시도 {attempt+1}/2, "
                f"{time.monotonic() - start:.1f}초 경과 시점 ssh 트레이스 마지막 부분:\n"
                f"{trace[-2000:]}"
            )
    if result is None:
        raise last_error

    if result.returncode != 0:
        err = RuntimeError(f"farm SSH 실패 ({host}:{port}): {result.stderr.strip()}")
        # 원격 스크립트가 실패하면서도 표준출력에 결과를 남기는 경우가 있다(예: idmap-group-sync 는 일부 그룹이
        # 거절되면 종료 코드 1이지만 그룹별 결과를 출력한다). 메시지는 그대로 두고 출력만 예외에 붙여 전달한다.
        err.stdout = result.stdout
        raise err
    return result.stdout


# 새 계정(또는 삭제 뒤 다시 만든 계정)은 모든 DC에 들어간 뒤에도 노드·NAS에서 한동안 틀리게 보인다. 계정이
# 생기기 전의 조회 결과를 노드 winbind(300초)·노드 커널 idmap(600초)·NAS가 각각 캐시하고, 우리 쪽에서는
# 이 캐시들을 비울 수 없다(2026-09-26 실측: DC 복제 뒤 노드에서 본 홈 소유자가 맞기까지 약 6분). 그 사이
# 컨테이너가 뜨면 사용자가 자기 홈에 쓰지 못하므로, 노드에서 한 번씩 확인해 준비될 때까지 기다린다.
# 한도는 캐시 수명을 모두 넘기도록 잡는다. 확인은 읽기만 하므로 오래 기다려도 남는 것이 없다.
NODE_IDENTITY_WAIT_SEC = float(os.getenv("NODE_IDENTITY_WAIT_SEC", "900"))
NODE_IDENTITY_POLL_SEC = float(os.getenv("NODE_IDENTITY_POLL_SEC", "10"))


class NodeIdentityTimeout(RuntimeError):
    """노드가 한도 안에 사용자와 홈 소유자를 기대한 uid로 보지 못함."""


def _wait_node_identity(node: dict, username: str, uid: int, gid: int | None = None) -> None:
    identity = f"{username} {int(uid)}" if gid is None else f"{username} {int(uid)} {int(gid)}"
    deadline = time.monotonic() + NODE_IDENTITY_WAIT_SEC
    last = None
    while True:
        out = _farm_ssh(node["host"], node["port"], f"check-identity {identity}")
        state = next((line.strip() for line in out.splitlines() if line.startswith("identity_state=")), "")
        if state == "identity_state=ready":
            return
        if not state:
            raise RuntimeError(f"check-identity 응답을 해석하지 못함: {out.strip()[-200:]!r}")
        if state != last:
            app.logger.info(f"[KRB5] 노드 신원 대기 {username} → {node['name']}: {state}")
            last = state
        if time.monotonic() >= deadline:
            raise NodeIdentityTimeout(
                f"{node['name']}에서 {username}(uid {uid})이 {int(NODE_IDENTITY_WAIT_SEC)}초 안에 준비되지 않음: {state}")
        time.sleep(NODE_IDENTITY_POLL_SEC)


# NAS 는 한 계정의 그룹 목록을 한 번 조회하면 약 300초 동안 같은 답을 준다(NAS smb.conf 에 winbind cache time
# 설정이 없어 기본값 300초, 2026-11-13 실측 281~309초). AD 그룹에 넣은 변경이 NAS 가 조회하는 DC 에 복제되기
# 전에 NAS 에 조회하면 그 조회 때문에 NAS 가 옛 답을 300초 유지한다. 그래서 첫 조회 전에 복제될 시간을 먼저
# 기다린다 — DC 사이 복제는 5초 주기로 나가므로 변경이 다른 DC 에 나타나기까지 최대 5초쯤 걸린다(같은 날
# 실측: 다른 DC 에 변경이 나타난 시각 14건이 모두 5초 간격에 맞음). 주기 두 번을 넘기도록 10초로 잡는다.
# 이 대기가 모자라거나 다른 프로그램이 먼저 조회했더라도 아래 반복 조회가 NAS 의 답이 바뀔 때까지 기다리므로
# 결과는 같고 시간만 더 걸린다. 한도는 NAS 캐시 수명 한 번(300초)과 조회 간격을 넘기도록 잡는다.
NAS_GROUP_SETTLE_SEC = float(os.getenv("NAS_GROUP_SETTLE_SEC", "10"))
NAS_GROUP_WAIT_SEC = float(os.getenv("NAS_GROUP_WAIT_SEC", "420"))
NAS_GROUP_POLL_SEC = float(os.getenv("NAS_GROUP_POLL_SEC", "20"))


class NasGroupsTimeout(RuntimeError):
    """NAS 가 한도 안에 사용자의 보조 그룹을 기대한 gid 로 답하지 않음."""


def _wait_nas_groups(username: str, gids) -> int:
    """NAS 가 이 사용자의 보조 그룹으로 gids 를 모두 답할 때까지 기다린다. 읽기만 한다.
    답을 받기까지 NAS 에 조회한 횟수를 돌려준다(1이면 기다리지 않고 바로 답한 것)."""
    wanted = {int(g) for g in gids}
    if not wanted:
        return 0
    time.sleep(NAS_GROUP_SETTLE_SEC)
    deadline = time.monotonic() + NAS_GROUP_WAIT_SEC
    polls = 0
    while True:
        polls += 1
        # 조회 범위를 기다리는 gid 에 맞춘다. 공용 대역 설정(SHARED_GID_MIN/MAX)과 어긋난 gid 가 와도
        # NAS 가 답한 값이 걸러져 끝까지 기다리는 일이 없다.
        seen = nas_shared_gids_for_users([username], min(wanted), max(wanted)).get(username)
        if seen is not None and wanted <= seen:
            return polls
        if polls == 1:
            missing = "계정을 조회하지 못함" if seen is None else f"없는 gid {sorted(wanted - seen)}"
            app.logger.info(f"[NAS 그룹 대기] {username}: NAS 가 아직 공용 그룹을 답하지 않음({missing})")
        if time.monotonic() >= deadline:
            raise NasGroupsTimeout(
                f"NAS 가 {username}의 보조 그룹 {sorted(wanted)}을 {int(NAS_GROUP_WAIT_SEC)}초 안에 답하지 않음"
                f"(마지막 답: {'계정을 조회하지 못함' if seen is None else sorted(seen)}, 조회 {polls}회)")
        time.sleep(NAS_GROUP_POLL_SEC)


def _deploy_krb5_to_farm(username: str, uid: int, node_name: str, gid: int | None = None) -> None:
    """k8s Secret에서 keytab을 꺼내 원격 관리 스크립트의 deploy 액션으로 전달한다.
    keytab/env 작성, timer 기동, TGT 발급 확인까지 전부 원격에서 끝난다."""
    node = _get_farm_node_info(node_name)

    v1 = client.CoreV1Api()
    secret = v1.read_namespaced_secret(
        name=f"krb5-keytab-{username}",
        namespace=app.config["NAMESPACE"],
    )
    keytab_b64 = secret.data["krb5.keytab"]

    identity = f"{username} {int(uid)}"
    if gid is not None and (gid != uid or _legacy_lab_id(uid)):
        if CLUSTER_ID != "LAB":
            raise RuntimeError("node helper does not support a separate primary GID")
        _wait_node_identity(node, username, uid, gid)
        identity += f" {int(gid)}"
    else:
        _wait_node_identity(node, username, uid)
    _farm_ssh(node["host"], node["port"], f"deploy {identity}", stdin_data=keytab_b64)
    app.logger.info(f"[KRB5] farm 배포 완료 + TGT 확인됨: {username} → {node_name}")
    try:
        _clear_krb5_cleanup_pending(username, node_name)
    except Exception:
        # 배포 자체는 이미 성공했으니 실패로 처리하지 않는다 — 다만 예전 정리 예약이
        # 그대로 남아있을 수 있어서, 재조정 잡이 방금 배포한 keytab을 지울 위험이
        # 있다는 걸 명확히 남긴다. 절대 이 예약을 새로 다시 걸지는 않는다(성공한
        # 배포를 실패 경로로 되돌리는 꼴이 되므로).
        app.logger.exception(f"[KRB5] cleanup_pending 정리 실패(수동 확인 필요, 배포 자체는 성공): {username} ← {node_name}")


def _remove_krb5_from_farm(username: str, node_name: str) -> None:
    node = _get_farm_node_info(node_name)
    _farm_ssh(node["host"], node["port"], f"remove {username}")
    app.logger.info(f"[KRB5] farm 정리 완료: {username} ← {node_name}")


def _record_krb5_cleanup_pending(username: str, node_name: str) -> None:
    """farm 노드에서 keytab/timer 정리가 실패했을 때 재조정 잡이 나중에 재시도할 수 있도록 기록한다."""
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO krb5_cleanup_pending (username, node_name, failed_at)
                VALUES (%s, %s, NOW())
                ON DUPLICATE KEY UPDATE failed_at = NOW()
                """,
                (username, node_name),
            )
        conn.commit()
    except Exception:
        app.logger.exception(f"[KRB5] cleanup_pending 기록 실패: {username} ← {node_name}")
        conn.rollback()
    finally:
        conn.close()


def _clear_krb5_cleanup_pending(username: str, node_name: str) -> None:
    """_deploy_krb5_to_farm이 (username, node_name)에 대한 keytab 배포를 확인한 직후
    호출한다. 예전에 실패했던 시도가 이 정확한 (username, node_name) 조합에 남긴 '나중에
    삭제' 예약을 지워서, 재조정 잡이 방금 살려놓은 keytab을 뒤늦게 지워버리는 사고를 막는다.

    username만으로 지우면 이번에 안 건드린 다른 노드의 정당한 정리 예약까지 같이
    지워버리므로 반드시 node_name까지 조건에 건다 — krb5_cleanup_pending 자체가
    (username, node_name) 조합으로 예약을 구분하는 테이블이다.

    DB 실패는 조용히 삼키지 않고 그대로 올린다. 호출자가 "정리 예약이 그대로 남아있을
    수 있다"는 걸 알고, 그렇다고 방금 성공한 배포를 실패로 되돌리지는 않게 대응해야
    하기 때문이다."""
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM krb5_cleanup_pending WHERE username = %s AND node_name = %s",
                (username, node_name),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _remove_krb5_from_all_farms(username: str) -> None:
    for node in _infra_nodes():
        try:
            _remove_krb5_from_farm(username, node["name"])
        except Exception as e:
            app.logger.warning(f"[KRB5] farm 정리 실패, 재조정 잡에 위임: {node['name']} — {e}")
            _record_krb5_cleanup_pending(username, node["name"])


# ---- Pod 별 독립 NFS client ----
# 노드가 NAS 를 한 번 마운트한 것을 그 노드의 Pod 가 모두 함께 쓰면, Pod 들이 NFS client 하나와 TCP 연결 하나를
# 나눠 쓴다. 한 Pod 의 대량 쓰기가 같은 연결을 쓰는 다른 Pod 의 요청을 늦춘다. 리눅스의 NFS client 는 네트워크
# 네임스페이스마다 따로 생기므로, 노드의 provi-pod-nfs 가 Pod 마다 네트워크 네임스페이스를 만들어 그 안에서 NAS 를
# 마운트한다(admin_infra_server kerberos-nfs/script/farm/provi-pod-nfs). 여기서는 그 스크립트를
# ailab-krb5-admin 의 nfs-attach·nfs-detach·nfs-list 로 부르기만 한다.
#
# 노드 NFS helper 의 런타임 루트. FARM의 기존 helper는 이 루트 바로 아래에 마운트하지만, LAB 전용 helper는
# 같은 루트 아래에서 mounts·pipefs를 분리하므로 실제 Pod 마운트는 mounts/<namespace>/<pod>에 둔다. 노드가
# 답한 경로가 이 계약과 다르면 Pod를 만들지 않는다. /run 아래라 노드가 재부팅하면 경로가 사라지고,
# hostPath(type: Directory)로 받는 Pod는 그때 시작되지 않는다 — 마운트 없는 빈 디렉터리를 /home으로 받는 일이 없다.
def _resolve_pod_nfs_mount_root(env=None) -> str:
    env = os.environ if env is None else env
    raw = (env.get("POD_NFS_MOUNT_ROOT") or "/run/provi/nfs").strip()
    normalized = os.path.normpath(raw)
    if not raw.startswith("/") or normalized != raw or raw == "/":
        raise SystemExit(f"POD_NFS_MOUNT_ROOT must be a normalized absolute path, got {raw!r}")
    if CLUSTER_ID == "LAB" and (
        raw == "/run/provi/nfs" or not raw.startswith("/run/provi/lab-")
    ):
        raise SystemExit("LAB POD_NFS_MOUNT_ROOT must use a dedicated /run/provi/lab-* root")
    return raw


POD_NFS_MOUNT_ROOT = _resolve_pod_nfs_mount_root()
# Pod 삭제를 요청한 뒤 컨테이너가 끝날 때까지 노드는 "아직 사용 중"(busy)이라고 답한다. 사용자 컨테이너는 종료
# 신호를 받고 끝나기까지 유예 시간 30초를 다 쓰는 일이 많아 그보다 길게 기다린다. 그 뒤에도 busy 면 그대로 두고
# krb5-reconcile(reconcile_pod_nfs)이 다시 지운다.
POD_NFS_DETACH_WAIT_SEC = float(os.getenv("POD_NFS_DETACH_WAIT_SEC", "60"))
POD_NFS_DETACH_POLL_SEC = float(os.getenv("POD_NFS_DETACH_POLL_SEC", "3"))


class PodNfsError(RuntimeError):
    """노드가 Pod 전용 NFS client 를 만들거나 지우지 못함. 메시지는 노드 스크립트가 답한 이유다."""


def pod_nfs_enabled() -> bool:
    """새로 만드는 Pod 에 Pod 별 독립 NFS client 를 붙이는가. Kerberos 를 쓰는 환경이면 항상 붙인다 — Pod 를 만들기
    직전에 노드가 그 Pod 전용 NFS client 로 NAS 를 따로 마운트하고, Pod 는 그 마운트를 /home 으로 받는다
    (_attach_pod_nfs). Kerberos 가 꺼진 환경에서는 노드의 NFS client(노드가 마운트해 둔 것)를 쓴다.
    이미 만든 Pod 를 지울 때는 이 값이 아니라 그 Pod 의 설정(pod_uses_nfs_client)을 본다."""
    return bool(app.config["KRB5_REALM"])


def pod_nfs_path(pod_name: str) -> str:
    mount_root = f"{POD_NFS_MOUNT_ROOT}/mounts" if CLUSTER_ID == "LAB" else POD_NFS_MOUNT_ROOT
    return f"{mount_root}/{app.config['NAMESPACE']}/{pod_name}"


def pod_uses_nfs_client(pod) -> bool:
    """이 Pod 가 /home 을 Pod 전용 NFS client 의 마운트로 받았는가. 지울 때 노드 정리가 필요한지를 이 값으로
    정한다 — 이 기능을 넣기 전에 노드의 NFS client 로 만든 Pod 는 노드에서 정리할 것이 없다."""
    for volume in getattr(pod.spec, "volumes", None) or []:
        host_path = getattr(volume, "host_path", None)
        if volume.name == "nfs-home" and host_path is not None \
                and str(host_path.path).startswith(POD_NFS_MOUNT_ROOT + "/"):
            return True
    return False


def _pod_nfs_answer(text) -> dict:
    """노드 스크립트 출력의 마지막 nfs_state 줄을 {이름: 값}으로. 예: nfs_state=busy reason=holders=1(pid=7:/home)"""
    for line in reversed((text if isinstance(text, str) else "").splitlines()):
        if line.startswith("nfs_state="):
            return dict(part.split("=", 1) for part in line.split() if "=" in part)
    return {}


def _pod_nfs_call(node_name: str, command: str) -> dict:
    """노드 스크립트를 한 번 부르고 답을 돌려준다. 스크립트는 busy(종료 코드 75)·failed(1)일 때도 표준출력에
    상태 줄을 남기고, _farm_ssh 는 그 출력을 예외에 붙여 준다. 상태 줄이 없으면(접속 실패, 스크립트 없음) 예외를 그대로 올린다."""
    node = _get_farm_node_info(node_name)
    try:
        return _pod_nfs_answer(_farm_ssh(node["host"], node["port"], command))
    except RuntimeError as e:
        answer = _pod_nfs_answer(getattr(e, "stdout", None))
        if not answer:
            raise
        return answer


def _attach_pod_nfs(username: str, uid: int, node_name: str, pod_name: str) -> str:
    """노드에 이 Pod 전용 NFS client 를 만들고, Pod 가 /home 으로 받을 노드 경로를 돌려준다. _deploy_krb5_to_farm
    뒤에 부른다 — 노드는 그때 받은 사용자 티켓으로 마운트한다. 같은 Pod 이름으로 다시 부르면 노드는 이미 만든
    것을 그대로 답하므로, Pod 생성을 다시 시도할 때 그대로 불러도 된다."""
    ns = app.config["NAMESPACE"]
    answer = _pod_nfs_call(node_name, f"nfs-attach {username} {int(uid)} {ns} {pod_name}")
    path = pod_nfs_path(pod_name)
    if answer.get("nfs_state") != "ready":
        raise PodNfsError(f"{node_name}: {answer.get('reason') or answer or '노드 스크립트가 상태를 답하지 않음'}")
    if answer.get("path") != path:
        raise PodNfsError(f"{node_name}: 노드가 답한 경로 {answer.get('path')!r} 가 {path!r} 와 다름")
    app.logger.info(f"[POD NFS] 준비됨: {pod_name} @ {node_name} (slot={answer.get('slot')}, reused={answer.get('reused')})")
    return path


def _detach_pod_nfs(node_name: str, pod_name: str, wait_sec: float = 0.0, min_age_sec: int = 0) -> dict:
    """노드에서 이 Pod 전용 NFS client 를 지우고 노드의 답을 돌려준다. nfs_state 는 removed(지움)·absent(없었음)·
    busy(지우지 않음) 중 하나다. 그 밖의 답과 접속 실패는 예외로 올린다.

    busy 는 그 마운트를 잡은 컨테이너나 NAS 로 가는 연결이 아직 있다는 뜻이고, 노드는 그때 아무것도 지우지 않는다
    (NAS 가 응답하지 않는 동안 지우면 그 NFS client 가 복구되지 못한다). wait_sec 를 주면 그동안 다시 부른다.
    min_age_sec 를 주면 노드는 마지막 nfs-attach 뒤 그 시간이 지나지 않은 것도 busy 로 답하고 그대로 둔다."""
    ns = app.config["NAMESPACE"]
    command = f"nfs-detach {ns} {pod_name}" + (f" {int(min_age_sec)}" if min_age_sec else "")
    deadline = time.monotonic() + wait_sec
    while True:
        answer = _pod_nfs_call(node_name, command)
        state = answer.get("nfs_state")
        if state in ("removed", "absent"):
            return answer
        if state != "busy":
            raise PodNfsError(f"{node_name}: {answer.get('reason') or answer or '노드 스크립트가 상태를 답하지 않음'}")
        if time.monotonic() >= deadline:
            return answer
        time.sleep(POD_NFS_DETACH_POLL_SEC)


def release_pod_nfs(node_name, pod_name, request_id=None, username=None) -> str:
    """Pod 삭제를 요청한 뒤 그 Pod 전용 NFS client 를 노드에서 지운다. 지우지 못해도 예외를 올리지 않는다 — 남은 것은
    krb5-reconcile(reconcile_pod_nfs)이 다시 지운다. 결과(removed·absent·busy·failed)를 돌려준다.
    request_id 를 주면 작업 이력에 단계로 남긴다."""
    def record(phase, **extra):
        if request_id is not None:
            log_operation(request_id=request_id, username=username, pod_name=pod_name, node_name=node_name,
                          resource_type="pod_nfs", action=Action.DETACH_POD_NFS, phase=phase, **extra)

    record(Phase.START)
    try:
        answer = _detach_pod_nfs(node_name, pod_name, wait_sec=POD_NFS_DETACH_WAIT_SEC)
    except Exception as e:
        app.logger.warning(f"[POD NFS] 정리 실패, krb5-reconcile 에 맡김: {pod_name} @ {node_name} — {str(e)[-500:]}")
        record(_fail_phase(e), error_code="POD_NFS_DETACH_FAILED", error_detail=str(e)[-1000:])
        return "failed"
    state = answer["nfs_state"]
    if state == "busy":
        app.logger.warning(
            f"[POD NFS] 아직 사용 중이라 남겨 둠, krb5-reconcile 에 맡김: {pod_name} @ {node_name} — {answer.get('reason')}")
        record(Phase.FAIL, error_code="POD_NFS_BUSY", error_detail=answer.get("reason"))
        return state
    app.logger.info(f"[POD NFS] 정리됨({state}): {pod_name} @ {node_name}")
    record(Phase.SUCCESS, error_detail=json.dumps({"nfs_state": state}))
    return state


accounts_bp = Blueprint("accounts", __name__)

# ---------- 계정 생성 단계 (v2.0) ----------
# 순서: 계정(passwd·group·shadow·sudoers) → NAS 홈 → Kerberos principal



# ---------- 계정 회수 단계 (v2.0) ----------
# 순서: 계정(passwd·shadow·group) → NAS 홈 → Kerberos principal·keytab
# 제어기의 회수 작업은 보존 대상인 홈을 지우지 않으므로 홈 단계를 빼고 실행한다(논문 REVOKED 정의, 계획서 v2.0).



# 컨테이너 이미지가 이미 가진 그룹 이름. 이 이름으로 팀 그룹을 만들면 이미지 entrypoint 의
# ensure_supplemental_groups() 가 "이름은 있는데 gid 가 다르다"로 판단해 컨테이너를 죽인다
# (admin_infra_server container-images/entrypoint.sh:182-189). 사용자 컨테이너의 /etc/group 은
# 이미지 자신의 것이고 config-server 가 마운트하지 않으므로, group 파일 중복 검사로는 못 막는다.
#
# 출처: 운영 중인 dguailab/decs 이미지(cuda11.8-tf2.13-ubuntu22.04 의 260627·260915, 두 판 동일)의
# /etc/group 과 base_etc/group 시드의 합집합. 이미지를 바꾸면 아래로 다시 뽑아 갱신한다.
#   kubectl exec <사용자 Pod> -- cut -d: -f1 /etc/group
# 사용자 개인 그룹은 entrypoint 가 실행 중에 만드는 것이라 목록에 넣지 않는다.
# crontab·docker·input·kvm·render·ssh 는 지금 이미지에는 없지만 데비안·NVIDIA 계열 이미지에서
# 흔히 생기는 이름이라 미리 막는다(admin_infra-proposed#152).
RESERVED_GROUP_NAMES = frozenset("""
_ssh adm audio backup bin cdrom crontab daemon dialout dip disk docker fax floppy games gnats
input irc kmem kvm list lp mail man messagebus news nogroup nova operator plugdev polkitd proxy
render root sasl shadow src ssh ssl-cert staff sudo svmanager sys systemd-journal systemd-network
systemd-resolve systemd-timesync tape tty users utmp uucp video voice www-data
""".split())

# 이미지 그룹이 아니어도 계정명으로 쓰면 안 되는 이름: base_etc/passwd 시드의 시스템 계정과
# 노드·이미지 운영용 계정. 원장 시드 계정은 새로 만들 때 USER_ALREADY_EXISTS 로도 막히지만,
# admin_be 가 가입 단계에서 한 목록으로 거르도록 여기 함께 둔다.
RESERVED_USER_NAMES = frozenset("""
root daemon bin sys sync games man lp mail news uucp proxy www-data backup list irc _apt nobody
systemd-network systemd-timesync messagebus polkitd admin ubuntu ailab-krb5
""".split())

# 새 계정명으로 받지 않는 이름 전체. admin_be 는 GET /reserved-names 로 이 목록을 받아 가입 단계에서 쓴다.
RESERVED_ACCOUNT_NAMES = RESERVED_GROUP_NAMES | RESERVED_USER_NAMES


@accounts_bp.route("/reserved-names", methods=["GET"])
def get_reserved_names():
    """
    예약 이름 목록 API

    새 계정명으로 받지 않는 이름(이미지 그룹·시스템 계정·운영용 계정)을 돌려준다.
    admin_be 가 가입 단계에서 같은 목록으로 거르도록 목록의 원본을 여기 한 곳에 둔다.

    ---
    tags:
    - Accounts

    summary: 예약 이름 목록

    responses:

      200:
        description: 정렬된 예약 이름 목록
        schema:
          type: object
          example: {"names": ["_apt", "admin", "root"]}
    """
    return jsonify(names=sorted(RESERVED_ACCOUNT_NAMES)), 200


# ----------- 공용 그룹 -----------
# 생성·멤버 추가·제거는 작업으로만 한다(POST /operations/group, lifecycle_steps/group.py).


# ----------- 로그인 비밀번호 -----------
# 교체는 작업으로만 한다(POST /operations/password, lifecycle_steps/password.py). 아래는 그 단계와
# 원장에 남은 계정을 이어받는 생성 경로가 함께 쓰는 원장·되돌리기 함수다.

def set_ledger_password(username: str, passwd_hash: str, expected_hash=None):
    """계정 원장(shadow)의 해시와 변경일을 바꾼다. 반환: 바꾸기 전 해시, 계정이 없으면 None."""
    ensure_etc_layout()
    with ledger_lock(), LockedFile(app.config["SHADOW_PATH"], "r+") as f:
        sh_lines = f.read().splitlines()
        for i, line in enumerate(sh_lines):
            rec = parse_shadow_line(line)
            if rec and rec["name"] == username:
                old_hash = rec["passwd"]
                if expected_hash is not None and old_hash not in (expected_hash, passwd_hash):
                    raise ValueError("PASSWORD_STATE_CONFLICT")
                rec["passwd"], rec["lastchg"] = passwd_hash, int(time.time() // 86400)
                sh_lines[i] = format_shadow_entry(rec)
                replace_file_atomically(app.config["SHADOW_PATH"], "\n".join(sh_lines) + "\n")
                return old_hash
    return None


def _restore_password(username: str, old_hash: str) -> bool:
    """비밀번호 교체가 중간에 실패했을 때 원장·Secret·떠 있는 Pod 를 옛 해시로 되돌린다. 일부만 바뀐 채로
    남으면 컨테이너마다 비밀번호가 달라지고, admin_be 는 옛 해시를 계속 기준으로 삼는다.

    옛 해시가 SHA-512 crypt 가 아니면(잠긴 계정 "!" 등) Secret 에 넣을 수 없어(이미지가 기동을 거부한다)
    원장만 되돌린다. 반환: 모두 되돌렸는지. 되돌리기까지 실패하면 같은 요청을 다시 보내면 맞춰진다."""
    try:
        set_ledger_password(username, old_hash)
        if not SHA512_CRYPT_RE.match(old_hash or ""):
            app.logger.error("[ACCOUNTS] 옛 해시가 SHA-512 crypt 가 아니라 원장만 되돌림: %s", username)
            return False
        update_account_secrets(username, old_hash)
        pods = sync_running_pod_password(username, old_hash)
        if pods["failed"] or pods.get("error"):
            app.logger.error("[ACCOUNTS] 비밀번호 되돌리기 중 Pod 반영 실패: %s %s", username, pods)
            return False
        return True
    except Exception:
        app.logger.exception("[ACCOUNTS] 비밀번호 되돌리기 실패 — 같은 요청으로 다시 맞출 것: %s", username)
        return False

# Register the blueprint under /accounts
app.register_blueprint(accounts_bp)

# ==========================================
# Swagger 설정
# ==========================================
swagger_config = {
    "headers": [],
    "specs": [
        {
            "endpoint": 'apispec_1',
            "route": '/apispec_1.json',
            "rule_filter": lambda rule: True, # 모든 라우트 강제 문서화
            "model_filter": lambda tag: True,
        }
    ],
    "static_url_path": "/flasgger_static",
    "swagger_ui": True,
    "specs_route": "/apidocs/"
}

swagger_template = {
    "info": {
        "title": "GPU Server Manager API",
        "description": "Kubernetes Pod 동적 할당 및 시스템 계정 관리 API",
        "version": "1.0.0"
    },
    # 요청 스키마는 request_models의 모델에서 만든다(경로 docstring은 $ref만 적는다).
    "definitions": {
        **swagger_definitions(),

        "ErrorResponse": {
            "type": "object",
            "properties": {
                "step": {"type": "string", "example": "VALIDATE_REQUEST"},
                "error": {"type": "string", "example": "INVALID_REQUEST"},
                "detail": {"type": "string", "example": "request_id: request_id는 admin_be 신청 번호(양의 정수)여야 합니다"},
                "errors": {"type": "array", "items": {"type": "object", "properties": {
                    "field": {"type": "string"}, "message": {"type": "string"}}}}
            }
        }
    }
}

app.config['SWAGGER'] = {
    'title': 'GPU Server Manager API',
    'uiversion': 3
}

# config와 template를 모두 넣어준다.
swagger = Swagger(app, config=swagger_config, template=swagger_template)

# ////////////////////// 작업 등록과 제어기 (v2.0) //////////////////////
# 승인 API는 작업만 등록하고 바로 응답한다. 실행은 별도 제어기(controller.py)가 위의 단계 함수로 한다.
# 작업 목록은 따로 두지 않고 operation_log의 작업 단위 행(PROVISION/REVOKE)으로 판단한다: START만
# 있고 끝(SUCCESS/FAIL/UNKNOWN)이 없는 것이 아직 끝나지 않은 작업이다. 실행에 필요한 입력은
# Redis(영속화 켬)에 두며, 비밀번호는 평문이 아니라 shadow에 그대로 쓸 해시만 저장한다.



# 홈 생성(mkdir -p)과 회수 경로 전 단계는 원래 멱등이라 재실행이 곧 관찰이다.

# 재실행 전에 앞선 시도의 흔적을 걷어내 멱등하게 만드는 사전 정리. 첫 실행에 돌아도 해가 없다.

# 매번 다시 실행하는 순수 조회 단계. 이어하기 때 뒤 단계가 쓰는 user_info를 되살린다.

# spec 객체는 JSON으로 저장할 수 없어, Pod 생성 전이면 재실행해 다시 만든다(사전 정리가 포트 중복을
# 막는다). Pod가 이미 만들어졌으면 spec이 필요 없으므로 건너뛴다.

# 이어하기 때 복원하는 컨텍스트. JSON으로 남길 수 있는 값만.



# 생성·회수 단계는 lifecycle_steps/로 이동했다(얇은 이동). 재수출로 기존 참조를 유지한다.
from lifecycle_steps.provision import (  # noqa: E402
    reconcile_nodeport_allocations, get_cluster_reserved_nodeports, allocate_nodeports,
    release_nodeports, _cleanup_create_failure, step_fetch_user_config, step_prepare_pod,
    step_select_node, step_build_pod_spec, step_create_pod_k8s, step_wait_ready,
    step_create_services, POD_CREATE_STEPS, build_pod_spec, _normalize_gid_list,
    _resolve_primary_group, _build_user_groups_env, _get_sudo_allowed_commands,
    _build_sudoers_policy, _rollback_user, _allocate_next_uid, _allocate_next_gid,
    step_verify_legacy_identity, step_create_account, step_create_home, step_create_krb5_principal, ACCOUNT_CREATE_STEPS,
    step_add_user_groups, step_sync_ad_groups, SUPP_GROUPS_ONLY_STEPS,
    account_secret_name, ensure_account_secret, own_account_secret, delete_account_secret,
    LoginPasswordMissing, decode_login_password, login_password_for_recreate, login_password_hash)
from lifecycle_steps.revoke import (  # noqa: E402
    step_delete_services, step_release_nodeports, step_delete_pod_k8s, step_detach_pod_nfs,
    step_cleanup_pod_node_krb5, _new_delete_rollback, POD_DELETE_STEPS,
    step_check_account_revocable, step_delete_account, step_remove_krb5,
)

from lifecycle_steps.migrate import (  # noqa: E402
    step_migrate_select_target, step_migrate_inherit_password, step_migrate_commit_image,
    step_migrate_cleanup_old, MIGRATE_STEPS,
)
from lifecycle_steps.password import step_change_login_password, step_password_transaction, PASSWORD_CHANGE_STEPS  # noqa: E402
from lifecycle_steps.home import (  # noqa: E402
    step_delete_expired_home, step_restore_missing_home, HOME_DELETE_STEPS)
from lifecycle_steps.port import step_change_ports, PORT_CHANGE_STEPS  # noqa: E402
from lifecycle_steps.access import step_set_account_access, ACCESS_CHANGE_STEPS  # noqa: E402
from lifecycle_steps.group import (  # noqa: E402
    step_group_create, step_group_add_member, step_group_remove_member, GROUP_STEPS, step_resolve_new_groups,
    check_create as check_group_create, check_add as check_group_add, check_remove as check_group_remove,
)

# 작업 실행 엔진은 application/jobs.py로 이동했다(얇은 이동). 아래 재수출은 기존 소비자
# (라우트·제어기·테스트의 main.* 참조)를 무수정으로 유지한다.
from application.jobs import (  # noqa: E402
    STEP_MAX_ATTEMPTS, RETRY_DELAY_SEC, STEP_OBSERVERS, RERUN_SAFE, PRE_STEP,
    ALWAYS_RERUN, DEFER_DONE, SAVED_CTX_KEYS, _saved_ctx, _StepDegraded, _execute_step,
    JOB_ACTIONS, _JOB_KIND, job_key, _job_steps, _job_ctx, find_unfinished_jobs, job_end_exists, _finish_job,
    _record_job_result, _compensate_provision, run_job, _release_lease, _run_job,
    _observe_account_created, _observe_krb5_principal, _observe_pod_created,
    RESUME_JUDGES, _judge_interrupted_account, _account_missing_parts,
)


def _now_ms():
    """작업 등록 시각. 접속 차단 여부를 정하는 작업(access·migrate·port)이 입력에 남겨, 다시 실행돼도 같은 값으로
    결정의 순서를 견준다(lifecycle_steps/access.py)."""
    return int(time.time() * 1000)


from adapters.pod_status import update_approval_input
from adapters.provision_admission import approval_identity, document, is_open_approval, locked_provision_start, prior_approval


def _approval_conflict():
    return jsonify(infra_error("REGISTER_JOB", "APPROVAL_IDENTITY_CONFLICT",
                               "request ID already belongs to another or unverifiable approval")), 409


def _accepted_job(request_id, job_id):
    return jsonify({"request_id": request_id, "job_id": job_id, "status": "accepted"}), 202


def _register_job(kind, request_id, username, job):
    action = JOB_ACTIONS[kind]
    key = job_key(kind, request_id)
    identity = getattr(g, "provision_approval", None) if kind == "provision" else None
    if identity and not getattr(g, "repair_strict_input", False):
        job["approval_identity"] = identity
        job["approval_token"] = uuid4().hex
        job["retry_after_job_id"] = g.provision_retry_after
    try:
        if not getattr(g, "repair_strict_input", False) and not save_job_input(action.value, key, job):
            return jsonify(infra_error(
                "REGISTER_JOB", "JOB_ALREADY_REGISTERED",
                f"{kind} job for request {request_id} is already registered and not finished",
            )), 409
    except Exception as e:
        app.logger.exception("[JOB] job input save failed")
        return jsonify(infra_error("REGISTER_JOB", "JOB_STORE_UNAVAILABLE", str(e))), 503

    # 이 START 행이 제어기가 작업을 찾는 근거이자 작업 번호(행 id)라, 기록이 실패하면 등록도 실패로 돌린다.
    # 목표 상태는 이 행에 남긴다(비밀번호 해시 제외).
    target = {k: v for k, v in job.items() if k not in ("account", "passwd_hash", "expected_hash")}
    if job.get("account"):
        target["account"] = {k: v for k, v in job["account"].items() if k != "passwd_hash"}
    try:
        job_id = log_operation(request_id=key, username=username, action=action,
                               phase=Phase.START, target_state=json.dumps(target, ensure_ascii=False),
                               start_job=True, raise_errors=True, **(
                                   {"connection": g.provision_connection} if kind == "provision" and
                                   getattr(g, "provision_connection", None) is not None else {}))
    except Exception as e:
        # A commit may have reached MySQL even if its reply was lost. The next
        # strict POST recovers the saved input or returns the committed receipt.
        if identity is None:
            delete_job_input(action.value, key)
        return jsonify(infra_error("REGISTER_JOB", "JOB_LOG_UNAVAILABLE", str(e))), 503

    if kind in ("provision", "migrate"):
        set_pod_creation_status(request_id, "started", "요청 접수")
    app.logger.info(f"[JOB] registered {kind} request_id={request_id} job_id={job_id} username={username}")
    return _accepted_job(request_id, job_id)


def _adoptable_account_uid(username: str, expected_uid, expected_gid=None):
    """원장에 같은 이름의 계정이 있고 UID 가 expected_uid 와 같으면 그 UID. 아니면 None.
    UID 가 다르면 같은 이름을 쓰던 다른 사람의 계정일 수 있어 이어받지 않는다(새로 만들려다 막힌다)."""
    if expected_uid is None:
        return None
    users = [u for line in read_passwd_lines() if (u := parse_passwd_line(line))]
    named = [u for u in users if u["name"] == username]
    if not named:
        return None
    if expected_gid is not None:
        if (len(named) != 1 or (named[0]["uid"], named[0]["gid"]) != (expected_uid, expected_gid)
                or any(u["name"] != username and u["uid"] == expected_uid for u in users)):
            raise ValueError("existing ledger UID/GID differs from requested identity or UID is ambiguous")
    return expected_uid if named[0]["uid"] == expected_uid else None


def _username_group_conflict(username: str) -> Optional[str]:
    """새 계정명이 예약 이름(RESERVED_ACCOUNT_NAMES)이나 공용 그룹 이름과 겹치면 사유를, 아니면 None 을 돌려준다.
    uid 대역(UID_MIN 이상, 공용 gid 대역 미만)의 같은 이름 그룹은 이 사용자의 개인 그룹이 남은
    것이라 계정 단계가 그대로 이어 쓴다 — 충돌로 보지 않는다."""
    if username in RESERVED_ACCOUNT_NAMES:
        return f"username is reserved by the container image or operations: {username}"
    for line in read_group_lines():
        rec = parse_group_line(line)
        if not rec or rec["name"] != username:
            continue
        if UID_MIN <= rec["gid"] < SHARED_GID_MIN:
            return None
        return f"username collides with an existing group: {username} (gid {rec['gid']})"
    return None


@app.route("/operations/provision/existing-home", methods=["POST"])
@app.route("/operations/provision", methods=["POST"])
@validate_body(ProvisionRequest)
def register_provision(body: ProvisionRequest):
    """
    생성 작업 등록 (v2.0)

    계정(선택)과 Pod 생성을 작업으로 등록하고 바로 202를 돌려준다. 실행은 제어기가 한다.
    계정이 이미 있으면 account를 빼고 보낸다. supplementary_groups은 account 여부와
    무관하게 pod 생성 후 추가된다(기존 계정 재사용 경로). 진행 상황은 GET /requests/<request_id>/status,
    작업 결과는 GET /operations/provision/<request_id>로 조회한다.
    ---
    tags:
    - Operations
    parameters:
      - in: body
        name: body
        required: true
        schema:
          $ref: '#/definitions/ProvisionRequest'
    responses:
      202: {description: 등록됨}
      400: {description: 입력 오류}
      409: {description: 같은 신청의 생성 작업이 아직 끝나지 않음}
    """
    strict = request.path.endswith("/existing-home")
    if body.retry_after_job_id is not None and not strict:
        return jsonify(infra_error("PROVISION", "INVALID_APPROVAL_RETRY", "retry requires existing-home")), 400
    if strict and not (body.home_must_exist and body.account and body.account.expected_uid is not None
                       and body.account.expected_gid is not None):
        return jsonify(infra_error("PROVISION", "EXISTING_IDENTITY_REQUIRED",
                                   "existing-home requires home_must_exist and the exact account UID/GID")), 400
    try:
        identity = approval_identity(body) if strict else None
    except ValueError as error:
        return jsonify(infra_error("PROVISION", "CONFLICTING_GROUPS", str(error))), 400
    try:
        with locked_provision_start(CLUSTER_ID, body.request_id) as (connection, previous):
            g.provision_connection = connection
            g.provision_approval = identity
            retry_after = g.provision_retry_after = body.retry_after_job_id
            if previous:
                job_id, target, phase, outcome = previous
                if strict or prior_approval(target):
                    prior = target.get("approval_identity")
                    if strict and identity == prior and retry_after == target.get("retry_after_job_id"):
                        return _accepted_job(body.request_id, job_id)
                    if not (strict and prior and retry_after == job_id and phase == "FAIL" and
                            outcome.get("approval_retry_safe") is True and prior["username"] == body.username):
                        return _approval_conflict()
            elif retry_after is not None:
                return _approval_conflict()
            if previous is None or retry_after is not None:
                # A dead writer may have left a queued input without a START.
                # An old worker can also die after its terminal SQL commit.
                pending = load_job_input(Action.PROVISION.value, body.request_id) or {}
                queued = pending.get("job") or {}
                if pending and (strict or prior_approval(queued)):
                    if (retry_after is not None and previous and target.get("approval_token")
                            and queued.get("approval_token") == target["approval_token"]):
                        update_approval_input(Action.PROVISION.value, body.request_id, target["approval_token"], "delete")
                    elif (strict and queued.get("approval_identity") == identity and
                          queued.get("retry_after_job_id") == retry_after and pending.get("state") == "queued"):
                        g.repair_strict_input = True
                        return _register_job("provision", body.request_id, body.username, queued)
                    else:
                        return _approval_conflict()
            return _register_provision_input(body)
    except (pymysql.MySQLError, RedisError, TimeoutError, ValueError, OSError):
        app.logger.exception("[JOB] provision admission lookup failed")
        return jsonify(infra_error("REGISTER_JOB", "APPROVAL_STORE_UNAVAILABLE", "cannot verify approval journal")), 503


def _register_provision_input(body):
    username = body.username
    job = {"username": username}
    if body.home_must_exist:
        job["home_must_exist"] = True
    account = body.account
    strict_route = request.path.endswith("/existing-home")
    if body.account_must_exist:
        if not (body.home_must_exist and account and account.expected_uid is not None and account.expected_gid is not None):
            return jsonify(infra_error("PROVISION", "EXISTING_IDENTITY_REQUIRED",
                                       "existing-home requires home_must_exist and the exact account UID/GID")), 400
    if account and account.expected_gid is not None:
        if username in RESERVED_ACCOUNT_NAMES or account.primary_group_name in RESERVED_ACCOUNT_NAMES:
            return jsonify(infra_error("PROVISION", "RESERVED_IDENTITY", "reserved username or primary group")), 400
        upper = min(UID_MAX or SHARED_GID_MIN - 1, SHARED_GID_MIN - 1)
        ids = (account.expected_uid, account.expected_gid)
        if CLUSTER_ID == "LAB" and any(_legacy_lab_id(i) for i in ids):
            if not (strict_route and all(_legacy_lab_id(i) for i in ids)
                    and account.primary_group_name and _ad_enabled()):
                return jsonify(infra_error("PROVISION", "LEGACY_IDENTITY_REQUIRED",
                                           "legacy LAB IDs require strict existing-home, AD and a named primary group")), 400
            if account.supplementary_groups or body.supplementary_groups:
                return jsonify(infra_error("PROVISION", "LEGACY_GROUP_CHANGE",
                                           "request group membership separately from a legacy import")), 400
            job["legacy_identity"] = {"uid": ids[0], "gid": ids[1], "group": account.primary_group_name}
        elif any(number == 65534 or not UID_MIN <= number <= upper for number in ids):
            return jsonify(infra_error("PROVISION", "IDENTITY_OUT_OF_RANGE", "UID/GID outside private account range")), 400
        if account.expected_gid != account.expected_uid and CLUSTER_ID != "LAB":
            return jsonify(infra_error("PROVISION", "SEPARATE_GID_UNSUPPORTED", "LAB node helper is required")), 400
    if (CLUSTER_ID == "LAB" and account and account.expected_gid is None and account.expected_uid is not None
            and _legacy_lab_id(account.expected_uid)):
        return jsonify(infra_error("PROVISION", "LEGACY_IDENTITY_REQUIRED", "explicit legacy UID/GID approval required")), 400
    try:
        adopted_uid = _adoptable_account_uid(username, account.expected_uid, account.expected_gid) if account else None
    except ValueError as error:
        return jsonify(infra_error("PROVISION", "EXISTING_IDENTITY_MISMATCH", str(error))), 409
    if body.account_must_exist and adopted_uid is None:
        return jsonify(infra_error("PROVISION", "EXISTING_ACCOUNT_REQUIRED", "existing matching ledger account required")), 409
    if adopted_uid is not None:
        # admin_be 의 계정 기록만 빠진 경우다(실패 작업이 계정을 남겼거나 수동 정리). 새로 만들면
        # USER_ALREADY_EXISTS 로 막히므로, 이 사용자가 쓰던 바로 그 계정이면 재사용 경로로 돌린다.
        if account.expected_gid is not None:
            groups_by_gid = [g["name"] for line in read_group_lines()
                             if (g := parse_group_line(line)) and g["gid"] == account.expected_gid]
            if len(groups_by_gid) != 1 or (account.primary_group_name and groups_by_gid != [account.primary_group_name]):
                return jsonify(infra_error("PROVISION", "EXISTING_IDENTITY_MISMATCH", "existing primary group differs")), 409
            job["adopted_gid"] = account.expected_gid
        elif not body.home_must_exist:
            set_ledger_password(username, account.password_hash())
        groups = {g.name: g.model_dump() for g in [*body.account.supplementary_groups, *body.supplementary_groups]}
        job["adopted_uid"] = adopted_uid
        if groups:
            job["supp_groups_only"] = list(groups.values())
        app.logger.warning(f"[JOB] 원장에 남은 계정을 이어받음: user={username} uid={adopted_uid}")
        return _register_job("provision", body.request_id, username, job)
    if body.account is not None:
        conflict = _username_group_conflict(username)
        if conflict:
            # 개인 그룹을 계정명으로 만들고 AD 는 사용자·그룹 이름 공간을 공유한다 — 작업으로 넘기면
            # 계정 단계에서 primary group conflict 로 실패하고 되돌리므로 등록 전에 거절한다.
            # 409 는 admin_be 가 "같은 신청의 작업이 진행 중"으로 읽으므로 400 으로 돌려준다.
            return jsonify(infra_error("PROVISION", "USERNAME_CONFLICTS_GROUP", conflict)), 400
        account = body.account
        if account.expected_uid is None:
            # Stored on new jobs; old interrupted requests keep their recovery semantics.
            job["new_home_only"] = True
        job["account"] = {
            "pg_name": account.primary_group_name or username,
            "supp_groups": [group.model_dump() for group in account.supplementary_groups],
            "gecos": account.gecos,
            "passwd_hash": account.password_hash(),
            # 원장엔 없지만 이 사람이 예전에 쓰던 uid — 계정 단계가 NAS 홈 소유자와 맞춰 보고 되돌려 준다.
            "expected_uid": account.expected_uid,
            "expected_gid": account.expected_gid,
        }

    # supplementary_groups는 account가 없을 때도 처리 (기존 계정 재사용 경로)
    if body.supplementary_groups:
        job["supp_groups_only"] = [group.model_dump() for group in body.supplementary_groups]
    
    return _register_job("provision", body.request_id, username, job)


@app.route("/operations/revoke", methods=["POST"])
@validate_body(RevokeRequest)
def register_revoke(body: RevokeRequest):
    """
    회수 작업 등록 (v2.0)

    Pod 회수(Service·NodePort·Pod·그 노드 keytab)와, delete_account가 참이면 계정·Kerberos 회수까지
    작업으로 등록하고 바로 202를 돌려준다. 홈 디렉터리는 보존한다.
    ---
    tags:
    - Operations
    parameters:
      - in: body
        name: body
        required: true
        schema:
          $ref: '#/definitions/RevokeRequest'
    responses:
      202: {description: 등록됨}
      400: {description: 입력 오류}
      409: {description: 같은 신청의 회수 작업이 아직 끝나지 않음}
    """
    username = body.username or _pod_username(body.pod_name)
    job = {"username": username, "pod_name": body.pod_name, "node_name": body.node_name,
           "delete_account": body.delete_account}
    return _register_job("revoke", body.request_id, username, job)


@app.route("/operations/migrate", methods=["POST"])
@validate_body(MigrateRequest)
def register_migrate(body: MigrateRequest):
    """
    마이그레이션 작업 등록 (v2.0)

    사용자 Pod를 다른 노드로 옮기는 작업을 등록하고 바로 202를 돌려준다. 제어기가 옮길 노드를 고르고(force면
    개선 비율을 보지 않음), 새 노드에 Pod를 만들어 준비되면 기존 Pod를 정리한다. 옮길 이유가 없으면 작업은
    성공으로 끝나고 결과의 status가 skipped다. 결과는 GET /operations/migrate/<request_id>로 조회한다.
    홈 디렉터리는 유지되고 컨테이너 안의 시스템 변경은 유지되지 않는다.

    recreate가 true면 노드를 고르지 않고 현재 노드에서 Pod를 다시 만든다(GPU 목록 갱신·재시작). 이때
    keep_changes(기본 true)면 컨테이너 변경분을 그 노드의 이미지로 구워 새 Pod에 이어 준다. 실행 중이던
    프로세스는 이어지지 않는다. 굽지 못하면 작업은 실패하고 기존 Pod는 그대로 남는다.
    image를 주면(recreate=true, keep_changes=false일 때만) 새 Pod를 그 이미지로 만들고 결과의 image에 돌려준다.
    ---
    tags:
    - Operations
    parameters:
      - in: body
        name: body
        required: true
        schema:
          $ref: '#/definitions/MigrateRequest'
    responses:
      202: {description: 등록됨}
      400: {description: 입력 오류}
      409: {description: 같은 신청의 마이그레이션 작업이 아직 끝나지 않음}
    """
    job = {"username": body.username, "pod_name": body.pod_name, "nodes": body.nodes, "force": bool(body.force),
           "recreate": bool(body.recreate), "keep_changes": body.keep_changes is not False}
    if body.min_improvement_ratio is not None:
        job["min_improvement_ratio"] = body.min_improvement_ratio
    if body.image:
        job["image"] = body.image
    if body.access_blocked:
        job["access_blocked"] = True
    job["decided_at"] = _now_ms()
    return _register_job("migrate", body.request_id, body.username, job)


@app.route("/operations/password", methods=["POST"])
@validate_body(PasswordChangeRequest)
def register_password_change(body: PasswordChangeRequest):
    """
    로그인 비밀번호 교체 작업 등록

    계정 원장(shadow), 사용자의 모든 계정 Secret, 떠 있는 모든 Pod 의 /etc/shadow 를 새 해시로 바꾸는 작업을
    등록하고 바로 202를 돌려준다. 중간에 실패하면 옛 해시로 되돌리고 작업을 실패로 끝낸다 — 실패의
    error_detail 에 되돌렸는지(rolled_back)가 남는다. Pod 가 하나도 없어도 성공이다.
    결과는 GET /operations/password/<request_id>로 조회한다.
    ---
    tags:
    - Operations
    parameters:
      - in: body
        name: body
        required: true
        schema:
          $ref: '#/definitions/PasswordChangeRequest'
    responses:
      202: {description: 등록됨}
      400: {description: 입력 오류}
      409: {description: 같은 신청의 비밀번호 교체 작업이 아직 끝나지 않음}
    """
    job = {"username": body.username, "passwd_hash": body.passwd_hash}
    return _register_job("password", body.request_id, body.username, job)


@app.route("/operations/password-tx", methods=["POST"])
@validate_body(PasswordTransactionRequest)
def register_password_transaction(body: PasswordTransactionRequest):
    # Distinct action: an older controller cannot silently ignore the guard and execute this job.
    job = {"username": body.username, "passwd_hash": body.passwd_hash, "expected_hash": body.expected_hash}
    return _register_job("password-tx", body.request_id, body.username, job)


@app.route("/operations/home", methods=["POST"])
@validate_body(HomeDeleteRequest)
def register_home_delete(body: HomeDeleteRequest):
    """
    보존 기간이 지난 홈 삭제 작업 등록

    사용이 끝난 계정의 홈을 NAS 에서 지우는 작업을 등록하고 바로 202를 돌려준다. 그 계정의 컨테이너가
    남아 있거나, 생성·이동 작업이 돌고 있거나, 홈 소유자가 expected_uid 와 다르면 지우지 않고 작업을
    실패로 끝낸다. 홈이 이미 없으면 성공이다(result.deleted 가 false). 계정과 uid 는 그대로 둔다.
    결과는 GET /operations/home/<request_id>로 조회한다.
    ---
    tags:
    - Operations
    parameters:
      - in: body
        name: body
        required: true
        schema:
          $ref: '#/definitions/HomeDeleteRequest'
    responses:
      202: {description: 등록됨}
      400: {description: 입력 오류}
      409: {description: 같은 번호의 홈 삭제 작업이 아직 끝나지 않음}
    """
    from lifecycle_steps.home import require_home_cleanup_enabled
    try:
        require_home_cleanup_enabled()
    except ValueError as exc:
        return jsonify(infra_error("DELETE_HOME", "HOME_CLEANUP_DISABLED", str(exc))), 409
    job = {"username": body.username, "expected_uid": body.expected_uid}
    return _register_job("home", body.request_id, body.username, job)


@app.route("/operations/port", methods=["POST"])
@validate_body(PortChangeRequest)
def register_port_change(body: PortChangeRequest):
    """
    추가 포트 변경 작업 등록

    떠 있는 Pod 의 추가 포트를 ports(바뀐 뒤 전체 목록)에 맞추는 작업을 등록하고 바로 202를 돌려준다.
    Pod 는 다시 만들지 않는다 — 빠진 포트의 Service 와 외부 포트를 놓고, 새 포트의 외부 포트를 잡아 Service 를
    만든다. 기본 포트(ssh·jupyter)와 noVNC 포트는 건드리지 않는다. 이미 맞춰진 조각은 그대로 두므로 실패한
    작업은 다시 등록하면 이어서 끝난다.
    결과는 GET /operations/port/<request_id>로 조회한다(result.ports 는 기본 포트를 포함한 전체 목록).
    ---
    tags:
    - Operations
    parameters:
      - in: body
        name: body
        required: true
        schema:
          $ref: '#/definitions/PortChangeRequest'
    responses:
      202: {description: 등록됨}
      400: {description: 입력 오류(예약 포트, 중복, 개수 초과 포함)}
      409: {description: 같은 번호의 포트 변경 작업이 아직 끝나지 않음}
    """
    job = {"username": body.username, "pod_name": body.pod_name,
           "ports": [p.model_dump() for p in body.ports]}
    if body.access_blocked:
        job["access_blocked"] = True
    job["decided_at"] = _now_ms()
    return _register_job("port", body.request_id, body.username, job)


@app.route("/operations/access", methods=["POST"])
@validate_body(AccessChangeRequest)
def register_access_change(body: AccessChangeRequest):
    """
    계정 접속 차단·해제 작업 등록

    계정의 모든 Pod 의 모든 접속 포트(ssh·jupyter·추가 포트)를 막거나 푸는 작업을 등록하고 바로 202를 돌려준다.
    Pod 와 외부 포트 배정은 건드리지 않는다 — Service 가 Pod 를 가리키지 않게만 바꾸므로, 풀면 같은 포트로
    다시 접속된다. 계정에 Pod 가 없으면 할 일 없이 성공으로 끝난다. 이미 맞춰진 Service 는 그대로 두므로
    실패한 작업은 다시 등록하면 이어서 끝난다. 더 나중에 등록된 작업이 이미 반대 상태로 맞춰 놓았으면 아무것도
    바꾸지 않고 ACCESS_SUPERSEDED 실패로 끝난다.
    결과는 GET /operations/access/<request_id>로 조회한다(result.services 는 대상 Service 수).
    ---
    tags:
    - Operations
    parameters:
      - in: body
        name: body
        required: true
        schema:
          $ref: '#/definitions/AccessChangeRequest'
    responses:
      202: {description: 등록됨}
      400: {description: 입력 오류}
      409: {description: 같은 번호의 접속 작업이 아직 끝나지 않음}
    """
    job = {"username": body.username, "blocked": body.blocked, "decided_at": _now_ms()}
    return _register_job("access", body.request_id, body.username, job)


@app.route("/operations/group", methods=["POST"])
@validate_body(GroupJobRequest)
def register_group_change(body: GroupJobRequest):
    """
    공용 그룹 작업 등록

    그룹 생성(op=create), 사용자의 그룹 추가(op=add)·제거(op=remove)를 작업으로 등록하고 바로 202를
    돌려준다. 제어기가 AD · 계정 원장 · 떠 있는 Pod 를 차례로 맞춘다. 이미 맞춰진 조각은
    그대로 두므로 실패한 작업은 다시 등록하면 이어서 끝난다. 이름 충돌·없는 사용자나 그룹처럼 다시 해도
    같은 결과인 입력은 등록하지 않고 바로 거절한다.
    결과는 GET /operations/group/<request_id>로 조회한다(create 는 result.gid 에 배정된 번호).
    ---
    tags:
    - Operations
    parameters:
      - in: body
        name: body
        required: true
        schema:
          $ref: '#/definitions/GroupJobRequest'
    responses:
      202: {description: 등록됨}
      400: {description: 입력 오류}
      404: {description: 사용자 또는 그룹 없음}
      409: {description: 이름·번호 충돌, 기본 그룹 제거, 또는 같은 번호의 작업이 아직 끝나지 않음}
    """
    try:
        if body.op == "create":
            check_group_create(body.name, body.gid, body.members)
            job = {"op": "create", "username": body.username or body.name, "name": body.name,
                   "gid": body.gid, "members": body.members}
        elif body.op == "add":
            check_group_add(body.username, body.groups)
            job = {"op": "add", "username": body.username, "groups": body.groups}
        else:
            check_group_remove(body.username, body.name)
            job = {"op": "remove", "username": body.username, "name": body.name}
    except StepFailed as e:
        return jsonify(e.body), e.status
    return _register_job("group", body.request_id, job["username"], job)


@app.route("/operations/<kind>/<request_id>", methods=["GET"])
def get_job_result(kind, request_id):
    """
    작업 결과 조회 (v2.0)

    phase: none(등록 이력 없음) / START(대기·실행 중) / SUCCESS / FAIL / UNKNOWN

    성공한 작업은 만든 자원을 result로 함께 돌려준다(생성: 계정 uid·gid, Pod 이름·노드, 외부 포트
    목록 — 포트는 internal_port·external_port·usage_purpose). 하루가 지나면 result는 사라지고 phase만 남는다.
    ---
    tags:
    - Operations
    parameters:
      - {in: path, name: kind, required: true, type: string, enum: [provision, revoke, migrate, password, group, home, port, access]}
      - {in: path, name: request_id, required: true, type: string}
    responses:
      200: {description: 조회 성공}
      404: {description: 알 수 없는 작업 종류}
    """
    action = JOB_ACTIONS.get(kind)
    if action is None:
        return jsonify(infra_error("GET_JOB", "UNKNOWN_JOB_KIND", f"unknown job kind {kind!r}")), 404
    key = job_key(kind, request_id)
    conn = get_log_db_connection()
    try:
        with conn.cursor() as cur:
            if kind == "provision":
                query = ("SELECT op.phase, op.error_code, op.created_at, op.job_id, op.username, "
                         "op.target_state, origin.target_state FROM operation_log op "
                         "LEFT JOIN operation_log origin ON origin.id=op.job_id "
                         "WHERE op.request_id=%s AND op.action=%s ORDER BY op.id DESC LIMIT 1")
            else:
                query = ("SELECT phase, error_code, created_at, job_id FROM operation_log "
                         "WHERE request_id=%s AND action=%s ORDER BY id DESC LIMIT 1")
            cur.execute(query, (str(key), action.value))
            row = cur.fetchone()
    finally:
        conn.close()
    if row is None:
        return jsonify({"request_id": request_id, "kind": kind, "phase": "none"}), 200
    if kind != "provision":
        phase, error_code, created_at, job_id = row
        return jsonify({"request_id": request_id, "kind": kind, "job_id": job_id, "phase": phase,
                        "error_code": error_code, "updated_at": str(created_at),
                        "result": load_job_result(action.value, key)}), 200
    phase, error_code, created_at, job_id, username, terminal, origin = row
    result = None
    stored = document(terminal)
    receipt = document(origin)
    if phase == Phase.SUCCESS.value:
        if "result" in stored:
            result = stored["result"]
        else:
            # Old releases cached by request alone; only an unambiguous,
            # single-attempt result can be assigned to a pre-upgrade job.
            old = load_job_result(action.value, key)
            if old is not None:
                conn = get_log_db_connection()
                try:
                    with conn.cursor() as cur:
                        cur.execute("SELECT COUNT(*), MAX(id) FROM operation_log WHERE request_id=%s "
                                    "AND action=%s AND phase='START' AND job_id=id", (str(key), action.value))
                        count, only = cur.fetchone()
                        if count == 1 and only == job_id:
                            result = old
                finally:
                    conn.close()
    return jsonify({"request_id": request_id, "kind": kind, "job_id": job_id, "username": username, "phase": phase,
                    "error_code": error_code, "updated_at": str(created_at),
                    "approval_identity": receipt.get("approval_identity"), "retry_after_job_id": receipt.get("retry_after_job_id"),
                    "approval_retry_safe": phase == "FAIL" and stored.get("approval_retry_safe") is True,
                    "result": result}), 200


# 한 신청에서 돌려줄 최근 작업 수. 재승인·재회수가 반복돼도 응답이 커지지 않게 한다.
JOB_STEPS_MAX_JOBS = 5
# 단계 기록 요약에 내보내도 되는 근거 항목. 접근 시험 근거에는 노드 내부 주소, NAS 마운트 경로,
# 명령 출력이 섞여 있어 그대로 내보내지 않는다(이 기록은 관리자 화면에 보인다).
_STEP_SUMMARY_KEYS = ("expected_uid", "requested", "visible", "node", "placed_in_candidates", "roundtrip",
                      "owner_uid", "connected", "reason", "likely_cause", "step", "compensation",
                      "interrupted_after", "unknown", "degraded", "rc", "stat_rc",
                      # 컨테이너 준비 대기: 이미지 새로 받음/노드에 있던 이미지, 받은 시간·크기, 재시도 횟수
                      "image_source", "image_pull_seconds", "image_size_mb", "mount_retries", "restarts")
_INTERNAL_ADDRESS = re.compile(r"\d{1,3}(\.\d{1,3}){3}|:/")
_TERMINAL_PHASES = (Phase.SUCCESS.value, Phase.FAIL.value, Phase.UNKNOWN.value)


def _step_summary(detail):
    try:
        data = json.loads(detail) if detail else None
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    summary = {}
    for key in _STEP_SUMMARY_KEYS:
        value = data.get(key)
        if value is None or isinstance(value, (dict, list)):
            continue
        if isinstance(value, str):
            if _INTERNAL_ADDRESS.search(value):
                continue
            value = value[:120]
        summary[key] = value
    return summary or None


def _utc_iso(ts):
    # operation_log.created_at은 UTC로 저장된다.
    return ts.isoformat() + "Z" if isinstance(ts, datetime) else (str(ts) if ts is not None else None)


@app.route("/operations/<kind>/<request_id>/steps", methods=["GET"])
def get_job_steps(kind, request_id):
    """
    작업 단계 기록 조회 (v2.0)

    한 신청의 생성(provision) 또는 회수(revoke) 작업을 최근 순으로 최대 5개, 작업마다 단계별 결과를
    시각순으로 돌려준다. 단계는 끝난 행(SUCCESS/FAIL/RETRY/UNKNOWN)만 담는다. 접근 시험 근거는 화면에
    보여도 되는 항목만 summary로 요약한다(내부 주소·마운트 경로·명령 출력 제외). 관리자 인증은 이 API를
    부르는 admin_be가 맡는다.
    ---
    tags:
    - Operations
    parameters:
      - {in: path, name: kind, required: true, type: string, enum: [provision, revoke, migrate, password]}
      - {in: path, name: request_id, required: true, type: string}
    responses:
      200: {description: 조회 성공 — 작업이 없으면 jobs가 빈 목록}
      404: {description: 알 수 없는 작업 종류}
    """
    action = JOB_ACTIONS.get(kind)
    if action is None:
        return jsonify(infra_error("GET_JOB", "UNKNOWN_JOB_KIND", f"unknown job kind {kind!r}")), 404
    conn = get_log_db_connection()
    try:
        with conn.cursor() as cur:
            # 작업 시작 행은 자기 id가 작업 번호다.
            cur.execute(
                "SELECT id FROM operation_log WHERE request_id=%s AND action=%s AND phase=%s AND job_id=id "
                "ORDER BY id DESC LIMIT %s",
                (str(job_key(kind, request_id)), action.value, Phase.START.value, JOB_STEPS_MAX_JOBS),
            )
            job_ids = [r[0] for r in cur.fetchall()]
            rows = []
            if job_ids:
                marks = ",".join(["%s"] * len(job_ids))
                cur.execute(
                    "SELECT job_id, action, phase, attempt, resource_type, error_code, error_detail, created_at "
                    f"FROM operation_log WHERE job_id IN ({marks}) ORDER BY id",
                    tuple(job_ids),
                )
                rows = cur.fetchall()
    finally:
        conn.close()

    jobs = {job_id: {"job_id": job_id, "started_at": None, "finished_at": None, "phase": Phase.START.value,
                     "error_code": None, "steps": []} for job_id in job_ids}
    probe_actions = (Action.VERIFY_ACCESS.value, Action.VERIFY_REVOKED.value)
    for job_id, act, phase, attempt, resource_type, error_code, detail, created_at in rows:
        job = jobs.get(job_id)
        if job is None:
            continue
        at = _utc_iso(created_at)
        if act == action.value and phase == Phase.START.value:
            job["started_at"] = at
            continue
        if act != action.value and phase == Phase.START.value:
            continue  # 단계 시작 행은 끝 행과 짝이라 끝 행만 담는다
        if act == action.value and phase in _TERMINAL_PHASES:
            job.update(finished_at=at, phase=phase, error_code=error_code)
        job["steps"].append({
            "at": at, "action": act, "phase": phase, "attempt": attempt,
            "probe": resource_type if act in probe_actions else None,
            # 재시도 행의 resource_type은 다시 돌린 단계 이름이다
            "step": resource_type if phase == Phase.RETRY.value else None,
            # 그 밖의 행은 단계가 다룬 대상(account·groups·new_groups·replication 등) — 같은 action 이라도
            # 화면이 계정 생성과 공유 그룹 반영을 가려 보여 줄 수 있게 한다.
            "resource": resource_type if act not in probe_actions and phase != Phase.RETRY.value else None,
            "error_code": error_code, "summary": _step_summary(detail),
        })
    return jsonify({"request_id": str(request_id), "kind": kind,
                    "jobs": [jobs[job_id] for job_id in job_ids]}), 200



if KUBERNETES_CLIENT_VALIDATE_AT_STARTUP:
    # Helm 배포는 이 검사를 켠다. ServiceAccount 토큰/CA가 잘못된 Pod가 readiness만
    # 통과한 뒤 첫 사용자 작업에서야 실패하지 않도록 프로세스 시작 자체를 중단한다.
    load_k8s()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000)
