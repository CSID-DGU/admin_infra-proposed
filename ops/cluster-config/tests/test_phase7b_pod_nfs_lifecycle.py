import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path

import pytest


HELPERS = Path(__file__).resolve().parents[1] / "helpers"
DELEGATE = HELPERS / "delegates" / "provi-phase7b-lab-pod-nfs"


def load_pod_nfs(tmp_path):
    config = tmp_path / "phase7b-lab-pod-nfs.json"
    config.write_text(json.dumps({
        "runRoot": "/run/provi/lab-test",
        "nasHost": "lab-storage.lab.decs.internal",
        "nasExport": "/294t/dcloud/share/user-share",
        "nasNetwork": "100.100.100.0/24",
        "kdcHost": "192.168.1.197",
        "kdcNetwork": "192.168.1.197/32",
        "mountOptions": "rw,hard,vers=4.0,sec=krb5,proto=tcp,nconnect=1",
    }))
    config.chmod(0o644)
    source = DELEGATE.read_text().replace(
        'CONFIG_FILE = "/etc/provi/phase7b-lab-pod-nfs.json"',
        f"CONFIG_FILE = {str(config)!r}",
        1,
    )
    source = source.replace("st.st_uid != 0 or", "st.st_uid != os.getuid() or", 1)
    path = tmp_path / "provi-phase7b-lab-pod-nfs.py"
    path.write_text(source)
    loader = importlib.machinery.SourceFileLoader(
        f"phase7b_lab_pod_nfs_{tmp_path.name}", str(path)
    )
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class FakeSystem:
    """Small stateful model for the helper's root networking transaction."""

    def __init__(self, module, *, fail_kdc_probe=False):
        self.module = module
        self.fail_kdc_probe = fail_kdc_probe
        self.fail_firewall_delete = False
        self.calls = []
        self.files = {}
        self.directories = set()
        self.netns = set()
        self.interfaces = set()
        self.routes = {}
        self.chains = {"filter": set(), "nat": set()}
        self.rules = {"filter": [], "nat": []}
        self.active_units = set()
        self.clock = 1_700_000_000

    def log(self, _message):
        pass

    def hostname(self):
        return "lab1"

    def resolve(self, host):
        return {
            "lab-storage.lab.decs.internal": "100.100.100.100",
            "192.168.1.197": "192.168.1.197",
        }[host]

    def boot_id(self):
        return "boot-test"

    def now(self):
        self.clock += 1
        return self.clock

    def sleep(self, _seconds):
        pass

    def lock(self):
        return type("Lock", (), {"close": lambda self: None})()

    def write(self, path, text):
        self.files[path] = text

    def read(self, path):
        return self.files[path]

    def remove(self, path):
        self.files.pop(path, None)

    def records(self):
        return sorted(
            path for path in self.files
            if path.startswith(self.module.STATE_DIR + "/") and path.endswith(".json")
        )

    def makedirs(self, path, _mode):
        self.directories.add(path)

    def rmdir(self, path):
        self.directories.discard(path)

    def exists(self, path):
        netns_prefix = self.module.NETNS_DIR + "/"
        if path.startswith(netns_prefix):
            return path[len(netns_prefix):] in self.netns
        interface_prefix = "/sys/class/net/"
        if path.startswith(interface_prefix):
            return path[len(interface_prefix):] in self.interfaces
        return path in self.files or path in self.directories

    def own_mount_ns(self):
        return "mnt:[self]"

    def mount_views(self):
        return []

    def mountstats(self):
        return ""

    def _iptables(self, argv):
        table = "filter"
        index = 2
        if argv[index:index + 2] == ["-t", "nat"]:
            table = "nat"
            index += 2
        action = argv[index]
        rest = argv[index + 1:]
        if action == "-N":
            self.chains[table].add(rest[0])
        elif action in ("-A", "-I"):
            chain = rest[0]
            rule = rest[1:]
            if action == "-I" and rule and rule[0].isdigit():
                rule = rule[1:]
            self.rules[table].append((chain, tuple(rule)))
        elif action == "-D":
            if self.fail_firewall_delete:
                return 1, "", "injected delete failure"
            target = (rest[0], tuple(rest[1:]))
            if target in self.rules[table]:
                self.rules[table].remove(target)
        elif action == "-F":
            if self.fail_firewall_delete:
                return 1, "", "injected flush failure"
            self.rules[table] = [row for row in self.rules[table] if row[0] != rest[0]]
        elif action == "-X":
            if self.fail_firewall_delete:
                return 1, "", "injected chain delete failure"
            self.chains[table].discard(rest[0])
        elif action == "-S":
            lines = [f"-N {chain}" for chain in sorted(self.chains[table])]
            lines += [f"-A {chain} {' '.join(rule)}" for chain, rule in self.rules[table]]
            return 0, "\n".join(lines) + ("\n" if lines else ""), ""
        return 0, "", ""

    def run(self, argv, timeout=30, check=True, stdin=None):
        del timeout, stdin
        argv = list(argv)
        self.calls.append(argv)
        rc, out, err = 0, "", ""

        if argv[:2] == ["klist", "-s"]:
            pass
        elif argv[:4] == ["ip", "-o", "route", "get"]:
            endpoint = argv[4]
            if endpoint == "100.100.100.100":
                out = f"{endpoint} dev storage0 src 100.100.100.101\n"
            else:
                out = f"{endpoint} dev mgmt0 src 192.168.1.11\n"
        elif argv[:5] == ["ip", "-o", "-4", "addr", "show"]:
            out = ""
        elif argv[:3] == ["ip", "netns", "add"]:
            self.netns.add(argv[3])
            self.routes.setdefault(argv[3], set())
        elif argv[:3] == ["ip", "netns", "del"]:
            self.netns.discard(argv[3])
            self.routes.pop(argv[3], None)
        elif argv[:3] == ["ip", "link", "add"]:
            self.interfaces.add(argv[3])
        elif argv[:3] == ["ip", "link", "del"]:
            self.interfaces.discard(argv[3])
        elif argv[:2] == ["iptables", "-w"]:
            rc, out, err = self._iptables(argv)
        elif argv and argv[0] == "nsenter":
            netns = argv[1].split("/", 3)[-1]
            inner = argv[3:]
            if inner[:3] == ["ip", "route", "add"]:
                self.routes.setdefault(netns, set()).add(inner[3])
            if inner and inner[0] == "nc" and self.fail_kdc_probe:
                rc, err = 1, "injected KDC probe failure"
        elif argv[:3] == ["sysctl", "-n", self.module.SLOT_SYSCTL]:
            out = "128\n"
        elif argv[:2] == ["systemctl", "is-active"]:
            if argv[2] in self.active_units:
                out = "active\n"
            else:
                rc, out = 3, "inactive\n"
        elif argv and argv[0] == "systemd-run":
            unit_arg = next(item for item in argv if item.startswith("--unit="))
            self.active_units.add(unit_arg.split("=", 1)[1])
        elif argv[:2] == ["systemctl", "stop"]:
            self.active_units.discard(argv[2])

        if check and rc != 0:
            raise self.module.Failed(f"{' '.join(argv)} → rc={rc}: {err}")
        return rc, out, err


