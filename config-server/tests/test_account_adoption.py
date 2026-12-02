"""원장에 남은 본인 계정 이어받기 — admin_be 의 계정 기록만 빠졌을 때 USER_ALREADY_EXISTS 로 막히지 않게 한다."""
import pytest

import main

HASH = "$6$saltsalt$" + "a" * 86
OLD_HASH = "$6$oldsalt$" + "b" * 86


@pytest.fixture
def etc(tmp_path, monkeypatch):
    base = str(tmp_path / "etc")
    for k, val in list(main.app.config.items()):
        if isinstance(val, str) and val.startswith(main.BASE_ETC_DIR):
            monkeypatch.setitem(main.app.config, k, base + val[len(main.BASE_ETC_DIR):])
    with main.app.app_context():
        main.ensure_etc_layout()
        main.write_passwd_lines(main.read_passwd_lines() + [
            main.format_passwd_entry({"name": "alice", "passwd": "x", "uid": 55000, "gid": 55000,
                                      "gecos": "", "home": "/home/alice", "shell": "/bin/bash"})])
        main.write_shadow_lines(main.read_shadow_lines() + [
            main.format_shadow_entry({"name": "alice", "passwd": OLD_HASH, "lastchg": 1})])
        yield


@pytest.fixture
def registered(monkeypatch):
    """_register_job 을 가로챈다. 반환: 등록된 job 목록"""
    jobs = []

    def fake(kind, request_id, username, job):
        jobs.append(job)
        return main.jsonify({"request_id": request_id, "job_id": 1, "status": "accepted"}), 202
    monkeypatch.setattr(main, "_register_job", fake)
    return jobs


def _body(expected_uid):
    account = {"passwd_hash": HASH, "supplementary_groups": [{"name": "teamx", "gid": 70000}]}
    if expected_uid is not None:
        account["expected_uid"] = expected_uid
    return {"request_id": "41", "username": "alice", "account": account,
            "supplementary_groups": [{"name": "teamy", "gid": 70001}]}


def _shadow_hash():
    with main.app.app_context():
        return next(r for l in main.read_shadow_lines() if (r := main.parse_shadow_line(l)) and r["name"] == "alice")["passwd"]


def test_same_uid_is_adopted_as_existing_account(etc, api, registered):
    r = api.post("/operations/provision", json=_body(55000))
    assert r.status_code == 202
    job = registered[0]
    assert "account" not in job and job["adopted_uid"] == 55000
    assert {g["name"] for g in job["supp_groups_only"]} == {"teamx", "teamy"}
    assert _shadow_hash() == HASH


@pytest.mark.parametrize("expected_uid", [None, 55001])
def test_other_or_unknown_uid_still_tries_to_create(etc, api, registered, expected_uid):
    """같은 이름을 쓰던 다른 사람의 계정일 수 있다 — 이어받지 않고 새로 만들다 막히게 둔다."""
    r = api.post("/operations/provision", json=_body(expected_uid))
    assert r.status_code == 202
    assert "account" in registered[0] and "adopted_uid" not in registered[0]
    assert _shadow_hash() == OLD_HASH


def test_success_result_carries_ledger_uid_for_reused_account(etc, monkeypatch):
    from application import jobs
    saved = []
    monkeypatch.setattr(main, "save_job_result", lambda a, r, d: saved.append(d))
    monkeypatch.setattr(main, "log_operation", lambda **kw: None)
    # 앞 단계가 uid 키를 None 으로 남긴 경우까지 채워야 한다(실험 스택에서 재현).
    ctx = {"request_id": "41", "username": "alice", "pod_name": "ailab-alice-1", "node": "farm2",
           "uid": None, "gid": None}
    with main.app.app_context():
        jobs._finish_job("provision", "41", "alice", main.Phase.SUCCESS, ctx=ctx)
    assert saved and saved[0]["uid"] == 55000 and saved[0]["gid"] == 55000


