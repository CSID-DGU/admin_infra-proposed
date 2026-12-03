"""NodePort 예약 번호 제외와 여유 포트(컨테이너 안 번호 = 외부 번호)."""
import main


class _Cursor:
    def __init__(self, used, inserted):
        self.used, self.inserted = used, inserted
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        if sql.strip().startswith("SELECT node_port"):
            self._rows = [(p,) for p in self.used]
        elif "INSERT INTO nodeport_allocations" in sql:
            self.inserted.append(params)

    def fetchall(self):
        return self._rows


class _Conn:
    def __init__(self, used, inserted):
        self.c = _Cursor(used, inserted)

    def cursor(self):
        return self.c

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


def _allocate(monkeypatch, ports, used=(), reserved=(), lo=9101, hi=9110, live=(), node_ranges=None, node="lab1"):
    inserted = []
    monkeypatch.setattr(main, "NODEPORT_NODE_RANGES", node_ranges or {})
    monkeypatch.setattr(main, "NODEPORT_MIN", lo)
    monkeypatch.setattr(main, "NODEPORT_MAX", hi)
    monkeypatch.setattr(main, "NODEPORT_RESERVED", frozenset(reserved))
    monkeypatch.setattr(main, "reconcile_nodeport_allocations", lambda namespace: 0)
    monkeypatch.setattr(main, "get_cluster_reserved_nodeports", lambda: set(live))
    monkeypatch.setattr(main, "get_db_connection", lambda: _Conn(list(used), inserted))
    with main.app.app_context():
        main.app.config.setdefault("NAMESPACE", "test")
        result = main.allocate_nodeports("u", "pod", node, ports)
    return result, inserted


def test_reserved_ports_are_never_given(monkeypatch):
    ports = [{"internal_port": 22, "usage_purpose": "ssh"}, {"internal_port": 8888, "usage_purpose": "jupyter"}]
    result, _ = _allocate(monkeypatch, ports, used=[9101], reserved=[9102, 9103], live=[9104])
    assert [p["external_port"] for p in result] == [9105, 9106]


def test_spare_port_uses_the_external_number_inside(monkeypatch):
    ports = [{"internal_port": 22, "usage_purpose": "ssh"},
             {"internal_port": None, "usage_purpose": "spare"},
             {"internal_port": None, "usage_purpose": "spare"}]
    result, inserted = _allocate(monkeypatch, ports, reserved=[9102])
    assert result == [
        {"internal_port": 22, "external_port": 9101, "usage_purpose": "ssh"},
        {"internal_port": 9103, "external_port": 9103, "usage_purpose": "spare"},
        {"internal_port": 9104, "external_port": 9104, "usage_purpose": "spare"},
    ]
    # 배정 기록에도 같은 번호가 남아야 Service가 그 번호로 만들어진다.
    assert [row[3:5] for row in inserted] == [(22, 9101), (9103, 9103), (9104, 9104)]


def test_env_parsing_defaults():
    assert main.SPARE_PORT_PURPOSE == "spare"
    assert isinstance(main.NODEPORT_RESERVED, frozenset)


def test_node_range_follows_the_pod_node(monkeypatch):
    ranges = main._parse_nodeport_ranges("lab1=9000-9099, LAB5=9400-9499")
    ports = [{"internal_port": 22, "usage_purpose": "ssh"}, {"internal_port": None, "usage_purpose": "spare"}]
    result, _ = _allocate(monkeypatch, ports, lo=30000, hi=32767, reserved=[9400], node_ranges=ranges, node="lab5")
    assert [p["external_port"] for p in result] == [9401, 9402]
    assert result[1]["internal_port"] == 9402
    # 대역을 적지 않은 노드는 전체 대역
    result, _ = _allocate(monkeypatch, ports[:1], lo=30000, hi=32767, node_ranges=ranges, node="lab3")
    assert result[0]["external_port"] == 30000


def test_node_range_exhaustion_is_an_error(monkeypatch):
    import pytest
    ranges = {"lab1": (9000, 9001)}
    ports = [{"internal_port": 22, "usage_purpose": "ssh"}, {"internal_port": 8888, "usage_purpose": "jupyter"}]
    with pytest.raises(ValueError):
        _allocate(monkeypatch, ports, used=[9000], node_ranges=ranges, node="lab1")
