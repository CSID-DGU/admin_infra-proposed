import json
from pathlib import Path
import re
import subprocess


ROOT = Path(__file__).resolve().parents[1]
ACTIVATE = ROOT / "activate-lab.sh"
DEPLOY = ROOT / "deploy.sh"
CANARY = ROOT / "phase7b_canary.py"
PROBE = ROOT / "phase7b_dependency_probe.py"


def test_phase7b_entrypoints_have_valid_local_syntax():
    subprocess.run(["bash", "-n", str(ACTIVATE)], check=True)
    subprocess.run(["bash", "-n", str(DEPLOY)], check=True)
    subprocess.run(
        ["python3", "-m", "py_compile", str(CANARY), str(PROBE)], check=True
    )


def test_deploy_exposes_one_lab_only_activation_action_and_profile_digest():
    source = DEPLOY.read_text()
    activation = ACTIVATE.read_text()
    assert "deploy.sh --target lab --action activate" in source
    assert "activate is LAB-only" in source
    assert "--profile-sha256" in source
    assert "--excluded-baseline-sha256" not in source
    assert "--excluded-baseline-sha256" not in activation
    assert 'exec bash "$ACTIVATOR"' in source
    assert "activate-lab.sh" in source


def test_activation_orders_writer_zero_canary_and_active_as_one_state_machine():
    source = ACTIVATE.read_text()
    writer = source.index("apply_stage writer-zero")
    canary = source.index("apply_stage canary")
    transaction = source.index('python - <"$CANARY"')
    active = source.index("apply_stage active")
    assert writer < canary < transaction < active
    assert source.count('python - <"$CANARY"') == 1
    assert "CONFIG_API_CANARY_TOKEN" not in source  # never reads or prints Secret data on the host
    assert "CANARY_DISPATCHED=yes" in source
    assert "canary-only revision is intentionally retained" in source
    assert source.index("COMMITTED=yes", source.index("apply_stage active")) > source.index(
        "final LAB writer state does not match the active contract"
    )
    assert source.index("COMMITTED=yes", source.index("apply_stage active")) > source.index(
        "persist_evidence success"
    )
    assert "apply_stage writer-zero" in source
    assert "ACTIVE_ATTEMPTED=yes" in source


def test_canary_submits_the_validated_username_and_requires_successful_revoke_cleanup():
    source = CANARY.read_text()
    provision = source[source.index('api.post(f"{BASE}/operations/provision"'):]
    assert '"username": NAME' in provision
    assert 'result.get("phase") != "SUCCESS"' in source
    assert "canary revoke did not reach a terminal state" in source
    assert "canary revoke did not complete successfully" in source
    assert source.index('result.get("phase") != "SUCCESS"') < source.index(
        "canary account remains after revoke"
    )
    assert "exercise_nfs_lifecycle()" in source
    assert "_attach_pod_nfs" in source
    assert "_detach_pod_nfs" in source
    assert source.index("attach_attempted = True") < source.index("_attach_pod_nfs")
    assert "if attach_attempted:" in source
    assert "PHASE7B_CANARY_NFS=ready-detached" in source


def test_canary_password_is_random_but_always_utf8_decodable():
    source = CANARY.read_text()
    assert "secrets.token_urlsafe(18)" in source
    assert 'plaintext.encode("utf-8")' in source
    assert "os.urandom" not in source


def test_activation_requires_external_secret_and_known_hosts_contract_without_creating_it():
    source = ACTIVATE.read_text()
    probe = PROBE.read_text()
    for name, key in (
        ("lab-config-server-infra-ssh", "id_ed25519"),
        ("lab-config-server-infra-ad-ssh", "id_ed25519"),
        ("lab-config-server-nas-ssh", "id_ed25519"),
        ("lab-config-server-ssh-known-hosts", "known_hosts"),
        ("lab-config-server-phase7b-canary-gate", "token"),
    ):
        assert f"validate_secret {name} {key}" in source
    assert "provi.dgu.ac.kr/phase7b-ready" in source
    assert "ssh-keygen -l" in source
    assert "StrictHostKeyChecking=no" not in source
    assert '"BatchMode=yes"' in probe
    assert '"StrictHostKeyChecking=yes"' in probe
    assert '"UserKnownHostsFile=/etc/ssh-known-hosts/known_hosts"' in probe
    assert "StrictHostKeyChecking=no" not in probe
    assert "kubectl create secret" not in source
    assert "kubectl delete secret" not in source


