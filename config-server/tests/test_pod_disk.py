"""Pod 로컬 디스크(홈 밖) 사용량 경고 — 단계 판정, 재알림, 큰 폴더 고르기, 알림 경로."""
import types

import pytest

import check_gpu_pods as c
from adapters import pod_disk
from adapters.gpu_check_state import CheckState

NS = types.SimpleNamespace
GIB = 1024 ** 3


def _pod(name="ailab-u-1", user="u", node="n1", limit="50Gi", request_id="24", phase="Running"):
    res = NS(limits={"ephemeral-storage": limit} if limit else {})
    return NS(metadata=NS(name=name, labels={"username": user}, deletion_timestamp=None,
                          annotations={"ailab.dgu/request-id": request_id} if request_id else {}),
              spec=NS(node_name=node, containers=[NS(name="shell", resources=res)]),
              status=NS(phase=phase))


def test_pod_limit_sums_containers_and_is_none_without_a_limit():
    assert pod_disk.pod_limit_bytes(_pod()) == 50 * GIB
    assert pod_disk.pod_limit_bytes(_pod(limit=None)) is None


@pytest.mark.parametrize("used,level", [(34, None), (35, "WARNING"), (40, "ALERT"), (44.9, "ALERT"), (45, "CRITICAL"), (60, "CRITICAL")])
def test_level_by_ratio_of_limit(used, level):
    assert pod_disk.level_for(used * GIB, 50 * GIB, 0.7, 0.9) == level


def test_level_is_none_without_a_limit():
    assert pod_disk.level_for(100 * GIB, None, 0.7, 0.9) is None


def test_notify_first_time_on_escalation_and_after_interval_only():
    assert pod_disk.should_notify(None, "WARNING", 0, 100)
    warned = {"level": "WARNING", "at": 1000}
    assert not pod_disk.should_notify(warned, "WARNING", 1050, 100)
    assert pod_disk.should_notify(warned, "CRITICAL", 1050, 100)        # 단계가 오르면 바로
    assert not pod_disk.should_notify(warned, "WARNING", 1100, 100)
    assert pod_disk.should_notify({"level": "CRITICAL", "at": 1000}, "WARNING", 1050, 100)
    assert not pod_disk.should_notify(None, None, 0, 100)


def test_top_dirs_prefers_the_child_that_holds_most_of_its_parent():
    # 2026-12-04 LAB10 duong Pod 실측 모양
    out = "\n".join([
        f"{16 * GIB}\t/var/tmp",
        f"{15 * GIB}\t/var/tmp/openresearch-duong",
        f"{11 * GIB}\t/var/tmp/openresearch-duong/shared-envs",
        f"{3 * GIB}\t/var/tmp/openresearch-duong/data",
        f"{int(1.4 * GIB)}\t/var/tmp/ai-agents-10082",
        f"{33 * 1024 ** 2}\t/tmp",
        "du: cannot read directory '/x': Permission denied",
        "",
    ])
    assert "/tmp" not in [d["path"] for d in pod_disk.top_dirs(out)]  # 100MiB 미만은 빼고
    paths = [d["path"] for d in pod_disk.top_dirs(out, limit=3)]
    assert paths == ["/var/tmp/openresearch-duong/shared-envs", "/var/tmp/openresearch-duong/data",
                     "/var/tmp/ai-agents-10082"]


def test_terminal_message_says_what_happens_and_where():
    text = pod_disk.terminal_message("u", 46 * GIB, 50 * GIB, [{"path": "/var/tmp/x", "bytes": 40 * GIB}], "CRITICAL")
    assert "곧 컨테이너가 멈춥니다" in text and "46.0GB / 한도 50.0GB (92%)" in text
    assert "/home/u" in text and "/var/tmp/x  40.0GB" in text


class FakeV1:
    def __init__(self, pods, cm=None):
        self.pods, self.cm, self.saved = pods, cm, {}

    def read_namespaced_config_map(self, name, ns):
        from kubernetes import client
        if self.cm is None:
            raise client.exceptions.ApiException(status=404)
        return NS(data=self.cm)

    def replace_namespaced_config_map(self, name, ns, body):
        self.saved[name] = body.data

    def list_namespaced_pod(self, ns, label_selector=None):
        return NS(items=self.pods)

    def list_node(self):
        return NS(items=[NS(metadata=NS(name="n1"), status=NS(addresses=[NS(type="InternalIP", address="10.0.0.1")]))])


