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
    assert "deploy.sh --target lab --action activate" in source
    assert "activate is LAB-only" in source
    assert "--profile-sha256" in source
    assert "--excluded-baseline-sha256" in source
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
    assert "PHASE7B_CANARY_NFS=ready-detached" in source


def test_activation_requires_external_secret_and_known_hosts_contract_without_creating_it():
    source = ACTIVATE.read_text()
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
    assert "kubectl create secret" not in source
    assert "kubectl delete secret" not in source


def test_managed_lab_nodes_are_audited_and_lab5_lab10_receive_no_helper_calls():
    activation = ACTIVATE.read_text()
    probe = PROBE.read_text()
    canary = CANARY.read_text()
    assert "runtime-before.txt" in activation
    assert "runtime-after-canary.txt" in activation
    assert "runtime-final.txt" in activation
    assert "cmp -s" in activation
    assert 'expected_nodes = {"lab1", "lab2", "lab3", "lab4", "lab6", "lab7", "lab8", "lab9"}' in probe
    assert "for name in sorted(by_name" in probe
    assert '"lab-node-v1", "audit-runtime"' in probe
    assert "-eq 8" in activation
    assert "MANAGED_LAB_PROTECTED_RUNTIME_PRESERVED=yes" in activation
    assert "EXCLUDED_NODE_BASELINE_DIGEST_PRESERVED=yes" in activation
    assert 'CLEANUP_NODE in {"lab5", "lab10"}' in canary
    assert "PHASE7B_CANARY_CLEANUP_NODE=lab1" not in activation
    assert "PHASE7B_CANARY_USERNAME=lab-canary-phase7b" not in activation
    assert "lab5-lab10-runtime-baseline" in activation
    assert "--excluded-baseline-sha256" in activation
    assert activation.count('sha256sum "$EXCLUDED_BASELINE"') >= 2


def test_activation_keeps_the_ledger_on_the_phase7a_pvc_without_an_unmeasured_nfs_path():
    source = ACTIVATE.read_text()
    assert source.count('.nfs.kubeSharePath == ""') >= 2
    assert source.count('.kubeShare.claimName == "lab-config-ledger"') >= 2


def test_activation_binds_storage_management_host_key_and_keeps_endpoints_separate():
    source = ACTIVATE.read_text()
    assert "192.168.1.20" in source
    assert "6953" in source
    assert "SHA256:GX1HNVCCsmWDzMwqzTytn/odmctgfbTyOc5aKhAJfyM" in source
    assert "ssh-keygen -F" in source
    assert "STORAGE_HOST\" == 100.100.100.100" not in source
    probe = PROBE.read_text()
    assert 'require_socket("Kerberos KDC"' not in probe
    assert 'r"probe=ok kdc=reachable nfs=reachable"' in probe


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

    persistence_start = source.index("persist_evidence() {")
    persistence_end = source.index("\n}\ncleanup()", persistence_start)
    persistence = source[persistence_start:persistence_end]
    for safe_file in (
        "release-before.txt",
        "release-final.txt",
        "secret-contract.tsv",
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
