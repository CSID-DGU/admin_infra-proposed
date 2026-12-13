"""LAB: 원장 group 파일에 멤버로 적힌 옛 공유 그룹을 Pod 의 DECS_SUPPLEMENTAL_GROUPS 에 넣는다."""
import main
from test_e2e_virtual import env  # noqa: F401  (env는 pytest fixture)


def _seed(lines):
    with main.app.app_context():
        main.ensure_etc_layout()
        main.write_group_lines(main.read_group_lines() + lines)


def _env(username, primary, gid, gid_list=()):
    with main.app.app_context():
        return main._build_user_groups_env(username, primary, gid, list(gid_list))


def test_lab_adds_ledger_groups_listing_the_user(env, monkeypatch):
    monkeypatch.setattr(main, "CLUSTER_ID", "LAB")
    _seed(["seungwoo77_gid:x:10069:seungwoo77", "vlm_jua:x:10077:seungwoo77,jua97",
           "medical_vla:x:10081:bongdong2,msko021220"])
    assert _env("seungwoo77", "seungwoo77_gid", 10069) == "seungwoo77_gid:10069,vlm_jua:10077"
    assert _env("msko021220", "msko021220_gid", 10066) == "msko021220_gid:10066,medical_vla:10081"
    # 멤버가 아니면 넣지 않는다
    assert _env("zio", "zio_gid", 10002) == "zio_gid:10002"


def test_lab_does_not_duplicate_groups_sent_by_admin_be(env, monkeypatch):
    monkeypatch.setattr(main, "CLUSTER_ID", "LAB")
    _seed(["vlm_jua:x:10077:jua97"])
    assert _env("jua97", "jua97_gid", 10063, [10077]) == "jua97_gid:10063,vlm_jua:10077"


def test_farm_keeps_only_groups_sent_by_admin_be(env, monkeypatch):
    """FARM 은 admin_be 가 보낸 그룹만 쓴다(기존 동작). 원장 멤버십으로 그룹을 늘리지 않는다."""
    monkeypatch.setattr(main, "CLUSTER_ID", "FARM")
    _seed(["teamx:x:70010:alice"])
    assert _env("alice", "alice", 50001) == "alice:50001"
    assert _env("alice", "alice", 50001, [70010]) == "alice:50001,teamx:70010"
