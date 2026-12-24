import pathlib
import re
import shutil
import subprocess

import pytest
import yaml


ROOT = pathlib.Path(__file__).resolve().parents[1]
CHART = ROOT / "Chart"


def _render(release, values, *extra):
    helm = shutil.which("helm")
    if not helm:
        pytest.skip("helm is not installed")
    version = subprocess.run([helm, "version", "--short"], capture_output=True, text=True)
    if version.returncode:
        pytest.skip(f"helm cannot run in this environment: {version.stderr.strip()}")
    rendered = subprocess.run(
        [helm, "template", release, str(CHART), "-f", str(CHART / values), *extra],
        capture_output=True, text=True, timeout=30,
    )
    assert rendered.returncode == 0, rendered.stderr
    return rendered.stdout


def _render_failure(release, values, *extra):
    helm = shutil.which("helm")
    if not helm:
        pytest.skip("helm is not installed")
    rendered = subprocess.run(
        [helm, "template", release, str(CHART), "-f", str(CHART / values), *extra],
        capture_output=True, text=True, timeout=30,
    )
    assert rendered.returncode != 0
    return rendered.stderr


def test_chart_source_has_no_implicit_management_desktop_or_farm_env_output():
    values = (CHART / "values.yaml").read_text()
    helpers = (CHART / "templates" / "_helpers.tpl").read_text()
    assert "csid-dgu-desktop" not in values
    assert "nodeSelector: {}" in values
    assert "cluster.id를 지정해야" in helpers
    assert "- name: INFRA_NODES_JSON" in helpers
    assert "- name: FARM_NODES_JSON" not in helpers


@pytest.mark.parametrize(
    ("release", "values", "cluster", "role"),
    [
        ("farm-config", "values-farm.example.yaml", "farm", "farm-management"),
        ("lab-config", "values-lab.example.yaml", "lab", "lab-management"),
    ],
)
def test_farm_and_lab_profiles_render_as_independent_releases(release, values, cluster, role):
    rendered = _render(release, values)
    assert f'name: {release}\n' in rendered
    assert f'app.kubernetes.io/instance: "{release}"' in rendered
    assert f'provi.dgu.ac.kr/cluster-id: "{cluster}"' in rendered
    assert f'value: "{cluster}"' in rendered
    assert 'name: KUBERNETES_CLIENT_MODE\n              value: "in-cluster"' in rendered
    assert 'name: KUBERNETES_CLIENT_VALIDATE_AT_STARTUP\n              value: "true"' in rendered
    assert f'provi.dgu.ac.kr/role: {role}' in rendered
    assert "app: containerssh-config-server" in rendered
    if cluster == "farm":
        # 기존 FARM 기본 동작은 두 주기 작업을 유지한다.
        assert 'name: CONFIG_API_READ_ONLY\n              value: "false"' in rendered
        assert 'name: CONFIG_API_MAINTENANCE\n              value: "false"' in rendered
        assert f"name: {release}-gpu-check" in rendered
        assert f"name: {release}-krb5-reconcile" in rendered
        assert f"{release}-disk-stats" not in rendered
        assert "name: DISK_" not in rendered
        assert 'schedule: "*/10 * * * *"' in rendered
        assert rendered.count(f'provi.dgu.ac.kr/role: {role}') >= 3
    else:
        # 신규 LAB은 API health/read-only 검증 전까지 controller와 주기 작업을 만들지 않는다.
        assert 'name: CONFIG_API_READ_ONLY\n              value: "true"' in rendered
        assert 'name: CONFIG_API_MAINTENANCE\n              value: "false"' in rendered
        assert f"name: {release}-gpu-check" not in rendered
        assert f"name: {release}-krb5-reconcile" not in rendered
        assert f"name: {release}-controller" not in rendered
    for suffix in ("-db", "-log-db", "-api-token", "-infra-ssh", "-infra-ad-ssh", "-krb5"):
        assert f'{release}{suffix}' in rendered
    assert "FARM_NODES_JSON" not in rendered


def test_lab_read_only_profile_has_no_kubernetes_mutation_rbac():
    rendered = _render("lab-config", "values-lab.example.yaml")
    role = re.search(
        r"kind: Role\nmetadata:\n  name: lab-config-role\n.*?---",
        rendered,
        re.DOTALL,
    )
    assert role
    body = role.group(0)
    manifest_lines = [line for line in body.splitlines() if not line.lstrip().startswith("#")]
    manifest = "\n".join(manifest_lines)
    assert 'resources: ["pods", "pods/log", "services", "persistentvolumeclaims", "events"]' in body
    assert 'verbs: ["get", "list", "watch"]' in body
    for forbidden in ('pods/exec', 'resources: ["secrets"]', '"create"', '"delete"', '"patch"', '"update"'):
        assert forbidden not in manifest


