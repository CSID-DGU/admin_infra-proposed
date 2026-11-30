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


def test_lab5_and_lab10_are_never_scheduled():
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
    assert set(node_exporter_values) == {
        "lab-mgmt", "lab1", "lab2", "lab3", "lab4", "lab6", "lab7", "lab8", "lab9"
    }
    assert set(dcgm_values) == {"lab2", "lab3", "lab4", "lab6"}
    assert {"lab5", "lab10"}.isdisjoint(node_exporter_values)
    assert {"lab5", "lab10"}.isdisjoint(dcgm_values)


def test_dcgm_image_and_required_metrics_are_pinned():
    daemonset = _manifest("DaemonSet", "lab-dcgm-exporter")
    image = daemonset["spec"]["template"]["spec"]["containers"][0]["image"]
    assert image == (
        "nvcr.io/nvidia/k8s/dcgm-exporter@sha256:"
        "0b98c0aceb106d3eac170bbaf21e70da7bc3a5136991fced511ea1f3dd0022e0"
    )
    metrics = _manifest("ConfigMap", "lab-dcgm-exporter-metrics")["data"]["metrics"]
    for name in ("DCGM_FI_DEV_GPU_UTIL", "DCGM_FI_DEV_FB_USED", "DCGM_FI_DEV_GPU_TEMP"):
        assert name in metrics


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
