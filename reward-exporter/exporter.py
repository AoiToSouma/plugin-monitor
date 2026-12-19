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
RPC_TIMEOUT = 8
WITHDRAWABLE_PAYMENT_SELECTOR = "0xe2e40317"  # withdrawablePayment(address)
ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
METRIC_HEADERS = (
    "# HELP pli_reward_poll_success Whether the last reward read succeeded.\n"
    "# TYPE pli_reward_poll_success gauge\n"
    "# HELP pli_withdrawable_rewards Current withdrawable rewards in PLI.\n"
    "# TYPE pli_withdrawable_rewards gauge\n"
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
            })
    return jobs


def load_config(path):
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
        for field in ("nodeAddress", "contractAddress"):
            value = job.get(field)
            if not isinstance(value, str) or not ADDRESS.fullmatch(value):
                raise ValueError(f"jobs[{index}].{field} must be a 0x-prefixed address")
        key = (job["node"], job["job_spec_id"])
        if key in seen:
            raise ValueError(f"jobs[{index}] duplicates a node and job_spec_id")
        seen.add(key)
    return rpc, jobs


def read_reward(rpc, job):
    data = WITHDRAWABLE_PAYMENT_SELECTOR + job["nodeAddress"][2:].lower().zfill(64)
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "eth_call",
        "params": [{"to": job["contractAddress"], "data": data}, "latest"],
    }
    request = Request(
        rpc, json.dumps(payload).encode(), {"Content-Type": "application/json"}
    )
    with urlopen(request, timeout=RPC_TIMEOUT) as response:
        reply = json.load(response)
    result = reply.get("result") if isinstance(reply, dict) else None
    if not isinstance(result, str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", result):
        raise ValueError("RPC did not return an ABI-encoded amount")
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
        updated, samples = self.server.snapshot
        if monotonic() - updated >= 2 * POLL_SECONDS:
            samples = ""
        body = (METRIC_HEADERS + samples).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


def poll(server, rpc, jobs):
    with ThreadPoolExecutor(max_workers=8) as workers:
        while True:
            started = monotonic()
            samples = "".join(workers.map(lambda job: reward_metrics(rpc, job), jobs))
            server.snapshot = (monotonic(), samples)
            sleep(max(0, POLL_SECONDS - (monotonic() - started)))


if __name__ == "__main__":
    with ThreadingHTTPServer(("0.0.0.0", 9100), MetricsHandler) as server:
        server.snapshot = (0, "")
        config_path = Path(__file__).with_name("config.json")
        if config_path.exists():
            rpc, jobs = load_config(config_path)
            Thread(target=poll, args=(server, rpc, jobs), daemon=True).start()
        else:
            print("No config.json found. Reward collection is disabled.")
        server.serve_forever()
