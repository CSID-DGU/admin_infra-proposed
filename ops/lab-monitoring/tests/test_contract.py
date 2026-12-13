from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
VALUES = yaml.safe_load((ROOT / "values.yaml").read_text())


def _manifest(kind, name):
    return next(
        item
        for item in VALUES["extraManifests"]
        if item["kind"] == kind and item["metadata"]["name"] == name
    )


def test_fixed_release_and_internal_federation_endpoint():
    assert VALUES["nameOverride"] == "lab-monitoring"
    assert VALUES["namespaceOverride"] == "lab-monitoring"
    assert VALUES["prometheus"]["service"] == {
        "type": "NodePort",
        "nodePort": 30084,
        "externalTrafficPolicy": "Local",
    }
    assert VALUES["prometheus"]["ingress"]["enabled"] is False


def test_all_lab_workers_receive_node_and_gpu_exporters():
    node_exporter_values = (
        VALUES["prometheus-node-exporter"]["affinity"]["nodeAffinity"]
        ["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"][0]
        ["matchExpressions"][0]["values"]
    )
    dcgm_values = (
        _manifest("DaemonSet", "lab-dcgm-exporter")["spec"]["template"]["spec"]
        ["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]
        ["nodeSelectorTerms"][0]["matchExpressions"][0]["values"]
    )
    assert set(node_exporter_values) == {"lab-mgmt", *(f"lab{i}" for i in range(1, 11))}
    # Config Server resolves a node's GPUs from DCGM metrics, so every LAB GPU node needs the exporter.
    assert set(dcgm_values) == {f"lab{i}" for i in range(1, 11)}


def test_all_lab_gpu_process_exporters_are_scraped_directly():
    configs = VALUES["prometheus"]["prometheusSpec"]["additionalScrapeConfigs"]
    assert len(configs) == 1
    config = configs[0]
    assert config["job_name"] == "gpu-user-exporter"
    assert config["scrape_interval"] == "30s"
    assert config["scrape_timeout"] == "10s"
    actual = {
        (entry["targets"][0], entry["labels"]["server_id"])
        for entry in config["static_configs"]
    }
    expected = {
        (f"192.168.1.{node}:30072", f"LAB{index}")
        for index, node in enumerate([11, 12, 13, 14, 15, 16, 17, 18, 19, 110], start=1)
    }
    assert actual == expected
    assert all(entry["labels"]["cluster"] == "lab" for entry in config["static_configs"])


def test_nfs_client_metrics_do_not_treat_kerberos_stat_denial_as_device_failure():
    args = VALUES["prometheus-node-exporter"]["extraArgs"]
    assert "--collector.mountstats" in args
    assert (
        "--collector.filesystem.mount-points-exclude="
        "^/(dev|proc|sys|run/containerd/.+|var/lib/docker/.+|var/lib/kubelet/.+|"
        "home/[^/]+/share/user-share.*)($|/)"
    ) in args
    assert any(arg.startswith("--collector.filesystem.fs-types-exclude=") for arg in args)


def test_dcgm_image_and_required_metrics_are_pinned():
    daemonset = _manifest("DaemonSet", "lab-dcgm-exporter")
    container = daemonset["spec"]["template"]["spec"]["containers"][0]
    image = container["image"]
    assert image == (
        "nvcr.io/nvidia/k8s/dcgm-exporter@sha256:"
        "0b98c0aceb106d3eac170bbaf21e70da7bc3a5136991fced511ea1f3dd0022e0"
    )
    assert container["resources"] == {
        "requests": {"cpu": "100m", "memory": "512Mi"},
        "limits": {"cpu": "200m", "memory": "1Gi"},
    }
    metrics = _manifest("ConfigMap", "lab-dcgm-exporter-metrics")["data"]["metrics"]
    for name in ("DCGM_FI_DEV_GPU_UTIL", "DCGM_FI_DEV_FB_USED", "DCGM_FI_DEV_GPU_TEMP"):
        assert name in metrics

    assert container["startupProbe"] == {
        "httpGet": {"path": "/health", "port": 9400},
        "periodSeconds": 5,
        "timeoutSeconds": 5,
        "failureThreshold": 36,
    }
    assert container["livenessProbe"] == {
        "httpGet": {"path": "/health", "port": 9400},
        "periodSeconds": 15,
        "timeoutSeconds": 5,
        "failureThreshold": 4,
    }
    assert container["readinessProbe"] == {
        "httpGet": {"path": "/health", "port": 9400},
        "periodSeconds": 10,
        "timeoutSeconds": 5,
        "failureThreshold": 3,
    }


def test_storage_is_local_retained_and_bound_to_lab_mgmt():
    storage_class = _manifest("StorageClass", "lab-monitoring-local")
    assert storage_class["reclaimPolicy"] == "Retain"
    assert storage_class["provisioner"] == "kubernetes.io/no-provisioner"
    for name in ("lab-monitoring-prometheus", "lab-monitoring-grafana"):
        pv = _manifest("PersistentVolume", name)
        assert pv["spec"]["persistentVolumeReclaimPolicy"] == "Retain"
        values = (
            pv["spec"]["nodeAffinity"]["required"]["nodeSelectorTerms"][0]
            ["matchExpressions"][0]["values"]
        )
        assert values == ["lab-management"]


def test_every_lab_mgmt_component_tolerates_only_the_control_plane_taint():
    expected = [{
        "key": "node-role.kubernetes.io/control-plane",
        "operator": "Exists",
        "effect": "NoSchedule",
    }]
    assert VALUES["alertmanager"]["alertmanagerSpec"]["tolerations"] == expected
    assert VALUES["grafana"]["tolerations"] == expected
    assert VALUES["kube-state-metrics"]["tolerations"] == expected
    assert VALUES["prometheus-node-exporter"]["tolerations"] == expected
    assert VALUES["prometheusOperator"]["tolerations"] == expected
    assert VALUES["prometheusOperator"]["admissionWebhooks"]["deployment"]["tolerations"] == expected
    assert VALUES["prometheusOperator"]["admissionWebhooks"]["patch"]["tolerations"] == expected
    assert VALUES["prometheus"]["prometheusSpec"]["tolerations"] == expected


def test_grafana_retained_rwo_volume_uses_recreate_strategy():
    assert VALUES["grafana"]["persistence"]["existingClaim"] == "lab-monitoring-grafana"
    assert VALUES["grafana"]["deploymentStrategy"] == {"type": "Recreate"}
    assert VALUES["grafana"]["initChownData"]["enabled"] is False


def test_prometheus_can_discover_and_scrape_lab_targets():
    policy = VALUES["prometheus"]["networkPolicy"]
    assert policy["enabled"] is True
    egress_cidrs = {
        target["ipBlock"]["cidr"]
        for rule in policy["egress"]
        for target in rule["to"]
    }
    assert egress_cidrs == {"10.112.0.0/12", "10.240.0.0/16", "192.168.1.0/24"}
    ingress_sources = policy["ingress"][0]["from"]
    allowed_namespaces = {
        source["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"]
        for source in ingress_sources
        if "namespaceSelector" in source
    }
    assert allowed_namespaces == {"lab-monitoring", "ailab-operation"}
    assert [
        source["ipBlock"]["cidr"]
        for source in ingress_sources
        if "ipBlock" in source
    ] == ["192.168.1.199/32"]


def test_unexposed_control_plane_targets_do_not_create_false_alerts():
    for component in ("kubeControllerManager", "kubeEtcd", "kubeProxy", "kubeScheduler"):
        assert VALUES[component]["enabled"] is False


def test_slow_lab8_node_exporter_has_bounded_scrape_headroom():
    monitor = VALUES["prometheus-node-exporter"]["prometheus"]["monitor"]
    assert monitor["interval"] == "1m"
    assert monitor["scrapeTimeout"] == "45s"
