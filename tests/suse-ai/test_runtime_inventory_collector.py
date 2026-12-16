"""Scrape inventory that runtime freshness relies on, through the real Collector and vLLM overlay."""

import copy
import http.server
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
import uuid

import yaml

from test_contract import ROOT

RUNTIME = os.environ.get("AI_CONTAINER_RUNTIME", "docker")


class VllmHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"# TYPE vllm:num_requests_running gauge\nvllm:num_requests_running 0\n"
        if self.server.waiting:
            body += b"# TYPE vllm:num_requests_waiting gauge\nvllm:num_requests_waiting 0\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


def points(directory):
    """Yield (resource attributes, metric name, value, no-recorded-value flag) in export order."""
    output = directory / "metrics.jsonl"
    if not output.exists():
        return
    for line in output.read_text().splitlines():
        try:
            batches = json.loads(line).get("resourceMetrics", [])
        except json.JSONDecodeError:
            continue
        for batch in batches:
            attrs = {a["key"]: next(iter(a["value"].values())) for a in batch["resource"]["attributes"]}
            for scope in batch.get("scopeMetrics", []):
                for metric in scope.get("metrics", []):
                    for point in metric.get("gauge", {}).get("dataPoints", []):
                        value = point.get("asDouble", point.get("asInt"))
                        yield attrs, metric["name"], value, point.get("flags", 0) & 1 == 1


@unittest.skipUnless(os.environ.get("AI_COLLECTOR_IMAGE"), "Set AI_COLLECTOR_IMAGE")
class RuntimeInventoryCollectorTest(unittest.TestCase):
    def test_up_shares_the_gauge_identity_and_marks_removed_series_stale(self):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), VllmHandler)
        server.waiting = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        example = ROOT / "examples/suse-ai"
        base = yaml.safe_load((example / "collector.yaml").read_text())
        overlay = yaml.safe_load((example / "vllm-receiver.yaml").read_text())
        pipeline = copy.deepcopy(overlay["service"]["pipelines"]["metrics/vllm"])
        processors = base["processors"] | overlay["processors"]
        with tempfile.TemporaryDirectory(prefix="suse-ai-inventory-") as directory:
            directory = Path(directory)
            directory.chmod(0o777)
            receiver = copy.deepcopy(overlay["receivers"]["prometheus/vllm"])
            job = receiver["config"]["scrape_configs"][0]
            # Replace only the static target so the test can remove it from discovery.
            job.pop("static_configs")
            job["file_sd_configs"] = [{"files": ["/test/targets.json"], "refresh_interval": "1s"}]
            job["scrape_interval"] = "1s"
            target = f"127.0.0.1:{server.server_port}"
            targets = directory / "targets.json"
            targets.write_text(json.dumps([{"targets": [target]}]))
            targets.chmod(0o666)
            pipeline["exporters"] = ["file"]
            config = {
                "receivers": {"prometheus/vllm": receiver},
                "processors": {name: processors[name] for name in pipeline["processors"]},
                "exporters": {"file": {"path": "/test/metrics.jsonl", "flush_interval": "100ms"}},
                "service": {"pipelines": {"metrics/vllm": pipeline}, "telemetry": {"metrics": {"level": "none"}}},
            }
            (directory / "collector.yaml").write_text(yaml.safe_dump(config))
            container = "suse-ai-inventory-" + uuid.uuid4().hex[:10]
            subprocess.run([
                RUNTIME, "run", "--detach", "--name", container, "--network", "host",
                "-v", f"{directory}:/test:rw,z", "-e", "VLLM_SERVICE_NAME=engine",
                "-e", "VLLM_SERVICE_NAMESPACE=ai-test", "-e", "VLLM_METRICS_TARGET=unused:1",
                os.environ["AI_COLLECTOR_IMAGE"], "--config=/test/collector.yaml",
            ], check=True, capture_output=True, text=True)
            self.addCleanup(subprocess.run, [RUNTIME, "rm", "--force", container], capture_output=True)

            def wait(predicate, seconds=20):
                deadline = time.monotonic() + seconds
                while time.monotonic() < deadline:
                    seen = list(points(directory))
                    if predicate(seen):
                        return seen
                    time.sleep(0.2)
                self.fail("Collector output did not reach the expected state")

            def live(seen, name):
                return any(n == name and not stale for _, n, _, stale in seen)

            seen = wait(lambda s: live(s, "up") and live(s, "vllm:num_requests_waiting"))
            identity = {}
            for attrs, name, value, stale in seen:
                if name in {"up", "vllm:num_requests_waiting"} and not stale:
                    identity.setdefault(name, attrs)
            # The runtime monitor joins these on service, namespace, product and instance.
            self.assertEqual(identity["up"], identity["vllm:num_requests_waiting"])
            self.assertEqual(identity["up"]["service.name"], "engine")
            self.assertEqual(identity["up"]["service.namespace"], "ai-test")
            self.assertEqual(identity["up"]["service.instance.id"], target)
            self.assertEqual(identity["up"]["suse.ai.product"], "vllm")

            # The exporter drops the gauge while the target is still scraped.
            server.waiting = False
            mark = len(seen)
            seen = wait(lambda s: any(n == "vllm:num_requests_waiting" and stale for _, n, _, stale in s[mark:]))
            after = seen[mark:]
            stale_at = next(i for i, (_, n, _, stale) in enumerate(after) if n == "vllm:num_requests_waiting" and stale)
            seen = wait(lambda s: sum(n == "up" and v == 1 and not st for _, n, v, st in s[mark + stale_at:]) >= 2)
            self.assertFalse(live(seen[mark + stale_at + 1:], "vllm:num_requests_waiting"))

            # Removal from discovery ends the inventory with a stale marker on up.
            mark = len(seen)
            targets.write_text("[]")
            seen = wait(lambda s: any(n == "up" and stale for _, n, _, stale in s[mark:]))
            stale_up = next(i for i, (_, n, _, st) in enumerate(seen[mark:]) if n == "up" and st)
            time.sleep(2)
            self.assertFalse(live(list(points(directory))[mark + stale_up + 1:], "up"))
            log = subprocess.check_output([RUNTIME, "logs", container], stderr=subprocess.STDOUT, text=True)
            self.assertNotIn('"level":"error"', log.lower())
