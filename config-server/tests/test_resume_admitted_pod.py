"""Exercise the leased lifecycle across a process death, including work unacknowledged by the API."""
import copy
import json

import pytest
from kubernetes.client.exceptions import ApiException

import main
from adapters import job_control
from lifecycle_steps import pod_resume
from test_e2e_virtual import env, PW, result, tick


class WorkerDied(BaseException):
    pass


def queue(e):
    response = e.api.post("/operations/provision", json={"request_id": "930", "username": "resume-pod",
                                                          "account": {"passwd_base64": PW}})
    assert response.status_code == 202
    return response.get_json()["job_id"]


def kill_worker(e, lease, mp, cut):
    jid = queue(e)
    with mp.context() as patch:
        if cut == "checkpoint":
            patch.setattr(e.v1, "create_namespaced_secret", lambda **kw: crash())
        elif cut == "secret":
            create = e.v1.create_namespaced_secret
            def secret_and_die(**kw):
                create(**kw)
                crash()
            patch.setattr(e.v1, "create_namespaced_secret", secret_and_die)
        elif cut == "admission":
            create = e.v1.create_namespaced_pod
            def create_and_die(**kw):
                create(**kw)
                crash()
            patch.setattr(e.v1, "create_namespaced_pod", create_and_die)
        else:
            record = job_control.record_step
            def record_and_die(job_id, done, saved, **kw):
                record(job_id, done, saved, **kw)
                if "step_create_pod_k8s" in done:
                    crash()
            patch.setattr(job_control, "record_step", record_and_die)
        with pytest.raises(WorkerDied):
            tick(e)
    lease[jid].update(owner="dead-worker", alive=False)
    # Serialize like MySQL rather than leaving pointers to the interrupted Python interpreter.
    lease[jid]["ctx"] = json.loads(json.dumps(lease[jid]["ctx"]))
    return lease[jid]


def reason(e):
    detail = e.db.execute("SELECT error_detail FROM operation_log WHERE request_id='930' AND action='PROVISION' "
                          "AND phase IN ('FAIL', 'UNKNOWN') ORDER BY id DESC").fetchone()[0]
    return json.loads(detail)["reason"]


def crash():
    raise WorkerDied


@pytest.mark.parametrize("mode", ["noprobe", "full"])
@pytest.mark.parametrize("cut", ["checkpoint", "secret", "admission", "step-done"])
def test_reclaims_the_original_resources(env, lease_env, monkeypatch, mode, cut):
    e = env
    monkeypatch.setattr(main, "VERIFY_MODE", mode)
    # The external SSH/Jupyter probes are validated separately; run all actual provision steps.
    if mode == "full":
        from lifecycle_steps import verify
        monkeypatch.setattr(verify, "VERIFY_ACCESS_STEPS", [])
    lease = kill_worker(e, lease_env, monkeypatch, cut)
    saved = lease["ctx"]
    pod = e.v1.pods.get(saved["pod_name"])
    secret = e.v1.secrets.get(saved["pod_name"] + "-account")
    before = list(e.calls)
    tick(e)
    out = result(e, "provision", "930")
    assert out["phase"] == "SUCCESS" and out["result"]["ports"] == saved["allocated_ports"]
    recovered = e.v1.pods[saved["pod_name"]]
    if pod:
        assert recovered is pod and e.v1.secrets[saved["pod_name"] + "-account"] is secret
    assert e.v1.secrets[saved["pod_name"] + "-account"]["owners"][0]["uid"] == recovered.metadata.uid
    assert not {k for k, args in e.calls[len(before):]} & {"release", "allocate", "krb5_deploy", "create_home"}


