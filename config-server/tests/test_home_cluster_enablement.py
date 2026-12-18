import pytest
import main
from lifecycle_steps.home import require_home_cleanup_enabled

def test_lab_home_requires_profile_root_and_explicit_activation(monkeypatch):
    monkeypatch.setattr(main, "CLUSTER_ID", "LAB")
    monkeypatch.setenv("LAB_HOME_CLEANUP_ENABLED", "true")
    monkeypatch.setenv("NAS_SSH_COMMAND_PROFILE", "lab-storage-v1")
    monkeypatch.setenv("NFS_USER_SHARE_PATH", "/farm/home")
    with pytest.raises(ValueError):
        require_home_cleanup_enabled()
    monkeypatch.setenv("NFS_USER_SHARE_PATH", "/294t/dcloud/share/user-share")
    require_home_cleanup_enabled()
    monkeypatch.setenv("NAS_SSH_COMMAND_PROFILE", "farm")
    with pytest.raises(ValueError):
        require_home_cleanup_enabled()

def test_disabled_lab_worker_stops_before_storage_access(monkeypatch):
    from lifecycle_steps.home import step_delete_expired_home
    monkeypatch.setattr(main, "CLUSTER_ID", "LAB")
    monkeypatch.delenv("LAB_HOME_CLEANUP_ENABLED", raising=False)
    def forbidden(*args, **kwargs):
        pytest.fail("disabled LAB cleanup accessed storage")
    monkeypatch.setattr(main, "user_home_owner_uid", forbidden)
    monkeypatch.setattr(main, "delete_user_home_directory", forbidden)
    with pytest.raises(ValueError, match="not enabled"):
        step_delete_expired_home({"request_id": 1, "username": "alice", "expected_uid": 1001})


def test_farm_does_not_depend_on_lab_switch(monkeypatch):
    monkeypatch.setattr(main, "CLUSTER_ID", "FARM")
    monkeypatch.delenv("LAB_HOME_CLEANUP_ENABLED", raising=False)
    require_home_cleanup_enabled()
