"""
v1.0: operation_log(log-mysql/operation_state_db)에 기록

main.py의 실제 계정/Pod 생성 로직은 변경되지 않으며,
그 로직 사이사이에 log_operation() 호출만 끼워 넣는 방식으로 사용해 로그를 기록
"""
from contextvars import ContextVar
from enum import Enum

from flask import current_app as app

from utils import get_log_db_connection
from adapters import fault_injection
from adapters.bg_img_redis import r as _redis

# 기록 실패(유실) 카운터 — 스택 자기 Redis 에 쌓이고 stack-down 때 함께 사라진다.
# gunicorn 워커 4개 + 제어기가 별도 프로세스라 메모리 카운터로는 합산이 안 된다.
_WRITE_FAILURES_KEY = "oplog:write_failures"


def _count_write_failure():
    """이력 기록 실패를 센다. 카운터 자신이 흐름을 막으면 안 되므로 실패는 무시한다 —
    이중 실패(로그 DB·Redis 동시 다운)의 최후 백업은 호출부의 app.logger 행이다."""
    try:
        _redis.incr(_WRITE_FAILURES_KEY)
    except Exception:
        pass


def write_failure_count():
    """/health 노출용 누적 유실 건수. 조회 불능은 0(유실 없음)과 구분해 None."""
    try:
        return int(_redis.get(_WRITE_FAILURES_KEY) or 0)
    except Exception:
        return None


# 제어기가 지금 실행 중인 작업의 번호(작업 시작 행의 id). 제어기가 작업을 실행하는 동안 여기에 두면
# 그 사이의 모든 기록에 job_id가 붙어, 단계 함수가 작업 번호를 몰라도 된다. 동기 엔드포인트는 비어 있다.
current_job_id = ContextVar("current_job_id", default=None)
# 실행 중 단계의 시도 번호(v2.1). 재시도 엔진이 단계를 다시 돌릴 때 올려 두면, 단계 안의 모든
# log_operation 호출이 attempt 인자 없이도 그 시도 번호로 기록된다.
current_attempt = ContextVar("current_attempt", default=1)
# 실행 중 단계의 함수 이름. 재시도 엔진이 단계를 부르는 동안 둔다. 장애 주입(X6)이 이 기록이
# 어느 단계 안에서 나왔는지 알기 위해 쓴다.
current_step = ContextVar("current_step", default=None)


def _fault_x6(username):
    """X6 sigkill_before_journal: 장전된 단계의 자원 SUCCESS 행을 쓰기 직전에 제어기를 끝낸다. 발동 표시가 kill 보다 먼저 커밋된다.
    스위치가 꺼져 있으면 fault_injection 이 DB 를 보지 않고 곧바로 돌아온다."""
    step = current_step.get()
    if step is None:
        return
    row = fault_injection.armed(username, step, "X6", "sigkill_before_journal")
    if row is not None and fault_injection.mark_fired(row["id"]):
        fault_injection.kill_process()