@pytest.mark.parametrize(("conflict", "expected"), [
    ("other-job", "POD_OWNERSHIP_CONFLICT"), ("old-pod", "POD_OWNERSHIP_CONFLICT"),
    ("ledger", "POD_PORT_ALLOCATION_MISMATCH"), ("uid", "POD_OWNERSHIP_CONFLICT"),
    ("node", "POD_OWNERSHIP_CONFLICT"), ("username", "POD_OWNERSHIP_CONFLICT"),
    ("image", "POD_SPEC_MISMATCH"), ("secret-ref", "POD_SPEC_MISMATCH"), ("secret-owner", "POD_SECRET_OWNERSHIP_CONFLICT"),
    ("secret-uid", "POD_SECRET_OWNERSHIP_CONFLICT"), ("new-attempt", "POD_OWNERSHIP_CONFLICT"),
])
def test_unproved_identity_holds_all_resources(env, lease_env, monkeypatch, conflict, expected):
    e = env
    lease = kill_worker(e, lease_env, monkeypatch, "step-done")
    ctx = lease["ctx"]
    name = ctx["pod_name"]
    p = e.v1.pods[name]
    secret = e.v1.secrets[name+"-account"]
    if conflict == "other-job":
        p.metadata.annotations[pod_resume.JOB] = "999999"
    elif conflict == "new-attempt":
        p.metadata.annotations[pod_resume.ADMISSION] = "other-attempt"
    elif conflict == "secret-ref":
        p.spec.containers[0].env[0].value_from.secret_key_ref.name = "other-secret"
    elif conflict == "image":
        p.spec.containers[0].image = "wrong:tag"
    elif conflict == "old-pod":
        lease["ctx"].pop("pod_spec")
        p.metadata.annotations = {}
    elif conflict == "ledger":
        e.db.execute("UPDATE nodeport_allocations SET node_port=node_port+5 WHERE pod_name=?", (name,))
    elif conflict == "uid":
        p.metadata.uid = "replacement-object"
    elif conflict == "node":
        p.spec.node_name = "farm7"
    elif conflict == "username":
        p.metadata.labels["username"] = "another-user"
    elif conflict == "secret-owner":
        secret["owners"][0]["uid"] = "foreign"
    else:
        secret["metadata"].uid = "replacement-secret"
    owners = copy.deepcopy(secret["owners"])
    start = len(e.calls)
    tick(e)
    assert result(e, "provision", "930")["error_code"] == "DEGRADED"
    assert reason(e) == expected
    assert e.v1.pods[name] is p and e.v1.secrets[name+"-account"] is secret and secret["owners"] == owners
    assert not {k for k, args in e.calls[start:]} & {"allocate", "release", "svc_delete", "krb5_deploy", "krb5_remove"}


def test_conflict_after_preflight_never_deletes_the_other_pod(env, monkeypatch):
    e = env
    create = e.v1.create_namespaced_pod
    def conflict(**kwargs):
        p = create(**kwargs)
        p.metadata.annotations = {}
        raise ApiException(status=409, reason="AlreadyExists")
    monkeypatch.setattr(e.v1, "create_namespaced_pod", conflict)
    queue(e)
    tick(e)
    assert result(e, "provision", "930")["error_code"] == "DEGRADED"
    assert len(e.v1.pods) == len(e.v1.secrets) == 1
    assert not [1 for op, _ in e.calls if op in ("release", "svc_delete")]


def test_response_loss_is_adopted_without_another_create(env, monkeypatch):
    e = env
    create = e.v1.create_namespaced_pod
    attempts = []
    def admit_and_lose_response(**kwargs):
        attempts.append(create(**kwargs))
        raise ApiException(status=504)
    monkeypatch.setattr(e.v1, "create_namespaced_pod", admit_and_lose_response)
    queue(e)
    tick(e)
    assert result(e, "provision", "930")["phase"] == "SUCCESS"
    assert list(e.v1.pods.values()) == attempts and len(attempts) == 1


def test_read_throttling_after_crash_does_not_rollback(env, lease_env, monkeypatch):
    e = env
    kill_worker(e, lease_env, monkeypatch, "admission")
    read = e.v1.read_namespaced_pod
    calls = []
    def flaky(*args):
        calls.append(args)
        if len(calls) == 1:
            raise ApiException(status=429)
        return read(*args)
    monkeypatch.setattr(e.v1, "read_namespaced_pod", flaky)
    tick(e)
    assert result(e, "provision", "930")["phase"] == "SUCCESS"