@pytest.fixture
def env(monkeypatch, tmp_path):
    token = tmp_path / "token"
    token.write_text("t0k\n")
    monkeypatch.setattr(c, "DISK_STATS_TOKEN_PATH", str(token))
    e = NS(usage={}, execs=[], user_posts=[], slack=[], user_sent=True)
    monkeypatch.setattr(pod_disk, "fetch_pod_usage", lambda ip, tok, ns, port=10250: dict(e.usage))
    monkeypatch.setattr(c, "_exec_rc", lambda v1, pod, cmd: e.execs.append((pod, cmd)) or (
        f"{40 * GIB}\t/var/tmp\n{39 * GIB}\t/var/tmp/big\n" if "du " in cmd else "", 0))
    monkeypatch.setattr(c, "_send_slack", lambda m, w: e.slack.append(m) or True)
    monkeypatch.setattr(c, "_notify_user_disk", lambda pod, level, used, limit, dirs, previous:
                        e.user_posts.append((pod.metadata.name, level, dirs)) or e.user_sent)
    return e


def _run(v1, now):
    state = CheckState(v1, c.NAMESPACE, c.app.logger, now)
    c._check_disk_usage(v1, state, now)
    state.save()
    v1.cm = v1.saved.get("gpu-check-state", v1.cm)


def test_warning_goes_to_user_and_terminal_once_per_transition(env, monkeypatch):
    monkeypatch.setattr(c.time, "time", lambda: 1000)
    v1 = FakeV1([_pod()])
    env.usage = {"ailab-u-1": 36 * GIB}
    _run(v1, 1000)
    assert env.user_posts == [("ailab-u-1", "WARNING", [{"path": "/var/tmp/big", "bytes": 39 * GIB}])]
    assert any("wall" in cmd and c.DISK_WARNING_FILE in cmd for _, cmd in env.execs)
    assert env.slack == []                                   # 관리자 채널에는 보내지 않는다
    _run(v1, 1000 + 600)                                     # 10분 뒤: 다시 보내지 않는다
    assert len(env.user_posts) == 1
    _run(v1, 1000 + c.DISK_NOTICE_INTERVAL_SEC)              # 같은 주의 단계는 반복하지 않는다
    assert len(env.user_posts) == 1


def test_critical_escalates_immediately_via_backend(env, monkeypatch):
    monkeypatch.setattr(c.time, "time", lambda: 1000)
    v1 = FakeV1([_pod()])
    env.usage = {"ailab-u-1": 36 * GIB}
    _run(v1, 1000)
    env.usage = {"ailab-u-1": 46 * GIB}
    _run(v1, 1600)
    assert [p[1] for p in env.user_posts] == ["WARNING", "CRITICAL"]
    assert env.slack == []


def test_dropping_below_warning_clears_record_and_in_pod_notice(env, monkeypatch):
    monkeypatch.setattr(c.time, "time", lambda: 1000)
    v1 = FakeV1([_pod()])
    env.usage = {"ailab-u-1": 36 * GIB}
    _run(v1, 1000)
    env.usage = {"ailab-u-1": 5 * GIB}
    env.execs.clear()
    _run(v1, 1600)
    assert any(cmd.startswith("rm -f " + c.DISK_WARNING_FILE) for _, cmd in env.execs)
    env.usage = {"ailab-u-1": 36 * GIB}
    _run(v1, 2200)                                           # 다시 넘으면 처음처럼 알린다
    assert [p[1] for p in env.user_posts] == ["WARNING", "NORMAL", "WARNING"]


def test_no_token_means_no_check(env, monkeypatch, tmp_path):
    monkeypatch.setattr(c, "DISK_STATS_TOKEN_PATH", str(tmp_path / "missing"))
    v1 = FakeV1([_pod()])
    env.usage = {"ailab-u-1": 49 * GIB}
    _run(v1, 1000)
    assert env.user_posts == [] and env.execs == []


def test_pods_without_limit_or_not_running_are_skipped(env, monkeypatch):
    monkeypatch.setattr(c.time, "time", lambda: 1000)
    v1 = FakeV1([_pod("a", limit=None), _pod("b", phase="Pending"), _pod("c", user="Bad User")])
    env.usage = {"a": 49 * GIB, "b": 49 * GIB, "c": 49 * GIB}
    _run(v1, 1000)
    assert env.user_posts == []


def test_user_notice_posts_to_admin_be_with_request_id(monkeypatch):
    posts = []

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"data": {"sent": True}}

    monkeypatch.setattr(c.requests, "post", lambda url, json, headers, timeout: posts.append((url, json)) or Resp())
    monkeypatch.setattr(c, "admin_be_headers", lambda: {})
    assert c._notify_user_disk(_pod(request_id="24"), "WARNING", 1, 2, []) is True
    assert posts[0][0].endswith("/api/internal/requests/24/notices/disk-usage")
    assert posts[0][1] == {"level": "WARNING", "previousLevel": None, "usedBytes": 1, "limitBytes": 2, "topDirs": []}
    assert c._notify_user_disk(_pod(request_id="24"), "NORMAL", 1, 2, [], "CRITICAL")
    assert posts[-1][1]["previousLevel"] == "CRITICAL"
    assert c._notify_user_disk(_pod(request_id=None), "WARNING", 1, 2, []) is False


