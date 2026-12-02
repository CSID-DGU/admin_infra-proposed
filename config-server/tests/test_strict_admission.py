"""The CHECK + START share a named MySQL lock in production; use the E2E SQL journal here."""
from contextlib import contextmanager
from copy import deepcopy
import json

import pytest
import main
from adapters import provision_admission
from adapters.operation_log import current_job_id
from test_e2e_virtual import env  # noqa: F401


@pytest.fixture
def trial(env, monkeypatch):
    monkeypatch.setattr(main, "CLUSTER_ID", "LAB")
    @contextmanager
    def guard(cluster, request_id):
        row = env.db.execute("SELECT id,target_state FROM operation_log WHERE request_id=? "
                             "AND action='PROVISION' AND phase='START' AND job_id=id ORDER BY id DESC LIMIT 1",
                             (str(request_id),)).fetchone()
        terminal = env.db.execute("SELECT phase,target_state FROM operation_log WHERE job_id=? "
                                  "AND action='PROVISION' AND phase IN ('SUCCESS','FAIL','UNKNOWN') ORDER BY id DESC LIMIT 1",
                                  (row[0],)).fetchone() if row else None
        yield None, (row[0], provision_admission.document(row[1]), terminal[0] if terminal else None,
                     provision_admission.document(terminal[1]) if terminal else {}) if row else None
    monkeypatch.setattr(main, "locked_provision_start", guard)
    def retire(action, rid, token, state, result=None):
        key = (action, rid)
        if (env.redis.get(key, {}).get("job") or {}).get("approval_token") == token:
            if state == "delete":
                env.redis.pop(key)
            else:
                env.redis[key].update(state=state, result=result)
            return 1
        return 0
    monkeypatch.setattr(main, "update_approval_input", retire)
    body = {"request_id": "702", "username": "strict-user", "home_must_exist": True,
            "account": {"expected_uid": 53004, "expected_gid": 53003,
                        "primary_group_name": "strict-group", "passwd_base64": "c2FtcGxl"}}
    return env, body


def submit(env, body, strict=True):
    return env.api.post("/operations/provision" + ("/existing-home" if strict else ""), json=body)


def finish(env, rid, jid, phase):
    token = current_job_id.set(jid)
    try:
        with main.app.app_context():
            main._finish_job("provision", rid, "strict-user", phase,
                             ctx={"uid": 53004, "gid": 53003, "pod_name": "trial-pod"})
    finally:
        current_job_id.reset(token)


@pytest.mark.parametrize("phase", [main.Phase.SUCCESS, main.Phase.FAIL, main.Phase.UNKNOWN])
def test_replays_across_terminal_job_and_cache_loss(trial, phase, monkeypatch):
    env, body = trial
    one = submit(env, body)
    assert one.status_code == 202
    jid = one.get_json()["job_id"]
    assert submit(env, body).get_json()["job_id"] == jid
    assert env.api.get("/operations/provision/702").get_json()["result"] is None
    finish(env, "702", jid, phase)
    env.job_results.clear()
    # The local account may have been deprovisioned since; a retry does not
    # revalidate or create another account. Credentials aren't an instruction to change it.
    monkeypatch.setattr(main, "_adoptable_account_uid", lambda *args: pytest.fail("unexpected provision"))
    replay = deepcopy(body)
    replay["account"]["passwd_base64"] = "bmV3"
    two = submit(env, replay)
    assert two.status_code == 202 and two.get_json()["job_id"] == jid
    result = env.api.get("/operations/provision/702").get_json()
    assert result["job_id"] == jid and result["phase"] == phase.value and result["username"] == "strict-user"
    assert result["approval_identity"]["expected_gid"] == 53003
    assert result["approval_identity"]["account_supplementary_groups"] == []
    assert "passwd" not in json.dumps(result)
    assert (result["result"] or {}).get("pod_name") == ("trial-pod" if phase == main.Phase.SUCCESS else None)
    assert env.db.execute("SELECT COUNT(*) FROM operation_log WHERE id=job_id").fetchone() == (1,)


def test_changed_identity_or_ordinary_route_cannot_take_over_request(trial):
    env, body = trial
    jid = submit(env, body).get_json()["job_id"]
    finish(env, "702", jid, main.Phase.SUCCESS)
    cases = [(dict(body, username="someone"), True), (dict(body, account_must_exist=True), True),
             (dict(body, account={**body["account"], "expected_gid": 53008}), True), (body, False)]
    for other, strict in cases:
        resp = submit(env, other, strict)
        assert resp.status_code == 409 and resp.get_json()["error"] == "APPROVAL_IDENTITY_CONFLICT"
    assert submit(env, dict(body, request_id=703)).get_json()["job_id"] != jid


def test_unknown_legacy_journal_never_becomes_evidence_of_approval(trial):
    env, body = trial
    env.db.execute("INSERT INTO operation_log(id,job_id,request_id,action,phase,username) "
                   "VALUES(19,19,'702','PROVISION','START','strict-user')")
    resp = submit(env, body)
    assert resp.status_code == 409 and resp.get_json()["error"] == "APPROVAL_IDENTITY_CONFLICT"
    assert env.api.get("/operations/provision/702").get_json()["approval_identity"] is None


