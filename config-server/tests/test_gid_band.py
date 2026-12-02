"""#148 공용 gid 대역 분리 — 개인 그룹(gid=uid)과 팀 그룹이 같은 번호를 두고 다투지 않는지."""
import pytest

import main
from lifecycle_steps import provision


@pytest.fixture
def etc(tmp_path, monkeypatch):
    """계정 원장을 임시 폴더의 실제 파일로 바꾼다(test_e2e_virtual.py와 같은 방식).
    반환한 함수로 passwd/group 초기 내용을 넣는다."""
    base = str(tmp_path / "etc")
    for k, val in list(main.app.config.items()):
        if isinstance(val, str) and val.startswith(main.BASE_ETC_DIR):
            monkeypatch.setitem(main.app.config, k, base + val[len(main.BASE_ETC_DIR):])
    monkeypatch.setattr(main, "UID_MIN", 21000)
    monkeypatch.setattr(main, "UID_MAX", 49999)
    monkeypatch.setattr(main, "SHARED_GID_MIN", 70000)
    monkeypatch.setattr(main, "SHARED_GID_MAX", 79999)
    with main.app.app_context():        # utils 의 app.config 는 current_app 프록시다
        main.ensure_etc_layout()

        def seed(passwd=(), group=()):
            main.write_passwd_lines(main.read_passwd_lines() + list(passwd))
            main.write_group_lines(main.read_group_lines() + list(group))
        yield seed


def _drop_group_line(name):
    main.write_group_lines([l for l in main.read_group_lines() if (main.parse_group_line(l) or {}).get("name") != name])


def _gids():
    return {r["name"]: r["gid"] for l in main.read_group_lines() if (r := main.parse_group_line(l))}


def test_new_group_gets_first_shared_band_number(etc, group_job):
    etc(group=["yoon6yo:x:21000:"])          # uid 대역의 개인 그룹은 후보가 되면 안 된다
    r = group_job("create", **{"name": "teamx"})
    assert r.phase == "SUCCESS" and r.gid == 70000


def test_explicit_gid_must_be_inside_shared_band(etc, group_job):
    etc()
    r = group_job("create", **{"name": "teamx", "gid": 21003})
    assert r.status == 400 and r.error == "GID_OUT_OF_RANGE"

    r = group_job("create", **{"name": "teamx", "gid": 70001})
    assert r.phase == "SUCCESS" and _gids()["teamx"] == 70001


def test_shared_group_does_not_steal_the_next_uid(etc):
    etc(passwd=["yoon6yo:x:21000:21000::/home/yoon6yo:/bin/bash",
                "csuhyeon:x:21001:21001::/home/csuhyeon:/bin/bash",
                "dongmin0204:x:21002:21002::/home/dongmin0204:/bin/bash"],
        group=["yoon6yo:x:21000:", "csuhyeon:x:21001:", "dongmin0204:x:21002:",
               "testgroup:x:70000:yoon6yo"])
    assert provision._allocate_next_uid(main.read_passwd_lines(), min_uid=21000) == 21003
    assert provision._allocate_next_gid(main.read_group_lines(), min_gid=70000) == 70001


def test_primary_group_name_collision_fails_and_rolls_back(etc, logs):
    etc(passwd=["yoon6yo:x:21000:21000::/home/yoon6yo:/bin/bash"],
        group=["yoon6yo:x:21000:", "newbie:x:21099:"])   # 이름만 같고 gid가 다른 줄
    ctx = {"request_id": "r1", "name": "newbie", "pg_name": "newbie",
           "supp_groups": [], "gecos": "", "plaintext_pw": "pw"}
    with pytest.raises(main.StepFailed):
        provision.step_create_account(ctx)
    assert "newbie" not in {r["name"] for l in main.read_passwd_lines() if (r := main.parse_passwd_line(l))}
    assert [r["error_code"] for r in logs if r.get("phase") == main.Phase.FAIL] == ["GROUP_WRITE_FAILED"]


# ---- proposed#177: 한 번 준 번호는 원장에서 지워져도 다시 주지 않는다 ----

def _uids():
    return {r["name"]: r["uid"] for l in main.read_passwd_lines() if (r := main.parse_passwd_line(l))}


def _account_ctx(name):
    return {"request_id": f"r-{name}", "name": name, "pg_name": name,
            "supp_groups": [], "gecos": "", "plaintext_pw": "pw"}


def test_deleted_top_uid_is_not_reissued(etc, logs):
    etc(passwd=["yoon6yo:x:21000:21000::/home/yoon6yo:/bin/bash"], group=["yoon6yo:x:21000:"])
    provision.step_create_account(_account_ctx("olduser"))
    assert _uids()["olduser"] == 21001

    provision._rollback_user("olduser")          # 맨 끝 번호의 계정이 원장에서 사라진다
    provision.step_create_account(_account_ctx("newuser"))
    assert _uids()["newuser"] == 21002


def test_deleted_top_shared_gid_is_not_reissued(etc, group_job):
    etc()
    assert group_job("create", **{"name": "oldteam"}).phase == "SUCCESS"
    assert _gids()["oldteam"] == 70000

    _drop_group_line("oldteam")
    r = group_job("create", **{"name": "newteam"})
    assert r.phase == "SUCCESS" and r.gid == 70001


def test_explicit_gid_raises_the_issued_floor(etc, group_job):
    etc()
    assert group_job("create", **{"name": "restored", "gid": 70005}).phase == "SUCCESS"
    _drop_group_line("restored")
    r = group_job("create", **{"name": "teamx"})
    assert r.gid == 70006


