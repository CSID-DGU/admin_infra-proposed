from pathlib import Path
import os
import shlex
import subprocess

import yaml


CHART = Path(__file__).resolve().parents[1]
FIXTURE = CHART / "fixtures" / "values-shadow-test.yaml"


def helm_template(*extra: str, check: bool = True):
    return subprocess.run(
        [
            "helm",
            "template",
            "master-admin",
            str(CHART),
            "--namespace",
            "provi-admin",
            "--values",
            str(FIXTURE),
            *extra,
        ],
        check=check,
        capture_output=True,
        text=True,
    )


def rendered_objects(*extra: str):
    result = helm_template(*extra)
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def by_kind_name(objects):
    return {(obj["kind"], obj["metadata"]["name"]): obj for obj in objects}


def pod_template(obj):
    return obj["spec"]["template"]


def run_restore_empty_gate(script: str, data_dir: Path):
    """Execute the rendered gate against a same-owner 0700 fixture.

    Kubernetes mounts the real target as 999:999:0700 and the chart now runs
    the gate as 999:999.  The unprivileged test process cannot chown to 999, so
    this substitutes only the mount path and its expected owner with the
    current test identity while preserving the rendered glob and symlink
    checks byte-for-byte.
    """
    assert "test \"$(stat -Lc '%u:%g:%a' /data)\" = \"999:999:700\"" in script
    fixture_script = script.replace("/data", shlex.quote(str(data_dir)))
    fixture_script = fixture_script.replace(
        "999:999:700", f"{os.getuid()}:{os.getgid()}:700"
    )
    return subprocess.run(
        ["/bin/sh", "-ec", fixture_script],
        check=False,
        capture_output=True,
        text=True,
    )