def test_farm_profile_keeps_existing_mutation_rbac():
    rendered = _render("farm-config", "values-farm.example.yaml")
    role = re.search(
        r"kind: Role\nmetadata:\n  name: farm-config-role\n.*?---",
        rendered,
        re.DOTALL,
    )
    assert role
    body = role.group(0)
    assert 'resources: ["pods", "pods/exec", "pods/log", "services"]' in body
    assert 'resources: ["secrets"]' in body
    assert 'verbs: ["get", "list", "watch", "create", "delete", "patch", "update"]' in body


def test_phase7b_writer_zero_profile_is_full_but_has_no_writer():
    rendered = _render("lab-config-server", "fixtures/values-lab-phase7b.yaml")
    assert 'name: CONFIG_API_READ_ONLY\n              value: "true"' in rendered
    assert 'name: CONFIG_API_CANARY_ONLY\n              value: "false"' in rendered
    assert 'name: POD_NFS_MOUNT_ROOT\n              value: "/run/provi/lab-nfs"' in rendered
    assert 'name: NAS_IDMAP_DOMAIN\n              value: "lab"' in rendered
    assert 'name: NFS_USER_SHARE_PATH\n              value: "/294t/dcloud/share/user-share"' in rendered
    assert 'name: HOME_MOUNT_ROOT_TEMPLATE\n              value: "/home/tako{index}/share/user-share"' in rendered
    assert "/294t/dcloud/share/kube_share/lab-operation" not in rendered
    assert "claimName: lab-config-ledger" in rendered
    assert 'name: INFRA_SSH_COMMAND_PROFILE\n              value: "lab-node-v1"' in rendered
    assert 'name: INFRA_AD_SSH_COMMAND_PROFILE\n              value: "lab-directory-v1"' in rendered
    assert 'name: INFRA_AD_SSH_USER\n              value: "lab-directory-helper"' in rendered
    assert '\\"host\\":\\"192.168.1.197\\",\\"name\\":\\"lab-ad1\\",\\"port\\":22' in rendered
    assert "kdc = 192.168.1.197" in rendered
    assert "admin_server = 192.168.1.197" in rendered
    assert 'name: NAS_SSH_COMMAND_PROFILE\n              value: "lab-storage-v1"' in rendered
    assert "optional: false" in rendered
    assert "name: lab-config-server-controller" not in rendered
    assert "name: lab-config-server-gpu-check" not in rendered
    assert "name: lab-config-server-krb5-reconcile" not in rendered
    assert "nas.farm" not in rendered
    assert "FARM\\\\" not in rendered


@pytest.mark.parametrize(
    "override_args",
    [
        ("--set-string", "cluster.adSsh.user=legacy-directory-helper"),
        ("--set-json", "cluster.adSsh.nodes=[]"),
        ("--set-string", "cluster.adSsh.nodes[1].name=lab-ad2"),
        ("--set-string", "cluster.adSsh.nodes[0].name=lab-directory-legacy"),
        ("--set-string", "cluster.adSsh.nodes[0].host=192.168.1.12"),
        ("--set-string", "cluster.adSsh.nodes[0].port=8082"),
        ("--set-json", 'krb5.kdcHosts=["192.168.1.197","192.168.1.12"]'),
        ("--set-string", "krb5.kdcHosts[0]=100.100.100.102"),
        ("--set-string", "krb5.adminServer=100.100.100.102"),
    ],
)
def test_phase7b_fixture_rejects_noncanonical_directory_and_kdc(override_args):
    stderr = _render_failure(
        "lab-config-server", "fixtures/values-lab-phase7b.yaml", *override_args
    )
    assert "LAB Phase 7-B" in stderr


def test_phase7b_canary_profile_has_one_controller_and_a_separate_gate_secret():
    rendered = _render(
        "lab-config-server", "fixtures/values-lab-phase7b.yaml",
        "--set", "api.readOnly=false",
        "--set", "api.canaryOnly=true",
        "--set", "controller.enabled=true",
    )
    assert "name: lab-config-server-controller" in rendered
    assert 'name: CONFIG_API_CANARY_ONLY\n              value: "true"' in rendered
    assert 'name: "lab-config-server-phase7b-canary-gate"' in rendered
    assert "name: lab-config-server-gpu-check" not in rendered
    assert "name: lab-config-server-krb5-reconcile" not in rendered


def test_phase7b_active_profile_enables_controller_and_both_cronjobs_without_canary_token():
    rendered = _render(
        "lab-config-server", "values-lab.example.yaml",
        "-f", str(CHART / "fixtures/values-lab-phase7b.yaml"),
        "--set", "api.readOnly=false",
        "--set", "controller.enabled=true",
        "--set", "cronjobs.gpuCheck.enabled=true",
        "--set", "cronjobs.gpuCheck.suspend=false",
        "--set", "cronjobs.krb5Reconcile.enabled=true",
        "--set", "cronjobs.krb5Reconcile.suspend=false",
    )
    assert "name: lab-config-server-controller" in rendered
    assert "name: lab-config-server-gpu-check" in rendered
    assert "name: lab-config-server-krb5-reconcile" in rendered
    disk_objects = {
        (obj["kind"], obj["metadata"]["name"])
        for obj in yaml.safe_load_all(rendered)
        if obj and obj["metadata"]["name"].startswith("lab-config-server-disk-stats")
    }
    assert disk_objects == {
        ("ServiceAccount", "lab-config-server-disk-stats"),
        ("Secret", "lab-config-server-disk-stats-token"),
        ("ClusterRole", "lab-config-server-disk-stats"),
        ("ClusterRoleBinding", "lab-config-server-disk-stats"),
    }
    assert "name: DISK_STATS_TOKEN_PATH" in rendered
    assert 'schedule: "* * * * *"' in rendered        # 디스크 경고를 켜면 1분마다
    assert 'name: CONFIG_API_CANARY_ONLY\n              value: "false"' in rendered
    assert "CONFIG_API_CANARY_TOKEN" not in rendered