class Action(str, Enum):
    """
    action 속성에 들어갈 값 전체 목록
    """

    CREATE_ACCOUNT = "CREATE_ACCOUNT"
    # 계정 생성 단계에서 계정 다음에 이어지는 두 단계. 계정과 action을
    # 나눠야 단계별 소요시간이 따로 잡히고, 어느 단계에서 실패했는지가 action만으로 드러난다.
    CREATE_HOME = "CREATE_HOME"
    CREATE_KRB5_PRINCIPAL = "CREATE_KRB5_PRINCIPAL"
    FETCH_USER_CONFIG = "FETCH_USER_CONFIG"  # WAS에서 사용자 설정 조회
    SELECT_NODE = "SELECT_NODE"              # Prometheus 기반 노드 선택
    ALLOCATE_NODEPORT = "ALLOCATE_NODEPORT"
    CREATE_POD_K8S = "CREATE_POD_K8S"
    WAIT_READY = "WAIT_READY"
    DEPLOY_KRB5 = "DEPLOY_KRB5"
    CREATE_SERVICE = "CREATE_SERVICE"
    DELETE_SERVICE = "DELETE_SERVICE"
    RELEASE_NODEPORT = "RELEASE_NODEPORT"
    DELETE_POD_K8S = "DELETE_POD_K8S"
    # 회수 경로. Pod/Service/NodePort 제거만 기록하면 계정과 인증 정보가 실제로 지워졌는지를
    # 이력에서 확인할 수 없다 — 회수 완료로 기록됐는데 접근 경로가 남는 경우를 판별하려면
    # 이 세 단계가 함께 남아야 한다.
    DELETE_ACCOUNT = "DELETE_ACCOUNT"
    DELETE_HOME = "DELETE_HOME"
    REMOVE_KRB5 = "REMOVE_KRB5"
    # 접근 검증(VERIFY_MODE=full, v3.0). resource_type이 시험 이름, error_detail이 관찰 근거다.
    VERIFY_ACCESS = "VERIFY_ACCESS"
    VERIFY_REVOKED = "VERIFY_REVOKED"
    # v2.0 작업 단위 행. 작업 등록 시 START, 제어기가 작업을 끝내면 SUCCESS/FAIL/UNKNOWN.
    # 제어기는 START만 있고 끝이 없는 행으로 아직 끝나지 않은 작업을 찾는다.
    PROVISION = "PROVISION"
    REVOKE = "REVOKE"
    MIGRATE = "MIGRATE"
    # 로그인 비밀번호 교체. 컨테이너 신청이 아니라 비밀번호 재설정 신청에 딸린 작업이라 request_id에 접두어가 붙는다.
    CHANGE_PASSWORD = "CHANGE_PASSWORD"
    PASSWORD_TRANSACTION = "PASSWORD_TRANSACTION"
    # 공용 그룹 생성·멤버 추가·제거. admin_be 그룹 작업 번호에 딸린 작업이라 request_id에 접두어가 붙는다.
    CHANGE_GROUP = "CHANGE_GROUP"
    # 보존 기간이 지난 홈 삭제. admin_be 홈 정리 번호에 딸린 작업이라 request_id에 접두어가 붙는다.
    # 실제로 지운 단계는 DELETE_HOME 으로 따로 남는다(홈이 이미 없으면 남지 않는다).
    PURGE_HOME = "PURGE_HOME"
    # 떠 있는 Pod 의 추가 포트 변경. admin_be 포트 작업 번호에 딸린 작업이라 request_id에 접두어가 붙는다.
    CHANGE_PORT = "CHANGE_PORT"
    # 계정의 접속 차단·해제. admin_be 접속 작업 번호에 딸린 작업이라 request_id에 접두어가 붙는다.
    CHANGE_ACCESS = "CHANGE_ACCESS"
    # 컨테이너 준비 대기(WAIT_READY) 안의 세부 단계. Pod 이벤트로 판정하며 다른 단계와 같이 START/SUCCESS/FAIL로 남는다.
    PULL_IMAGE = "PULL_IMAGE"            # 노드에 이미지를 받는 중 (이미 있으면 기록되지 않음)
    START_CONTAINER = "START_CONTAINER"  # 이미지 준비 뒤 컨테이너 생성·시작·준비 확인
    MOUNT_VOLUME = "MOUNT_VOLUME"        # 볼륨 마운트 재시도 중
    # 같은 노드에서 Pod를 다시 만들기 전에 컨테이너 변경분을 그 노드의 이미지로 굽는다.
    COMMIT_IMAGE = "COMMIT_IMAGE"
    # Pod 별 독립 NFS client. Pod 를 만들기 전에 노드가 그 Pod 전용 NFS client 로 NAS 를 마운트하고(ATTACH),
    # Pod 를 지운 뒤 노드에서 지운다(DETACH). Kerberos 를 쓰는 환경에서 기록된다.
    ATTACH_POD_NFS = "ATTACH_POD_NFS"
    DETACH_POD_NFS = "DETACH_POD_NFS"


class Phase(str, Enum):
    START = "START"
    SUCCESS = "SUCCESS"
    FAIL = "FAIL"
    RETRY = "RETRY"
    # 요청은 나갔으나 응답을 못 받아 실제로 실행됐는지 알 수 없음(timeout). FAIL과 구분한다 (v2.0)
    UNKNOWN = "UNKNOWN"