def test_shadow_render_is_isolated_and_data_retaining():
    objects = rendered_objects()
    indexed = by_kind_name(objects)

    assert all(
        obj["metadata"].get("namespace", "provi-admin") == "provi-admin"
        for obj in objects
        if obj["kind"] not in {"PersistentVolume", "StorageClass"}
    )
    assert ("Ingress", "master-admin") not in indexed
    assert ("StatefulSet", "master-admin-mysql") in indexed
    assert ("StatefulSet", "master-admin-redis") in indexed
    assert ("Deployment", "master-admin-backend") in indexed
    assert ("Deployment", "master-admin-frontend") in indexed

    names = {obj["metadata"]["name"] for obj in objects}
    assert not any("config" in name and name != "master-admin-release-contract" for name in names)
    assert "redis-bg-master" not in names
    assert "infra-mysql" not in names
    assert "log-mysql" not in names
    assert not any(obj["kind"] == "Secret" for obj in objects)

    for suffix in ("mysql", "redis", "backup"):
        pv = indexed[("PersistentVolume", f"provi-master-admin-{suffix}")]
        pvc = indexed[("PersistentVolumeClaim", f"master-admin-{suffix}")]
        assert pv["spec"]["persistentVolumeReclaimPolicy"] == "Retain"
        assert pv["spec"]["local"]["path"] == f"/var/lib/provi/master-admin/{suffix}"
        assert pv["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"
        assert pvc["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"
        assert pvc["spec"]["volumeName"] == f"provi-master-admin-{suffix}"
        assert pv["spec"]["claimRef"] == {
            "apiVersion": "v1",
            "kind": "PersistentVolumeClaim",
            "name": f"master-admin-{suffix}",
            "namespace": "provi-admin",
        }


def test_shadow_write_and_exposure_guards_are_rendered():
    indexed = by_kind_name(rendered_objects())
    mysql = pod_template(indexed[("StatefulSet", "master-admin-mysql")])
    redis = pod_template(indexed[("StatefulSet", "master-admin-redis")])
    backend = pod_template(indexed[("Deployment", "master-admin-backend")])
    backend_service = indexed[("Service", "master-admin-backend")]

    assert backend_service["spec"]["type"] == "ClusterIP"
    assert "externalTrafficPolicy" not in backend_service["spec"]
    assert backend_service["spec"]["ports"] == [
        {"name": "http", "port": 80, "targetPort": "http"}
    ]

    mysql_args = mysql["spec"]["containers"][0]["args"]
    assert "--read-only=ON" in mysql_args
    assert "--super-read-only=ON" in mysql_args
    mysql_receipt = mysql["spec"]["initContainers"][0]["args"][0]
    assert "artifact_sha256=1111111111111111111111111111111111111111111111111111111111111111" in mysql_receipt
    assert 'test ! -L "$receipt"' in mysql_receipt
    assert "0:0:444:1" in mysql_receipt
    assert "verified_at=" in mysql_receipt

    redis_script = redis["spec"]["containers"][0]["args"][0]
    assert "+@read" in redis_script
    assert "+@all" not in redis_script
    assert "user default off" not in redis_script
    assert redis_script.count("user default reset on") == 1
    assert "nopass" not in redis_script
    redis_receipt = redis["spec"]["initContainers"][0]["args"][0]
    assert "artifact_sha256=2222222222222222222222222222222222222222222222222222222222222222" in redis_receipt
    assert 'test ! -L "$receipt"' in redis_receipt
    assert "0:0:444:1" in redis_receipt

    # The retained local paths are provisioned as 999:999 before the first
    # mount.  fsGroup would recursively chgrp/chmod the root-owned receipt and
    # make the exact restart gate nondeterministic.
    for datastore in (mysql, redis):
        pod_security = datastore["spec"]["securityContext"]
        assert pod_security["runAsUser"] == 999
        assert pod_security["runAsGroup"] == 999
        assert "fsGroup" not in pod_security
        assert "fsGroupChangePolicy" not in pod_security

        receipt_gate_security = datastore["spec"]["initContainers"][0]["securityContext"]
        assert receipt_gate_security["runAsNonRoot"] is True
        assert receipt_gate_security["runAsUser"] == 999
        assert receipt_gate_security["runAsGroup"] == 999
        assert receipt_gate_security["allowPrivilegeEscalation"] is False
        assert receipt_gate_security["readOnlyRootFilesystem"] is True
        assert receipt_gate_security["capabilities"]["drop"] == ["ALL"]

    backend_container = backend["spec"]["containers"][0]
    assert "--provi.runtime-mode=SHADOW" in backend_container["args"]
    assert "--spring.datasource.hikari.read-only=true" in backend_container["args"]
    assert "--spring.flyway.enabled=false" in backend_container["args"]
    assert "--spring.jpa.hibernate.ddl-auto=validate" in backend_container["args"]
    assert (
        "--prometheus.base-url=http://master-monitoring-prometheus."
        "provi-monitoring.svc.cluster.local:9090"
    ) in backend_container["args"]
    assert "--issuance-sheet.enabled=false" in backend_container["args"]
    assert "--slack.membership-check.enabled=false" in backend_container["args"]
    assert backend["spec"]["automountServiceAccountToken"] is False

    mounts = {mount["name"]: mount for mount in backend_container["volumeMounts"]}
    assert mounts["farm-readonly-kubeconfig"]["mountPath"] == (
        "/etc/provi/kubeconfigs/farm-readonly.yaml"
    )
    volumes = {volume["name"]: volume for volume in backend["spec"]["volumes"]}
    assert volumes["farm-readonly-kubeconfig"]["secret"]["secretName"] == (
        "master-admin-farm-readonly"
    )
    assert backend["metadata"]["annotations"]["provi.dgu.ac.kr/lab-cluster-enabled"] == "false"
    assert not any("lab" in volume["name"].lower() for volume in volumes.values())
    assert not any(
        "lab" in volume.get("secret", {}).get("secretName", "").lower()
        for volume in volumes.values()
    )

    backend_policy = indexed[("NetworkPolicy", "master-admin-backend")]
    monitoring_egress = [
        rule
        for rule in backend_policy["spec"]["egress"]
        if any(
            peer.get("namespaceSelector", {}).get("matchLabels", {}).get(
                "kubernetes.io/metadata.name"
            )
            == "provi-monitoring"
            for peer in rule.get("to", [])
        )
    ]
    assert len(monitoring_egress) == 1
    monitoring_rule = monitoring_egress[0]
    assert monitoring_rule["to"] == [
        {
            "namespaceSelector": {
                "matchLabels": {"kubernetes.io/metadata.name": "provi-monitoring"}
            },
            "podSelector": {
                "matchLabels": {
                    "prometheus": "master-monitoring-prometheus"
                }
            },
        }
    ]
    assert monitoring_rule["ports"] == [{"protocol": "TCP", "port": 9090}]


def test_active_lab_readonly_credential_is_exact_and_secret_values_are_external():
    objects = rendered_objects(
        "--set-string", "dataMode=ACTIVE",
        "--set-string", "runtimeMode=ACTIVE",
        "--set", "activation.confirmSingleWriter=true",
        "--set", "mysql.readOnly=false",
        "--set", "redis.readOnly=false",
        "--set", "adminBackend.labReadOnlyCredential.enabled=true",
        "--set-string", "adminBackend.applicationSecretName=master-admin-be-config-active-lab-slack-v3",
    )
    indexed = by_kind_name(objects)
    backend = pod_template(indexed[("Deployment", "master-admin-backend")])
    container = backend["spec"]["containers"][0]
    mounts = {mount["name"]: mount for mount in container["volumeMounts"]}
    volumes = {volume["name"]: volume for volume in backend["spec"]["volumes"]}

    assert mounts["lab-readonly-kubeconfig"] == {
        "name": "lab-readonly-kubeconfig",
        "mountPath": "/etc/provi/kubeconfigs/lab-readonly.yaml",
        "subPath": "kubeconfig",
        "readOnly": True,
    }
    assert volumes["lab-readonly-kubeconfig"] == {
        "name": "lab-readonly-kubeconfig",
        "secret": {
            "secretName": "master-admin-lab-readonly",
            "defaultMode": 0o400,
            "items": [{"key": "kubeconfig", "path": "kubeconfig"}],
        },
    }
    assert backend["metadata"]["annotations"] == {
        "provi.dgu.ac.kr/infra-sha": "63015e92eb2930e4662863a744ba1ea97d324bd1",
        "provi.dgu.ac.kr/backend-sha": "a4af5f32075cf825374cc92de1870fcf8c3efada",
        "provi.dgu.ac.kr/runtime-mode": "ACTIVE",
        "provi.dgu.ac.kr/application-secret": "master-admin-be-config-active-lab-slack-v3",
        "provi.dgu.ac.kr/lab-cluster-enabled": "true",
    }
    assert not any(obj["kind"] == "Secret" for obj in objects)


def test_frontend_network_policy_targets_the_actual_unprivileged_container_port():
    indexed = by_kind_name(rendered_objects())
    frontend = pod_template(indexed[("Deployment", "master-admin-frontend")])
    policy = indexed[("NetworkPolicy", "master-admin-frontend")]
    assert frontend["spec"]["containers"][0]["ports"] == [
        {"name": "http", "containerPort": 8080}
    ]
    ingress_ports = [
        port for rule in policy["spec"]["ingress"] for port in rule["ports"]
    ]
    assert ingress_ports == [{"protocol": "TCP", "port": 8080}]
    assert {port["port"] for port in ingress_ports} == {8080}


def test_lab_readonly_credential_rejects_any_other_mount_path():
    result = helm_template(
        "--set", "adminBackend.labReadOnlyCredential.enabled=true",
        "--set-string", "adminBackend.labReadOnlyCredential.mountPath=/tmp/lab.yaml",
        check=False,
    )
    assert result.returncode != 0
    assert "labReadOnlyCredential.mountPath is fixed" in result.stderr


def test_farm_and_lab_readonly_credentials_cannot_reuse_one_secret():
    result = helm_template(
        "--set", "adminBackend.labReadOnlyCredential.enabled=true",
        "--set-string", "adminBackend.labReadOnlyCredential.secretName=master-admin-farm-readonly",
        check=False,
    )
    assert result.returncode != 0
    assert "must use distinct Secrets" in result.stderr


def test_release_contract_records_both_readonly_credential_switches():
    indexed = by_kind_name(
        rendered_objects("--set", "adminBackend.labReadOnlyCredential.enabled=true")
    )
    contract = indexed[("ConfigMap", "master-admin-release-contract")]
    assert contract["data"]["farm-readonly-credential-enabled"] == "true"
    assert contract["data"]["lab-readonly-credential-enabled"] == "true"


def test_active_lab_backend_nodeport_is_exact_and_source_restricted():
    options = (
        "--set-string", "dataMode=ACTIVE",
        "--set-string", "runtimeMode=ACTIVE",
        "--set", "activation.confirmSingleWriter=true",
        "--set", "mysql.readOnly=false",
        "--set", "redis.readOnly=false",
        "--set-string", "adminBackend.service.type=NodePort",
        "--set", "adminBackend.service.nodePort=31083",
        "--set-string", "adminBackend.service.externalTrafficPolicy=Local",
        "--set", "networkPolicy.backendLabIngress.enabled=true",
    )
    indexed = by_kind_name(rendered_objects(*options))
    service = indexed[("Service", "master-admin-backend")]
    assert service["spec"]["type"] == "NodePort"
    assert service["spec"]["externalTrafficPolicy"] == "Local"
    assert service["spec"]["ports"] == [
        {"name": "http", "port": 80, "targetPort": "http", "nodePort": 31083}
    ]

    policy = indexed[("NetworkPolicy", "master-admin-backend")]
    lab_rules = [
        rule for rule in policy["spec"]["ingress"]
        if {peer.get("ipBlock", {}).get("cidr") for peer in rule.get("from", [])}
        == {"10.240.0.0/16", "192.168.1.198/32", "192.168.1.199/32"}
    ]
    assert len(lab_rules) == 1
    assert lab_rules[0]["ports"] == [{"protocol": "TCP", "port": 8080}]

    farm_rule = {"from": [{"ipBlock": {"cidr": "192.168.2.198/32"}}], "ports": [{"protocol": "TCP", "port": 8080}]}
    assert farm_rule not in policy["spec"]["ingress"]
    enabled = by_kind_name(rendered_objects(*options, "--set", "networkPolicy.allowFarmConfigCallback=true"))
    assert enabled[("NetworkPolicy", "master-admin-backend")]["spec"]["ingress"] == [*policy["spec"]["ingress"], farm_rule]


def test_farm_callback_is_rejected_without_active_nodeport():
    result = helm_template("--set", "networkPolicy.allowFarmConfigCallback=true", check=False)
    assert result.returncode != 0
    assert "FARM callback ingress requires" in result.stderr


def test_lab_backend_nodeport_is_rejected_outside_active():
    result = helm_template(
        "--set-string", "adminBackend.service.type=NodePort",
        "--set", "adminBackend.service.nodePort=31083",
        "--set-string", "adminBackend.service.externalTrafficPolicy=Local",
        "--set", "networkPolicy.backendLabIngress.enabled=true",
        check=False,
    )
    assert result.returncode != 0
    assert "Admin Backend NodePort is allowed only in ACTIVE" in result.stderr


def test_frontend_uses_an_unprivileged_port_without_added_capabilities():
    indexed = by_kind_name(rendered_objects())
    service = indexed[("Service", "master-admin-frontend")]
    frontend = pod_template(indexed[("Deployment", "master-admin-frontend")])
    spec = frontend["spec"]
    container = spec["containers"][0]

    assert service["spec"]["ports"] == [
        {"name": "http", "port": 80, "targetPort": "http"}
    ]
    assert container["ports"] == [
        {"name": "http", "containerPort": 8080}
    ]
    assert container["startupProbe"]["httpGet"]["port"] == "http"
    assert container["readinessProbe"]["httpGet"]["port"] == "http"
    assert container["livenessProbe"]["httpGet"]["port"] == "http"
    assert container["securityContext"]["capabilities"] == {"drop": ["ALL"]}

    assert len(spec["initContainers"]) == 1
    prepare = spec["initContainers"][0]
    assert prepare["name"] == "prepare-nginx-config"
    assert prepare["image"] == container["image"]
    assert prepare["imagePullPolicy"] == container["imagePullPolicy"]
    assert prepare["command"] == ["/bin/sh", "-ceu"]
    prepare_script = prepare["args"][0]
    assert prepare_script.count("listen 80;") == 3
    assert prepare_script.count("listen 8080;") == 2
    assert "sed 's/^    listen 80;$/    listen 8080;/'" in prepare_script
    assert 'chmod 0444 "$output"' in prepare_script
    assert prepare["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "capabilities": {"drop": ["ALL"]},
    }
    assert prepare["volumeMounts"] == [
        {"name": "nginx-config", "mountPath": "/work"}
    ]

    mounts = {mount["name"]: mount for mount in container["volumeMounts"]}
    assert mounts["nginx-config"] == {
        "name": "nginx-config",
        "mountPath": "/etc/nginx/conf.d/default.conf",
        "subPath": "default.conf",
        "readOnly": True,
    }
    volumes = {volume["name"]: volume for volume in spec["volumes"]}
    assert volumes["nginx-config"] == {
        "name": "nginx-config",
        "emptyDir": {"sizeLimit": "1Mi"},
    }


def test_redis_runtime_tmpfs_is_prepared_without_mutating_retained_data():
    indexed = by_kind_name(rendered_objects())
    redis = pod_template(indexed[("StatefulSet", "master-admin-redis")])
    init_containers = redis["spec"]["initContainers"]
    assert [container["name"] for container in init_containers] == [
        "verify-restore-receipt",
        "prepare-redis-runtime",
    ]

    runtime = init_containers[1]
    redis_container = redis["spec"]["containers"][0]
    assert runtime["image"] == redis_container["image"]
    assert runtime["imagePullPolicy"] == redis_container["imagePullPolicy"]
    assert runtime["command"] == ["/bin/sh", "-ec"]
    runtime_script = runtime["args"][0]
    assert "test -d /run/redis" in runtime_script
    assert "test ! -L /run/redis" in runtime_script
    assert runtime_script.index("chmod 0700 /run/redis") < runtime_script.index(
        "chown 999:999 /run/redis"
    )
    assert "999:999:700" in runtime_script
    assert "/data" not in runtime_script

    security = runtime["securityContext"]
    assert security == {
        "runAsNonRoot": False,
        "runAsUser": 0,
        "runAsGroup": 0,
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "capabilities": {"drop": ["ALL"], "add": ["CHOWN"]},
    }
    assert runtime["volumeMounts"] == [
        {"name": "runtime", "mountPath": "/run/redis"}
    ]
    volumes = {volume["name"]: volume for volume in redis["spec"]["volumes"]}
    assert volumes["runtime"]["emptyDir"] == {
        "medium": "Memory",
        "sizeLimit": "8Mi",
    }
    assert "fsGroup" not in redis["spec"]["securityContext"]
    assert "fsGroupChangePolicy" not in redis["spec"]["securityContext"]


def test_redis_acl_has_exactly_one_mode_specific_default_user_directive():
    cases = (
        ((), "+@read +ping +select -@dangerous", "+@all"),
        (
            (
                "--set-string", "dataMode=RESTORE",
                "--set", "mysql.readOnly=false",
                "--set", "redis.readOnly=false",
                "--set", "adminBackend.replicas=0",
                "--set", "adminFrontend.replicas=0",
                "--set-string", "mysql.expectedReceiptSha256=",
                "--set-string", "redis.expectedReceiptSha256=",
            ),
            "+@all",
            "-@dangerous",
        ),
        (
            (
                "--set-string", "dataMode=ACTIVE",
                "--set-string", "runtimeMode=ACTIVE",
                "--set", "activation.confirmSingleWriter=true",
                "--set", "mysql.readOnly=false",
                "--set", "redis.readOnly=false",
                "--set", "adminBackend.replicas=0",
                "--set", "adminFrontend.replicas=0",
            ),
            "+@all -@dangerous +info",
            "user default off",
        ),
    )
    for overrides, required, forbidden in cases:
        indexed = by_kind_name(rendered_objects(*overrides))
        redis = pod_template(indexed[("StatefulSet", "master-admin-redis")])
        script = redis["spec"]["containers"][0]["args"][0]
        assert script.count("user default reset on") == 1
        assert "user default on" not in script
        assert "nopass" not in script
        assert "~* &*" in script
        assert required in script
        assert forbidden not in script


def test_provenance_and_immutable_images_are_live_workload_identity():
    objects = rendered_objects()
    indexed = by_kind_name(objects)
    expected = yaml.safe_load(FIXTURE.read_text())["provenance"]

    backend = pod_template(indexed[("Deployment", "master-admin-backend")])
    frontend = pod_template(indexed[("Deployment", "master-admin-frontend")])
    mysql = pod_template(indexed[("StatefulSet", "master-admin-mysql")])
    redis = pod_template(indexed[("StatefulSet", "master-admin-redis")])

    assert backend["metadata"]["annotations"]["provi.dgu.ac.kr/backend-sha"] == expected["backendSha"]
    assert frontend["metadata"]["annotations"]["provi.dgu.ac.kr/frontend-sha"] == expected["frontendSha"]
    for template in (backend, frontend, mysql, redis):
        assert template["metadata"]["annotations"]["provi.dgu.ac.kr/infra-sha"] == expected["infraSha"]
        image = template["spec"]["containers"][0]["image"]
        assert "@sha256:" in image
        assert ":latest" not in image


def test_application_chart_provenance_does_not_roll_datastores_when_separately_pinned():
    current_datastore_sha = "ff1e93176f136da74b9c26ad493e2ae50ad3e584"
    new_chart_sha = "967ed951b667d8922c9a2387d5b0ee712913fb5c"
    indexed = by_kind_name(
        rendered_objects(
            "--set-string", f"provenance.infraSha={new_chart_sha}",
            "--set-string", f"provenance.datastoreInfraSha={current_datastore_sha}",
        )
    )

    backend = pod_template(indexed[("Deployment", "master-admin-backend")])
    frontend = pod_template(indexed[("Deployment", "master-admin-frontend")])
    mysql = pod_template(indexed[("StatefulSet", "master-admin-mysql")])
    redis = pod_template(indexed[("StatefulSet", "master-admin-redis")])
    contract = indexed[("ConfigMap", "master-admin-release-contract")]

    assert backend["metadata"]["annotations"]["provi.dgu.ac.kr/infra-sha"] == new_chart_sha
    assert frontend["metadata"]["annotations"]["provi.dgu.ac.kr/infra-sha"] == new_chart_sha
    for datastore in (mysql, redis):
        assert datastore["metadata"]["annotations"]["provi.dgu.ac.kr/infra-sha"] == current_datastore_sha
    assert contract["data"]["infra-sha"] == new_chart_sha
    assert contract["data"]["datastore-infra-sha"] == current_datastore_sha


def test_active_stage_one_preserves_zero_replicas_and_no_ingress():
    objects = rendered_objects(
        "--set-string", "dataMode=ACTIVE",
        "--set-string", "runtimeMode=ACTIVE",
        "--set", "activation.confirmSingleWriter=true",
        "--set", "mysql.readOnly=false",
        "--set", "redis.readOnly=false",
        "--set", "adminBackend.replicas=0",
        "--set", "adminFrontend.replicas=0",
    )
    indexed = by_kind_name(objects)
    assert indexed[("Deployment", "master-admin-backend")]["spec"]["replicas"] == 0
    assert indexed[("Deployment", "master-admin-frontend")]["spec"]["replicas"] == 0
    assert ("Ingress", "master-admin") not in indexed

    mysql_args = pod_template(indexed[("StatefulSet", "master-admin-mysql")])["spec"]["containers"][0]["args"]
    redis_script = pod_template(indexed[("StatefulSet", "master-admin-redis")])["spec"]["containers"][0]["args"][0]
    assert "--read-only=OFF" in mysql_args
    assert "--super-read-only=OFF" in mysql_args
    assert "+@all" in redis_script
    assert "-@dangerous" in redis_script

    backend_args = pod_template(
        indexed[("Deployment", "master-admin-backend")]
    )["spec"]["containers"][0]["args"]
    assert "--issuance-sheet.enabled=false" not in backend_args
    assert "--slack.membership-check.enabled=false" not in backend_args


def test_active_ingress_requires_explicit_host_and_renders_frontend_only():
    objects = rendered_objects(
        "--set-string", "dataMode=ACTIVE",
        "--set-string", "runtimeMode=ACTIVE",
        "--set", "activation.confirmSingleWriter=true",
        "--set", "mysql.readOnly=false",
        "--set", "redis.readOnly=false",
        "--set", "ingress.enabled=true",
        "--set-string", "ingress.host=admin.example.invalid",
    )
    ingress = by_kind_name(objects)[("Ingress", "master-admin")]
    rule = ingress["spec"]["rules"][0]
    assert rule["host"] == "admin.example.invalid"
    assert rule["http"]["paths"][0]["backend"]["service"]["name"] == "master-admin-frontend"


def test_active_hostless_ingress_and_external_egress_are_explicit_and_bounded():
    objects = rendered_objects(
        "--set-string", "dataMode=ACTIVE",
        "--set-string", "runtimeMode=ACTIVE",
        "--set", "activation.confirmSingleWriter=true",
        "--set", "mysql.readOnly=false",
        "--set", "redis.readOnly=false",
        "--set", "ingress.enabled=true",
        "--set", "ingress.allowHostless=true",
        "--set", "networkPolicy.backendExternalEgress.enabled=true",
    )
    indexed = by_kind_name(objects)
    rule = indexed[("Ingress", "master-admin")]["spec"]["rules"][0]
    assert "host" not in rule
    assert rule["http"]["paths"][0]["backend"]["service"]["name"] == (
        "master-admin-frontend"
    )

    backend_policy = indexed[("NetworkPolicy", "master-admin-backend")]
    external = [
        entry
        for entry in backend_policy["spec"]["egress"]
        if entry.get("to") == [
            {
                "ipBlock": {
                    "cidr": "0.0.0.0/0",
                    "except": [
                        "10.0.0.0/8",
                        "100.64.0.0/10",
                        "169.254.0.0/16",
                        "172.16.0.0/12",
                        "192.168.0.0/16",
                    ],
                }
            }
        ]
    ]
    assert len(external) == 1
    assert external[0]["ports"] == [
        {"protocol": "TCP", "port": 443},
        {"protocol": "TCP", "port": 587},
    ]


ACTIVE_WIKI = (
    "--set-string", "dataMode=ACTIVE",
    "--set-string", "runtimeMode=ACTIVE",
    "--set", "activation.confirmSingleWriter=true",
    "--set", "mysql.readOnly=false",
    "--set", "redis.readOnly=false",
    "--set", "wiki.enabled=true",
    "--set-string", "wiki.image.repository=docker.io/dguailab/admin-wiki",
    "--set-string", "wiki.image.digest=sha256:" + "3" * 64,
    "--set-string", "wiki.siteUrl=https://admin.example.invalid/wiki/",
)


def sync_environment(deployment):
    sync = pod_template(deployment)["spec"]["containers"][0]
    return {entry["name"]: entry["value"] for entry in sync["env"]}


def test_wiki_is_absent_by_default():
    indexed = by_kind_name(rendered_objects())
    assert not any("wiki" in name for _, name in indexed)
    frontend_policy = indexed[("NetworkPolicy", "master-admin-frontend")]
    assert len(frontend_policy["spec"]["egress"]) == 2


def test_wiki_is_reachable_only_through_the_frontend():
    indexed = by_kind_name(rendered_objects(*ACTIVE_WIKI))
    wiki_labels = {
        "app.kubernetes.io/name": "master-admin",
        "app.kubernetes.io/instance": "master-admin",
        "app.kubernetes.io/component": "wiki",
    }
    service = indexed[("Service", "master-admin-wiki")]
    assert service["spec"].get("type", "ClusterIP") == "ClusterIP"
    assert service["spec"]["selector"] == wiki_labels
    assert pod_template(indexed[("Deployment", "master-admin-wiki")])["metadata"]["labels"] == wiki_labels

    policy = indexed[("NetworkPolicy", "master-admin-wiki")]["spec"]
    assert policy["podSelector"]["matchLabels"] == wiki_labels
    assert policy["ingress"] == [
        {
            "from": [{"podSelector": {"matchLabels": {
                **wiki_labels, "app.kubernetes.io/component": "frontend",
            }}}],
            "ports": [{"protocol": "TCP", "port": 8080}],
        }
    ]
    external = [rule for rule in policy["egress"] if "ipBlock" in rule["to"][0]]
    assert external == [
        {
            "to": [{"ipBlock": {"cidr": "0.0.0.0/0", "except": [
                "10.0.0.0/8", "100.64.0.0/10", "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16",
            ]}}],
            "ports": [{"protocol": "TCP", "port": 443}],
        }
    ]
    assert len(policy["egress"]) == 2

    frontend_egress = indexed[("NetworkPolicy", "master-admin-frontend")]["spec"]["egress"]
    assert {
        "to": [{"podSelector": {"matchLabels": wiki_labels}}],
        "ports": [{"protocol": "TCP", "port": 8080}],
    } in frontend_egress


def test_wiki_containers_are_locked_down():
    indexed = by_kind_name(rendered_objects(*ACTIVE_WIKI))
    spec = pod_template(indexed[("Deployment", "master-admin-wiki")])["spec"]
    assert spec["automountServiceAccountToken"] is False
    assert spec["securityContext"]["runAsNonRoot"] is True
    for container in spec["containers"]:
        assert "@sha256:" in container["image"]
        security = container["securityContext"]
        assert security["readOnlyRootFilesystem"] is True
        assert security["allowPrivilegeEscalation"] is False
        assert security["capabilities"] == {"drop": ["ALL"]}
    web = next(c for c in spec["containers"] if c["name"] == "web")
    site = next(m for m in web["volumeMounts"] if m["name"] == "site")
    assert site == {"name": "site", "mountPath": "/srv/wiki", "readOnly": True}


def test_wiki_reads_a_private_repository_with_a_mounted_deploy_key():
    public = by_kind_name(rendered_objects(*ACTIVE_WIKI))
    environment = sync_environment(public[("Deployment", "master-admin-wiki")])
    assert environment["WIKI_REPOSITORY_URL"] == "https://github.com/CSID-DGU/admin_wiki.git"
    assert "WIKI_SSH_KEY_FILE" not in environment

    objects = rendered_objects(*ACTIVE_WIKI, "--set", "wiki.deployKey.enabled=true")
    assert not any(obj["kind"] == "Secret" for obj in objects)
    deployment = by_kind_name(objects)[("Deployment", "master-admin-wiki")]
    environment = sync_environment(deployment)
    assert environment["WIKI_REPOSITORY_URL"] == (
        "ssh://git@ssh.github.com:443/CSID-DGU/admin_wiki.git"
    )
    assert environment["WIKI_SSH_KEY_FILE"] == "/etc/wiki-deploy-key/key"
    spec = pod_template(deployment)["spec"]
    volume = next(v for v in spec["volumes"] if v["name"] == "deploy-key")
    assert volume["secret"]["secretName"] == "master-admin-wiki-deploy-key"
    web = next(c for c in spec["containers"] if c["name"] == "web")
    assert "deploy-key" not in {mount["name"] for mount in web["volumeMounts"]}


def test_unsafe_wiki_values_fail_before_render():
    cases = (
        ("--set-string", "dataMode=SHADOW", "--set-string", "runtimeMode=SHADOW",
         "--set", "activation.confirmSingleWriter=false",
         "--set", "mysql.readOnly=true", "--set", "redis.readOnly=true"),
        ("--set-string", "wiki.image.digest=latest"),
        ("--set-string", "wiki.siteUrl=http://admin.example.invalid/wiki/"),
        ("--set-string", "wiki.siteUrl=https://admin.example.invalid/"),
        ("--set", "wiki.deployKey.enabled=true", "--set-string", "wiki.deployKey.secretName="),
    )
    for args in cases:
        result = helm_template(*ACTIVE_WIKI, *args, check=False)
        assert result.returncode != 0, args
        assert "wiki" in result.stderr, (args, result.stderr)


def test_unsafe_value_combinations_fail_before_render():
    cases = (
        ("--set", "ingress.enabled=true"),
        ("--set", "ingress.allowHostless=true"),
        ("--set-string", "runtimeMode=ACTIVE"),
        ("--set-string", "mysql.expectedReceiptSha256="),
        ("--set-string", "redis.expectedReceiptSha256=bad"),
        ("--set", "networkPolicy.enabled=false"),
        (
            "--set-string",
            "networkPolicy.backendMonitoringEgress.namespace=default",
        ),
        (
            "--set-string",
            "networkPolicy.backendMonitoringEgress.prometheusLabel=prometheus",
        ),
        ("--set", "networkPolicy.backendMonitoringEgress.port=9091"),
        ("--set", "networkPolicy.backendExternalEgress.enabled=true"),
        ("--set-string", "adminBackend.prometheusBaseUrl=http://localhost:9090"),
        ("--set-string", "adminBackend.image.digest=latest"),
        ("--set-string", "provenance.backendSha=short"),
    )
    for args in cases:
        result = helm_template(*args, check=False)
        assert result.returncode != 0, (args, result.stdout, result.stderr)


def test_wrong_release_namespace_is_rejected():
    result = subprocess.run(
        [
            "helm", "template", "master-admin", str(CHART),
            "--namespace", "default", "--values", str(FIXTURE),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "release namespace must be provi-admin" in result.stderr


def test_wrong_release_name_is_rejected():
    result = subprocess.run(
        [
            "helm", "template", "not-master-admin", str(CHART),
            "--namespace", "provi-admin", "--values", str(FIXTURE),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "release name must be master-admin" in result.stderr


def test_restore_mode_is_the_only_empty_pv_bootstrap_contract():
    objects = rendered_objects(
        "--set-string", "dataMode=RESTORE",
        "--set", "mysql.readOnly=false",
        "--set", "redis.readOnly=false",
        "--set", "adminBackend.replicas=0",
        "--set", "adminFrontend.replicas=0",
        "--set-string", "mysql.expectedReceiptSha256=",
        "--set-string", "redis.expectedReceiptSha256=",
    )
    indexed = by_kind_name(objects)
    assert indexed[("Deployment", "master-admin-backend")]["spec"]["replicas"] == 0
    assert indexed[("Deployment", "master-admin-frontend")]["spec"]["replicas"] == 0
    assert ("Ingress", "master-admin") not in indexed

    mysql = pod_template(indexed[("StatefulSet", "master-admin-mysql")])
    redis = pod_template(indexed[("StatefulSet", "master-admin-redis")])
    for datastore in (mysql, redis):
        init_containers = datastore["spec"]["initContainers"]
        expected_count = 2 if datastore is redis else 1
        assert len(init_containers) == expected_count
        empty_gate = init_containers[0]
        assert empty_gate["name"] == "verify-empty-restore-target"
        assert empty_gate["image"] == datastore["spec"]["containers"][0]["image"]
        assert "@sha256:" in empty_gate["image"]
        assert empty_gate["imagePullPolicy"] == datastore["spec"]["containers"][0]["imagePullPolicy"]
        assert empty_gate["command"] == ["/bin/sh", "-ec"]
        empty_gate_script = empty_gate["args"][0]
        assert "test -d /data" in empty_gate_script
        assert "test ! -L /data" in empty_gate_script
        assert "stat -Lc '%u:%g:%a' /data" in empty_gate_script
        assert '999:999:700' in empty_gate_script
        assert "/data/.[!.]* /data/..?* /data/*" in empty_gate_script
        assert "RESTORE target is not empty" in empty_gate_script
        assert ".provi-restore-receipt" not in empty_gate_script
        for forbidden_mutation in ("rm ", "mv ", "chown ", "chmod ", "touch ", "> /data"):
            assert forbidden_mutation not in empty_gate_script

        gate_security = empty_gate["securityContext"]
        assert gate_security["runAsNonRoot"] is True
        assert gate_security["runAsUser"] == 999
        assert gate_security["runAsGroup"] == 999
        assert gate_security["allowPrivilegeEscalation"] is False
        assert gate_security["readOnlyRootFilesystem"] is True
        assert gate_security["capabilities"]["drop"] == ["ALL"]
        assert empty_gate["volumeMounts"] == [
            {"name": "data", "mountPath": "/data", "readOnly": True}
        ]
    redis_runtime = redis["spec"]["initContainers"][1]
    assert redis_runtime["name"] == "prepare-redis-runtime"
    assert redis_runtime["volumeMounts"] == [
        {"name": "runtime", "mountPath": "/run/redis"}
    ]
    assert "--read-only=OFF" in mysql["spec"]["containers"][0]["args"]
    assert "+@all" in redis["spec"]["containers"][0]["args"][0]
    assert "-@dangerous" not in redis["spec"]["containers"][0]["args"][0]


def test_restore_empty_gate_executes_same_owner_normal_hidden_and_symlink_fixtures(tmp_path):
    objects = rendered_objects(
        "--set-string", "dataMode=RESTORE",
        "--set", "mysql.readOnly=false",
        "--set", "redis.readOnly=false",
        "--set", "adminBackend.replicas=0",
        "--set", "adminFrontend.replicas=0",
        "--set-string", "mysql.expectedReceiptSha256=",
        "--set-string", "redis.expectedReceiptSha256=",
    )
    indexed = by_kind_name(objects)
    scripts = [
        pod_template(indexed[("StatefulSet", "master-admin-mysql")])["spec"]
        ["initContainers"][0]["args"][0],
        pod_template(indexed[("StatefulSet", "master-admin-redis")])["spec"]
        ["initContainers"][0]["args"][0],
    ]

    for index, script in enumerate(scripts):
        empty = tmp_path / f"empty-{index}"
        empty.mkdir(mode=0o700)
        empty.chmod(0o700)
        assert run_restore_empty_gate(script, empty).returncode == 0

        fixtures = (
            ("normal", lambda path: path.write_text("not-empty", encoding="utf-8")),
            (".hidden", lambda path: path.write_text("not-empty", encoding="utf-8")),
            ("..double-hidden", lambda path: path.write_text("not-empty", encoding="utf-8")),
            ("dangling", lambda path: path.symlink_to(path.parent / "missing-target")),
        )
        for fixture_name, create_fixture in fixtures:
            target = tmp_path / f"{fixture_name}-{index}"
            target.mkdir(mode=0o700)
            target.chmod(0o700)
            create_fixture(target / fixture_name)
            result = run_restore_empty_gate(script, target)
            assert result.returncode != 0, fixture_name
            assert "RESTORE target is not empty:" in result.stderr


def test_restore_mode_rejects_any_application_replica_or_ingress():
    base = (
        "--set-string", "dataMode=RESTORE",
        "--set", "mysql.readOnly=false",
        "--set", "redis.readOnly=false",
        "--set", "adminBackend.replicas=0",
        "--set", "adminFrontend.replicas=0",
        "--set-string", "mysql.expectedReceiptSha256=",
        "--set-string", "redis.expectedReceiptSha256=",
    )
    for override in (
        ("--set", "adminBackend.replicas=1"),
        ("--set", "adminFrontend.replicas=1"),
        ("--set", "ingress.enabled=true"),
    ):
        result = helm_template(*base, *override, check=False)
        assert result.returncode != 0


def test_wiki_writer_has_no_public_port_or_other_secrets():
    settings = (
        *ACTIVE_WIKI,
        "--set", "wiki.deployKey.enabled=true",
        "--set", "networkPolicy.backendExternalEgress.enabled=true",
        "--set", "wiki.editor.enabled=true",
        "--set-string", "wiki.editor.image.repository=docker.io/dguailab/admin-wiki",
        "--set-string", "wiki.editor.image.digest=sha256:" + "e" * 64,
    )
    objects = by_kind_name(rendered_objects(*settings))
    pod = pod_template(objects[("Deployment", "master-admin-backend")])["spec"]
    backend, writer = pod["containers"]
    assert writer["name"] == "wiki-editor"
    assert not writer.get("ports") and not writer.get("envFrom")
    assert writer["securityContext"]["readOnlyRootFilesystem"]
    assert {v["name"] for v in writer["volumeMounts"]} == {"wiki-writer-key", "wiki-writer-tmp"}
    assert "wiki-writer-key" not in {v["name"] for v in backend["volumeMounts"]}
    assert {"name": "WIKI_EDITOR_ENABLED", "value": "true"} in backend["env"]
    assert not any(e["name"].startswith("WIKI_GITHUB") for e in backend["env"])
    oauth = by_kind_name(rendered_objects(*settings, "--set-string", "wiki.editor.githubClientId=testclient"))
    oauth_pod = pod_template(oauth[("Deployment", "master-admin-backend")])["spec"]
    assert {"name": "WIKI_GITHUB_CLIENT_ID", "value": "testclient"} in oauth_pod["containers"][0]["env"]
    assert oauth_pod["containers"][1] == writer
    assert len(objects[("Service", "master-admin-backend")]["spec"]["ports"]) == 1
    for option in ("wiki.enabled=false", "wiki.deployKey.enabled=false",
                   "wiki.editor.secretName=master-admin-wiki-deploy-key",
                   "wiki.repository=another/repo", "networkPolicy.backendExternalEgress.enabled=false"):
        assert helm_template(*settings, "--set", option, check=False).returncode != 0
