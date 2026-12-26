import json
import re
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from time import monotonic, sleep
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


POLL_SECONDS = 60
NONCE_STALL_SECONDS = 3600
RPC_TIMEOUT = 8
WITHDRAWABLE_PAYMENT_SELECTOR = "0xe2e40317"  # withdrawablePayment(address)
ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
METRIC_HEADERS = (
    "# HELP pli_reward_poll_success Whether the last reward read succeeded.\n"
    "# TYPE pli_reward_poll_success gauge\n"
    "# HELP pli_withdrawable_rewards Current withdrawable rewards in PLI.\n"
    "# TYPE pli_withdrawable_rewards gauge\n"
    "# HELP pli_wallet_nonce Transaction count by wallet and block tag.\n"
    "# TYPE pli_wallet_nonce gauge\n"
    "# HELP pli_wallet_nonce_poll_success Whether the last nonce read succeeded.\n"
    "# TYPE pli_wallet_nonce_poll_success gauge\n"
    "# HELP pli_wallet_latest_nonce_stalled Whether latest nonce was unchanged for one hour of successful reads.\n"
    "# TYPE pli_wallet_latest_nonce_stalled gauge\n"
)


def jobs_by_node(nodes):
    if not isinstance(nodes, list) or not nodes:
        raise ValueError("nodes must be a non-empty list")
    seen_nodes = set()
    jobs = []
    for index, node in enumerate(nodes):
        location = f"nodes[{index}]"
        if not isinstance(node, dict):
            raise ValueError(f"{location} must be an object")
        label = node.get("node")
        if not isinstance(label, str) or not label.strip():
            raise ValueError(f"{location}.node must be a non-empty string")
        if label in seen_nodes:
            raise ValueError(f"{location}.node duplicates an existing node")
        seen_nodes.add(label)
        node_jobs = node.get("jobs")
        if not isinstance(node_jobs, list) or not node_jobs:
            raise ValueError(f"{location}.jobs must be a non-empty list")
        for job_index, job in enumerate(node_jobs):
            if not isinstance(job, dict):
                raise ValueError(f"{location}.jobs[{job_index}] must be an object")
            jobs.append({
                "node": label,
                "nodeAddress": node.get("nodeAddress"),
                "job_spec_id": job.get("job_spec_id"),
                "contractAddress": job.get("contractAddress"),
                "senderAddress": node.get("senderAddress", node.get("nodeAddress")),
            })
    return jobs


def load_config(path):
    rpc, jobs, _ = load_monitor_config(path)
    return rpc, jobs


def load_monitor_config(path):
    config = json.loads(path.read_text())
    rpc = config["rpc"]
    url = urlsplit(rpc)
    if url.scheme not in ("http", "https") or not url.hostname:
        raise ValueError("rpc must be an HTTP(S) URL")
    if "nodes" in config and "jobs" in config:
        raise ValueError("use either nodes or legacy top-level jobs")
    jobs = jobs_by_node(config["nodes"]) if "nodes" in config else config.get("jobs")
    if not isinstance(jobs, list) or not jobs:
        raise ValueError("jobs must be a non-empty list")
    seen = set()
    for index, job in enumerate(jobs):
        if not isinstance(job, dict):
            raise ValueError(f"jobs[{index}] must be an object")
        for field in ("node", "job_spec_id"):
            if not isinstance(job.get(field), str) or not job[field].strip():
                raise ValueError(f"jobs[{index}].{field} must be a non-empty string")
        address_fields = ("nodeAddress", "contractAddress")
        if "senderAddress" in job:
            address_fields += ("senderAddress",)
        for field in address_fields:
            value = job.get(field)
            if not isinstance(value, str) or not ADDRESS.fullmatch(value):
                raise ValueError(f"jobs[{index}].{field} must be a 0x-prefixed address")
        key = (job["node"], job["job_spec_id"])
        if key in seen:
            raise ValueError(f"jobs[{index}] duplicates a node and job_spec_id")
        seen.add(key)
    node_names = {}
    for job in jobs:
        wallet = job.get("senderAddress", job["nodeAddress"]).lower()
        node_names.setdefault(wallet, set()).add(job["node"])

    nodes = config.get("nodes", [])
    if any("nonceWallet" in node for node in nodes):
        enabled = set()
        for index, node in enumerate(nodes):
            monitor = node.get("nonceWallet", False)
            if not isinstance(monitor, bool):
                raise ValueError(f"nodes[{index}].nonceWallet must be true or false")
            if monitor:
                enabled.add(node["node"])
        wallets = {
            wallet: sorted(names & enabled)
            for wallet, names in node_names.items()
            if names & enabled
        }
    elif "nonceWallets" in config:
        wallets = config["nonceWallets"]
        if not isinstance(wallets, list):
            raise ValueError("nonceWallets must be a list")
        for index, wallet in enumerate(wallets):
            if not isinstance(wallet, str) or not ADDRESS.fullmatch(wallet):
                raise ValueError(f"nonceWallets[{index}] must be a 0x-prefixed address")
        wallets = {
            wallet: sorted(node_names.get(wallet, {wallet}))
            for wallet in {address.lower() for address in wallets}
        }
    else:
        wallets = {wallet: sorted(names) for wallet, names in node_names.items()}
    return rpc, jobs, wallets


