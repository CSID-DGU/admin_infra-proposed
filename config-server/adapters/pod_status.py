import os
import json
import redis
from redis.backoff import NoBackoff
from redis.retry import Retry
from datetime import datetime, timezone

REDIS_HOST = os.getenv("REDIS_HOST", "redis-bg-master.ailab-infra.svc.cluster.local")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
REDIS_DB = int(os.getenv("REDIS_DB", "0"))

# 이 저장소가 멈췄을 때 서버까지 함께 멈추지 않도록 짧은 제한을 둔다. 여기 담는 값은 같은 클러스터
# 안에서 밀리초 단위로 오가므로, 이 시간을 넘긴다면 저장소 쪽 문제다. 제한이 없으면 저장소가 사라졌을
# 때 연결 시도가 20초 넘게 매달리고, /health까지 그 시간을 물어 준비 상태 점검(5초)을 넘긴다 —
# 실제로 그 때문에 배포가 10분을 기다린 뒤 실패했다.
REDIS_TIMEOUT_SEC = float(os.getenv("REDIS_TIMEOUT_SEC", "2"))

r = redis.Redis(host=REDIS_HOST, port=REDIS_PORT, db=REDIS_DB, decode_responses=True,
                socket_connect_timeout=REDIS_TIMEOUT_SEC, socket_timeout=REDIS_TIMEOUT_SEC,
                # 이 판(8.x)은 연결 오류를 기본 10회까지 다시 시도한다. 그러면 위 제한이 시도마다
                # 곱해져 저장소가 사라졌을 때 한 번의 호출이 17초씩 걸렸다. 다시 시도해도 살아나지
                # 않는 상황이므로 끄고, 제한 시간이 곧 최대 대기가 되게 한다.
                retry=Retry(NoBackoff(), 0))

STATUS_TTL_SEC = 3600  # 완료/실패 후에도 조회 가능하도록 1시간 유지, 이후 자동 만료


def set_pod_creation_status(key_value, stage: str, message: str = "") -> None:
    # key_value는 생성 작업에서는 request_id, migrate 경로에서는 아직 username이다
    # (한 사용자가 Pod를 여러 개 동시에 만들 수 있게 되면서, username 하나로는 서로 다른
    # 생성 시도의 진행 상황이 같은 키에서 덮어써져 구분이 안 됐다).
    key = f"pod_status:{key_value}"
    data = {
        "stage": stage,
        "message": message,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        r.set(key, json.dumps(data), ex=STATUS_TTL_SEC)
    except Exception:
        pass  # 상태 조회는 부가 기능 — Redis 장애가 pod 생성 자체를 막으면 안 됨


def get_pod_creation_status(key_value):
    key = f"pod_status:{key_value}"
    raw = r.get(key)
    if raw is None:
        return None
    return json.loads(raw)


# ---------- v2.0 작업 입력 ----------
# 작업 등록 API가 저장하고 제어기가 꺼내 쓴다. 진행 상황과 달리 만료시키지 않고 작업이 끝나면
# 제어기가 지운다(실험 스택은 이 Redis에 영속화를 켜 두어 Redis가 재시작돼도 남는다).
# 진행 상황 저장과 달리 실패를 삼키지 않는다 — 저장이 안 되면 작업 등록 자체가 실패해야 한다.

def _job_key(action, request_id):
    return f"op_job:{action}:{request_id}"


def save_job_input(action, request_id, job) -> bool:
    """같은 작업이 이미 등록돼 있으면 덮어쓰지 않고 False."""
    return bool(r.set(_job_key(action, request_id), json.dumps({"state": "queued", "job": job}), nx=True))


def load_job_input(action, request_id):
    raw = r.get(_job_key(action, request_id))
    return json.loads(raw) if raw else None


def mark_job_running(action, request_id):
    key = _job_key(action, request_id)
    raw = r.get(key)
    if raw:
        stored = json.loads(raw)
        stored["state"] = "running"
        r.set(key, json.dumps(stored))


def mark_job_done(action, request_id, result):
    """작업은 끝났지만 결과 행 기록에 실패했을 때, 결과를 들고 "done"으로 남긴다(다음 바퀴에 기록만 재시도)."""
    key = _job_key(action, request_id)
    raw = r.get(key)
    stored = json.loads(raw) if raw else {}
    stored.update(state="done", result=result)
    r.set(key, json.dumps(stored))


def delete_job_input(action, request_id):
    r.delete(_job_key(action, request_id))


# 작업이 만든 자원. admin_be가 작업 결과를 받아 신청 기록에 반영하는 데 쓴다(계정 uid/gid, Pod 이름·
# 노드, 외부 포트). 작업 결과 행에는 남지 않는 값이라 따로 둔다. 신청 처리에 쓰고 나면 필요 없어
# 만료시킨다. 진행 상황과 같이 저장 실패는 삼킨다 — 부가 정보 저장이 작업 결과 기록을 막으면 안 된다.
JOB_RESULT_TTL_SEC = int(os.getenv("JOB_RESULT_TTL_SEC", str(24 * 3600)))


def _job_result_key(action, request_id):
    return f"op_job_result:{action}:{request_id}"


def save_job_result(action, request_id, detail) -> None:
    try:
        r.set(_job_result_key(action, request_id), json.dumps(detail), ex=JOB_RESULT_TTL_SEC)
    except Exception:
        pass


def load_job_result(action, request_id):
    try:
        raw = r.get(_job_result_key(action, request_id))
    except Exception:
        return None
    return json.loads(raw) if raw else None


def update_approval_input(action, request_id, token, state, result=None):
    """Mutate only this generation, including when a late worker finishes."""
    key = _job_key(action, request_id)
    with r.pipeline() as pipe:
        while True:
            try:
                pipe.watch(key)
                raw = pipe.get(key)
                stored = json.loads(raw) if raw else {}
                if (stored.get("job") or {}).get("approval_token") != token:
                    return False
                pipe.multi()
                if state == "delete":
                    pipe.delete(key)
                else:
                    stored["state"] = state
                    if state == "done":
                        stored["result"] = result
                    pipe.set(key, json.dumps(stored))
                pipe.execute()
                return True
            except redis.WatchError:
                continue