def test_unwritable_state_does_not_repeat_the_notice_every_minute(env, monkeypatch):
    """기록을 저장하지 못하면 1분마다 같은 메일이 나갈 수 있다. 긴급만 12시간 창에서 알린다."""
    from kubernetes import client
    v1 = FakeV1([_pod()])

    def denied(name, ns, body):
        raise client.exceptions.ApiException(status=403)
    v1.replace_namespaced_config_map = denied
    env.usage = {"ailab-u-1": 36 * GIB}
    for minute in range(120):
        now = 720_000 + 60 * minute + 5
        monkeypatch.setattr(c.time, "time", lambda: now)
        _run(v1, now)
    assert not env.user_posts
    env.usage = {"ailab-u-1": 46 * GIB}
    for now in [864000, 864060, 864000 + 43200]:
        _run(v1, now)
    assert [p[1] for p in env.user_posts] == ["CRITICAL", "CRITICAL"]


@pytest.fixture
def checks(env, monkeypatch):
    clock, full = NS(now=0), []
    v1 = FakeV1([_pod()])
    monkeypatch.setattr(c, "load_k8s", lambda: None)
    monkeypatch.setattr(c.client, "CoreV1Api", lambda: v1)
    monkeypatch.setattr(c.time, "time", lambda: clock.now)
    monkeypatch.setattr(c, "check_gpu_pods", lambda: full.append(clock.now))

    def run(now):
        clock.now = now
        c.run_checks()
        v1.cm = v1.saved.get("gpu-check-state", v1.cm)
    return NS(run=run, full=full, v1=v1)


def test_disk_is_checked_every_minute_and_the_rest_every_ten(env, checks):
    env.usage = {"ailab-u-1": 5 * GIB}
    for minute in range(30):
        if minute == 13:
            env.usage = {"ailab-u-1": 36 * GIB}
        if minute == 17:
            env.usage = {"ailab-u-1": 46 * GIB}
        checks.run(600_000 + 60 * minute + 7)
    assert [int(t - 600_007) // 60 for t in checks.full] == [0, 10, 20]
    assert [p[1] for p in env.user_posts] == ["WARNING", "CRITICAL"]


def test_full_check_runs_late_when_its_minute_was_skipped(env, checks):
    checks.run(600_007)
    checks.run(600_000 + 60 * 12)        # 10·11분 실행이 건너뛰어졌다
    assert len(checks.full) == 2


def test_full_check_always_runs_when_disk_notice_is_off(env, checks, monkeypatch, tmp_path):
    monkeypatch.setattr(c, "DISK_STATS_TOKEN_PATH", str(tmp_path / "missing"))
    checks.run(600_007)
    checks.run(600_100)
    assert len(checks.full) == 2


def test_disk_failure_does_not_stop_the_full_check(env, checks, monkeypatch):
    def boom(*a):
        raise RuntimeError("x")
    monkeypatch.setattr(c, "_check_disk_usage", boom)
    checks.run(600_007)
    assert len(checks.full) == 1


@pytest.mark.parametrize("prior,boundary,next_level", [
    ("WARNING", 65, "NORMAL"), ("ALERT", 75, "WARNING"), ("CRITICAL", 85, "ALERT")
])
def test_recovery_strictly_below_boundary(prior, boundary, next_level):
    assert pod_disk.level_for(boundary, 100, .7, .9, prior) == prior
    assert pod_disk.level_for(boundary - .01, 100, .7, .9, prior) == next_level


def test_full_transition_sequence_and_critical_only_repeat(env):
    v1 = FakeV1([_pod()])
    for i, pct in enumerate([60, 72, 76, 83, 92, 88, 82, 73, 60, 60]):
        env.usage = {"ailab-u-1": pct * GIB // 2}
        _run(v1, 1000 + i * 60)
    assert [p[1] for p in env.user_posts] == ["WARNING", "ALERT", "CRITICAL", "ALERT", "WARNING", "NORMAL"]
    env.usage = {"ailab-u-1": 48 * GIB}
    for now in [2000, 2000 + 43199, 2000 + 43200]:
        _run(v1, now)
    env.usage = {"ailab-u-1": 0}
    _run(v1, 46000)
    assert [p[1] for p in env.user_posts[6:]] == ["CRITICAL", "CRITICAL", "NORMAL"]

def test_existing_warning_at_76_percent_and_missing_samples_are_silent(env):
    v1 = FakeV1([_pod()])
    env.usage = {"ailab-u-1": 38 * GIB}
    _run(v1, 1000)
    env.usage = {}
    _run(v1, 2000)
    env.usage = {"ailab-u-1": 38 * GIB}
    _run(v1, 100000)
    assert [p[1] for p in env.user_posts] == ["WARNING"]