def test_all_ten_managed_lab_nodes_are_audited_through_the_helper():
    activation = ACTIVATE.read_text()
    probe = PROBE.read_text()
    canary = CANARY.read_text()
    assert "runtime-before.txt" in activation
    assert "runtime-after-canary.txt" in activation
    assert "runtime-final.txt" in activation
    assert "cmp -s" in activation
    expected_block = probe[
        probe.index("expected_nodes = {"):probe.index("\n    if set(by_name)")
    ]
    assert set(re.findall(r'"(lab(?:[1-9]|10))"', expected_block)) == {
        f"lab{index}" for index in range(1, 11)
    }
    assert "exactly the ten canonical nodes" in probe
    assert "for name in sorted(by_name" in probe
    assert '"lab-node-v1", "audit-runtime"' in probe
    assert "^lab([1-9]|10)_runtime_sha256=" in activation
    assert "-eq 10" in activation
    assert "MANAGED_LAB_PROTECTED_RUNTIME_PRESERVED=yes" in activation
    assert "EXCLUDED_NODE_BASELINE_DIGEST_PRESERVED" not in activation
    assert 'CLEANUP_NODE in {"lab5", "lab10"}' not in canary
    assert "PHASE7B_CANARY_CLEANUP_NODE=lab1" not in activation
    assert "PHASE7B_CANARY_USERNAME=lab-canary-phase7b" not in activation
    assert "lab5-lab10-runtime-baseline" not in activation
    assert "EXCLUDED_BASELINE" not in activation


def test_activation_keeps_the_ledger_on_the_phase7a_pvc_without_an_unmeasured_nfs_path():
    source = ACTIVATE.read_text()
    assert source.count('.nfs.kubeSharePath == ""') >= 2
    assert source.count('.kubeShare.claimName == "lab-config-ledger"') >= 2


def test_activation_binds_storage_management_host_key_and_keeps_endpoints_separate():
    source = ACTIVATE.read_text()
    assert "DIRECTORY_USER" in source
    assert "lab-directory-helper" in source
    assert "DIRECTORY_NAME" in source
    assert "lab-ad1" in source
    assert "192.168.1.197" in source
    assert "SHA256:5HJgoxV8ky7/JRombtK3fla+QXlfzS2AA6a4fo9u6jY" in source
    assert "directory-known-host-fingerprint.txt" in source
    assert '[[ $(wc -l <"$matched") -eq 1 ]]' in source
    assert '"$key_type" == ssh-ed25519' in source
    assert "192.168.1.20" in source
    assert "6953" in source
    assert "SHA256:GX1HNVCCsmWDzMwqzTytn/odmctgfbTyOc5aKhAJfyM" in source
    assert "ssh-keygen -F" in source
    assert "STORAGE_HOST\" == 100.100.100.100" not in source
    probe = PROBE.read_text()
    assert 'require_socket("Kerberos KDC"' not in probe
    assert 'r"probe=ok kdc=reachable nfs=reachable"' in probe


