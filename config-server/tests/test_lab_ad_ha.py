"""Keep LAB DC failover restricted to transport failure, not remote rejection."""
import subprocess
from types import SimpleNamespace

import pytest

import main


@pytest.fixture
def lab_directory(monkeypatch):
    monkeypatch.setattr(main, "CLUSTER_ID", "LAB")
    settings = {
        "INFRA_AD_DC_NODES": [
            {"name": "lab-ad1", "host": "192.168.1.197", "port": 22},
            {"name": "lab-ad2", "host": "192.168.1.196", "port": 22},
        ],
        "INFRA_AD_SSH_USER": "lab-directory-helper",
        "INFRA_AD_SSH_KEY_PATH": "/etc/infra-ad-ssh/id_ed25519",
        "INFRA_AD_SSH_COMMAND_PROFILE": "lab-directory-v1",
    }
    for name, value in settings.items():
        monkeypatch.setitem(main.app.config, name, value)
    monkeypatch.setattr(main, "_known_hosts_available", lambda: True)


@pytest.mark.parametrize("failure", ["transport", "timeout"])
def test_lab_ad1_unreachable_tries_exact_ad2(monkeypatch, lab_directory, failure):
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        if len(calls) == 1:
            if failure == "timeout":
                raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
            return SimpleNamespace(returncode=255, stdout="", stderr="unreachable")
        return SimpleNamespace(returncode=0, stdout="probe=ok\n", stderr="")

    monkeypatch.setattr(main.subprocess, "run", run)
    with main.app.app_context():
        assert main._farm_ad_ssh("probe") == "probe=ok\n"
    assert [cmd[-2] for cmd in calls] == [
        "lab-directory-helper@192.168.1.197",
        "lab-directory-helper@192.168.1.196",
    ]
    assert all(cmd[-1] == "lab-directory-v1 probe" for cmd in calls)
    assert all("StrictHostKeyChecking=yes" in cmd for cmd in calls)


def test_lab_remote_rejection_does_not_replay_on_ad2(monkeypatch, lab_directory):
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=64, stdout="", stderr="outside allowlist")

    monkeypatch.setattr(main.subprocess, "run", run)
    with main.app.app_context(), pytest.raises(RuntimeError, match="lab-ad1.*outside allowlist"):
        main._farm_ad_ssh("probe")
    assert len(calls) == 1