def test_phase7b_current_profile_manages_all_workers():
    rendered = _render(
        "lab-config-server", "fixtures/values-lab-phase7b.yaml",
    )
    assert 'name: EXCLUDED_PLACEMENT_NODES\n              value: ""' in rendered
    assert '\\"host\\":\\"198.51.100.15\\",\\"name\\":\\"lab5\\"' in rendered
    assert '\\"host\\":\\"198.51.100.20\\",\\"name\\":\\"lab10\\"' in rendered


def test_phase7b_worker_partition_cannot_leave_a_node_unmanaged():
    stderr = _render_failure(
        "lab-config-server", "fixtures/values-lab-phase7b.yaml",
        "--set-json", 'phase7b.excludedNodes=["lab5"]',
    )
    assert "정확히 한 곳" in stderr


def test_lab_gpu_check_cronjob_uses_the_common_environment_contract():
    rendered = _render(
        "lab-config-server", "fixtures/values-lab-phase7b.yaml",
        "--set", "api.readOnly=false",
        "--set", "controller.enabled=true",
        "--set", "cronjobs.gpuCheck.enabled=true",
        "--set", "cronjobs.gpuCheck.suspend=false",
        "--set", "cronjobs.krb5Reconcile.enabled=true",
        "--set", "cronjobs.krb5Reconcile.suspend=false",
    )
    documents = rendered.split("\n---\n")
    api_documents = [
        document for document in documents
        if "kind: Deployment\n" in document
        and "\n  name: lab-config-server\n" in document
    ]
    gpu_check_documents = [
        document for document in documents
        if "kind: CronJob\n" in document
        and "\n  name: lab-config-server-gpu-check\n" in document
    ]
    assert len(api_documents) == 1
    assert len(gpu_check_documents) == 1

    env_name_pattern = re.compile(r"(?m)^\s+- name: ([A-Z][A-Z0-9_]*)$")
    api_env_names = set(env_name_pattern.findall(api_documents[0]))
    gpu_check_env_names = set(env_name_pattern.findall(gpu_check_documents[0]))
    assert api_env_names <= gpu_check_env_names
    assert re.search(
        r'(?m)^\s+- name: POD_NFS_MOUNT_ROOT\n\s+value: "/run/provi/lab-nfs"$',
        gpu_check_documents[0],
    )

    template = (CHART / "templates" / "cronjob-gpu-check.yaml").read_text()
    assert '{{- include "containerssh-config-server.env" . | nindent 16 }}' in template


@pytest.mark.parametrize(
    "overrides",
    [
        ("--set", "controller.enabled=true"),
        ("--set", "nfs.server=nas.farm"),
        ("--set", "nas.ssh.host=192.168.2.30"),
        ("--set", "nfs.userSharePath=/volume1/share/lab"),
        ("--set", "nfs.userSharePath=/294t/lab/users"),
        ("--set", "nfs.podMountRoot=/run/provi/nfs"),
        ("--set", "nas.idmapDomain=FARM"),
        ("--set", "nas.idmapDomain=LAB"),
        ("--set", "cluster.ssh.commandProfile=farm-node-v1"),
        ("--set", "phase7b.canary.cleanupNode=lab11"),
    ],
)
def test_phase7b_rejects_partial_writer_states_and_farm_contract_reuse(overrides):
    stderr = _render_failure(
        "lab-config-server", "fixtures/values-lab-phase7b.yaml", *overrides
    )
    assert "LAB Phase 7-B" in stderr


def test_phase7b_separates_worker_nfs_data_and_storage_management_ssh_endpoints():
    rendered = _render("lab-config-server", "fixtures/values-lab-phase7b.yaml")
    assert 'name: NAS_SSH_HOST\n              value: "192.168.1.20"' in rendered
    assert 'name: NAS_SSH_PORT\n              value: "6953"' in rendered
    assert (
        'name: NFS_SERVER\n              value: "lab-storage.lab.decs.internal"'
        in rendered
    )
    assert "/volume1/share" not in rendered


def test_phase7b_rejects_literal_ip_for_kerberos_nfs_mount_identity():
    stderr = _render_failure(
        "lab-config-server",
        "fixtures/values-lab-phase7b.yaml",
        "--set-string",
        "nfs.server=100.100.100.100",
    )
    assert "Kerberos SPN" in stderr
    assert "lab-storage.lab.decs.internal" in stderr


