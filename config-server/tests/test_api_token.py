"""내부 API 토큰: admin_be만 config-server를 부르도록 공유 토큰을 요구한다."""
import pytest

import main


def _headers(token="s3cret", cluster=None):
    return {"X-Internal-Token": token, "X-Cluster-Id": cluster or main.CLUSTER_ID}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(main, "API_AUTH_DISABLED", False)
    monkeypatch.setattr(main, "API_TOKEN", "s3cret")
    return main.app.test_client()


def test_request_without_token_is_rejected_before_validation(client):
    r = client.post("/operations/provision", json={})
    assert r.status_code == 401 and r.get_json()["error"] == "UNAUTHORIZED"


def test_wrong_token_is_rejected(client):
    r = client.delete("/pods/ailab-u-1", headers=_headers("nope"))
    assert r.status_code == 401


@pytest.mark.parametrize("cluster", ["FARM", "LAB"])
def test_password_transaction_requires_token_and_exact_cluster(client, monkeypatch, cluster):
    monkeypatch.setattr(main, "CLUSTER_ID", cluster)
    path = "/operations/password-tx"
    assert client.post(path, json={}).status_code == 401
    other = "LAB" if cluster == "FARM" else "FARM"
    assert client.post(path, json={}, headers=_headers(cluster=other)).status_code == 409
    assert client.post(path, json={}, headers=_headers(cluster=cluster)).status_code == 400
    assert client.get(path + "/13").status_code == 401
    assert client.get(path + "/13", headers=_headers(cluster=other)).status_code == 409


def test_right_token_reaches_the_route(client):
    r = client.post("/operations/provision", json={}, headers=_headers())
    assert r.status_code == 400   # 토큰은 통과하고 본문 검증에서 걸린다


def test_only_health_stays_open(client):
    assert client.get("/health").status_code == 200
    assert client.get("/healthz").status_code == 401   # 앞부분만 같은 경로는 열지 않는다


@pytest.mark.parametrize("path", ["/apispec_1.json", "/apidocs/", "/flasgger_static/swagger-ui.css",
                                  "/requests/1/status"])
def test_api_docs_and_status_need_the_token(client, path):
    """Service가 NodePort라 노드 밖에서도 닿는다. 경로·요청 형식(API 문서)과 신청 진행 상황은 토큰을 가진 쪽에만 준다."""
    assert client.get(path).status_code == 401
    assert client.get(path, headers=_headers()).status_code != 401


def test_cluster_id_is_required_after_token_authentication(client):
    missing = client.post("/operations/provision", json={}, headers={"X-Internal-Token": "s3cret"})
    wrong = client.post("/operations/provision", json={}, headers=_headers(cluster="lab-wrong"))
    assert missing.status_code == 409 and missing.get_json()["error"] == "CLUSTER_ID_MISMATCH"
    assert wrong.status_code == 409 and wrong.get_json()["error"] == "CLUSTER_ID_MISMATCH"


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
    assert main.admin_be_headers() == {
        "X-Internal-Token": "s3cret",
        "X-Cluster-Id": main.CLUSTER_ID,
    }


def test_admin_be_headers_empty_when_not_configured(monkeypatch):
    monkeypatch.setattr(main, "API_TOKEN", "")
    assert main.admin_be_headers() == {"X-Cluster-Id": main.CLUSTER_ID}