def record(module, namespace="ailab-operation", pod="pod-a"):
    names = module.names(0)
    return {
        "namespace": namespace,
        "pod": pod,
        "user": "hyrn2",
        "uid": 20003,
        "slot": 0,
        **names,
        "path": module.mount_path(namespace, pod),
        "identifier": "provi-lab1-test",
        "nas_ip": "100.100.100.100",
        "uplink_if": "storage0",
        "node_ip": "100.100.100.101",
        "nfs_host": module.NAS_HOST,
        "kdc_host": module.KDC_HOST,
        "kdc_ip": "192.168.1.197",
        "kdc_uplink_if": "mgmt0",
        "kdc_node_ip": "192.168.1.11",
        "boot_id": "boot-test",
        "created_at": 1_700_000_000,
        "attached_at": 1_700_000_000,
        "phase": "creating",
    }


def call_present(calls, expected):
    return any(call == expected for call in calls)


def test_build_executes_separate_routes_firewall_and_canonical_mount(monkeypatch, tmp_path):
    module = load_pod_nfs(tmp_path)
    system = FakeSystem(module)
    tool = module.Tool(system)
    current = record(module)
    monkeypatch.setattr(module.shutil, "which", lambda _command: None)
    monkeypatch.setattr(tool, "start_gssd", lambda _record: None)
    monkeypatch.setattr(tool, "host_mounted", lambda _record: True)
    monkeypatch.setattr(tool, "sockets", lambda _record: 1)

    tool.build(current)

    net = current["netns"]
    assert call_present(system.calls, module.in_netns(net, "ip", "route", "add", module.NAS_NET, "via", current["host_addr"]))
    assert call_present(system.calls, module.in_netns(net, "ip", "route", "add", module.KDC_NET, "via", current["host_addr"]))
    assert call_present(system.calls, [
        "iptables", "-w", "-t", "nat", "-A", current["nat_chain"],
        "-s", f"{current['peer_addr']}/32", "-d", module.KDC_NET,
        "-o", "mgmt0", "-j", "SNAT", "--to-source", "192.168.1.11",
    ])
    assert call_present(system.calls, [
        "iptables", "-w", "-A", current["fwd_chain"], "-i", current["host_if"],
        "-s", f"{current['peer_addr']}/32", "-d", module.KDC_NET, "-j", "ACCEPT",
    ])
    assert call_present(system.calls, module.in_netns(
        net, "mount", "-t", "nfs4", "-o",
        f"{module.MOUNT_OPTS},addr=100.100.100.100",
        f"{module.NAS_HOST}:{module.NAS_EXPORT}", current["path"],
    ))
    assert not any(call and call[0] == "nmcli" for call in system.calls)