def test_phase7b_rejects_unmeasured_nfs_ledger_path_while_using_local_ledger_pvc():
    stderr = _render_failure(
        "lab-config-server", "fixtures/values-lab-phase7b.yaml",
        "--set-string", "nfs.kubeSharePath=/294t/unmeasured/ledger",
    )
    assert "lab-config-ledger PVC" in stderr
    assert "nfs.kubeSharePath" in stderr


def test_phase7b_rejects_home_mount_template_that_differs_from_phase6_evidence():
    stderr = _render_failure(
        "lab-config-server", "fixtures/values-lab-phase7b.yaml",
        "--set-string", "cluster.homeMountRootTemplate=/home/tako{index}/tako{index}-data",
    )
    assert "/home/tako{index}/share/user-share" in stderr


def test_farm_maintenance_profile_closes_admission_and_background_writers():
    rendered = _render(
        "containerssh-config-server", "fixtures/values-legacy-upgrade.yaml",
        "--set", "cluster.id=farm",
        "--set", "image.tag=test",
        "--set", "api.maintenance=true",
        "--set", "controller.replicas=0",
        "--set", "cronjobs.gpuCheck.suspend=true",
        "--set", "cronjobs.krb5Reconcile.suspend=true",
    )
    assert 'name: CONFIG_API_MAINTENANCE\n              value: "true"' in rendered
    controller = re.search(
        r"kind: Deployment\nmetadata:\n  name: containerssh-config-server-controller\n.*?spec:\n  replicas: (\d+)",
        rendered,
        re.DOTALL,
    )
    assert controller and controller.group(1) == "0"
    assert rendered.count("  suspend: true") == 2
    # Maintenance changes values and replicas only; the legacy public name and
    # immutable selectors remain byte-for-byte compatible.
    assert "name: containerssh-config-service" in rendered
    assert "app: containerssh-config-server\n    component: api" in rendered