def _lookup_elapsed_ms(conn, request_id, action, attempt):
    """
    같은 (request_id, action, attempt)의 가장 최근 START 행으로부터 지금까지 걸린 시간(ms)
    duration_ms 계산에 사용

    START 행의 created_at은 MySQL 서버 시계로 찍힌다. 끝 시각을 파이썬 쪽 datetime.now()로
    잡으면 config-server Pod와 MySQL Pod의 시계나 시간대 설정이 다를 때 값이 통째로
    어긋나므로(TZ가 한쪽에만 설정되면 9시간), 양쪽 끝을 모두 DB 시계로 잰다.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT TIMESTAMPDIFF(MICROSECOND, created_at, NOW(3)) DIV 1000 "
            "FROM operation_log "
            "WHERE request_id=%s AND action=%s AND attempt=%s AND phase=%s "
            "ORDER BY id DESC LIMIT 1",
            (request_id, action, attempt, Phase.START.value),
        )
        row = cur.fetchone()
        return int(row[0]) if row and row[0] is not None else None


def log_operation(
    *,
    request_id,
    username,
    action,
    phase,
    pod_name=None,
    node_name=None,
    resource_type=None,
    attempt=1,
    duration_ms=None,
    error_code=None,
    error_detail=None,
    raise_errors=False,
    job_id=None,
    target_state=None,
    start_job=False,
    connection=None,
    timeouts=None,
):
    """
    operation_log에 한 줄 기록. 절대 예외를 밖으로 던지지 않음
    로깅 실패가 실제 계정/Pod 생성 흐름을 막으면 안 되므로 실패하면 app.logger에만 남김

    duration_ms를 안 넘기고 phase가 SUCCESS/FAIL이면,
    같은 (request_id, action, attempt)의 START로부터 걸린 시간을 DB 시계로 계산해 채움

    job_id를 안 넘기면 current_job_id(제어기가 실행 중인 작업)를 쓴다. start_job=True면 이 행이 작업의
    시작 행이라 job_id를 자기 id로 채운다. 기록한 행의 id를 돌려준다(실패하면 None).

    raise_errors=True면 기록 실패를 호출자에게 다시 던진다. 작업 등록처럼 이 행 자체가
    이후 처리의 근거인 경우에만 쓴다.

    timeouts=dict(connect_timeout=..., read_timeout=..., write_timeout=...)를 넘기면 그 값으로 DB에
    연결한다. 기본(None)은 제한 없음 — 대부분의 호출부는 계정 파일 잠금 밖에서 실행돼 이 기록이
    늦어져도 다른 작업을 막지 않는다. 잠금을 쥔 채 기록하는 호출부(계정 삭제 성공 등, #213)만 이 값을
    넘겨, 로그 DB가 멈춰도 잠금을 오래 쥐고 있지 않게 한다.
    """
    action_value = action.value if isinstance(action, Action) else action
    phase_value = phase.value if isinstance(phase, Phase) else phase
    # admin_be는 신청 PK를 숫자로 보낸다. 컬럼이 VARCHAR라 숫자 그대로 비교하면 MySQL이
    # 컬럼 쪽을 숫자로 변환해 인덱스를 못 타고, 숫자로 시작하는 다른 키와도 같다고 판정할
    # 수 있으므로 기록·조회 모두 문자열로 맞춘다.
    request_id = str(request_id)
    if job_id is None:
        job_id = current_job_id.get()
    if attempt == 1:
        attempt = current_attempt.get()
    if phase_value == Phase.SUCCESS.value and resource_type:
        _fault_x6(username)

    conn = None
    try:
        conn = connection if connection is not None else get_log_db_connection(**(timeouts or {}))

        if duration_ms is None and phase_value in (Phase.SUCCESS.value, Phase.FAIL.value, Phase.UNKNOWN.value):
            duration_ms = _lookup_elapsed_ms(conn, request_id, action_value, attempt)

        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO operation_log "
                "(job_id, request_id, username, pod_name, node_name, resource_type, "
                " action, phase, attempt, duration_ms, error_code, error_detail, target_state) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    job_id, request_id, username, pod_name, node_name, resource_type,
                    action_value, phase_value, attempt, duration_ms,
                    error_code, error_detail, target_state,
                ),
            )
            row_id = cur.lastrowid
            if start_job:
                cur.execute("UPDATE operation_log SET job_id=%s WHERE id=%s", (row_id, row_id))
        conn.commit()
        return row_id

    except Exception:
        app.logger.exception(
            f"[OPERATION LOG] insert failed request_id={request_id} "
            f"action={action_value} phase={phase_value}"
        )
        _count_write_failure()
        if raise_errors:
            raise
    finally:
        if conn is not None and connection is None:
            conn.close()
