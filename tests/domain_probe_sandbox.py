"""Run the domain probe and watch.py against local fixture servers.

Started by tests/test_domain_probe.py inside a private user, network and
mount namespace (`unshare -rnm`), so neither program can reach the real
network and ports 80 and 443 can be bound without privileges:

    unshare -rnm python3 -I tests/domain_probe_sandbox.py SCENARIOS.json OUT.json

Inside the namespace:
- the loopback interface is the only network;
- /etc/hosts is replaced so rdap.verisign.com is 127.0.0.1;
- a fixture CA signs every certificate and is the only trusted root;
- `dig` is tests/fixtures/domain/bin/dig, answering from scenario data.

A scenario runs the probe (and watch.py) directly, the dispatcher once
on an inline config ("dispatch_config"), or the dispatcher several times
on a saved config file ("dispatch_config_file" + "dispatch_runs").
"""

import http.server
import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / "domain-monitor" / "domain-probe.sh"
WATCH = ROOT / "domain-monitor" / "watch.py"
DISPATCH = ROOT / "domain-monitor" / "domain-dispatch.sh"
FAKE_BIN = ROOT / "tests" / "fixtures" / "domain" / "bin"
DOMAIN = "vivekshyamm.com"
WWW = f"www.{DOMAIN}"
RDAP_HOST = "rdap.verisign.com"
RDAP_PATH = f"/com/v1/domain/{DOMAIN}"
DEFAULT_BODY = "<html><body><h1>Vivek Shyam</h1></body></html>"

CERTS = {  # name -> (subject alternative names, days valid)
    "apex": ([DOMAIN], 80),
    "apex_expiring": ([DOMAIN], 10),
    "apex_and_www": ([DOMAIN, WWW], 80),
    "rdap": ([RDAP_HOST], 80),
}

STATE = {"scenario": None, "contexts": {}}


def isolated():
    """True only when loopback is the sole network interface."""
    # if_nameindex asks the kernel about this namespace; /sys/class/net
    # would still show the host's interfaces without a sysfs remount.
    return [name for _, name in socket.if_nameindex()] == ["lo"]


def run(*args, **kwargs):
    return subprocess.run(args, check=True, capture_output=True, text=True, **kwargs)


def make_certificates(directory):
    ca_key, ca_pem = directory / "ca.key", directory / "ca.pem"
    run("openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
        "-nodes", "-keyout", ca_key, "-out", ca_pem, "-days", "2",
        "-subj", "/CN=InfraGuard Fixture CA",
        "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    paths = {}
    for name, (sans, days) in CERTS.items():
        key, csr, pem, ext = (directory / f"{name}.{suffix}"
                              for suffix in ("key", "csr", "pem", "ext"))
        ext.write_text(
            "basicConstraints=critical,CA:FALSE\n"
            "keyUsage=critical,digitalSignature\n"
            "extendedKeyUsage=serverAuth\n"
            "subjectKeyIdentifier=hash\n"
            "authorityKeyIdentifier=keyid,issuer\n"
            f"subjectAltName={','.join('DNS:' + s for s in sans)}\n")
        run("openssl", "req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
            "-nodes", "-keyout", key, "-out", csr, "-subj", f"/CN={sans[0]}")
        run("openssl", "x509", "-req", "-in", csr, "-CA", ca_pem, "-CAkey", ca_key,
            "-set_serial", str(int.from_bytes(os.urandom(8), "big")),
            "-days", str(days), "-extfile", ext, "-out", pem)
        paths[name] = (pem, key)
    return ca_pem, paths


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 (http.server naming)
        scenario = STATE["scenario"]
        host = (self.headers.get("Host") or "").split(":")[0].lower()
        scheme = "https" if isinstance(self.connection, ssl.SSLSocket) else "http"
        if host == RDAP_HOST and self.path == RDAP_PATH:
            spec = scenario["rdap"]
            body = spec["raw"] if "raw" in spec else json.dumps(spec["json"])
            self.reply(spec.get("status", 200), body, None, "application/rdap+json")
            return
        spec = scenario.get("responses", {}).get(f"{scheme} {host}", {})
        self.reply(spec.get("status", 200), spec.get("body", DEFAULT_BODY),
                   spec.get("location"), "text/html")

    def reply(self, status, body, location, content_type):
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if location:
            self.send_header("Location", location)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass  # clients that reject the certificate abort the handshake


class TLSServer(Server):
    def get_request(self):
        sock, address = super().get_request()
        # Handshake in the handler thread, not the accept loop.
        return STATE["contexts"]["default"].wrap_socket(
            sock, server_side=True, do_handshake_on_connect=False), address

    def finish_request(self, request, client_address):
        try:
            request.do_handshake()
        except (ssl.SSLError, OSError):
            return
        super().finish_request(request, client_address)


class Server6(Server):
    address_family = socket.AF_INET6


class TLSServer6(TLSServer):
    address_family = socket.AF_INET6


def sni(sslobj, server_name, _context):
    context = STATE["contexts"].get(server_name or "")
    if context is not None:
        sslobj.context = context


def context_for(pem, key):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem, key)
    context.sni_callback = sni
    return context