def test_result_fills_gid_when_only_uid_was_set(etc, monkeypatch):
    """full 모드의 접근 시험은 ctx 에 uid 만 채운다 — gid 가 비면 admin_be 가 계정 기록을 채우지 못한다."""
    from application import jobs
    saved = []
    monkeypatch.setattr(main, "save_job_result", lambda a, r, d: saved.append(d))
    monkeypatch.setattr(main, "log_operation", lambda **kw: None)
    ctx = {"request_id": "42", "username": "alice", "pod_name": "ailab-alice-2", "node": "farm2", "uid": 55000}
    with main.app.app_context():
        jobs._finish_job("provision", "42", "alice", main.Phase.SUCCESS, ctx=ctx)
    assert saved[0]["uid"] == 55000 and saved[0]["gid"] == 55000


def test_strict_registration_validates_and_reuses_exact_pair_without_password_change(etc, api, registered, monkeypatch):
    monkeypatch.setattr(main, "CLUSTER_ID", "LAB")
    with main.app.app_context():
        main.write_passwd_lines([l.replace("alice:x:55000:55000:", "alice:x:55000:54999:") for l in main.read_passwd_lines()])
        main.write_group_lines(main.read_group_lines() + ["labprimary:x:54999:"])
    data = dict(_body(55000), home_must_exist=True, account_must_exist=True)
    data["account"].update(expected_gid=54999, primary_group_name="labprimary")
    url = "/operations/provision/existing-home"
    assert api.post(url, json=data).status_code == 202
    assert registered[0]["adopted_gid"] == 54999 and "account" not in registered[0]
    from application import jobs
    assert jobs._job_steps("provision", registered[0])[0] is main.step_restore_missing_home
    assert _shadow_hash() == OLD_HASH
    for field, value in (("expected_gid", 55001), ("primary_group_name", "wrong")):
        bad = {**data, "account": {**data["account"], field: value}}
        response = api.post(url, json=bad)
        assert response.status_code == 409 and response.get_json()["error"] == "EXISTING_IDENTITY_MISMATCH"
    assert api.post(url, json={**data, "username": "noentry"}).status_code == 409
    with main.app.app_context():
        main.write_passwd_lines(main.read_passwd_lines() + ["other:x:55000:54789::/home/other:/bin/bash"])
    assert api.post(url, json=data).status_code == 409
    assert len(registered) == 1 and _shadow_hash() == OLD_HASH


@pytest.mark.parametrize("updates", [{"home_must_exist": False}, {"account": None}])
def test_strict_url_cannot_downgrade_requirements(etc, api, registered, updates, monkeypatch):
    monkeypatch.setattr(main, "CLUSTER_ID", "LAB")
    data = dict(_body(55000), home_must_exist=True)
    data["account"]["expected_gid"] = 55000
    r = api.post("/operations/provision/existing-home", json={**data, **updates})
    assert r.status_code == 400
    assert not registered and _shadow_hash() == OLD_HASH


@pytest.mark.parametrize("gid", [110, 65534, 70000])
def test_requested_gid_range(etc, api, registered, gid, monkeypatch):
    monkeypatch.setattr(main, "CLUSTER_ID", "LAB")
    data = dict(_body(55000), home_must_exist=True)
    data["account"]["expected_gid"] = gid
    assert api.post("/operations/provision/existing-home", json=data).status_code == 400
    assert not registered and _shadow_hash() == OLD_HASH


def test_strict_worker_checks_identity_again_before_touching_home(etc):
    from lifecycle_steps import home
    with main.app.app_context(), pytest.raises(main.StepFailed) as changed:
        home.step_restore_missing_home({"username": "alice", "request_id": "41", "expected_identity": (55000,54999), "home_must_exist": True})
    assert changed.value.body["error"] == "EXISTING_IDENTITY_MISMATCH"
    with main.app.app_context(), pytest.raises(main.StepFailed) as missing:
        home.step_restore_missing_home({"username": "absent", "request_id": "42", "home_must_exist": True})
    assert missing.value.body["error"] == "ACCOUNT_NOT_FOUND"