def test_create_failure_after_kdc_rules_removes_routes_chains_and_jumps(monkeypatch, tmp_path):
    module = load_pod_nfs(tmp_path)
    system = FakeSystem(module, fail_kdc_probe=True)
    tool = module.Tool(system)
    monkeypatch.setattr(module.shutil, "which", lambda _command: None)

    with pytest.raises(module.Failed, match="injected KDC probe failure"):
        tool.create("ailab-operation", "pod-failed", "hyrn2", 20003)

    assert system.netns == set()
    assert system.routes == {}
    assert system.chains == {"filter": set(), "nat": set()}
    assert system.rules == {"filter": [], "nat": []}
    assert system.records() == []


def test_teardown_retains_record_on_firewall_residue_then_retries_idempotently(tmp_path):
    module = load_pod_nfs(tmp_path)
    system = FakeSystem(module)
    tool = module.Tool(system)
    current = record(module, pod="pod-residue")
    path = module.record_path(current["namespace"], current["pod"])
    tool.save(current)
    system.netns.add(current["netns"])
    system.routes[current["netns"]] = {module.NAS_NET, module.KDC_NET}
    system.interfaces.add(current["host_if"])
    system.directories.update({current["path"], current["pipefs"]})
    system.chains["filter"].add(current["fwd_chain"])
    system.chains["nat"].add(current["nat_chain"])
    system.rules["filter"].append(("FORWARD", ("-i", current["host_if"], "-j", current["fwd_chain"])))
    system.rules["nat"].append((
        "POSTROUTING",
        ("-s", f"{current['peer_addr']}/32", "-j", current["nat_chain"]),
    ))
    system.fail_firewall_delete = True

    with pytest.raises(module.Failed, match="iptables-(filter|nat)"):
        tool.teardown(current)

    assert path in system.files
    assert current["fwd_chain"] in system.chains["filter"]
    assert current["nat_chain"] in system.chains["nat"]
    # Network namespace removal also removes both endpoint routes even though
    # the record remains for a later idempotent firewall cleanup retry.
    assert current["netns"] not in system.netns
    assert current["netns"] not in system.routes

    system.fail_firewall_delete = False
    tool.teardown(current)

    assert path not in system.files
    assert system.chains == {"filter": set(), "nat": set()}
    assert system.rules == {"filter": [], "nat": []}