@pytest.mark.parametrize("committed", [False, True])
def test_start_reply_loss_recovers_one_original_input(trial, monkeypatch, committed):
    env, body = trial
    log = main.log_operation
    def lose_reply(**kwargs):
        if committed:
            log(**kwargs)
        raise OSError("simulated lost MySQL response")
    with monkeypatch.context() as m:
        m.setattr(main, "log_operation", lose_reply)
        assert submit(env, body).status_code == 503
    original = deepcopy(env.redis[("PROVISION", "702")]["job"])
    changed = dict(body, username="another-user")
    assert submit(env, changed).status_code == 409
    resp = submit(env, body)
    assert resp.status_code == 202
    assert env.redis[("PROVISION", "702")]["job"] == original
    assert env.db.execute("SELECT COUNT(*) FROM operation_log WHERE id=job_id").fetchone() == (1,)


def test_ordinary_sequential_attempts_never_mix_previous_result_into_new_start(trial):
    env, _ = trial
    body = {"request_id": 703, "username": "strict-user"}
    one = submit(env, body, False)
    finish(env, "703", one.get_json()["job_id"], main.Phase.SUCCESS)
    two = submit(env, body, False)
    assert two.status_code == 202 and two.get_json()["job_id"] != one.get_json()["job_id"]
    env.job_results[("PROVISION","703")] = {"pod_name":"old-pod"}
    result = env.api.get("/operations/provision/703").get_json()
    assert result["job_id"] == two.get_json()["job_id"] and result["result"] is None


def test_ambiguous_old_success_cache_is_not_assigned_to_another_job(trial):
    env, _ = trial
    for sql in ("(1,1,'START')","(2,1,'SUCCESS')","(3,3,'START')","(4,3,'SUCCESS')"):
        env.db.execute("INSERT INTO operation_log(id,job_id,phase) VALUES" + sql)
    env.db.execute("UPDATE operation_log SET request_id='703',action='PROVISION',username='strict-user'")
    env.job_results[("PROVISION","703")] = {"pod_name":"unknown-generation"}
    result = env.api.get("/operations/provision/703").get_json()
    assert result["phase"] == "SUCCESS" and result["result"] is None


def test_only_explicit_retry_after_proven_unmodified_failure_can_correct_ids(trial):
    env, body = trial
    rid = body["request_id"]
    first = submit(env, body).get_json()["job_id"]
    old_job = deepcopy(env.redis[("PROVISION", rid)])
    corrected = deepcopy(body)
    corrected["account"]["expected_uid"] = 53100
    assert submit(env, dict(corrected, retry_after_job_id=first)).status_code == 409
    token = current_job_id.set(first)
    try:
        with main.app.app_context():
            main._finish_job("provision", rid, body["username"], main.Phase.FAIL, "HOME_OWNER_MISMATCH",
                             ctx={"approval_token":old_job["job"]["approval_token"], "approval_retry_safe":True})
    finally:
        current_job_id.reset(token)
    assert env.api.get("/operations/provision/"+rid).json["approval_retry_safe"] is True
    assert submit(env, corrected).status_code == 409
    assert submit(env, dict(corrected, username="another", retry_after_job_id=first)).status_code == 409
    # A delayed old completion must never erase the new work.
    env.redis[("PROVISION",rid)] = old_job
    retry = dict(corrected, retry_after_job_id=first)
    second = submit(env, retry)
    assert second.status_code == 202 and second.json["job_id"] != first
    assert submit(env, retry).json["job_id"] == second.json["job_id"]
    assert main.update_approval_input("PROVISION",rid,old_job["job"]["approval_token"],"delete") == 0
    assert env.redis[("PROVISION",rid)]["job"]["retry_after_job_id"] == first
    assert submit(env, body).status_code == 409
    assert env.api.get("/operations/provision/"+rid).json["retry_after_job_id"] == first


def test_invalid_retry_groups_and_unavailable_journal_have_identified_errors(trial, monkeypatch):
    env, body = trial
    assert submit(env, dict(body, retry_after_job_id=12), False).json["error"] == "INVALID_APPROVAL_RETRY"
    bad = deepcopy(body)
    bad["supplementary_groups"] = [{"name":"team", "gid":60000}, {"name":"team","gid":60001}]
    assert submit(env, bad).json["error"] == "CONFLICTING_GROUPS"
    def unavailable(*a): raise TimeoutError()
    monkeypatch.setattr(main, "locked_provision_start", unavailable)
    response = submit(env, body)
    assert response.status_code == 503 and response.json["error"] == "APPROVAL_STORE_UNAVAILABLE"



def test_worker_certifies_only_a_read_only_legacy_preflight_failure(trial, monkeypatch):
    env, body = trial
    monkeypatch.setattr(main, "_ad_enabled", lambda: True)
    monkeypatch.setattr(main, "is_open_approval", lambda job_id, token: True)
    monkeypatch.setattr(main, "_farm_ad_ssh", lambda *args: "existing")
    body["account"].update(expected_uid=11004, expected_gid=11003)
    env.homes[body["username"]] = 14000
    job_id = submit(env, body).json["job_id"]
    with main.app.app_context():
        main.run_job("provision", body["request_id"], body["username"], job_id)
    state = env.api.get("/operations/provision/702").json
    assert (state["phase"], state["error_code"], state["approval_retry_safe"]) == ("FAIL", "HOME_OWNER_MISMATCH", True)
    assert env.homes[body["username"]] == 14000 and not env.v1.pods
