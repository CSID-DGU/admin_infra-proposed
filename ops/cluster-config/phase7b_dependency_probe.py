"""Phase 7-B dependency/read-only runtime probe executed inside the LAB API Pod.

The three remote helpers are forced-command profiles.  They must not execute the
text as a shell command; they interpret only the following allowlisted requests:

* ``lab-node-v1 probe`` -> ``probe=ok kdc=reachable nfs=reachable``
* ``lab-node-v1 audit-runtime`` -> ``runtime_sha256=<64 lowercase hex>``
* ``lab-directory-v1 probe`` -> ``probe=ok``
* ``lab-storage-v1 probe`` -> ``probe=ok``

``audit-runtime`` is read-only and its digest covers Docker container identity,
``decs-lab-nfs-client``, relevant mounts and systemd unit state on the eight
lifecycle-managed LAB nodes. LAB5/LAB10 are deliberately absent: their separately
captured operator baseline is verified by the host activator without contacting them.
"""

import hashlib
import json
import os
import re
import socket
import subprocess
import sys
from urllib.parse import urlparse


def require_socket(label, host, port):
    try:
        with socket.create_connection((host, int(port)), timeout=5):
            pass
    except OSError as exc:
        raise RuntimeError(f"{label} endpoint is unreachable") from exc


def require_url_socket(label, value):
    parsed = urlparse(value)
    if not parsed.hostname:
        raise RuntimeError(f"{label} URL is invalid")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    require_socket(label, parsed.hostname, port)


def ssh_probe(host, port, user, key, profile, action, expected):
    command = [
        "ssh", "-i", key,
        "-o", "BatchMode=yes",
        "-o", "GSSAPIAuthentication=no",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "UserKnownHostsFile=/etc/ssh-known-hosts/known_hosts",
        "-o", "ConnectTimeout=5",
        "-p", str(port), f"{user}@{host}", f"{profile} {action}",
    ]
    result = subprocess.run(command, capture_output=True, text=True, timeout=20)
    if result.returncode != 0:
        raise RuntimeError(f"{profile} {action} failed")
    output = result.stdout.strip()
    if not re.fullmatch(expected, output):
        raise RuntimeError(f"{profile} {action} returned an invalid contract response")
    return output


def main():
    nodes = json.loads(os.environ["INFRA_NODES_JSON"])
    directory_nodes = json.loads(os.environ["INFRA_AD_DC_NODES_JSON"])
    by_name = {node["name"]: node for node in nodes}
    expected_nodes = {"lab1", "lab2", "lab3", "lab4", "lab6", "lab7", "lab8", "lab9"}
    if set(by_name) != expected_nodes or len(nodes) != len(expected_nodes):
        raise RuntimeError("LAB lifecycle inventory must exclude lab5/lab10 and contain eight nodes")

    require_socket("database", os.environ["DB_HOST"], os.environ["DB_PORT"])
    require_socket("log database", os.environ["LOG_DB_HOST"], os.environ["LOG_DB_PORT"])
    require_socket("redis", os.environ["REDIS_HOST"], os.environ["REDIS_PORT"])
    require_url_socket("Admin BE", os.environ["ADMIN_BE_INTERNAL_URL"])
    require_url_socket("Prometheus", os.environ["PROMETHEUS_URL"])
    for node in nodes:
        ssh_probe(
            node["host"], node["port"], os.environ["INFRA_SSH_USER"],
            os.environ["INFRA_SSH_KEY_PATH"], "lab-node-v1", "probe",
            r"probe=ok kdc=reachable nfs=reachable",
        )
    for node in directory_nodes:
        ssh_probe(
            node["host"], node["port"], os.environ["INFRA_AD_SSH_USER"],
            os.environ["INFRA_AD_SSH_KEY_PATH"], "lab-directory-v1", "probe", r"probe=ok",
        )
    ssh_probe(
        os.environ["NAS_SSH_HOST"], os.environ["NAS_SSH_PORT"], os.environ["NAS_SSH_USER"],
        os.environ["NAS_SSH_KEY_PATH"], "lab-storage-v1", "probe", r"probe=ok",
    )

    audits = {}
    for name in sorted(by_name, key=lambda value: int(value[3:])):
        node = by_name[name]
        output = ssh_probe(
            node["host"], node["port"], os.environ["INFRA_SSH_USER"],
            os.environ["INFRA_SSH_KEY_PATH"], "lab-node-v1", "audit-runtime",
            r"runtime_sha256=[0-9a-f]{64}",
        )
        audits[name] = output.split("=", 1)[1]

    # 원장/image PVC가 현재 Pod에 실제로 mount되어 있고 읽을 수 있는지만 본다.
    for path in ("/kube_share", "/image-store"):
        if not os.path.isdir(path) or not os.access(path, os.R_OK | os.X_OK):
            raise RuntimeError(f"required mounted directory is unavailable: {path}")

    # stdout은 activation script가 전후 비교할 두 digest와 결과 표식만 소비한다.
    for name in sorted(audits):
        print(f"{name}_runtime_sha256={audits[name]}")
    print("PHASE7B_DEPENDENCY_PROBE=success")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        fingerprint = hashlib.sha256(type(exc).__name__.encode()).hexdigest()[:12]
        print(f"PHASE7B_DEPENDENCY_PROBE=failed:{fingerprint}", file=sys.stderr)
        raise SystemExit(1) from exc
