"""홈 소유자 불일치 방어: 이미 있는 홈의 소유자가 배정하려는 uid 와 다르면 덮어쓰지 않고 멈춘다.

NAS 가 Kerberos 주체를 푸는 값과 계정 대장의 uid 가 어긋날 수 있다. 구 운영에서 넘어온 계정이
그런 경우이고, 그대로 chown 하면 사용자가 자기 홈을 잃는다(2026-09-19 yoon6yo 사례).
"""
import threading

import paramiko
import pytest

import main
import utils


class _Chan:
    """명령이 곧바로 끝난 채널. finished=False 면 끝나지 않는 명령을 흉내 낸다."""

    def __init__(self, code, finished=True):
        self._code = code
        self.status_event = threading.Event()
        if finished:
            self.status_event.set()
        self.closed = False

    def recv_exit_status(self):
        return self._code

    def close(self):
        self.closed = True


class _Out:
    def __init__(self, code, data=b""):
        self.channel = _Chan(code)
        self._data = data

    def read(self):
        return self._data


class _FakeSSH:
    """stat 은 미리 정한 값을 돌려주고, 나머지 명령은 실행 기록만 남긴다."""

    def __init__(self, stat_code, stat_out):
        self.stat_code, self.stat_out = stat_code, stat_out
        self.ran = []

    def exec_command(self, cmd):
        self.ran.append(cmd)
        _, _, _, _, action, path, uid, gid = cmd.split()
        if action == "stat":
            out = b"missing" if self.stat_code == 1 else b"present " + self.stat_out.strip() + b" 21000"
            return None, _Out(0, out), _Out(0)
        if self.stat_code == 1:
            return None, _Out(0, b"created"), _Out(0)
        if not self.stat_out.strip().isdigit():
            return None, _Out(1), _Out(1)
        if int(self.stat_out) != int(uid):
            return None, _Out(10, self.stat_out.strip() + b" conflicts with " + uid.encode()), _Out(0)
        return None, _Out(0, b"existing"), _Out(0)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture
def nas(monkeypatch, tmp_path):
    monkeypatch.setenv("NFS_USER_SHARE_PATH", "/volume1/share/user")
    monkeypatch.setenv("NAS_SSH_HOST", "nas")
    monkeypatch.setenv("NAS_SSH_USER", "admin")
    monkeypatch.setenv("NAS_SSH_KEY_PATH", str(tmp_path / "k"))

    def install(stat_code, stat_out):
        fake = _FakeSSH(stat_code, stat_out)
        monkeypatch.setattr(utils, "_nas_ssh_client", lambda: fake)
        return fake

    return install


def test_stops_when_existing_home_has_other_owner(nas):
    """대장은 21000 을 주는데 NAS 홈이 20016 소유면 chown 하지 않고 멈춘다."""
    fake = nas(0, b"20016\n")
    with main.app.app_context():
        with pytest.raises(utils.HomeOwnerMismatch) as err:
            utils.create_user_home_directory("yoon6yo", 21000, 21000)
    assert "20016" in str(err.value) and "21000" in str(err.value)
    assert len(fake.ran) == 1 and "provi ensure" in fake.ran[0]


def test_creates_when_home_is_absent(nas):
    """홈이 없으면(stat 실패) 평소대로 만든다."""
    fake = nas(1, b"")
    with main.app.app_context():
        assert utils.create_user_home_directory("newuser", 21005, 21005) is True
    assert fake.ran == ["sudo -n /usr/local/sbin/decs-prepare-home provi ensure /volume1/share/user/newuser 21005 21005"]


def test_lost_reply_does_not_authorize_cleanup(nas):
    fake = nas(1, b"")
    def lost_reply(cmd):
        raise ConnectionError("response lost")
    fake.exec_command = lost_reply
    with pytest.raises(ConnectionError) as err:
        utils.create_user_home_directory("newuser", 21005, 21005)
    assert not getattr(err.value, "home_created", False)


def test_creates_when_owner_already_matches(nas):
    """같은 uid 로 다시 프로비저닝하는 경우는 그대로 진행한다(재실행 안전)."""
    fake = nas(0, b"21001\n")
    with main.app.app_context():
        # 이미 있던 홈이라 알려야 Kerberos 실패 정리가 사용자 데이터를 지우지 않는다
        assert utils.create_user_home_directory("csuhyeon", 21001, 21001) is False
    assert len(fake.ran) == 1 and "provi ensure" in fake.ran[0]


@pytest.mark.parametrize("code,out,owner", [(0, b"21001\n", 21001), (1, b"", None)])
def test_home_owner_lookup(nas, code, out, owner):
    """돌아온 사용자 판별용 조회 — 홈이 없으면 None, 명령은 조회만 보낸다."""
    fake = nas(code, out)
    with main.app.app_context():
        assert utils.user_home_owner_uid("csuhyeon") == owner
    assert len(fake.ran) == 1 and "provi stat" in fake.ran[0]


def test_unreadable_owner_of_existing_home_is_an_error(nas):
    """홈은 있는데 소유자를 못 읽으면 "없음"으로 치지 않는다 — 없음으로 치면 남의 uid 로 chown 하고,
    이 작업이 만든 홈으로 알아 Kerberos 실패 정리가 사용자 데이터를 지울 수 있다."""
    fake = nas(0, b"?\n")
    with main.app.app_context():
        with pytest.raises(utils.HomeOwnerUnknown):
            utils.user_home_owner_uid("someone")
        with pytest.raises(utils.HomeOwnerUnknown):
            utils.create_user_home_directory("someone", 21006, 21006)
    assert [c.split()[4] for c in fake.ran] == ["stat", "ensure"]


