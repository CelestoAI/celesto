"""Live policy tests on a disposable Linux runner, using controlled destinations."""

from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

import pytest
from _util import BOOT_TIMEOUT, require_backend_available, selected_backend

from celesto import Celesto
from celesto.exceptions import CelestoError
from celesto.host.network import NetworkManager
from celesto.storage import MemoryStateManager
from celesto.types import SnapshotType

pytestmark = pytest.mark.e2e


def privileged(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        [*([] if os.geteuid() == 0 else ["sudo", "-n"]), *args],
        check=check,
        capture_output=True,
        text=True,
        timeout=15,
    )


@pytest.fixture
def policy_lab(tmp_path: Path):
    """A routed namespace with two HTTP destinations, a UDP echo service, and
    TCP streams on ports 18083 and 18084 that send ticks until reset."""
    if sys.platform != "linux":
        pytest.skip("Network policy packet tests require Linux")
    privileged("true")  # Fail, do not skip, if a selected Linux runner lacks privileges.
    suffix = secrets.token_hex(3)
    ns, host_if, peer_if = f"np-{suffix}", f"nph{suffix}", f"npp{suffix}"
    octet = secrets.randbelow(250) + 1
    prefix = f"198.18.{octet}"
    gateway, allowed, denied = f"{prefix}.1", f"{prefix}.2", f"{prefix}.3"
    log = tmp_path / "requests.jsonl"
    server = tmp_path / "server.py"
    server.write_text("""import http.server, json, socket, socketserver, threading, time
from pathlib import Path
import sys
log = Path(sys.argv[1])
def record(value):
    with log.open("a") as f: f.write(json.dumps(value) + "\\n")
def feed(conn, port):
    # Stream ticks until the connection breaks, so a test can see when
    # data stops flowing and whether the peer reset the connection.
    address = conn.getsockname()[0]
    record({"stream": port, "address": address, "event": "open"})
    conn.settimeout(0.1)
    tick = 0
    try:
        while True:
            try:
                if not conn.recv(4096):
                    time.sleep(0.1)
            except TimeoutError:
                pass
            conn.sendall(f"tick {tick}\\n".encode())
            tick += 1
    except OSError as error:
        record({"stream": port, "address": address, "event": type(error).__name__})
def stream(listener, port):
    while True:
        conn, _ = listener.accept()
        threading.Thread(target=feed, args=(conn, port), daemon=True).start()
for port in (18083, 18084):
    # Listen before the HTTP readiness endpoint starts, so a ready lab always
    # accepts stream connections. A bind failure stops the responder.
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("0.0.0.0", port))
    listener.listen()
    threading.Thread(target=stream, args=(listener, port), daemon=True).start()
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        record(self.path)
        self.send_response(200); self.end_headers(); self.wfile.write(b"policy-ok")
    def log_message(self, *args): pass
def udp(address):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    # Reply from the address the client contacted, not the namespace's first IP.
    sock.bind((address, 53))
    while True:
        data, addr = sock.recvfrom(4096)
        record(data.decode(errors="replace")); sock.sendto(data, addr)
class Server(http.server.ThreadingHTTPServer):
    def server_bind(self):
        # HTTPServer normally resolves the machine's hostname at bind time.
        # The isolated lab has no real DNS, so avoid that unrelated lookup.
        socketserver.TCPServer.server_bind(self)
        self.server_name = "policy-lab"
        self.server_port = self.server_address[1]
class V6Server(Server):
    address_family = socket.AF_INET6
def serve6(): V6Server(("::", 18082), Handler).serve_forever()
threading.Thread(target=serve6, daemon=True).start()
for address in sys.argv[2:]:
    threading.Thread(target=udp, args=(address,), daemon=True).start()
Server(("0.0.0.0", 18080), Handler).serve_forever()
""")
    process = None
    forwarding_rules: list[tuple[str, str]] = []
    ipv6_forwarding = privileged("sysctl", "-n", "net.ipv6.conf.all.forwarding").stdout.strip()
    try:
        privileged("sysctl", "-w", "net.ipv6.conf.all.forwarding=1")
        privileged("ip", "netns", "add", ns)
        privileged("ip", "link", "add", host_if, "type", "veth", "peer", "name", peer_if)
        privileged("ip", "link", "set", peer_if, "netns", ns)
        privileged("ip", "addr", "add", f"{gateway}/24", "dev", host_if)
        privileged("ip", "link", "set", host_if, "up")
        # Docker runners can default FORWARD to DROP. Permit only this lab's
        # interface through that ambient firewall; Celesto's earlier policy
        # chains still decide which guest packets may reach it.
        for binary in ("iptables", "ip6tables"):
            for direction in ("-i", "-o"):
                privileged(binary, "-w", "-I", "FORWARD", direction, host_if, "-j", "ACCEPT")
                forwarding_rules.append((binary, direction))
        privileged("sysctl", "-w", f"net.ipv6.conf.{host_if}.forwarding=1")
        privileged("sysctl", "-w", f"net.ipv6.conf.{host_if}.disable_ipv6=0")
        privileged("ip", "-6", "addr", "add", "fd00:534d:1::1/64", "dev", host_if, "nodad")
        for address in (allowed, denied):
            privileged("ip", "-n", ns, "addr", "add", f"{address}/24", "dev", peer_if)
        privileged("ip", "-n", ns, "addr", "add", "169.254.111.222/32", "dev", peer_if)
        privileged("ip", "route", "add", "169.254.111.222/32", "dev", host_if)
        privileged("ip", "-n", ns, "link", "set", peer_if, "up")
        privileged(
            "ip", "netns", "exec", ns, "sysctl", "-w", f"net.ipv6.conf.{peer_if}.disable_ipv6=0"
        )
        privileged(
            "ip", "-n", ns, "-6", "addr", "add", "fd00:534d:1::2/64", "dev", peer_if, "nodad"
        )
        privileged("ip", "-n", ns, "-6", "route", "add", "default", "via", "fd00:534d:1::1")
        privileged("ip", "-n", ns, "link", "set", "lo", "up")
        privileged("ip", "-n", ns, "route", "add", "default", "via", gateway)
        process = subprocess.Popen(
            [
                *([] if os.geteuid() == 0 else ["sudo", "-n"]),
                "ip",
                "netns",
                "exec",
                ns,
                sys.executable,
                str(server),
                str(log),
                allowed,
                denied,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        import urllib.request

        # Wait for both listeners and IPv6 neighbor discovery before probing
        # policy behavior. These local lab requests must bypass proxy settings.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        for url in (f"http://{allowed}:18080/ready", "http://[fd00:534d:1::2]:18082/ready"):
            for _ in range(50):
                try:
                    with opener.open(url, timeout=0.2) as response:
                        assert response.read() == b"policy-ok"
                    break
                except OSError:
                    if process.poll() is not None:
                        pytest.fail(f"Policy responder failed: {process.stderr.read().decode()}")
                    time.sleep(0.1)
            else:
                pytest.fail(f"Policy responder did not become ready at {url}")
        # This is a simulated metadata service entirely inside our namespace.
        with urllib.request.urlopen("http://169.254.111.222:18080/ready", timeout=1) as response:
            assert response.read() == b"policy-ok"
        yield allowed, denied, gateway, log, host_if
    finally:
        if process is not None:
            # Kill namespace-owned processes before deleting the namespace.
            result = privileged("ip", "netns", "pids", ns, check=False)
            for pid in result.stdout.split():
                privileged("kill", pid, check=False)
            with suppress(subprocess.TimeoutExpired):
                process.wait(timeout=5)
        for binary, direction in reversed(forwarding_rules):
            privileged(
                binary, "-w", "-D", "FORWARD", direction, host_if, "-j", "ACCEPT", check=False
            )
        privileged("ip", "link", "del", host_if, check=False)
        privileged("ip", "netns", "del", ns, check=False)
        privileged("sysctl", "-w", f"net.ipv6.conf.all.forwarding={ipv6_forwarding}")


@pytest.mark.parametrize("qemu_replies", [False, True], ids=["firecracker", "qemu"])
def test_firewall_packet_contract(policy_lab, qemu_replies):
    """Exercise TCP/UDP, host access, reuse and IPv6 without KVM."""
    allowed, denied, gateway, log, host_if = policy_lab
    suffix = secrets.token_hex(3)
    ns = f"npg-{suffix}"
    tap = f"tap{secrets.randbelow(1000000) + 100000}"
    peer = f"g{suffix}"
    # A test-only point-to-point subnet; no allocated Celesto addresses touched.
    local, guest = "192.0.2.1", "192.0.2.2"
    nm = NetworkManager(host_ip=local)
    reply_server = None
    local_port = None
    vm_id = f"pkt-{suffix}"

    def apply(destinations):
        nm.apply_network_policy(tap, destinations, **({"guest_ip": guest} if qemu_replies else {}))

    def host_request():
        import urllib.request

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        urls = [f"http://{guest}:18080"]
        if local_port is not None:
            urls.append(f"http://127.0.0.1:{local_port}")
        for url in urls:
            with opener.open(url, timeout=2) as response:
                assert response.read() == b"reply-ok", url

    probe = """import socket,sys
family = socket.AF_INET6 if ":" in sys.argv[1] else socket.AF_INET
s=socket.socket(family, socket.SOCK_DGRAM if sys.argv[2]=="udp" else socket.SOCK_STREAM)
s.settimeout(1.5)
if sys.argv[2]=="udp": s.bind(("0.0.0.0", 19001))
try:
 port = 53 if sys.argv[2]=="udp" else (18082 if family==socket.AF_INET6 else 18080)
 s.connect((sys.argv[1], port))
 request = sys.argv[3] if sys.argv[2]=="udp" else "GET /"+sys.argv[3]+" HTTP/1.0\\r\\n\\r\\n"
 s.send(request.encode())
 assert s.recv(4096)
except (OSError,AssertionError): sys.exit(1)
"""

    def reachable(address, protocol="tcp", token="probe"):
        return (
            privileged(
                "ip",
                "netns",
                "exec",
                ns,
                sys.executable,
                "-c",
                probe,
                address,
                protocol,
                token,
                check=False,
            ).returncode
            == 0
        )

    try:
        privileged("ip", "netns", "add", ns)
        privileged("ip", "link", "add", tap, "type", "veth", "peer", "name", peer)
        privileged("ip", "link", "set", peer, "netns", ns)
        privileged("ip", "addr", "add", f"{local}/30", "dev", tap)
        privileged("ip", "link", "set", tap, "up")
        # The real TAP preparation enables this for localhost forwarding.
        privileged("sysctl", "-w", f"net.ipv4.conf.{tap}.route_localnet=1")
        privileged("sysctl", "-w", f"net.ipv6.conf.{tap}.forwarding=1")
        privileged("ip", "-n", ns, "addr", "add", f"{guest}/30", "dev", peer)
        privileged("ip", "-n", ns, "link", "set", peer, "up")
        privileged("ip", "-n", ns, "route", "add", "default", "via", local)
        privileged("sysctl", "-w", f"net.ipv6.conf.{tap}.disable_ipv6=0")
        privileged(
            "ip", "netns", "exec", ns, "sysctl", "-w", f"net.ipv6.conf.{peer}.disable_ipv6=0"
        )
        privileged("ip", "-6", "addr", "add", "fd00:534d:2::1/64", "dev", tap, "nodad")
        privileged("ip", "-n", ns, "-6", "addr", "add", "fd00:534d:2::2/64", "dev", peer, "nodad")
        privileged("ip", "-n", ns, "-6", "route", "add", "default", "via", "fd00:534d:2::1")
        apply(None)
        nm.setup_nat(tap)
        if qemu_replies:
            reply_server = subprocess.Popen(
                [
                    *([] if os.geteuid() == 0 else ["sudo", "-n"]),
                    "ip",
                    "netns",
                    "exec",
                    ns,
                    sys.executable,
                    "-c",
                    "import socket\n"
                    "s=socket.socket(); s.bind(('0.0.0.0',18080)); s.listen()\n"
                    "while True:\n"
                    " c,_=s.accept(); c.recv(4096); "
                    "c.sendall(b'HTTP/1.0 200 OK\\r\\nContent-Length: 8\\r\\n\\r\\nreply-ok'); "
                    "c.close()\n",
                ]
            )
            for attempt in range(50):
                try:
                    host_request()
                    break
                except OSError:
                    if attempt == 49:
                        raise
                    time.sleep(0.02)
            import socket

            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                local_port = listener.getsockname()[1]
            nm.setup_local_port_forward(vm_id, guest, local_port, 18080)
            host_request()
        assert reachable(allowed, token="open"), privileged("nft", "list", "ruleset").stdout
        assert reachable("fd00:534d:1::2", token="ipv6-open"), "\n".join(
            (
                privileged("nft", "list", "ruleset").stdout,
                privileged("ip", "-6", "neigh").stdout,
                privileged("ip", "-n", ns, "-6", "neigh").stdout,
                privileged("ip", "-6", "route").stdout,
                privileged("ip", "-n", ns, "-6", "route").stdout,
                privileged("sysctl", "-n", "net.ipv6.conf.all.forwarding").stdout,
            )
        )
        assert not reachable("169.254.111.222", token="metadata-denied")
        assert reachable(allowed, "udp", "dns-open")
        # Temporarily model another sandbox's routed interface, then restore it.
        neighbor_tap = f"tap{secrets.randbelow(1000000) + 2000000}"
        privileged("ip", "link", "set", host_if, "name", neighbor_tap)
        try:
            # Keep the ambient firewall permissive for the renamed lab too,
            # so only Celesto's isolation rule can make this probe fail.
            for direction in ("-i", "-o"):
                privileged(
                    "iptables", "-w", "-I", "FORWARD", direction, neighbor_tap, "-j", "ACCEPT"
                )
            assert not reachable(allowed, token="neighbor-denied")
        finally:
            for direction in ("-i", "-o"):
                privileged(
                    "iptables",
                    "-w",
                    "-D",
                    "FORWARD",
                    direction,
                    neighbor_tap,
                    "-j",
                    "ACCEPT",
                    check=False,
                )
            privileged("ip", "link", "set", neighbor_tap, "name", host_if)
        assert reachable(allowed, token="neighbor-restored")
        apply([allowed])
        if qemu_replies:
            host_request()
        assert reachable(allowed, token="allowed")
        assert not reachable("fd00:534d:1::2", token="ipv6-restricted")
        assert reachable(allowed, "udp", "dns-allowed")
        assert not reachable(denied, token="denied")
        # A guest changing its own source address cannot escape the interface policy.
        privileged("ip", "route", "add", "192.0.2.4/32", "dev", tap)
        privileged("ip", "-n", ns, "addr", "add", "192.0.2.4/32", "dev", peer)
        privileged("ip", "-n", ns, "route", "replace", "default", "via", local, "src", "192.0.2.4")
        assert reachable(allowed, token="spoof-allowed")
        assert not reachable(denied, token="spoof-denied")
        privileged("ip", "-n", ns, "route", "replace", "default", "via", local, "src", guest)
        assert not reachable(denied, "udp", "dns-denied")
        # Invalid replacement must leave the old policy intact, not flush it.
        with pytest.raises(CelestoError):
            nm._run_nft_script(nm._network_policy_script(tap, None) + "invalid nft syntax\n")
        assert not reachable(denied, token="failed-update")
        assert reachable(allowed, token="old-policy")
        if qemu_replies:
            host_request()
        apply([])
        if qemu_replies:
            host_request()
        # Even an accidental subsequent blanket NAT permission cannot bypass off.
        nm.setup_nat(tap)
        assert not reachable(allowed, token="off")
        assert not reachable("fd00:534d:1::2", token="ipv6-off")
        assert not reachable(allowed, "udp", "dns-off")
        # Host-addressed probes must hit the input drop, independently of a listener.
        assert not reachable(local, token="host-off")
        privileged("ip", "addr", "add", "2001:db8:123::1/64", "dev", tap, "nodad")
        privileged("ip", "-n", ns, "addr", "add", "2001:db8:123::2/64", "dev", peer, "nodad")
        assert not reachable("2001:db8:123::1", token="ipv6-off")
        # Counters prove the IPv6/input probes reached policy, not a missing route.
        rules = privileged("nft", "-j", "list", "table", "inet", nm._policy_table(tap)).stdout
        counters = [
            expr["counter"]["packets"]
            for item in json.loads(rules)["nftables"]
            for expr in item.get("rule", {}).get("expr", [])
            if "counter" in expr and item.get("rule", {}).get("chain") == "input"
        ]
        assert sum(counters) > 0
        nm.remove_network_policy(tap)
        apply([denied])
        if qemu_replies:
            host_request()
        assert reachable(denied, token="reused")
        assert not reachable(allowed, token="stale")
        requests = log.read_text()
        for blocked in (
            '"/denied"',
            '"dns-denied"',
            '"/off"',
            '"dns-off"',
            '"/stale"',
            '"/neighbor-denied"',
            '"/failed-update"',
            '"/ipv6-restricted"',
            '"/ipv6-off"',
        ):
            assert blocked not in requests
    finally:
        if local_port is not None:
            nm.cleanup_all_local_port_forwards(vm_id)
        if reply_server is not None:
            for pid in privileged("ip", "netns", "pids", ns, check=False).stdout.split():
                privileged("kill", pid, check=False)
            with suppress(subprocess.TimeoutExpired):
                reply_server.wait(timeout=5)
        privileged("ip", "link", "del", tap, check=False)
        with suppress(Exception):
            nm.remove_network_policy(tap)
        with suppress(Exception):
            nm.cleanup_nat_rules(tap)
        privileged("ip", "netns", "del", ns, check=False)


@pytest.mark.parametrize("mode", ["off", "restricted"])
def test_firecracker_policy_lifecycle(policy_lab, request, tmp_path, monkeypatch, mode):
    if selected_backend(request.config) == "qemu":
        pytest.skip("Explicit policy currently ships on Firecracker only")
    require_backend_available("firecracker", request.config, sandbox_name="network-policy")
    allowed, denied, gateway, log, host_if = policy_lab
    settings = {"mode": mode}
    if mode == "restricted":
        settings["allowed_cidrs"] = [allowed]
    data_dir = tmp_path / "runtime"
    inventory = MemoryStateManager(data_dir)
    sandbox = Celesto(
        backend="firecracker",
        os="alpine",
        comm_channel="vsock",
        internet_settings={"mode": "open"},
        data_dir=data_dir,
        state_manager=inventory,
    )
    restored = None
    snapshot = None
    evidence: dict[str, object] = {"mode": mode, "allowed": allowed, "denied": denied}
    checks: list[str] = []
    evidence["checks_passed"] = checks
    try:
        sandbox.start(boot_timeout=BOOT_TIMEOUT)
        stale_handle = Celesto.from_id(sandbox.vm_id, data_dir=data_dir, state_manager=inventory)
        open_probe = f"wget -T 1 -qO- http://{denied}:18080/vm-open"
        assert sandbox.run(open_probe).stdout == "policy-ok"

        apply_script = NetworkManager._run_nft_script

        def reject_policy(self, script):
            if "celesto_policy_" in script:
                script += "\ninvalid nft syntax\n"
            return apply_script(self, script)

        with monkeypatch.context() as patch:
            patch.setattr(NetworkManager, "_run_nft_script", reject_policy)
            with pytest.raises(CelestoError):
                sandbox.update_network_policy(settings)
        assert inventory.get_vm(sandbox.vm_id).config.internet_settings.mode == "open"
        assert sandbox.run(open_probe).stdout == "policy-ok"
        evidence["rejected_install_kept_open_policy"] = True

        def check_lifecycle_conflict(self, script):
            if "celesto_policy_" in script:
                with pytest.raises(CelestoError, match="busy"):
                    stale_handle.pause()
                with pytest.raises(CelestoError, match="busy"):
                    stale_handle._sdk.ensure_network_connectivity(stale_handle.info)
            return apply_script(self, script)

        with monkeypatch.context() as patch:
            patch.setattr(NetworkManager, "_run_nft_script", check_lifecycle_conflict)
            effective = sandbox.update_network_policy(settings)
        assert effective.mode == mode
        assert inventory.get_vm(sandbox.vm_id).config.internet_settings == effective
        evidence["effective_policy"] = effective.model_dump(mode="json")
        stale_handle._sdk.ensure_network_connectivity(stale_handle.info)
        # Valid against the handle's cached open policy, wider than the saved one.
        wider = {"mode": "restricted", "allowed_cidrs": [allowed, denied]}
        with pytest.raises(CelestoError, match="cannot broaden"):
            stale_handle.update_network_policy(wider)
        evidence["stale_handle_widening_refused"] = True
        payload = tmp_path / "payload"
        payload.write_bytes(b"network-off-file-transfer")
        sandbox.upload_file(str(payload), "/tmp/policy-payload")
        output = tmp_path / "downloaded"
        sandbox.download_file("/tmp/policy-payload", str(output))
        assert output.read_bytes() == payload.read_bytes()

        def check(vm, stage: str):
            vm.upload_file(str(payload), "/tmp/policy-payload")
            vm.download_file("/tmp/policy-payload", str(output))
            assert output.read_bytes() == payload.read_bytes()
            assert vm.run("printf control-ok").stdout == "control-ok"
            result = vm.run(f"wget -T 1 -qO- http://{allowed}:18080/vm-allowed", timeout=5)
            assert (result.exit_code == 0) is (mode == "restricted")
            assert (
                vm.run(f"wget -T 1 -qO- http://{denied}:18080/vm-denied", timeout=5).exit_code != 0
            )
            checks.append(stage)

        check(stale_handle, "stale_handle")
        stale_handle.close()
        sandbox.pause()
        sandbox.resume()
        check(sandbox, "after_pause_resume")
        sandbox.stop()
        sandbox.start(boot_timeout=BOOT_TIMEOUT)
        check(sandbox, "after_restart")
        snapshot = sandbox.snapshot(snapshot_type=SnapshotType.DISK)
        assert snapshot.vm_config.internet_settings == effective
        sandbox.stop()
        sandbox.delete()
        restored = Celesto.from_snapshot(
            snapshot.snapshot_id,
            backend="firecracker",
            resume_vm=True,
            data_dir=data_dir,
            state_manager=inventory,
        )
        check(restored, "after_snapshot_restore")
        requests = log.read_text()
        assert '"/vm-open"' in requests
        assert '"/vm-denied"' not in requests
        evidence["denied_requests_reached_server"] = False
    finally:
        with suppress(Exception):
            evidence["requests"] = log.read_text().splitlines()
        target = restored or sandbox
        with suppress(Exception):
            target.stop()
        with suppress(Exception):
            target.delete()
        if snapshot is not None:
            with suppress(Exception):
                target._sdk.delete_snapshot(snapshot.snapshot_id)
        evidence_dir = Path(os.environ.get("CELESTO_E2E_ARTIFACT_DIR", str(tmp_path)))
        evidence_dir.mkdir(parents=True, exist_ok=True)
        (evidence_dir / f"policy-lifecycle-{mode}-{sandbox.vm_id}.json").write_text(
            json.dumps(evidence, indent=2) + "\n"
        )


def test_firecracker_policy_change_ends_open_connections(policy_lab, request, tmp_path):
    """Tightening resets open connections to removed destinations and keeps the rest.

    Three connections are open before the change:
    - chatty: the computer keeps writing to a destination being removed.
    - quiet: the computer only reads from a destination being removed.
    - kept: the computer keeps writing to a destination that stays allowed.
    """
    if selected_backend(request.config) == "qemu":
        pytest.skip("Runtime policy changes ship on Firecracker only")
    require_backend_available("firecracker", request.config, sandbox_name="policy-reset")
    removed, kept, _gateway, log, _host_if = policy_lab
    data_dir = tmp_path / "runtime"
    sandbox = Celesto(
        backend="firecracker",
        os="alpine",
        comm_channel="vsock",
        internet_settings={"mode": "open"},
        data_dir=data_dir,
        state_manager=MemoryStateManager(data_dir),
    )
    pinger = "(while true; do echo ping; sleep 0.2; done)"
    streams = {
        "chatty": f"{pinger} | nc {removed} 18083",
        "quiet": f"sleep 3600 | nc {removed} 18084",
        "kept": f"{pinger} | nc {kept} 18083",
    }
    evidence: dict[str, object] = {"removed": removed, "kept": kept}

    def received(name: str) -> int:
        return int(sandbox.run(f"wc -c < /tmp/{name}.out").stdout.strip() or 0)

    def exited(name: str) -> bool:
        return sandbox.run(f"test -s /tmp/{name}.exit").exit_code == 0

    def exit_code(name: str) -> int:
        return int(sandbox.run(f"cat /tmp/{name}.exit").stdout.strip())

    def resets_sent() -> dict[str, int]:
        """Read the policy's TCP reset counters for each direction."""
        tap = sandbox.info.network.tap_device
        listing = privileged("nft", "list", "table", "inet", f"celesto_policy_{tap}").stdout
        counts = {"to_computer": 0, "to_remote": 0}
        for line in listing.splitlines():
            match = re.search(r"counter packets (\d+) .*reject with tcp reset", line)
            if match:
                key = "to_computer" if f'iifname "{tap}"' in line else "to_remote"
                counts[key] = int(match.group(1))
        return counts

    def server_events() -> list[dict]:
        lines = (json.loads(line) for line in log.read_text().splitlines())
        return [line for line in lines if isinstance(line, dict) and "stream" in line]

    def wait_for(condition, timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return True
            time.sleep(0.2)
        return condition()

    try:
        sandbox.start(boot_timeout=BOOT_TIMEOUT)
        for name, command in streams.items():
            script = f"{command} >/tmp/{name}.out 2>/tmp/{name}.err; echo $? >/tmp/{name}.exit"
            sandbox.run(f"setsid sh -c {shlex.quote(script)} </dev/null >/dev/null 2>&1 &")
        assert wait_for(lambda: all(received(name) > 0 for name in streams)), server_events()

        started = time.monotonic()
        sandbox.update_network_policy({"mode": "restricted", "allowed_cidrs": [kept]})
        evidence["update_seconds"] = round(time.monotonic() - started, 3)

        # The computer writes on "chatty", so its next packet gets a reset
        # from the firewall. BusyBox nc exits 0 on a reset, so the firewall's
        # own reset counter is the proof, not the exit status.
        assert wait_for(lambda: exited("chatty")), "The open connection was not reset"
        assert resets_sent()["to_computer"] > 0

        # The server writes on "quiet", so the firewall resets the server
        # there, and nothing more reaches the computer.
        def quiet_failed() -> bool:
            return any(
                event.get("stream") == 18084
                and event.get("address") == removed
                and event.get("event") != "open"
                for event in server_events()
            )

        assert wait_for(quiet_failed), server_events()
        assert resets_sent()["to_remote"] > 0
        evidence["resets_sent"] = resets_sent()
        quiet_bytes = received("quiet")
        time.sleep(1.0)
        assert received("quiet") == quiet_bytes, "Data still reached the computer"
        # A connection to a destination that stays allowed keeps flowing.
        kept_bytes = received("kept")
        time.sleep(1.0)
        assert received("kept") > kept_bytes
        assert not exited("kept")
        # Commands still work, and a new blocked connection fails at once
        # instead of waiting for its timeout.
        assert sandbox.run("printf control-ok").stdout == "control-ok"
        started = time.monotonic()
        blocked = sandbox.run(f"wget -T 10 -qO- http://{removed}:18080/after-reset", timeout=20)
        blocked_seconds = round(time.monotonic() - started, 3)
        evidence["blocked_seconds"] = blocked_seconds
        assert blocked.exit_code != 0
        assert blocked_seconds < 5, "The blocked connection waited instead of being reset"
        assert '"/after-reset"' not in log.read_text()
        evidence["streams"] = {
            name: {
                "bytes": received(name),
                "exit_code": exit_code(name) if exited(name) else None,
                "error": sandbox.run(f"cat /tmp/{name}.err").stdout.strip(),
            }
            for name in streams
        }
    finally:
        with suppress(Exception):
            evidence["server_events"] = server_events()
        with suppress(Exception):
            sandbox.stop()
        with suppress(Exception):
            sandbox.delete()
        evidence_dir = Path(os.environ.get("CELESTO_E2E_ARTIFACT_DIR", str(tmp_path)))
        evidence_dir.mkdir(parents=True, exist_ok=True)
        (evidence_dir / f"policy-reset-{sandbox.vm_id}.json").write_text(
            json.dumps(evidence, indent=2) + "\n"
        )


@pytest.mark.parametrize("mode", ["off", "restricted"])
def test_firecracker_policy_install_failure(policy_lab, request, tmp_path, monkeypatch, mode):
    """An actual nft rejection prevents start/restore; removing the fault recovers."""
    if selected_backend(request.config) == "qemu":
        pytest.skip("Explicit policy currently ships on Firecracker only")
    require_backend_available("firecracker", request.config, sandbox_name="policy-failure")
    allowed, *_ = policy_lab
    settings = {"mode": mode}
    if mode == "restricted":
        settings["allowed_cidrs"] = [allowed]
    inventory = MemoryStateManager(tmp_path / "inventory")
    sandbox = Celesto(
        backend="firecracker",
        os="alpine",
        comm_channel="vsock",
        internet_settings=settings,
        state_manager=inventory,
    )
    restored = snapshot = None
    run_nft = NetworkManager._run_nft_script

    def reject_policy(self, script):
        if "celesto_policy_" in script:
            script += "\ninvalid nft syntax\n"
        return run_nft(self, script)

    def firecracker_pids():
        return set(privileged("pgrep", "-x", "firecracker", check=False).stdout.split())

    try:
        before = firecracker_pids()
        with monkeypatch.context() as patch:
            patch.setattr(NetworkManager, "_run_nft_script", reject_policy)
            with pytest.raises(CelestoError):
                sandbox.start(boot_timeout=BOOT_TIMEOUT)
        assert firecracker_pids() == before, "Failed policy installation launched Firecracker"
        sandbox.start(boot_timeout=BOOT_TIMEOUT)
        assert sandbox.run("printf recovered").stdout == "recovered"
        snapshot = sandbox.snapshot(snapshot_type=SnapshotType.DISK)
        sandbox.stop()
        sandbox.delete()
        before = firecracker_pids()
        with monkeypatch.context() as patch:
            patch.setattr(NetworkManager, "_run_nft_script", reject_policy)
            with pytest.raises(CelestoError):
                Celesto.from_snapshot(
                    snapshot.snapshot_id,
                    backend="firecracker",
                    resume_vm=True,
                    state_manager=inventory,
                )
        assert firecracker_pids() == before, "Failed restore policy launched Firecracker"
        restored = Celesto.from_snapshot(
            snapshot.snapshot_id,
            backend="firecracker",
            resume_vm=True,
            state_manager=inventory,
        )
        assert restored.run("printf restored").stdout == "restored"
    finally:
        target = restored or sandbox
        with suppress(Exception):
            target.delete()
        if snapshot is not None:
            with suppress(Exception):
                target._sdk.delete_snapshot(snapshot.snapshot_id)