def start_servers():
    servers = [Server(("127.0.0.1", 80), Handler), TLSServer(("127.0.0.1", 443), Handler)]
    ipv6 = True
    try:
        servers += [Server6(("::1", 80), Handler), TLSServer6(("::1", 443), Handler)]
    except OSError:
        ipv6 = False
    for server in servers:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    return ipv6


def write_zone(path, scenario):
    path.write_text(json.dumps(scenario["dns"]))


def run_program(command, env):
    result = subprocess.run(command, capture_output=True, text=True, env=env,
                            timeout=120, check=False)
    output = None
    if result.stdout.strip():
        try:
            output = json.loads(result.stdout.strip().splitlines()[-1])
        except ValueError:
            output = None
    return {"rc": result.returncode, "stdout": result.stdout, "stderr": result.stderr,
            "document": output}


def run_dispatcher(scenario, tmp, env):
    """One dispatcher run with the real probe; returns the spooled documents."""
    state = tmp / f"state-{scenario['name']}"
    config = tmp / f"config-{scenario['name']}.json"
    config.write_text(json.dumps(scenario["dispatch_config"]))
    result = subprocess.run([str(DISPATCH), "run", "--config", str(config),
                             "--now", scenario["now"]],
                            capture_output=True, text=True, timeout=300, check=False,
                            env=dict(env, INFRAGUARD_STATE_DIR=str(state)))
    spool = sorted((state / "domain" / "spool").glob("[0-9]*.json"))
    return {"rc": result.returncode, "stderr": result.stderr,
            "documents": [json.loads(p.read_text()) for p in spool]}


def run_dispatch_sequence(scenario, tmp, env):
    """Dispatcher runs, in order, on one saved configuration file (used
    in place, read only) with one state directory, so claims carry over
    between runs. A run may replace the web responses for its minute.
    Returns, per run, the documents that run added to the spool."""
    state = tmp / f"state-{scenario['name']}"
    spool_dir, seen, runs = state / "domain" / "spool", set(), []
    for step in scenario["dispatch_runs"]:
        STATE["scenario"] = dict(scenario, responses=step.get("responses", {}))
        result = subprocess.run([str(DISPATCH), "run", "-v",
                                 "--config", scenario["dispatch_config_file"],
                                 "--now", step["now"]],
                                capture_output=True, text=True, timeout=300, check=False,
                                env=dict(env, INFRAGUARD_STATE_DIR=str(state)))
        added = [p for p in sorted(spool_dir.glob("[0-9]*.json")) if p.name not in seen]
        seen.update(p.name for p in added)
        runs.append({"now": step["now"], "rc": result.returncode, "stderr": result.stderr,
                     "documents": [json.loads(p.read_text()) for p in added]})
    STATE["scenario"] = scenario
    return runs


def main(scenarios_path, out_path):
    if not isolated():
        sys.exit("refusing to run: not inside a private network namespace")
    run("ip", "link", "set", "lo", "up")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        hosts = tmp / "hosts"
        hosts.write_text(f"127.0.0.1 localhost {RDAP_HOST}\n::1 localhost ip6-localhost\n")
        run("mount", "--bind", hosts, "/etc/hosts")
        ca_pem, certs = make_certificates(tmp)
        contexts = {name: context_for(*paths) for name, paths in certs.items()}
        STATE["contexts"][RDAP_HOST] = contexts["rdap"]
        ipv6 = start_servers()

        (tmp / "home").mkdir()
        (tmp / "certs").mkdir()
        zone = tmp / "zone.json"
        env = {"PATH": f"{FAKE_BIN}:{os.environ['PATH']}", "HOME": str(tmp / "home"),
               "LC_ALL": "C", "TMPDIR": str(tmp), "IG_FAKE_DNS": str(zone),
               "SSL_CERT_FILE": str(ca_pem), "SSL_CERT_DIR": str(tmp / "certs"),
               "CURL_CA_BUNDLE": str(ca_pem)}

        results = {"ipv6": ipv6}
        for scenario in json.loads(Path(scenarios_path).read_text()):
            if scenario.get("needs_ipv6") and not ipv6:
                results[scenario["name"]] = {"skipped": "IPv6 loopback unavailable"}
                continue
            STATE["scenario"] = scenario
            cert = contexts[scenario.get("cert", "apex")]
            STATE["contexts"]["default"] = cert
            STATE["contexts"][DOMAIN] = cert
            write_zone(zone, scenario)
            if "dispatch_runs" in scenario:
                results[scenario["name"]] = {"runs": run_dispatch_sequence(scenario, tmp, env)}
                continue
            if "dispatch_config" in scenario:
                results[scenario["name"]] = {"dispatch": run_dispatcher(scenario, tmp, env)}
                continue
            args = scenario.get("args", [])
            entry = {"probe": run_program([str(PROBE), "--slot", "2026-11-25T10:00:00Z",
                                           *scenario.get("probe_args", []), *args], env)}
            if not scenario.get("probe_only"):
                entry["python"] = run_program(
                    [sys.executable, "-I", str(WATCH), "--once", *args], env)
            results[scenario["name"]] = entry
        Path(out_path).write_text(json.dumps(results))


if __name__ == "__main__":
    main(*sys.argv[1:3])
