"""Serialize ordinary and existing-home admissions sharing the same PROVISION job key."""
from contextlib import contextmanager
import hashlib
import json

from utils import get_log_db_connection


def approval_identity(body):
    account = body.account
    by_name = {}
    for group in (*account.supplementary_groups, *body.supplementary_groups):
        if group.name in by_name and by_name[group.name] != group.gid:
            raise ValueError("one supplementary group has conflicting GIDs")
        by_name[group.name] = group.gid

    def groups(source):
        entries = {(g.name, g.gid) for g in source}
        return [{"name": name, "gid": gid} for name, gid in sorted(entries, key=lambda x: (x[0], x[1] or 0))]
    return {
        "username": body.username, "expected_uid": account.expected_uid, "expected_gid": account.expected_gid,
        "primary_group_name": account.primary_group_name or body.username,
        "home_must_exist": body.home_must_exist, "account_must_exist": body.account_must_exist,
        "gecos": account.gecos, "account_supplementary_groups": groups(account.supplementary_groups),
        "supplementary_groups": groups(body.supplementary_groups),
    }


def document(value):
    if value is None:
        return {}
    return value if isinstance(value, dict) else json.loads(value)


@contextmanager
def locked_provision_start(cluster, request_id):
    # The numeric request ID is normalized before this function is called. Keep
    # the named lock on the same session that commits START. A broken connection
    # cannot subsequently commit a second START after another caller takes over.
    conn = get_log_db_connection(connect_timeout=5, read_timeout=15, write_timeout=10)
    try:
        with conn.cursor() as cur:
            name = hashlib.sha256(f"provi:{cluster}:provision:{request_id}".encode()).hexdigest()
            cur.execute("SELECT GET_LOCK(%s, 10)", (name,))
            if cur.fetchone() != (1,):
                raise TimeoutError("provision admission lock unavailable")
            cur.execute("SELECT id, target_state FROM operation_log WHERE request_id=%s "
                        "AND action='PROVISION' AND phase='START' AND job_id=id ORDER BY id DESC LIMIT 1",
                        (str(request_id),))
            row = cur.fetchone()
        yield conn, (row[0], document(row[1])) if row else None
    finally:
        conn.close()  # Closes the transaction and releases its named lock.


def prior_approval(target):
    if "approval_identity" in target:
        return True
    # Pre-upgrade records did not stamp the route. Fail closed for a legacy
    # explicit-pair registration instead of binding another approval to it.
    return bool(target.get("legacy_identity") or (target.get("home_must_exist") and
                (target.get("adopted_gid") is not None or
                 (target.get("account") or {}).get("expected_gid") is not None)))