def test_activation_known_host_gate_accepts_one_ed25519_and_rejects_foreign_keys(tmp_path):
    source = ACTIVATE.read_text()
    start = source.index("validate_exact_known_host() {")
    end = source.index("\n}\n\nhelm template", start) + 2
    validator = source[start:end]

    key = tmp_path / "reviewed"
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],
        check=True,
    )
    _, key_data, *_ = (tmp_path / "reviewed.pub").read_text().split()
    fingerprint = subprocess.run(
        ["ssh-keygen", "-l", "-E", "sha256", "-f", str(key) + ".pub"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()[1]
    host = "192.0.2.197"
    expected_line = f"{host} ssh-ed25519 {key_data}\n"
    known_hosts = tmp_path / "known_hosts"
    evidence = tmp_path / "evidence"
    script = (
        "set -Eeuo pipefail\n"
        "fail() { printf '%s\\n' \"$*\" >&2; exit 1; }\n"
        + validator
        + "\nWORK_DIR=$1\n"
          "validate_exact_known_host directory \"$2\" 22 \"$3\" \"$4\"\n"
    )

    def run(lines, expected=fingerprint):
        known_hosts.write_text(lines)
        evidence.unlink(missing_ok=True)
        return subprocess.run(
            ["bash", "-c", script, "_", str(tmp_path), host, expected, str(evidence)],
            capture_output=True,
            text=True,
        )

    accepted = run(expected_line)
    assert accepted.returncode == 0, accepted.stderr
    assert "key_type=ED25519" in evidence.read_text()
    assert f"fingerprint={fingerprint}" in evidence.read_text()

    extra_foreign = run(expected_line + f"{host} ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQC7\n")
    assert extra_foreign.returncode != 0
    assert "exactly one known_hosts line" in extra_foreign.stderr
    assert not evidence.exists()

    foreign_only = run(f"{host} ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQC7\n")
    assert foreign_only.returncode != 0
    assert "exactly one unannotated ssh-ed25519 key" in foreign_only.stderr
    assert not evidence.exists()

    wrong_fingerprint = run(expected_line, "SHA256:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")
    assert wrong_fingerprint.returncode != 0
    assert "fingerprint does not match" in wrong_fingerprint.stderr
    assert not evidence.exists()


def test_activation_uses_equal_reset_value_semantics_and_checks_live_cronjobs():
    source = ACTIVATE.read_text()
    assert "--reuse-values" not in source
    assert "--reset-values -f \"$PROFILE\"" in source
    assert ".cronjobs.gpuCheck.suspend == false" in source
    assert ".cronjobs.krb5Reconcile.suspend == false" in source
    assert "get cronjob" in source
    active = source.index("ACTIVE_ATTEMPTED=yes")
    assert source.rfind("find_unfinished_jobs", 0, active) > source.index("probe-after-canary.txt")


def test_activation_has_host_lock_and_preflights_private_user_owned_evidence():
    source = ACTIVATE.read_text()
    assert "flock -n 9" in source
    assert "/run/lock/provi-phase7b-lab-activation.lock" in source
    assert "persist_evidence failed" in source
    assert "sudo -n" not in source
    assert "EVIDENCE_ROOT=/home/svmanager/.local/state/provi/phase7b" in source
    assert "svmanager must use its reviewed private primary group" in source
    assert "svmanager primary group is not exclusive" in source
    assert "svmanager primary group has another explicit member" in source
    assert "validate_private_directory /home/svmanager svmanager svmanager" in source
    assert "Phase 7-B evidence root must be svmanager:svmanager 0700" in source
    assert 'mkdir -m 0700 -- "$EVIDENCE_DIR"' in source
    assert '[[ ! -e "$EVIDENCE_DIR" && ! -L "$EVIDENCE_DIR" ]]' in source
    assert 'publish_evidence_file "$WORK_DIR/evidence-preflight.txt"' in source
    assert source.index("\nprepare_evidence_destination\n") < source.index(
        "\nCHANGE_STARTED=yes\n"
    )


def test_activation_evidence_publication_is_no_clobber_and_preserves_safe_audits():
    source = ACTIVATE.read_text()
    publisher_start = source.index("publish_evidence_file() {")
    publisher_end = source.index("\n}\n\nprepare_evidence_destination", publisher_start)
    publisher = source[publisher_start:publisher_end]
    assert 'if [[ -e "$target" || -L "$target" ]]' in publisher
    assert 'cmp -s -- "$source" "$target"' in publisher
    assert 'ln -- "$temporary" "$target"' in publisher
    assert "svmanager:svmanager:600:1" in publisher
    assert "hard link is the publication commit point" in publisher
    assert 'rm -f -- "$temporary" || :' in publisher
    assert publisher.rstrip().endswith("return 0")

    persistence_start = source.index("persist_evidence() {")
    persistence_end = source.index("\n}\ncleanup()", persistence_start)
    persistence = source[persistence_start:persistence_end]
    for safe_file in (
        "release-before.txt",
        "release-final.txt",
        "recovery.txt",
        "secret-contract.tsv",
        "directory-known-host-fingerprint.txt",
        "storage-known-host-fingerprint.txt",
        "protected-before.tsv",
        "protected-after.tsv",
        "runtime-before.txt",
        "runtime-after-canary.txt",
        "runtime-final.txt",
        "probe-before.txt",
        "probe-after-canary.txt",
        "probe-final.txt",
        "canary-result.txt",
    ):
        assert safe_file in persistence
    assert "known_hosts" not in persistence
    assert "secret.json" not in persistence
    assert persistence.rfind('publish_evidence_file "$WORK_DIR/result.txt"') > persistence.rfind(
        "canary-result.txt"
    )
    assert '"$EVIDENCE_DIR/evidence-manifest-$result.txt"' in persistence
    assert "final fallible command" in persistence
    assert '>"$WORK_DIR/result.txt" || return 1' in persistence
    assert ': >"$WORK_DIR/evidence-manifest.unsorted" || return 1' in persistence
    assert 'digest=$(sha256sum "$EVIDENCE_DIR/$file"' in persistence
    assert '[[ "$digest" =~ ^[0-9a-f]{64}$ ]] || return 1' in persistence
    assert '>"$WORK_DIR/evidence-manifest-$result.txt" || return 1' in persistence
    assert '[[ "$EVIDENCE_MANIFEST_SHA256" =~ ^[0-9a-f]{64}$ ]] || return 1' in persistence
    assert '[[ "$EVIDENCE_RESULT_SHA256" =~ ^[0-9a-f]{64}$ ]] || return 1' in persistence
    assert '[[ "$result" == success || "$result" == failed ]] || return 1' in persistence
    assert 'if [[ "$result" == success ]]' in persistence
    assert '[[ -f "$WORK_DIR/$file" && ! -L "$WORK_DIR/$file" ]] || return 1' in persistence
    assert 'manifest_files+=("${success_files[@]}")' in persistence
    assert '${#manifest_files[@]}' in persistence
    assert "release-final.txt" in persistence
    assert "recovery.txt" in persistence
    for field in (
        "recovery_action",
        "recovery_status",
        "recovery_target_revision",
        "recovery_observed_revision",
        "recovery_helm_status",
        "recovery_writer_zero_verified",
    ):
        assert field in persistence


def test_activation_recovery_captures_outcome_and_apply_stage_propagates_failures():
    source = ACTIVATE.read_text()
    cleanup_start = source.index("cleanup() {")
    cleanup_end = source.index("\n}\ntrap cleanup EXIT", cleanup_start)
    cleanup = source[cleanup_start:cleanup_end]
    assert "RECOVERY_ACTION=writer-zero" in cleanup
    assert "RECOVERY_ACTION=retain-isolated-canary" in cleanup
    assert "RECOVERY_ACTION=helm-rollback" in cleanup
    assert "RECOVERY_STATUS=success" in cleanup
    assert "RECOVERY_STATUS=failed" in cleanup
    assert 'helm status "$RELEASE"' in cleanup
    assert 'live_helm_status=%s' in cleanup
    assert "RECOVERY_TARGET_REVISION=$PREVIOUS_REVISION" in cleanup
    assert "RECOVERY_WRITER_ZERO_VERIFIED=yes" in cleanup
    assert "verify_writer_zero_live_contract" in cleanup
    assert '[[ "$COMMITTED" != yes ]]' in cleanup

    apply_start = source.index("apply_stage() {")
    apply_end = source.index("\n}\n\nverify_writer_zero_live_contract()", apply_start)
    apply_stage = source[apply_start:apply_end]
    assert "--rollback-on-failure || return 1" in apply_stage
    assert apply_stage.count("|| return 1") == 3

    verify_start = source.index("verify_writer_zero_live_contract() {")
    verify_end = source.index("\n}\n\napi_pod()", verify_start)
    verifier = source[verify_start:verify_end]
    assert 'get deployment "$RELEASE"' in verifier
    assert "get deployments" in verifier
    assert "get cronjobs" in verifier
    assert ".spec.suspend == true" in verifier


def test_activation_selects_api_by_the_canonical_chart_component_label():
    source = ACTIVATE.read_text()
    api_start = source.index("api_pod() {")
    api_end = source.index("\n}\n\nrun_dependency_probe()", api_start)
    api_pod = source[api_start:api_end]
    assert (
        'app.kubernetes.io/instance=$RELEASE,app.kubernetes.io/component=api'
        in api_pod
    )
    assert 'app.kubernetes.io/instance=$RELEASE,component=api' not in api_pod
    assert 'select(.metadata.deletionTimestamp == null)' in api_pod


def test_activation_ignores_a_terminating_ready_api_pod_during_rollout():
    source = ACTIVATE.read_text()
    api_start = source.index("api_pod() {")
    api_end = source.index("\n}\n\nrun_dependency_probe()", api_start)
    api_pod = source[api_start:api_end]
    query_match = re.search(r"-o json \| jq -r '(.*)\n  '$", api_pod, re.DOTALL)
    assert query_match

    ready = [{"type": "Ready", "status": "True"}]
    payload = {
        "items": [
            {
                "metadata": {
                    "name": "old-api",
                    "deletionTimestamp": "2026-11-30T20:10:04Z",
                },
                "status": {"phase": "Running", "conditions": ready},
            },
            {
                "metadata": {"name": "new-api"},
                "status": {"phase": "Running", "conditions": ready},
            },
        ]
    }
    result = subprocess.run(
        ["jq", "-r", query_match.group(1)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=True,
    )
    assert result.stdout == "new-api\n"


def test_activation_queries_unfinished_jobs_inside_flask_context_and_parses_one_count():
    source = ACTIVATE.read_text()
    start = source.index("unfinished_operation_count() {")
    end = source.index("\n}\n\nprintf '%s\\n' '[1/6]", start)
    query = source[start:end]

    assert "with main.app.app_context():" in query
    assert "print(len(main.find_unfinished_jobs()))" in query
    assert 'output=$(tail -n 1 <<<"$output")' in query
    assert '[[ "$output" =~ ^[0-9]+$ ]]' in query
    assert "could not query unfinished Config Server operations" in query
    assert source.count("UNFINISHED=$(unfinished_operation_count)") == 2
    assert "import main; print(len(main.find_unfinished_jobs()))" not in source


def test_activation_does_not_materialize_private_key_secrets_and_closes_commit_signal_gap():
    source = ACTIVATE.read_text()
    assert '"$WORK_DIR/secret.json"' not in source
    assert 'get secret "$name" -o json | jq -e' in source
    assert "trap '' INT TERM" in source
    assert source.index("trap '' INT TERM") < source.index("persist_evidence success")
    assert source.index("persist_evidence success") < source.index("COMMITTED=yes")
    assert "EVIDENCE_MANIFEST_SHA256=%s" in source
    assert "EVIDENCE_RESULT_SHA256=%s" in source


def test_activation_rechecks_source_state_and_records_strong_protected_pod_identity():
    source = ACTIVATE.read_text()
    assert "revalidate_phase7a_source_state" in source
    recheck_call = source.rfind("revalidate_phase7a_source_state")
    assert recheck_call < source.index("\nCHANGE_STARTED=yes\n", recheck_call)
    snapshot_start = source.index("snapshot_protected_pods() {")
    snapshot_end = source.index("\n}\nsnapshot_protected_pods", snapshot_start)
    snapshot = source[snapshot_start:snapshot_end]
    assert 'type == "Ready" and .status == "True"' in snapshot
    assert ".containerID" in snapshot
    assert ".restartCount" in snapshot
    assert "LAB API is not ready after activation" in source
    assert "one or more LAB Nodes are not Ready after activation" in source


def test_activation_has_no_host_runtime_mutator_commands():
    source = ACTIVATE.read_text()
    # Helm changes only chart-owned Config Server resources. Existing host Docker,
    # NFS client, mounts and services are observed through a read-only helper digest.
    for command in ("docker", "podman", "systemctl", "service", "mount", "umount", "reboot", "shutdown"):
        assert not re.search(rf"(?m)^\s*{command}(?:\s|$)", source)
    assert "kubectl drain" not in source
    assert "kubectl delete" not in source
    assert "helm uninstall" not in source


def test_farm_hardcodings_are_explicitly_rejected_from_rendered_lab_runtime():
    source = ACTIVATE.read_text()
    assert "nas\\.farm" in source
    assert "/run/provi/nfs" in source
    assert "FARM\\\\\\\\" in source
    probe = PROBE.read_text()
    assert "lab-node-v1" in probe
    assert "lab-directory-v1" in probe
    assert "lab-storage-v1" in probe