class _ListSSH:
    def __init__(self, code, out):
        self.code, self.out, self.cmds = code, out, []

    def exec_command(self, cmd):
        self.cmds.append(cmd)
        return None, _Out(self.code, self.out), _Out(0)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_other_homes_owned_by_lists_same_uid_except_self(nas, monkeypatch):
    fake = _ListSSH(0, b"21003 /volume1/share/user/alice\n21003 /volume1/share/user/bob\n"
                       b"21004 /volume1/share/user/carol\n0 /volume1/share/user/_g_teamx\n")
    monkeypatch.setattr(utils, "_nas_ssh_client", lambda: fake)
    with main.app.app_context():
        assert utils.other_homes_owned_by(21003, "alice") == ["bob"]
    assert fake.cmds == ["stat -c '%u %n' /volume1/share/user/*"]


def test_other_homes_listing_failure_is_an_error(nas, monkeypatch):
    monkeypatch.setattr(utils, "_nas_ssh_client", lambda: _ListSSH(1, b""))
    with main.app.app_context():
        with pytest.raises(RuntimeError):
            utils.other_homes_owned_by(21003, "alice")


def test_step_create_home_reports_mismatch_with_own_error_code(monkeypatch, logs):
    """저널과 응답에 NAS_SSH_FAILED 가 아니라 HOME_OWNER_MISMATCH 가 남아야 한다."""
    from lifecycle_steps import provision

    def boom(name, uid, gid):
        raise utils.HomeOwnerMismatch("홈이 이미 uid 20016 소유입니다")

    monkeypatch.setattr(main, "create_user_home_directory", boom)
    monkeypatch.setattr(main, "_rollback_user", lambda name: None)
    with main.app.app_context():
        with pytest.raises(main.StepFailed) as err:
            provision.step_create_home({"request_id": "r1", "name": "yoon6yo", "uid": 21000, "gid": 21000})
    assert err.value.body["error"] == "HOME_OWNER_MISMATCH"
    assert err.value.body["step"] == "CREATE_HOME_DIRECTORY"
    assert any(r.get("error_code") == "HOME_OWNER_MISMATCH" for r in logs)
    assert err.value.retry is False, "사람이 uid를 맞춰야 풀리므로 재시도해도 같은 결과 — 재시도 대상이면 안 된다"


def test_step_create_home_retries_on_plain_nas_failure(monkeypatch, logs):
    """소유자 불일치가 아닌 일반 NAS 장애(SSH 끊김 등)는 여전히 재시도 대상이다."""
    from lifecycle_steps import provision

    def boom(name, uid, gid):
        raise ConnectionError("nas ssh refused")

    monkeypatch.setattr(main, "create_user_home_directory", boom)
    monkeypatch.setattr(main, "_rollback_user", lambda name: None)
    with main.app.app_context():
        with pytest.raises(main.StepFailed) as err:
            provision.step_create_home({"request_id": "r1", "name": "yoon6yo", "uid": 21000, "gid": 21000})
    assert err.value.body["error"] == "NAS_SSH_FAILED"
    assert err.value.retry is True


# ---------- 예전 팀 디렉터리 (/home/_g_<팀>) ----------

def test_home_path_refuses_the_team_prefix(nas):
    """사용자 홈 삭제가 예전 팀 디렉터리를 지우지 않도록 _g_ 로 시작하는 이름은 홈으로 쓰지 않는다."""
    fake = nas(1, b"")
    with pytest.raises(ValueError):
        utils.delete_user_home_directory("_g_teamx")
    assert fake.ran == []


class _HangingSSH:
    """명령을 받기만 하고 끝내지 않는 NAS."""

    def __init__(self):
        self.out = _Out(0)
        self.out.channel = _Chan(0, finished=False)
        self.cmds = []

    def exec_command(self, cmd):
        self.cmds.append(cmd)
        return None, self.out, _Out(0)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_command_that_never_finishes_is_cut_off(nas, monkeypatch):
    """NAS 가 연결만 받고 응답하지 않으면 한도에서 멈춘다. 끝없이 기다리면 제어기가 그 작업을 쥔 채 선다."""
    fake = _HangingSSH()
    monkeypatch.setattr(utils, "_nas_ssh_client", lambda: fake)
    monkeypatch.setattr(utils, "NAS_SSH_COMMAND_TIMEOUT_SEC", 0.01)
    with main.app.app_context(), pytest.raises(utils.NasCommandTimeout):
        utils.home_root_is_reachable()
    assert fake.out.channel.closed


def test_home_delete_waits_longer_than_other_commands(nas, monkeypatch):
    """홈 삭제는 홈 크기만큼 걸리므로 조회·생성과 같은 한도로 끊지 않는다."""
    seen = {}

    def fake_exec(ssh, cmd, timeout):
        seen["timeout"] = timeout
        return 0, _Out(0), _Out(0)

    monkeypatch.setattr(utils, "_nas_ssh_client", lambda: _HangingSSH())
    monkeypatch.setattr(utils, "_ssh_exec", fake_exec)
    with main.app.app_context():
        utils.delete_user_home_directory("someone")
    assert seen["timeout"] == utils.NAS_SSH_DELETE_TIMEOUT_SEC > utils.NAS_SSH_COMMAND_TIMEOUT_SEC
