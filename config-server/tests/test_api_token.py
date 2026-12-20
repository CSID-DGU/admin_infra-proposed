"""내부 API 토큰: admin_be만 config-server를 부르도록 공유 토큰을 요구한다."""
import pytest

import main


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(main, "API_AUTH_DISABLED", False)
    monkeypatch.setattr(main, "API_TOKEN", "s3cret")
    return main.app.test_client()


def test_request_without_token_is_rejected_before_validation(client):
    r = client.post("/operations/provision", json={})
    assert r.status_code == 401 and r.get_json()["error"] == "UNAUTHORIZED"


def test_wrong_token_is_rejected(client):
    r = client.delete("/pods/ailab-u-1", headers={"X-Internal-Token": "nope"})
    assert r.status_code == 401


def test_right_token_reaches_the_route(client):
    r = client.post("/operations/provision", json={}, headers={"X-Internal-Token": "s3cret"})
    assert r.status_code == 400   # 토큰은 통과하고 본문 검증에서 걸린다


def test_only_health_stays_open(client):
    assert client.get("/health").status_code == 200
    assert client.get("/healthz").status_code == 401   # 앞부분만 같은 경로는 열지 않는다


@pytest.mark.parametrize("path", ["/apispec_1.json", "/apidocs/", "/flasgger_static/swagger-ui.css",
                                  "/requests/1/status"])
def test_api_docs_and_status_need_the_token(client, path):
    """Service가 NodePort라 노드 밖에서도 닿는다. 경로·요청 형식(API 문서)과 신청 진행 상황은 토큰을 가진 쪽에만 준다."""
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"X-Internal-Token": "s3cret"}).status_code != 401


def test_missing_token_config_rejects_instead_of_opening(monkeypatch):
    monkeypatch.setattr(main, "API_AUTH_DISABLED", False)
    monkeypatch.setattr(main, "API_TOKEN", "")
    c = main.app.test_client()
    r = c.post("/operations/provision", json={}, headers={"X-Internal-Token": ""})
    assert r.status_code == 503 and r.get_json()["error"] == "API_TOKEN_NOT_CONFIGURED"
    assert c.delete("/pods/ailab-u-1").status_code == 503
    assert c.get("/health").status_code == 200   # 공개 경로는 그대로 연다


def test_explicit_opt_out_disables_check(monkeypatch):
    monkeypatch.setattr(main, "API_AUTH_DISABLED", True)
    monkeypatch.setattr(main, "API_TOKEN", "s3cret")
    assert main.app.test_client().post("/operations/provision", json={}).status_code == 400


def test_admin_be_headers_carry_token(monkeypatch):
    monkeypatch.setattr(main, "API_TOKEN", "s3cret")
    monkeypatch.setitem(main.app.config, "NAMESPACE", "ailab-infra")
    assert main.admin_be_headers() == {"X-Internal-Token": "s3cret"}


def test_admin_be_headers_include_farm_cluster_for_noprobe(monkeypatch):
    monkeypatch.setattr(main, "API_TOKEN", "s3cret")
    monkeypatch.setitem(main.app.config, "NAMESPACE", "ailab-noprobe")
    assert main.admin_be_headers() == {
        "X-Internal-Token": "s3cret",
        "X-Cluster-Id": "FARM",
    }


def test_admin_be_headers_empty_when_not_configured(monkeypatch):
    monkeypatch.setattr(main, "API_TOKEN", "")
    assert main.admin_be_headers() == {}
