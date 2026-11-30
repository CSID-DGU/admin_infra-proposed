from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
OVERLAY = yaml.safe_load((ROOT / "values-federated.yaml").read_text())
SECRET = yaml.safe_load((ROOT / "federation-scrape-config-secret.yaml").read_text())
FARM_OBJECTS = list(yaml.safe_load_all((ROOT / "farm-federation-endpoint.yaml").read_text()))


def test_master_uses_one_fixed_external_scrape_config_secret():
    ref = OVERLAY["prometheus"]["prometheusSpec"]["additionalScrapeConfigsSecret"]
    assert ref == {
        "enabled": True,
        "name": "master-monitoring-federation-scrape-config",
        "key": "additional-scrape-configs.yaml",
    }
    assert SECRET["metadata"]["namespace"] == "provi-monitoring"
    assert SECRET["metadata"]["name"] == ref["name"]
    assert set(SECRET["stringData"]) == {ref["key"]}


def test_federation_is_allowlisted_to_two_metrics_and_two_fixed_endpoints():
    jobs = yaml.safe_load(SECRET["stringData"]["additional-scrape-configs.yaml"])
    assert [job["job_name"] for job in jobs] == [
        "federate-farm-admin-metrics",
        "federate-lab-admin-metrics",
    ]
    assert [job["static_configs"][0]["targets"] for job in jobs] == [
        ["192.168.2.198:30084"],
        ["192.168.1.198:30084"],
    ]
    assert [job["static_configs"][0]["labels"]["cluster"] for job in jobs] == [
        "farm",
        "lab",
    ]
    for job in jobs:
        assert job["honor_labels"] is True
        assert job["scrape_interval"] == "30s"
        assert job["scrape_timeout"] == "10s"
        assert job["metrics_path"] == "/federate"
        assert job["params"]["match[]"] == [
            '{__name__=~"DCGM_FI_DEV_GPU_UTIL|cluster_monitor_container_running"}'
        ]


def test_farm_endpoint_is_local_and_master_only():
    service, policy = FARM_OBJECTS
    assert (service["kind"], service["metadata"]["namespace"]) == ("Service", "monitoring")
    assert service["spec"]["type"] == "NodePort"
    assert service["spec"]["externalTrafficPolicy"] == "Local"
    assert service["spec"]["ports"] == [{
        "name": "http-web",
        "protocol": "TCP",
        "port": 9090,
        "targetPort": "http-web",
        "nodePort": 30084,
    }]
    assert service["spec"]["selector"] == {
        "app.kubernetes.io/name": "prometheus",
        "operator.prometheus.io/name": "monitoring-kube-prometheus-prometheus",
    }
    assert policy["kind"] == "NetworkPolicy"
    assert policy["spec"]["podSelector"]["matchLabels"] == service["spec"]["selector"]
    sources = policy["spec"]["ingress"][0]["from"]
    assert [item["ipBlock"]["cidr"] for item in sources if "ipBlock" in item] == [
        "192.168.2.199/32"
    ]