def legacy_request():
    return {"request_id": "42", "username": "labfixture", "home_must_exist": True,
            "account": {"passwd_hash": HASH, "expected_uid": 10104, "expected_gid": 10103,
                        "primary_group_name": "labfixtureg"}}


@pytest.mark.parametrize("case", ["ok", "farm", "ordinary", "mixed", "no_group", "no_ad", "add_group", "only_uid"])
def test_legacy_pair_requires_strict_lab_ad_existing_home(etc, api, registered, monkeypatch, case):
    data = legacy_request()
    route = "/operations/provision" if case in ("ordinary", "only_uid") else "/operations/provision/existing-home"
    monkeypatch.setattr(main, "CLUSTER_ID", "FARM" if case == "farm" else "LAB")
    monkeypatch.setitem(main.app.config, "KRB5_REALM", "" if case == "no_ad" else "LAB.TEST")
    monkeypatch.setattr(main, "UID_MIN", 20000)
    if case == "mixed":
        data["account"]["expected_gid"] = 20001
    if case == "no_group":
        del data["account"]["primary_group_name"]
    if case == "only_uid":
        del data["account"]["expected_gid"]
    if case == "add_group":
        data["supplementary_groups"] = [{"name": "a_team", "gid": 70001}]
    result = api.post(route, json=data)
    if case == "ok":
        assert result.status_code == 202
        job = registered[0]
        assert job["legacy_identity"] == {"uid": 10104, "gid": 10103, "group": "labfixtureg"}
        assert main._job_steps("provision", job)[0] is main.step_verify_legacy_identity
    else:
        assert result.status_code == 400 and not registered


def test_new_admissions_get_exclusive_home_semantics_and_old_jobs_keep_recovery(etc, api, registered):
    from application import jobs
    api.post("/operations/provision", json=_body(None))
    job = registered[0]
    assert job["new_home_only"] and jobs._job_ctx("provision", "41", job)["new_home_only"]
    del job["new_home_only"]
    assert "new_home_only" not in jobs._job_ctx("provision", "41", job)


def test_legacy_keytab_uses_existing_only_even_if_user_disappears(monkeypatch):
    commands = []
    def disappeared(command):
        commands.append(command)
        raise RuntimeError("AD user disappeared")
    monkeypatch.setattr(main, "CLUSTER_ID", "LAB")
    monkeypatch.setattr(main, "_farm_ad_ssh", disappeared)
    with pytest.raises(ValueError):
        main._create_krb5_principal_and_secret("labfixture", 10104, 10103, request_id="42")
    with pytest.raises(RuntimeError, match="disappeared"):
        main._create_krb5_principal_and_secret("labfixture", 10104, 10103, request_id="42", legacy_group="labfixtureg")
    assert commands == ["export-existing labfixture 10104 10103 labfixtureg"]


def test_reusing_a_legacy_ledger_account_requires_its_home_after_import(monkeypatch):
    from lifecycle_steps import home
    seen = []
    monkeypatch.setattr(main, "CLUSTER_ID", "LAB")
    monkeypatch.setattr(home, "_ledger_ids", lambda _: (10104, 10103))
    monkeypatch.setattr(main, "log_operation", lambda **_: None)
    def must_exist(name, uid, gid, **options):
        seen.append((name, uid, gid, options))
        raise main.HomeOwnerMismatch("missing home")
    monkeypatch.setattr(main, "create_user_home_directory", must_exist)
    with pytest.raises(main.StepFailed) as rejected:
        home.step_restore_missing_home({"request_id": "42", "username": "labfixture"})
    assert rejected.value.body["error"] == "HOME_OWNER_MISMATCH"
    assert seen == [("labfixture", 10104, 10103, {"must_exist": True})]