def test_missing_record_falls_back_to_ledger_max(etc, group_job):
    etc(group=["legacy:x:70003:"])               # 기록 파일이 생기기 전부터 있던 팀
    r = group_job("create", **{"name": "teamx"})
    assert r.gid == 70004


def test_corrupt_record_stops_allocation(etc, group_job):
    etc()
    with open(main.app.config["ISSUED_ID_MAX_PATH"], "w") as f:
        f.write("{not json")
    r = group_job("create", **{"name": "teamx"})
    assert r.phase == "FAIL" and r.error == "ISSUED_ID_RECORD_FAILED"
    assert "teamx" not in _gids()


@pytest.mark.parametrize("occupied", ["", "group", "other_primary", "missing_home", "foreign_home"])
def test_register_legacy_numeric_pair_preserves_private_gid_and_rejects_collisions(etc, logs, monkeypatch, occupied):
    etc(passwd=["other:x:30008:30005::/home/other:/bin/bash"] if occupied == "other_primary" else [],
        group=["othergroup:x:30005:"] if occupied == "group" else [])
    old_pw, old_groups = main.read_passwd_lines(), main.read_group_lines()
    monkeypatch.setattr(main, "user_home_owner_uid", lambda _name: {"missing_home": None, "foreign_home": 30099}.get(occupied, 30006))
    monkeypatch.setattr(main, "other_homes_owned_by", lambda *_: [])
    ctx = {"request_id": "15", "name": "newbie", "pg_name": "primary", "expected_gid": 30005,
           "expected_uid": 30006, "home_must_exist": True, "supp_groups": [], "gecos": "", "plaintext_pw": "test"}
    if occupied:
        with pytest.raises(main.StepFailed) as caught:
            provision.step_create_account(ctx)
        expected = "EXPECTED_GID_CONFLICT" if occupied in ("group", "other_primary") else "HOME_OWNER_MISMATCH"
        assert caught.value.body["error"] == expected
        assert main.read_passwd_lines() == old_pw
        assert main.read_group_lines() == old_groups
        return
    provision.step_create_account(ctx)
    assert (ctx["uid"], ctx["gid"]) == (30006, 30005)
    assert _gids()["primary"] == 30005
    assert main.read_issued_id_max("uid") == 30006


@pytest.mark.parametrize("problem", ["", "ad_missing", "lost_home", "shared_home", "ledger_collision"])
def test_legacy_lab_import_only_registers_a_proved_external_identity(etc, logs, monkeypatch, problem):
    etc(passwd=["other:x:10104:11000::/home/other:/bin/bash"] if problem == "ledger_collision" else [])
    before_pw, before_group = main.read_passwd_lines(), main.read_group_lines()
    before_issued = main.read_issued_id_max("uid")
    monkeypatch.setattr(main, "CLUSTER_ID", "LAB")
    monkeypatch.setitem(main.app.config, "KRB5_REALM", "LAB.TEST")
    calls = []
    def read_only(command):
        calls.append(command)
        assert command == "verify-existing newbie 10104 10103 primary"
        return "" if problem == "ad_missing" else "existing"
    monkeypatch.setattr(main, "_farm_ad_ssh", read_only)
    monkeypatch.setattr(main, "user_home_owner_uid", lambda _: None if problem == "lost_home" else 10104)
    monkeypatch.setattr(main, "other_homes_owned_by", lambda *_, **opts: ["other"] if problem == "shared_home" else [])
    identity = {"uid": 10104, "gid": 10103, "group": "primary"}
    ctx = dict(_account_ctx("newbie"), username="newbie", pg_name="primary", expected_uid=10104,
               expected_gid=10103, home_must_exist=True, legacy_identity=identity)
    if problem:
        with pytest.raises(main.StepFailed):
            provision.step_create_account(ctx)
        assert main.read_passwd_lines() == before_pw and main.read_group_lines() == before_group
    else:
        provision.step_create_account(ctx)
        assert (ctx["uid"], ctx["gid"]) == (10104, 10103) and _gids()["primary"] == 10103
        assert main.read_issued_id_max("uid") == before_issued
        provision.step_create_account(_account_ctx("fresh"))
        assert _uids()["fresh"] >= 21000
    assert calls and set(calls) == {"verify-existing newbie 10104 10103 primary"}


def test_untrusted_uid_never_claims_an_existing_home_even_during_publish(etc, logs, monkeypatch):
    etc()
    monkeypatch.setattr(main, "user_home_owner_uid", lambda _: 21000)
    ctx = dict(_account_ctx("newbie"), new_home_only=True)
    with pytest.raises(main.StepFailed) as rejected:
        provision.step_create_account(ctx)
    assert rejected.value.body["error"] == "HOME_OWNER_MISMATCH"
    assert "newbie" not in _uids()
    monkeypatch.setattr(main, "create_user_home_directory", lambda *_: False)
    monkeypatch.setattr(main, "_rollback_user", lambda *_: pytest.fail("unconfirmed home must preserve the ledger"))
    with pytest.raises(main.StepFailed) as failed:
        provision.step_create_home(dict(ctx, uid=21000, gid=21000))
    assert failed.value.body["error"] == "HOME_CREATION_UNCONFIRMED"


def test_legacy_retry_never_infers_ownership_from_existing_secret_or_removes_external_resources():
    from application import jobs
    ctx = {"legacy_identity": {"uid": 10104, "gid": 10103, "group": "primary"}}
    assert jobs._observe_krb5_principal(ctx) is False
    assert jobs._compensate_provision("provision", ctx, ctx, {"step_create_krb5_principal"}) == "preserved_existing_account"