@pytest.mark.parametrize(
    "override",
    [
        "controller.replicas=1",
        "cronjobs.gpuCheck.suspend=false",
        "cronjobs.krb5Reconcile.suspend=false",
    ],
)
def test_farm_maintenance_rejects_any_live_background_writer(override):
    helm = shutil.which("helm")
    if not helm:
        pytest.skip("helm is not installed")
    version = subprocess.run([helm, "version", "--short"], capture_output=True, text=True)
    if version.returncode:
        pytest.skip(f"helm cannot run in this environment: {version.stderr.strip()}")
    rendered = subprocess.run(
        [helm, "template", "containerssh-config-server", str(CHART), "-f",
         str(CHART / "fixtures/values-legacy-upgrade.yaml"),
         "--set", "cluster.id=farm",
         "--set", "image.tag=test",
         "--set", "api.maintenance=true",
         "--set", "controller.replicas=0",
         "--set", "cronjobs.gpuCheck.suspend=true",
         "--set", "cronjobs.krb5Reconcile.suspend=true",
         "--set", override],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert rendered.returncode != 0
    assert "api.maintenance=true" in rendered.stderr


@pytest.mark.parametrize(
    "override",
    [
        "controller.enabled=true",
        "cronjobs.gpuCheck.enabled=true",
        "cronjobs.krb5Reconcile.enabled=true",
    ],
)
def test_lab_read_only_profile_rejects_background_writers(override):
    helm = shutil.which("helm")
    if not helm:
        pytest.skip("helm is not installed")
    version = subprocess.run([helm, "version", "--short"], capture_output=True, text=True)
    if version.returncode:
        pytest.skip(f"helm cannot run in this environment: {version.stderr.strip()}")
    rendered = subprocess.run(
        [helm, "template", "lab-config", str(CHART), "-f", str(CHART / "values-lab.example.yaml"),
         "--set", override],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert rendered.returncode != 0
    assert "Phase 7-B" in rendered.stderr


def test_phase7a_legacy_ssh_placeholders_render_only_when_the_upgrade_bridge_clears_all():
    bridge = (
        "--set-string", "cluster.ssh.keyPath=",
        "--set-string", "cluster.adSsh.keyPath=",
        "--set-string", "nas.ssh.keyPath=",
    )
    rendered = _render(
        "lab-config", "values-lab.example.yaml",
        "-f", str(CHART / "fixtures/values-lab-phase7a-keypaths.yaml"),
        *bridge,
    )

    for legacy_path in (
        "/etc/infra-ssh/id_ed25519",
        "/etc/infra-ad-ssh/id_ed25519",
        "/etc/nas-ssh/id_ed25519",
    ):
        assert legacy_path not in rendered
    for variable in (
        "INFRA_SSH_KEY_PATH",
        "INFRA_AD_SSH_KEY_PATH",
        "NAS_SSH_KEY_PATH",
    ):
        assert re.search(rf"name: {variable}\n\s+value: \"\"", rendered)

    assert "name: lab-config-controller" not in rendered
    assert "kind: CronJob" not in rendered


@pytest.mark.parametrize(
    "omitted",
    ["cluster.ssh.keyPath", "cluster.adSsh.keyPath", "nas.ssh.keyPath"],
)
def test_phase7a_upgrade_bridge_rejects_each_uncleared_placeholder(omitted):
    helm = shutil.which("helm")
    if not helm:
        pytest.skip("helm is not installed")
    version = subprocess.run([helm, "version", "--short"], capture_output=True, text=True)
    if version.returncode:
        pytest.skip(f"helm cannot run in this environment: {version.stderr.strip()}")

    bridge = []
    for field in ("cluster.ssh.keyPath", "cluster.adSsh.keyPath", "nas.ssh.keyPath"):
        if field != omitted:
            bridge.extend(("--set-string", f"{field}="))
    rendered = subprocess.run(
        [
            helm, "template", "lab-config", str(CHART),
            "-f", str(CHART / "values-lab.example.yaml"),
            "-f", str(CHART / "fixtures/values-lab-phase7a-keypaths.yaml"),
            *bridge,
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert rendered.returncode != 0
    assert "Phase 7-B" in rendered.stderr


@pytest.mark.parametrize(
    "override_args",
    [
        ("--set", "api.readOnly=false"),
        ("--set", "controller.enabled=true"),
        ("--set", "cronjobs.gpuCheck.enabled=true"),
        ("--set", "cronjobs.krb5Reconcile.enabled=true"),
        ("--set-string", "nfs.server=198.51.100.31"),
        ("--set-string", "nfs.userSharePath=/volume/users"),
        ("--set-string", "nfs.kubeSharePath=/volume/ledger"),
        ("--set-string", "krb5.realm=LAB.EXAMPLE.INVALID"),
        ("--set-string", "krb5.kdcHosts="),
        ("--set-json", "krb5.kdcHosts={}"),
        ("--set-string", "krb5.kdcHosts[0]=198.51.100.21"),
        ("--set-string", "krb5.adminServer=198.51.100.21"),
        ("--set-string", "krb5.domain=lab.example.invalid"),
        ("--set-string", "nas.ssh.host=198.51.100.31"),
        ("--set-string", "nas.ssh.port=22"),
        ("--set-string", "nas.ssh.user=lab-nas"),
        ("--set-string", "nas.ssh.keyPath=/etc/nas-ssh/id_ed25519"),
        ("--set-string", "cluster.homeMountRootTemplate=/home/lab/{node}"),
        ("--set-string", "cluster.ssh.user=lab-node"),
        ("--set-string", "cluster.ssh.keyPath=/etc/infra-ssh/id_ed25519"),
        ("--set-string", "cluster.adSsh.user=lab-ad"),
        ("--set-string", "cluster.adSsh.keyPath=/etc/infra-ad-ssh/id_ed25519"),
        ("--set-string", "cluster.adSsh.nodes="),
        ("--set-json", "cluster.adSsh.nodes={}"),
        ("--set-string", "cluster.adSsh.nodes[0].name=lab-directory-legacy"),
        ("--set-string", "cluster.adSsh.nodes[0].host=192.168.1.12"),
        ("--set-string", "cluster.adSsh.nodes[0].port=8082"),
        ("--set-string", "cluster.adSsh.nodes[1].name=lab-ad2"),
        ("--set-string", "infra.adminBeInternalUrl=http://admin-prod"),
        ("--set-string", "monitoring.prometheusUrl=http://prometheus:9090"),
        ("--set-string", "kubeShare.claimName="),
        ("--set-string", "imageStore.claimName="),
    ],
)
def test_phase7b_latch_rejects_each_partial_lab_dependency(override_args):
    helm = shutil.which("helm")
    if not helm:
        pytest.skip("helm is not installed")
    version = subprocess.run([helm, "version", "--short"], capture_output=True, text=True)
    if version.returncode:
        pytest.skip(f"helm cannot run in this environment: {version.stderr.strip()}")
    rendered = subprocess.run(
        [helm, "template", "lab-config", str(CHART),
         "-f", str(CHART / "values-lab.example.yaml"), *override_args],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert rendered.returncode != 0
    assert "Phase 7-B" in rendered.stderr


def test_lab_phase7b_latch_must_be_a_boolean():
    helm = shutil.which("helm")
    if not helm:
        pytest.skip("helm is not installed")
    version = subprocess.run([helm, "version", "--short"], capture_output=True, text=True)
    if version.returncode:
        pytest.skip(f"helm cannot run in this environment: {version.stderr.strip()}")
    rendered = subprocess.run(
        [helm, "template", "lab-config", str(CHART),
         "-f", str(CHART / "values-lab.example.yaml"),
         "--set-string", "lab.lifecycleDependenciesReady=false"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert rendered.returncode != 0
    assert "lab.lifecycleDependenciesReady" in rendered.stderr
    assert "boolean" in rendered.stderr


def test_phase7b_latch_allows_lab_lifecycle_values_only_after_explicit_release():
    rendered = _render(
        "lab-config", "fixtures/values-lab-phase7b.yaml",
        "--set", "api.readOnly=false",
        "--set", "controller.enabled=true",
        "--set", "cronjobs.gpuCheck.enabled=true",
        "--set", "cronjobs.gpuCheck.suspend=false",
        "--set", "cronjobs.krb5Reconcile.enabled=true",
        "--set", "cronjobs.krb5Reconcile.suspend=false",
    )
    assert 'name: CONFIG_API_READ_ONLY\n              value: "false"' in rendered
    assert "name: lab-config-controller" in rendered
    assert "name: lab-config-gpu-check" in rendered
    assert "name: lab-config-krb5-reconcile" in rendered


def test_lab_lifecycle_latch_never_changes_farm_rendering():
    baseline = _render("farm-config", "values-farm.example.yaml")
    with_irrelevant_lab_value = _render(
        "farm-config", "values-farm.example.yaml",
        "--set-string", "lab.lifecycleDependenciesReady=not-a-boolean",
    )
    assert with_irrelevant_lab_value == baseline


@pytest.mark.parametrize(
    "value",
    [
        "cronjobs.gpuCheck.enabled=true",
        "cronjobs.krb5Reconcile.enabled=true",
    ],
)
def test_lab_cronjobs_cannot_be_enabled_independently_during_phase7b(value):
    stderr = _render_failure(
        "lab-config", "fixtures/values-lab-phase7b.yaml",
        "--set", value,
    )
    assert "원자적 writer 상태" in stderr


def test_legacy_values_render_with_the_exact_immutable_selectors_and_compatible_paths():
    rendered = _render(
        "containerssh-config-server",
        "fixtures/values-legacy-upgrade.yaml",
        "--set", "cluster.id=farm",
        "--set", "image.tag=test",
    )

    api_selector = re.search(
        r"kind: Deployment\nmetadata:\n  name: containerssh-config-server\n.*?selector:\n    matchLabels:\n(.*?)  template:",
        rendered,
        re.DOTALL,
    )
    controller_selector = re.search(
        r"kind: Deployment\nmetadata:\n  name: containerssh-config-server-controller\n.*?selector:\n    matchLabels:\n(.*?)  template:",
        rendered,
        re.DOTALL,
    )
    assert api_selector and api_selector.group(1).strip() == "app: containerssh-config-server"
    assert controller_selector and controller_selector.group(1).strip() == "app: containerssh-config-controller"
    assert "name: containerssh-config-service" in rendered
    legacy_service = re.search(
        r"kind: Service\nmetadata:\n  name: containerssh-config-service\n.*?selector:\n((?:    [^\n]+\n?)+)",
        rendered,
        re.DOTALL,
    )
    assert legacy_service
    selector_lines = [line.strip() for line in legacy_service.group(1).splitlines() if line.strip()]
    assert selector_lines == ["app: containerssh-config-server", "component: api"]
    assert "serviceAccountName: config-server" in rendered
    assert 'value: "/etc/farm-ssh/id_ed25519"' in rendered
    assert 'value: "/etc/farm-ad-ssh/id_ed25519"' in rendered
    assert "mountPath: /etc/infra-ssh" in rendered
    assert "mountPath: /etc/farm-ssh" in rendered
    assert "mountPath: /etc/infra-ad-ssh" in rendered
    assert "mountPath: /etc/farm-ad-ssh" in rendered
    assert "default_realm = LEGACY.EXAMPLE" in rendered
    assert "kdc = 192.0.2.31" in rendered
    assert "admin_server = 192.0.2.31" in rendered
    assert ".ailab.dgu = LEGACY.EXAMPLE" in rendered
    for secret in ("config-server-db-secret", "log-mysql-secret"):
        assert f'name: "{secret}"' in rendered
    for secret in ("nas-ssh-key", "farm-ssh-key", "farm-ad-ssh-key"):
        assert f'secretName: "{secret}"' in rendered


def test_chart_rejects_missing_cluster_id():
    helm = shutil.which("helm")
    if not helm:
        pytest.skip("helm is not installed")
    version = subprocess.run([helm, "version", "--short"], capture_output=True, text=True)
    if version.returncode:
        pytest.skip(f"helm cannot run in this environment: {version.stderr.strip()}")
    rendered = subprocess.run(
        [helm, "template", "missing-cluster", str(CHART), "--set", "image.tag=test"],
        capture_output=True, text=True, timeout=30,
    )
    assert rendered.returncode != 0
    assert "cluster.id" in rendered.stderr


def test_chart_rejects_unknown_cluster_id():
    helm = shutil.which("helm")
    if not helm:
        pytest.skip("helm is not installed")
    version = subprocess.run([helm, "version", "--short"], capture_output=True, text=True)
    if version.returncode:
        pytest.skip(f"helm cannot run in this environment: {version.stderr.strip()}")
    rendered = subprocess.run(
        [helm, "template", "unknown-cluster", str(CHART),
         "--set", "cluster.id=staging", "--set", "image.tag=test"],
        capture_output=True, text=True, timeout=30,
    )
    assert rendered.returncode != 0
    assert "farm" in rendered.stderr and "lab" in rendered.stderr


def test_chart_rejects_lab_with_farm_legacy_selector():
    helm = shutil.which("helm")
    if not helm:
        pytest.skip("helm is not installed")
    version = subprocess.run([helm, "version", "--short"], capture_output=True, text=True)
    if version.returncode:
        pytest.skip(f"helm cannot run in this environment: {version.stderr.strip()}")
    rendered = subprocess.run(
        [helm, "template", "lab-config", str(CHART),
         "-f", str(CHART / "fixtures/values-lab-phase7b.yaml"),
         "--set", "compatibility.deploymentSelectorMode=legacy",
         ],
        capture_output=True, text=True, timeout=30,
    )
    assert rendered.returncode != 0
    assert "LAB" in rendered.stderr and "legacy selector" in rendered.stderr


def test_lab_release_does_not_inherit_farm_ssh_values():
    rendered = _render(
        "lab-config",
        "fixtures/values-lab-phase7b.yaml",
        "--set", "farm.ssh.user=farm-secret-user",
        "--set", "farm.ssh.keyPath=/farm-secret/id_ed25519",
        "--set", "farm.adSsh.user=farm-ad-secret-user",
        "--set", "farm.adSsh.keyPath=/farm-ad-secret/id_ed25519",
    )
    for farm_value in (
        "farm-secret-user",
        "/farm-secret/id_ed25519",
        "farm-ad-secret-user",
        "/farm-ad-secret/id_ed25519",
    ):
        assert farm_value not in rendered


def test_lab_release_rejects_legacy_kdc_host_without_explicit_kdc_hosts():
    stderr = _render_failure(
        "lab-config",
        "fixtures/values-lab-phase7b.yaml",
        "--set-json", "krb5.kdcHosts=[]",
        "--set", "krb5.kdcHost=192.0.2.10",
    )
    assert "명시적인 LAB Kerberos" in stderr


def test_lab_release_uses_only_its_explicit_kdc_and_domain_settings():
    rendered = _render(
        "lab-config",
        "fixtures/values-lab-phase7b.yaml",
        "--set", "krb5.kdcHost=192.0.2.10",
    )
    assert "kdc = 192.168.1.197" in rendered
    assert "default_realm = LAB.DECS.INTERNAL" in rendered
    assert "192.0.2.10" not in rendered
    assert ".ailab.dgu" not in rendered


def test_phase7b_contract_exposes_only_the_canonical_directory_tuple():
    rendered = _render(
        "lab-config", "fixtures/values-lab-phase7b.yaml",
        "--show-only", "templates/phase7b-contract.yaml",
    )
    assert 'directoryUser: "lab-directory-helper"' in rendered
    assert 'directoryName: "lab-ad1"' in rendered
    assert 'directoryHost: "192.168.1.197"' in rendered
    assert 'directoryPort: "22"' in rendered
    assert "192.168.1.12" not in rendered


def test_phase7b_accepts_exact_ordered_ad_ha_pair():
    rendered = _render(
        "lab-config", "fixtures/values-lab-phase7b.yaml",
        "-f", str(CHART / "fixtures/values-lab-ad-ha-overlay.yaml"),
    )
    assert 'directoryName: "lab-ad1"' in rendered
    assert 'directoryNodes:' in rendered
    assert 'lab-ad2' in rendered
    assert "kdc = 192.168.1.197" in rendered
    assert "kdc = 192.168.1.196" in rendered


@pytest.mark.parametrize("args", [
    ("--set-string", "cluster.adSsh.nodes[1].host=192.168.1.12"),
    ("--set-string", "cluster.adSsh.nodes[1].name=lab-ad1"),
    ("--set", "cluster.adSsh.nodes[1].port=8082"),
    ("--set-string", "krb5.kdcHosts[1]=192.168.1.12"),
    ("--set-json", 'krb5.kdcHosts=["192.168.1.197"]'),
    ("--set-json", 'krb5.kdcHosts=["192.168.1.196","192.168.1.197"]'),
    ("--set-json", 'cluster.adSsh.nodes=[{"name":"lab-ad1","host":"192.168.1.197","port":22}]'),
])
def test_phase7b_rejects_mismatched_ad_ha_pairs(args):
    _render_failure(
        "lab-config", "fixtures/values-lab-phase7b.yaml",
        "-f", str(CHART / "fixtures/values-lab-ad-ha-overlay.yaml"), *args,
    )


def test_lab_release_can_use_an_independent_persistent_ledger_without_farm_nfs():
    rendered = _render(
        "lab-config",
        "values-lab.example.yaml",
        "--set", "kubeShare.claimName=lab-config-ledger",
    )
    assert "claimName: lab-config-ledger" in rendered
    assert 'server: "198.51.100.31"' not in rendered
    assert 'path: "/REPLACE_WITH_LAB_KUBE_SHARE"' not in rendered


def test_farm_release_keeps_the_existing_nfs_ledger_by_default():
    rendered = _render("farm-config", "values-farm.example.yaml")
    assert 'server: "192.0.2.31"' in rendered
    assert 'path: "/REPLACE_WITH_FARM_KUBE_SHARE"' in rendered


def test_farm_cronjob_suspension_is_chart_owned_and_can_be_flipped_atomically():
    rendered = _render(
        "farm-config",
        "values-farm.example.yaml",
        "--set", "cronjobs.gpuCheck.suspend=true",
        "--set", "cronjobs.krb5Reconcile.suspend=true",
    )
    documents = [document for document in rendered.split("\n---\n") if "kind: CronJob" in document]
    assert len(documents) == 2
    assert all(re.search(r"(?m)^  suspend: true$", document) for document in documents)

    resumed = _render("farm-config", "values-farm.example.yaml")
    resumed_cronjobs = [document for document in resumed.split("\n---\n") if "kind: CronJob" in document]
    assert len(resumed_cronjobs) == 2
    assert all(re.search(r"(?m)^  suspend: false$", document) for document in resumed_cronjobs)


def test_lab_api_profile_wires_only_lab_foundation_and_local_storage_contracts():
    rendered = _render(
        "lab-config", "values-lab.example.yaml",
        "--set-string", "db.host=lab-config-mysql.ailab-operation.svc.cluster.local",
        "--set-string", "db.secretName=lab-config-server-db",
        "--set-string", "logDb.host=lab-config-mysql.ailab-operation.svc.cluster.local",
        "--set-string", "logDb.secretName=lab-config-server-log-db",
        "--set-string", "redis.host=lab-config-redis.ailab-operation.svc.cluster.local",
        "--set-string", "apiToken.secretName=lab-config-server-api-token",
    )
    for exact_value in (
        'value: "lab-config-mysql.ailab-operation.svc.cluster.local"',
        'value: "lab-config-redis.ailab-operation.svc.cluster.local"',
        'name: "lab-config-server-db"',
        'name: "lab-config-server-log-db"',
        'name: "lab-config-server-api-token"',
        "claimName: REPLACE_WITH_LAB_IMAGE_STORE_PVC",
        "claimName: REPLACE_WITH_LAB_KUBE_SHARE_PVC",
        'name: POD_NFS_MOUNT_ROOT\n              value: "/run/provi/lab-nfs"',
    ):
        assert exact_value in rendered
    assert "kind: PersistentVolume" not in rendered
    assert "kind: PersistentVolumeClaim" not in rendered
    assert "nfs:" not in rendered
    assert "192.168.2." not in rendered


def test_lab_api_only_profile_rejects_the_farm_compatible_pod_nfs_root():
    stderr = _render_failure(
        "lab-config", "values-lab.example.yaml",
        "--set-string", "nfs.podMountRoot=/run/provi/nfs",
    )
    assert "Phase 7-B 전 LAB" in stderr
    assert "/run/provi/lab-nfs" in stderr


def test_release_can_pin_the_config_server_image_by_registry_digest():
    digest = "sha256:" + ("a" * 64)
    rendered = _render(
        "lab-config",
        "values-lab.example.yaml",
        "--set-string", f"image.digest={digest}",
    )
    assert f'image: "dguailab/config-server@{digest}"' in rendered


def test_legacy_farm_digest_keeps_the_existing_service_name():
    digest = "sha256:" + ("b" * 64)
    rendered = _render(
        "containerssh-config-server",
        "fixtures/values-legacy-upgrade.yaml",
        "--set", "cluster.id=farm",
        "--set-string", "image.tag=0123456789abcdef0123456789abcdef01234567",
        "--set-string", f"image.digest={digest}",
    )
    assert "name: containerssh-config-service" in rendered
    assert f'image: "dguailab/config-server@{digest}"' in rendered


def test_release_rejects_an_invalid_registry_digest():
    helm = shutil.which("helm")
    if not helm:
        pytest.skip("helm is not installed")
    version = subprocess.run([helm, "version", "--short"], capture_output=True, text=True)
    if version.returncode:
        pytest.skip(f"helm cannot run in this environment: {version.stderr.strip()}")
    rendered = subprocess.run(
        [helm, "template", "lab-config", str(CHART),
         "-f", str(CHART / "values-lab.example.yaml"),
         "--set-string", "image.digest=sha256:not-a-digest"],
        capture_output=True, text=True, timeout=30,
    )
    assert rendered.returncode != 0
    assert "image.digest" in rendered.stderr


def test_make_deploy_binds_helm_and_resource_namespace_and_selector_mode():
    makefile = (ROOT / "Makefile").read_text()
    assert "--set config.namespace=$(NAMESPACE)" in makefile
    assert "--set compatibility.deploymentSelectorMode=$(SELECTOR_MODE)" in makefile
    assert "SELECTOR_MODE ?= legacy" in makefile
