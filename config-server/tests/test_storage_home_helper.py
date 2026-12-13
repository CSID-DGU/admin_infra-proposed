import concurrent.futures
import os
from pathlib import Path
import runpy
import shutil
import subprocess

import pytest

helper = runpy.run_path(str(Path(__file__).resolve().parents[1] / "nas/decs-prepare-home"))


@pytest.fixture
def prepare(tmp_path):
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        def invoke(name="alice", uid=None, gid=None, profile="provi", verify=False):
            return helper["prepare"](fd, name, os.getuid() if uid is None else uid,
                                     os.getgid() if gid is None else gid, profile, verify)
        yield invoke
    finally:
        os.close(fd)


def test_only_one_caller_publishes(tmp_path, prepare):
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: prepare(), range(8)))
    assert sorted(results) == ["created"] + ["existing"] * 7
    assert (tmp_path / "alice").stat().st_mode & 0o777 == 0o711
    assert list(tmp_path.iterdir()) == [tmp_path / "alice"]


def test_existing_home_and_files_preserve_metadata(tmp_path, prepare):
    home = tmp_path / "alice"
    home.mkdir(mode=0o700)
    file = home / "data"
    file.write_bytes(b"original")
    if shutil.which("setfacl"):
        subprocess.run(["setfacl", "-m", "u:31410:r--", file], check=True)

    def metadata(path):
        st = path.stat()
        return (st.st_ino, st.st_mode, st.st_uid, st.st_gid, st.st_ctime_ns,
                {key: os.getxattr(path, key) for key in os.listxattr(path)})

    before = [metadata(home), metadata(file)]
    assert prepare(gid=os.getgid() + 5) == "existing"
    assert prepare(profile="uidctl", verify=True) == "existing"
    assert [metadata(home), metadata(file)] == before
    assert list(home.iterdir()) == [file]
    with pytest.raises(helper["OwnerConflict"]):
        prepare(uid=os.getuid() + 1)
    (tmp_path / "link").symlink_to(home)
    with pytest.raises(helper["OwnerConflict"]):
        prepare("link")
    with pytest.raises(FileNotFoundError):
        prepare("missing", verify=True)
    assert not (tmp_path / "missing").exists()


def test_uidctl_initializes_only_new_layout(tmp_path, prepare):
    assert prepare(profile="uidctl") == "created"
    home = tmp_path / "alice"
    assert home.stat().st_mode & 0o777 == 0o750
    assert (home / ".jupyter/jupyter_notebook_config.py").stat().st_mode & 0o777 == 0o600
    (home / ".vnc").rmdir()
    assert prepare(profile="uidctl") == "existing"
    assert not (home / ".vnc").exists()