def rpc_result(rpc, method, params):
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": method,
        "params": params,
    }
    request = Request(
        rpc, json.dumps(payload).encode(), {"Content-Type": "application/json"}
    )
    with urlopen(request, timeout=RPC_TIMEOUT) as response:
        reply = json.load(response)
    return reply.get("result") if isinstance(reply, dict) else None


def read_reward(rpc, job):
    data = WITHDRAWABLE_PAYMENT_SELECTOR + job["nodeAddress"][2:].lower().zfill(64)
    result = rpc_result(rpc, "eth_call", [{"to": job["contractAddress"], "data": data}, "latest"])
    if not isinstance(result, str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", result):
        raise ValueError("RPC did not return an ABI-encoded amount")
    return int(result, 16)


def read_nonce(rpc, wallet, tag):
    result = rpc_result(rpc, "eth_getTransactionCount", [wallet, tag])
    if not isinstance(result, str) or not re.fullmatch(r"0x[0-9a-fA-F]{1,16}", result):
        raise ValueError("RPC did not return a nonce")
    return int(result, 16)


def label_value(value):
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def reward_metrics(rpc, job):
    labels = ",".join(
        f'{key}="{label_value(job[key])}"' for key in ("node", "job_spec_id")
    )
    try:
        amount = read_reward(rpc, job)
    except (OSError, ValueError, HTTPException) as error:
        print(f"Reward read failed for {labels} ({type(error).__name__})")
        return f"pli_reward_poll_success{{{labels}}} 0\n"
    # Build the decimal exactly before Prometheus parses the sample as a float.
    pli = Decimal(f"{amount}e-18")
    return (
        f"pli_reward_poll_success{{{labels}}} 1\n"
        f"pli_withdrawable_rewards{{{labels}}} {pli:f}\n"
    )


class MetricsHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/metrics":
            self.send_error(404)
            return
        now = monotonic()
        samples = "".join(
            values for updated, values in self.server.snapshots.copy().values()
            if now - updated < 2 * POLL_SECONDS
        )
        body = (METRIC_HEADERS + samples).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


def poll(server, name, collect):
    with ThreadPoolExecutor(max_workers=8) as workers:
        while True:
            started = monotonic()
            samples = collect(workers)
            server.snapshots[name] = (monotonic(), samples)
            sleep(max(0, POLL_SECONDS - (monotonic() - started)))


class NonceMetrics:
    def __init__(self, rpc, wallets):
        self.rpc = rpc
        self.wallets = wallets
        self.requests = [(wallet, tag) for wallet in sorted(wallets) for tag in ("latest", "pending")]
        self.latest = {}

    def observe(self, request):
        wallet, tag = request
        try:
            nonce = read_nonce(self.rpc, wallet, tag)
        except (OSError, ValueError, HTTPException) as error:
            print(f"Nonce read failed for {wallet} ({tag}): {type(error).__name__}")
            nonce = None
        return wallet, tag, nonce, monotonic()

    def collect(self, workers):
        return "".join(self.samples(*observation) for observation in workers.map(self.observe, self.requests))

    def samples(self, wallet, tag, nonce, now):
        stalled = self.observe_latest(wallet, nonce, now) if tag == "latest" else False
        samples = []
        for node in self.wallets[wallet]:
            identity = f'wallet="{wallet}",node="{label_value(node)}"'
            labels = f'{identity},block_tag="{tag}"'
            samples.append(f"pli_wallet_nonce_poll_success{{{labels}}} {int(nonce is not None)}\n")
            if nonce is not None:
                samples.append(f"pli_wallet_nonce{{{labels}}} {nonce}\n")
            if tag == "latest":
                samples.append(f"pli_wallet_latest_nonce_stalled{{{identity}}} {int(stalled)}\n")
        return "".join(samples)

    def observe_latest(self, wallet, nonce, now):
        if nonce is None:
            self.latest.pop(wallet, None)
            return False
        previous, since, observed = self.latest.get(wallet, (nonce, now, now))
        if nonce != previous or now - observed >= 2 * POLL_SECONDS:
            since = now
        self.latest[wallet] = (nonce, since, now)
        return now - since >= NONCE_STALL_SECONDS


if __name__ == "__main__":
    with ThreadingHTTPServer(("0.0.0.0", 9100), MetricsHandler) as server:
        server.snapshots = {}
        config_path = Path(__file__).with_name("config.json")
        if config_path.exists():
            rpc, jobs, wallets = load_monitor_config(config_path)
            def collect_rewards(workers):
                return "".join(workers.map(lambda job: reward_metrics(rpc, job), jobs))

            Thread(target=poll, args=(server, "rewards", collect_rewards), daemon=True).start()
            if wallets:
                Thread(target=poll, args=(server, "nonce", NonceMetrics(rpc, wallets).collect), daemon=True).start()
        else:
            print("No config.json found. Reward collection is disabled.")
        server.serve_forever()
