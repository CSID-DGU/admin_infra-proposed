"""LAB API-bootstrap의 HTTP 쓰기 차단 계약."""

import pytest

import main


def test_read_only_env_is_strict_and_defaults_to_existing_farm_behavior():
    assert main._resolve_api_read_only({}) is False
    assert main._resolve_api_read_only({"CONFIG_API_READ_ONLY": "true"}) is True
    assert main._resolve_api_read_only({"CONFIG_API_READ_ONLY": " FALSE "}) is False
    with pytest.raises(SystemExit, match="must be true or false"):
        main._resolve_api_read_only({"CONFIG_API_READ_ONLY": "tru"})


def test_maintenance_env_is_strict_and_defaults_to_disabled():
    assert main._resolve_api_maintenance({}) is False
    assert main._resolve_api_maintenance({"CONFIG_API_MAINTENANCE": "true"}) is True
    assert main._resolve_api_maintenance({"CONFIG_API_MAINTENANCE": " FALSE "}) is False
    with pytest.raises(SystemExit, match="must be true or false"):
        main._resolve_api_maintenance({"CONFIG_API_MAINTENANCE": "on"})


def test_canary_env_is_strict_and_requires_a_separate_token():
    assert main._resolve_api_canary_only({}) is False
    assert main._resolve_api_canary_only({
        "CONFIG_API_CANARY_ONLY": "true",
        "CONFIG_API_CANARY_TOKEN": "one-time-gate",
    }) is True
    with pytest.raises(SystemExit, match="must be true or false"):
        main._resolve_api_canary_only({"CONFIG_API_CANARY_ONLY": "yes"})
    with pytest.raises(SystemExit, match="CANARY_TOKEN is required"):
        main._resolve_api_canary_only({"CONFIG_API_CANARY_ONLY": "true"})


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_read_only_mode_rejects_every_mutating_http_method(monkeypatch, method):
    monkeypatch.setattr(main, "API_READ_ONLY", True)
    response = getattr(main.app.test_client(), method)("/operations/provision", json={})

    assert response.status_code == 403
    assert response.get_json()["error"] == "CONFIG_API_READ_ONLY"
    assert response.headers["X-Config-Read-Only"] == "true"


def test_read_only_rejection_runs_after_authentication(monkeypatch):
    monkeypatch.setattr(main, "API_READ_ONLY", True)
    monkeypatch.setattr(main, "API_AUTH_DISABLED", False)
    monkeypatch.setattr(main, "API_TOKEN", "secret")

    response = main.app.test_client().post("/operations/provision", json={})

    assert response.status_code == 401
    assert response.get_json()["error"] == "UNAUTHORIZED"


def test_read_only_mode_keeps_health_and_authenticated_reads_available(monkeypatch):
    monkeypatch.setattr(main, "API_READ_ONLY", True)
    client = main.app.test_client()

    health = client.get("/health")
    assert health.status_code == 200
    assert health.get_json()["read_only"] is True

    # 존재하지 않는 작업 조회라도 middleware가 GET을 차단하지 않았음은 403이 아닌 것으로 증명한다.
    status = client.get("/operations/provision/not-found")
    assert status.status_code != 403


def test_default_mode_preserves_existing_farm_write_route(monkeypatch):
    monkeypatch.setattr(main, "API_READ_ONLY", False)
    monkeypatch.setattr(main, "API_MAINTENANCE", False)
    response = main.app.test_client().post("/operations/provision", json={})
    assert response.status_code == 400


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_maintenance_mode_rejects_mutations_but_keeps_health(monkeypatch, method):
    monkeypatch.setattr(main, "API_READ_ONLY", False)
    monkeypatch.setattr(main, "API_MAINTENANCE", True)
    client = main.app.test_client()

    response = getattr(client, method)("/operations/provision", json={})
    assert response.status_code == 503
    assert response.get_json()["error"] == "CONFIG_API_MAINTENANCE"
    assert response.headers["X-Config-Maintenance"] == "true"
    assert response.headers["Retry-After"] == "30"

    health = client.get("/health")
    assert health.status_code == 200
    assert health.get_json()["maintenance"] is True


def test_maintenance_rejection_runs_after_authentication(monkeypatch):
    monkeypatch.setattr(main, "API_READ_ONLY", False)
    monkeypatch.setattr(main, "API_MAINTENANCE", True)
    monkeypatch.setattr(main, "API_AUTH_DISABLED", False)
    monkeypatch.setattr(main, "API_TOKEN", "secret")

    response = main.app.test_client().post("/operations/provision", json={})
    assert response.status_code == 401
    assert response.get_json()["error"] == "UNAUTHORIZED"


def test_canary_mode_requires_both_normal_auth_and_one_time_header(monkeypatch):
    monkeypatch.setattr(main, "API_READ_ONLY", False)
    monkeypatch.setattr(main, "API_MAINTENANCE", False)
    monkeypatch.setattr(main, "API_CANARY_ONLY", True)
    monkeypatch.setattr(main, "API_CANARY_TOKEN", "one-time-gate")
    monkeypatch.setattr(main, "API_AUTH_DISABLED", False)
    monkeypatch.setattr(main, "API_TOKEN", "normal-api-token")
    client = main.app.test_client()
    auth = {"X-Internal-Token": "normal-api-token", "X-Cluster-Id": main.CLUSTER_ID}

    missing = client.post("/operations/provision", headers=auth, json={})
    assert missing.status_code == 403
    assert missing.get_json()["error"] == "CONFIG_API_CANARY_ONLY"
    assert missing.headers["X-Config-Canary-Only"] == "true"

    wrong = client.post(
        "/operations/provision",
        headers={**auth, "X-Activation-Canary-Token": "wrong"},
        json={},
    )
    assert wrong.status_code == 403

    accepted_by_gate = client.post(
        "/operations/provision",
        headers={**auth, "X-Activation-Canary-Token": "one-time-gate"},
        json={},
    )
    # 요청 모델에서 거절되며, canary middleware를 통과했으므로 canary 전용 403은 아니다.
    assert accepted_by_gate.status_code == 400


def test_health_exposes_canary_state_without_a_secret(monkeypatch):
    monkeypatch.setattr(main, "API_CANARY_ONLY", True)
    body = main.app.test_client().get("/health").get_json()
    assert body["canary_only"] is True
    assert "token" not in body