def test_terminal_cleanup_survives_crash_after_pod_delete(env, lease_env, monkeypatch):
    e = env
    jid = queue(e)
    delete = e.v1.delete_namespaced_pod
    with monkeypatch.context() as mp:
        mp.setattr(main, "is_pod_ready", lambda _: False)
        mp.setattr(main, "get_pod_failure_reason", lambda _: "ImagePullBackOff")
        def delete_and_die(*args, **kwargs):
            assert kwargs["body"].preconditions.uid
            delete(*args, **kwargs)
            crash()
        mp.setattr(e.v1, "delete_namespaced_pod", delete_and_die)
        with pytest.raises(WorkerDied):
            tick(e)
    assert lease_env[jid]["ctx"]["pod_cleanup_error"]["code"] == "POD_READY_TIMEOUT"
    lease_env[jid].update(owner="dead-worker", alive=False)
    tick(e)
    assert result(e, "provision", "930")["error_code"] == "POD_READY_TIMEOUT"
    assert not e.v1.pods and not e.v1.secrets
    assert e.db.execute("SELECT COUNT(*) FROM nodeport_allocations").fetchone()[0] == 0


def test_partial_service_create_reuses_only_matching_pod_owned_service(monkeypatch):
    import types
    import utils
    from application.jobs import _StepDegraded
    ns, user, name, uid = "ns", "test-user", "ailab-test", "pod-uid"
    ports = [{"internal_port": 22, "external_port": 32001}, {"internal_port": 8888, "external_port": 32002}]
    existing, created = [], []
    def create(namespace, body):
        existing.append(body)
        created.append(body)
    api = types.SimpleNamespace(create_namespaced_service=create,
                                list_namespaced_service=lambda *a, **kw: types.SimpleNamespace(items=existing))
    monkeypatch.setattr(utils, "load_k8s", lambda: None)
    monkeypatch.setattr(utils.client, "CoreV1Api", lambda: api)
    with main.app.app_context():
        utils.create_nodeport_services(user, ns, name, ports[:1], owner_uid=uid)
        utils.create_nodeport_services(user, ns, name, ports, owner_uid=uid)
        assert [s.spec.ports[0].node_port for s in created] == [32001, 32002]
        created[0].metadata.owner_references[0].uid = "foreign"
        with pytest.raises(_StepDegraded, match="POD_SERVICE_OWNERSHIP_CONFLICT"):
            utils.create_nodeport_services(user, ns, name, ports, owner_uid=uid)
        assert len(created) == 2


@pytest.mark.parametrize(("scenario", "error"), [
    ("pod-disappeared", "OWNED_POD_MISSING"), ("secret-disappeared", "OWNED_SECRET_MISSING"),
    ("receive-409-after-object-vanished", "POD_CREATE_CONFLICT"), ("unavailable", "POD_RECOVERY_READ_FAILED"),
])
def test_unknown_state_never_rewinds_the_job(env, lease_env, monkeypatch, scenario, error):
    e = env
    if scenario == "receive-409-after-object-vanished":
        queue(e)
        def conflict(**kwargs):
            raise ApiException(status=409)
        monkeypatch.setattr(e.v1, "create_namespaced_pod", conflict)
    else:
        cut = "admission" if scenario == "secret-disappeared" else "step-done"
        lease = kill_worker(e, lease_env, monkeypatch, cut)
        if scenario == "unavailable":
            def unavailable(*args):
                raise ApiException(status=503)
            monkeypatch.setattr(e.v1, "read_namespaced_pod", unavailable)
        else:
            e.v1.pods.clear()
            if scenario == "secret-disappeared":
                e.v1.secrets.clear()
    before = len(e.calls)
    tick(e)
    assert reason(e) == error
    assert not {k for k, _ in e.calls[before:]} & {"release", "svc_delete", "krb5_remove"}
