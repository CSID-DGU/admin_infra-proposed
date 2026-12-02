"""Recover an admitted Pod from the job lease before touching its named resources."""
import hashlib
import json
import time

import pymysql
import urllib3

from kubernetes import client

JOB = "ailab.dgu/create-job-id"
REQUEST = "ailab.dgu/request-id"
PORTS = "ailab.dgu/nodeport-sha256"
ADMISSION = "ailab.dgu/admission-id"
SECRET_UID = "ailab.dgu/account-secret-uid"


def hold(reason, detail):
    # A collision or an unreadable ledger cannot justify account compensation either.
    from application.jobs import _StepDegraded
    raise _StepDegraded("step_create_pod_k8s", reason, detail, unknowable=True)


def annotations(ctx):
    ports = json.dumps(ctx["allocated_ports"], sort_keys=True, separators=(",", ":")).encode()
    return {JOB: str(ctx["_pod_job_id"]), REQUEST: str(ctx["request_id"]), ADMISSION: ctx["pod_admission_id"],
            PORTS: hashlib.sha256(ports).hexdigest()}


def client_for(ctx):
    import main
    if "v1" not in ctx:
        main.load_k8s()
        ctx["v1"] = client.CoreV1Api()
    return ctx["v1"]


def allocation_rows(ctx, *, release=False):
    """When releasing, compare and delete in one transaction; never release rows by name alone."""
    import main
    conn = main.get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT username, node_name, internal_port, node_port, purpose "
                        "FROM nodeport_allocations WHERE pod_name=%s" + (" FOR UPDATE" if release else ""),
                        (ctx["pod_name"],))
            actual = sorted(cur.fetchall())
            if release and actual:
                check_allocations(ctx, actual)
                cur.execute("DELETE FROM nodeport_allocations WHERE pod_name=%s", (ctx["pod_name"],))
        if release:
            conn.commit()
        return actual
    finally:
        conn.close()


def check_allocations(ctx, actual=None):
    if actual is None:
        actual = allocation_rows(ctx)
    expected = sorted((ctx["username"], ctx["node"], p["internal_port"], p["external_port"],
                       p["usage_purpose"]) for p in ctx["allocated_ports"])
    if not expected or actual != expected:
        hold("POD_PORT_ALLOCATION_MISMATCH", ctx["pod_name"])


def read_pod(ctx):
    import main
    try:
        return client_for(ctx).read_namespaced_pod(ctx["pod_name"], main.app.config["NAMESPACE"])
    except client.exceptions.ApiException as e:
        if e.status != 404:
            raise
        return None


def validate_manifest(ctx):
    import main
    saved = ctx.get("pod_spec") or {}
    meta = saved.get("metadata") or {}
    labels = meta.get("labels") or {}
    expected = annotations(ctx) if ctx.get("allocated_ports") and ctx.get("pod_admission_id") else {}
    if (not expected or meta.get("name") != ctx["pod_name"] or meta.get("namespace") != main.app.config["NAMESPACE"]
            or labels.get("username") != ctx["username"] or labels.get("pod_name") != ctx["pod_name"]
            or (saved.get("spec") or {}).get("nodeName") != main.require_placement_node(ctx["node"])
            or any((meta.get("annotations") or {}).get(k) != v for k, v in expected.items())):
        hold("POD_OWNERSHIP_CONFLICT", ctx["pod_name"])


def validate(ctx, pod, *, deleting=False):
    import main
    meta = pod.metadata
    labels = meta.labels or {}
    saved = ctx.get("pod_spec") or {}
    expected = annotations(ctx) if ctx.get("allocated_ports") and ctx.get("pod_admission_id") else {}
    validate_manifest(ctx)
    containers = {c.name: c for c in pod.spec.containers}
    if (any((meta.annotations or {}).get(k) != v for k, v in expected.items())
            or (meta.name, meta.namespace, pod.spec.node_name) !=
               (ctx["pod_name"], main.app.config["NAMESPACE"], main.require_placement_node(ctx["node"]))
            or not ctx.get("created_secret_uid") or (meta.annotations or {}).get(SECRET_UID) != ctx["created_secret_uid"]
            or not meta.uid or (ctx.get("created_pod_uid") and ctx["created_pod_uid"] != meta.uid)
            or (meta.deletion_timestamp and not deleting) or labels.get("username") != ctx["username"]
            or labels.get("app") != "ailab-guest" or labels.get("managed-by") != "ailab-infra"
            or labels.get("pod_name") != ctx["pod_name"]):
        hold("POD_OWNERSHIP_CONFLICT", ctx["pod_name"])
    for spec in saved["spec"]["containers"]:
        actual = containers.get(spec["name"])
        if (actual is None or actual.image != spec["image"] or
                sorted(p.container_port for p in (actual.ports or [])) !=
                sorted(p["containerPort"] for p in spec.get("ports", []))):
            hold("POD_SPEC_MISMATCH", ctx["pod_name"])
        expected_refs = {e["name"]: e["valueFrom"]["secretKeyRef"] for e in spec.get("env", [])
                         if "secretKeyRef" in e.get("valueFrom", {})}
        for name, target in expected_refs.items():
            matches = [e for e in actual.env or [] if e.name == name]
            ref = matches[0].value_from.secret_key_ref if len(matches) == 1 and matches[0].value_from else None
            if ref is None or (ref.name, ref.key) != (target["name"], target["key"]):
                hold("POD_SPEC_MISMATCH", ctx["pod_name"])


def recover(ctx, *, required=False):
    """Bind the new worker's API client; a matching name alone never proves ownership."""
    import main
    from adapters.job_control import LeaseLost
    from application.jobs import _StepDegraded
    limit = max(1, main.STEP_MAX_ATTEMPTS)
    for attempt in range(limit):
        try:
            return _recover(ctx, required)
        except (_StepDegraded, LeaseLost):
            raise
        except (client.exceptions.ApiException, pymysql.OperationalError, pymysql.InterfaceError, OSError, urllib3.exceptions.HTTPError) as exc:
            if isinstance(exc, client.exceptions.ApiException) and exc.status not in (0, 409, 429) and 0 < (exc.status or 0) < 500:
                hold("POD_RECOVERY_READ_FAILED", exc)
            if attempt + 1 >= limit:
                hold("POD_RECOVERY_READ_FAILED", exc)
            time.sleep(main.RETRY_DELAY_SEC)
        except Exception as exc:
            hold("POD_RECOVERY_READ_FAILED", exc)


def _recover(ctx, required):
    import main
    from lifecycle_steps.provision import finish_owned_secret
    pod = read_pod(ctx)
    if pod is None:
        if required or ctx.get("created_pod_uid"):
            hold("OWNED_POD_MISSING", ctx["pod_name"])
        if ctx.get("pod_spec"):
            validate_manifest(ctx)
            check_allocations(ctx)
        else:
            # A legacy checkpoint did not prove who allocated an orphan Secret/port set.
            if allocation_rows(ctx):
                hold("POD_PORT_OWNERSHIP_UNCONFIRMED", ctx["pod_name"])
            try:
                client_for(ctx).read_namespaced_secret(ctx["pod_name"] + "-account", main.app.config["NAMESPACE"])
            except client.exceptions.ApiException as exc:
                if exc.status != 404:
                    raise
            else:
                hold("POD_SECRET_OWNERSHIP_CONFLICT", ctx["pod_name"])
        return False
    validate(ctx, pod)
    check_allocations(ctx)
    finish_owned_secret(client_for(ctx), main.app.config["NAMESPACE"], ctx, pod)
    ctx["created_pod_uid"] = pod.metadata.uid
    return True
