from unittest.mock import Mock

import pytest

import main


@pytest.mark.parametrize("origin,expected", [("created", True), ("existing", False)])
def test_prepare_tracks_identity_origin(monkeypatch, origin, expected):
    remote = Mock(return_value=f"{origin} Zml4dHVyZQ==")
    client = Mock()
    monkeypatch.setattr(main, "_farm_ad_ssh", remote)
    monkeypatch.setattr(main, "load_k8s", lambda: None)
    monkeypatch.setattr(main.client, "CoreV1Api", lambda: client)
    assert main._create_krb5_principal_and_secret("fixture", 31041, 31042, request_id="20") is expected
    remote.assert_called_once_with("prepare fixture 31041 31042")
    secret = client.create_namespaced_secret.call_args.kwargs["body"]
    assert secret.metadata.annotations["provi/request-id"] == "20"


@pytest.mark.parametrize("same_request", [True, False])
def test_prepare_secret_conflict_only_updates_own_version(monkeypatch, same_request):
    client = Mock()
    client.create_namespaced_secret.side_effect = main.client.exceptions.ApiException(status=409)
    previous = client.read_namespaced_secret.return_value
    previous.data = {"krb5.keytab": "b2xk"}
    previous.metadata.resource_version = "33"
    previous.metadata.annotations = {"provi/request-id": "20" if same_request else "19",
                                     "provi/uid": "31041", "provi/gid": "31042"}
    monkeypatch.setattr(main, "load_k8s", lambda: None)
    monkeypatch.setattr(main.client, "CoreV1Api", lambda: client)
    monkeypatch.setattr(main, "_farm_ad_ssh", lambda _: "existing bmV3")
    if same_request:
        assert not main._create_krb5_principal_and_secret("fixture", 31041, 31042, request_id="20")
        patch = client.patch_namespaced_secret.call_args.args[2]
        assert patch == {"metadata": {"resourceVersion": "33"}, "data": {"krb5.keytab": "bmV3"}}
    else:
        with pytest.raises(RuntimeError, match="existing keytab Secret conflicts"):
            main._create_krb5_principal_and_secret("fixture", 31041, 31042, request_id="20")
        client.patch_namespaced_secret.assert_not_called()
    client.delete_namespaced_secret.assert_not_called()
