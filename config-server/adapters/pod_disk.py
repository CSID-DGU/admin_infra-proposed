"""사용자 Pod 로컬 디스크(홈 밖) 사용량 점검에 쓰는 순수 함수와 kubelet 조회.

Pod 의 홈 밖(/var/tmp, 직접 설치한 패키지 등)은 노드 로컬 디스크의 컨테이너 쓰기 영역에 쌓인다. 합이 Pod 의
ephemeral-storage 한도를 넘으면 kubelet 이 Pod 를 쫓아내고 컨테이너를 지운다 — 홈 밖의 데이터가 모두 사라진다
(2026-12-04 LAB duong 의 Pod 두 개). 사용량은 kubelet 이 쫓아낼 때 쓰는 값과 같은 /stats/summary 의
ephemeral-storage 를 읽는다.

kubelet 은 노드마다 스스로 서명한 인증서를 쓰므로 인증서를 검증할 수 없다. 그래서 이 조회에는 config-server 의
토큰(Pod exec 권한이 있다)을 쓰지 않고, nodes/stats 읽기만 할 수 있는 전용 계정의 토큰을 쓴다 — 가로채이더라도
노드 통계밖에 볼 수 없다.
"""
import warnings

import requests
import urllib3

# 기존 70% WARNING 기록을 그대로 이어받는다.
LEVELS = ("WARNING", "ALERT", "CRITICAL")
LABELS = {"NORMAL": "정상", "WARNING": "주의", "ALERT": "경고", "CRITICAL": "긴급"}


def pod_limit_bytes(pod):
    """Pod 의 ephemeral-storage 한도(바이트). kubelet 은 컨테이너 한도의 합과 Pod 전체 사용량을 견준다.
    한도가 없는 컨테이너가 하나라도 있으면 Pod 한도가 없는 것이라 None."""
    from kubernetes.utils import parse_quantity
    total = 0
    for container in pod.spec.containers or []:
        limits = (container.resources.limits if container.resources else None) or {}
        value = limits.get("ephemeral-storage")
        if value is None:
            return None
        total += int(parse_quantity(value))
    return total or None


def level_for(used, limit, warn_ratio, crit_ratio, previous=None):
    """상승은 70/80/90%, 하락은 65/75/85% 미만. 여러 단계를 건너뛰어도 마지막 단계만 반환."""
    if not limit or used is None:
        return None
    ratio = used / limit
    # 각 경계는 이미 넘어선 경우에만 해제 기준(5%p 낮은 값)을 적용한다.
    rank = LEVELS.index(previous) if previous in LEVELS else -1
    thresholds = (warn_ratio, 0.80, crit_ratio)
    for i in reversed(range(len(LEVELS))):
        threshold = thresholds[i]
        if ratio >= (round(threshold - 0.05, 10) if rank >= i else threshold):
            return LEVELS[i]
    return "NORMAL" if previous in LEVELS else None


def should_notify(record, level, now, interval_sec):
    if level is None:
        return False
    if not record or level != record["level"]:
        return True
    return level == "CRITICAL" and now - record["at"] >= interval_sec


def top_dirs(du_output, limit=5, min_bytes=100 * 1024 ** 2):
    """`du -xb --max-depth=N 경로…` 출력에서 많이 쓰는 폴더를 고른다. 바로 아래 폴더 하나가 절반 이상을 차지하는
    폴더는 그 아래 폴더로 대신한다(/var/tmp 16G 보다 /var/tmp/openresearch/shared-envs 11G 가 쓸모 있다)."""
    entries = []
    for line in (du_output or "").splitlines():
        size, _, path = line.strip().partition("\t")
        if not size.isdigit() or not path.startswith("/"):
            continue
        entries.append((path.rstrip("/") or "/", int(size)))
    sizes = dict(entries)

    def has_big_child(path, size):
        prefix = path + "/"
        return any(p.startswith(prefix) and s * 2 >= size for p, s in sizes.items() if p != path)

    # 100MiB 보다 작은 폴더는 정리 대상으로 쓸모가 없어 보여 주지 않는다.
    picked = [(p, s) for p, s in sizes.items() if s >= min_bytes and not has_big_child(p, s)]
    picked.sort(key=lambda e: (-e[1], e[0]))
    return [{"path": p, "bytes": s} for p, s in picked[:limit]]


def gib(value):
    return f"{value / 1024 ** 3:.1f}"


def terminal_message(username, used, limit, dirs, level, previous=None):
    """컨테이너 터미널(wall·로그인 안내)에 띄울 글. 메일·DM 과 같은 내용을 짧게."""
    stage = LABELS[level]
    if previous in LEVELS and previous != level:
        stage = LABELS[previous] + " → " + stage
    head = f"[Provi {stage}] 홈 밖 디스크 사용량 안내"
    if level == "CRITICAL":
        head += " 곧 컨테이너가 멈춥니다."
    lines = [
        head,
        f"  홈 밖 사용량: {gib(used)}GB / 한도 {gib(limit)}GB ({round(100 * used / limit)}%)",
        f"  한도를 넘으면 컨테이너가 멈추고 홈(/home/{username}) 밖의 파일과 직접 설치한 프로그램이 지워집니다.",
    ]
    if dirs:
        lines.append("  많이 쓰는 폴더:")
        lines += [f"    {d['path']}  {gib(d['bytes'])}GB" for d in dirs]
    lines.append("  필요 없는 파일은 지우고, 필요한 파일과 프로그램의 데이터·캐시 경로는 홈 아래로 옮겨 주세요.")
    lines.append("  (같은 안내를 메일과 Slack으로도 보냈습니다)")
    return "\n".join(lines) + "\n"


def fetch_pod_usage(node_ip, token, namespace, port=10250, timeout=10):
    """노드 kubelet 의 /stats/summary 에서 namespace Pod 들의 ephemeral-storage 사용량(바이트)을 읽는다.
    {pod 이름: 바이트}. kubelet 인증서는 노드가 스스로 서명해 검증하지 않는다(모듈 설명 참고)."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", urllib3.exceptions.InsecureRequestWarning)
        resp = requests.get(f"https://{node_ip}:{port}/stats/summary",
                            headers={"Authorization": f"Bearer {token}"}, verify=False, timeout=timeout)
    resp.raise_for_status()
    usage = {}
    for pod in resp.json().get("pods", []):
        ref = pod.get("podRef") or {}
        used = (pod.get("ephemeral-storage") or {}).get("usedBytes")
        if ref.get("namespace") == namespace and used is not None:
            usage[ref.get("name")] = int(used)
    return usage
