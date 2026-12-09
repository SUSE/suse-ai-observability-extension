"""Monitor query states and operator remediation contracts."""

from datetime import timedelta
import os
import unittest

import promql_parser as promql

from monitor_cases import IDENTITY, MODEL, PREFIX, labels, matrix_cases, point, recipes
from test_contract import BY_ID, NODES, PACK, component, mapped, record, walk
from test_promql import run_promql_cases


RECENT, OBSERVED, INSTANT = timedelta(minutes=5), timedelta(minutes=15), timedelta(0)
SERVICE = ("service_namespace", "service_name", "k8s_cluster_name")
# Expected alert scopes. Rollout-changing labels (instance, job, Pod IP, probe URL, model,
# endpoint) must stay out, except where independent scrape inventory backs a replica.
FRESHNESS = {
    "product-scrape-freshness": ({None: {RECENT, OBSERVED}}, [SERVICE + ("suse_ai_product",)]),
    "http-probe-freshness": ({None: {RECENT, OBSERVED}}, [SERVICE]),
    "product-exporter-freshness": ({None: {RECENT, OBSERVED}, "up": {INSTANT}},
                                   [SERVICE + ("suse_ai_product",),
                                    SERVICE + ("suse_ai_product", "service_instance_id")]),
    "gpu-telemetry-freshness": ({None: {RECENT, OBSERVED}}, [("k8s_cluster_name", "k8s_node_name", "UUID")]),
    "genai-metric-stream-active": ({None: {INSTANT, timedelta(minutes=1), RECENT, OBSERVED}}, [SERVICE]),
}


def freshness_parity_errors(query, windows, scopes):
    """A recent and an observed selector that differ leave a fresh source counted as silent."""
    ranges, groupings, nested = {}, set(), set()
    endpoint_selectors = set()
    items = list(walk(promql.parse(query)))
    for item in items:
        if isinstance(item, promql.MatrixSelector):
            nested.add(id(item.vector_selector))
            ranges.setdefault(selector_key(item.vector_selector), set()).add(item.range)
        elif isinstance(item, promql.AggregateExpr) and str(item.op) in {"group", "max"}:
            groupings.add(frozenset(item.modifier.labels))
        elif isinstance(item, promql.BinaryExpr) and item.modifier and item.modifier.matching:
            if item.modifier.matching.labels != ["__name__"]:
                groupings.add(frozenset(item.modifier.matching.labels))
    for item in items:
        if isinstance(item, promql.VectorSelector) and id(item) not in nested:
            if item.offset is not None:
                endpoint_selectors.add((selector_key(item), item.offset))
            else:
                ranges.setdefault(selector_key(item), set()).add(INSTANT)
    errors = [f"{name} {sorted(map(str, found))}" for (name, _), found in ranges.items()
              if found != windows.get(name, windows[None])]
    expected_endpoints = {(selector, RECENT) for selector, found in ranges.items() if RECENT in found}
    if endpoint_selectors != expected_endpoints:
        errors.append("five-minute endpoint selectors differ from the recent ranges")
    if groupings != set(map(frozenset, scopes)):
        errors.append(f"source identities {sorted(map(sorted, groupings))}")
    return errors


def selector_key(selector):
    return selector.name, frozenset((m.name, str(m.op), m.value) for m in selector.matchers.matchers)


class MonitorContractTest(unittest.TestCase):
    def test_freshness_scopes_exclude_rollout_labels_and_selectors_stay_identical(self):
        for key, (windows, scopes) in FRESHNESS.items():
            query = BY_ID[PREFIX + key]["arguments"]["metric"]["query"]
            with self.subTest(monitor=key):
                self.assertEqual(freshness_parity_errors(query, windows, scopes), [])
                # Each check must detect a one-sided edit to its own selectors.
                drifts = [query.replace("[5m]", "[5m1ms]", 1),
                          query.replace("offset 5m", "offset 4m", 1),
                          query.replace(', suse_ai_managed!="false"', "", 1),
                          query.replace("group by (", "group by (instance, ", 1) if "group by (" in query
                          else query.replace("max by (service_namespace, service_name, k8s_cluster_name)",
                                             "max by (service_namespace, service_name, k8s_cluster_name, instance)", 1)]
                for drifted in drifts:
                    self.assertNotEqual(drifted, query)
                    self.assertNotEqual(freshness_parity_errors(drifted, windows, scopes), [])

    def test_freshness_monitors_keep_identity_units_and_thresholds(self):
        # Customized thresholds keep their meaning across the upgrade.
        expected = {"genai-metric-stream-active": ("s", 300), "product-scrape-freshness": ("short", 0),
                    "product-exporter-freshness": ("short", 0), "http-probe-freshness": ("short", 0),
                    "gpu-telemetry-freshness": ("short", 0)}
        for key, (unit, threshold) in expected.items():
            monitor = BY_ID[PREFIX + key]
            args = monitor["arguments"]
            self.assertEqual((monitor["intervalSeconds"], args["metric"]["unit"], args["threshold"],
                              args["comparator"], args["failureState"]),
                             (60, unit, threshold, "GT", "DEVIATING"), key)

    def test_agents_inherit_health_while_engines_serve_directly_monitored_models(self):
        monitor = BY_ID[PREFIX + "hosted-component-health"]
        self.assertTrue(monitor["function"].endswith(":derived-state-monitor"))
        self.assertEqual(monitor["arguments"], {"componentTypes": "genai agent"})
        for namespace in ("team-one", "team-two"):
            resource = {"service.name": "runtime", "service.namespace": namespace}
            observations = [
                ("genai agent", record(resource=resource, attributes={"gen_ai.agent.name": "agent"})),
                ("genai served model", record("METRICS", resource={**resource, "suse.ai.product": "vllm"}, metric="vllm:num_requests_running",
                                               attributes={"model_name": "model"})),
                ("genai served model", record("METRICS", resource={**resource, "suse.ai.product": "ollama"}, metric="ollama_model_info",
                                               attributes={"model": "model"})),
            ]
            for kind, data in observations:
                logical = component(data, kind)["identifier"]
                host = component(data, "otel service")["identifier"]
                relations = mapped(data, "OtelRelationMapping")
                source, target, relation = ((logical, host, "is-hosted-on") if kind == "genai agent"
                                             else (host, logical, "serves-model"))
                self.assertEqual([(r["sourceId"], r["targetId"], r["typeName"], r["dependencyType"]) for r in relations],
                                 [(source, target, relation, "HIERARCHICAL")])

    def test_every_monitor_has_three_state_fixtures_and_operator_guidance(self):
        nodes = {n["identifier"].removeprefix(PREFIX): n for n in NODES
                 if n["_type"] == "Monitor" and "threshold" in n["arguments"]}
        self.assertEqual(nodes.keys(), recipes().keys())
        for key, node in nodes.items():
            arguments = node["arguments"]
            self.assertIn("${", arguments["titleTemplate"], key)
            text = (PACK / "includes" / node["remediationHint"]).read_text()
            self.assertEqual([line for line in text.splitlines() if line.startswith("### ")],
                             ["### Check first", "### Likely causes", "### Fix", "### Verify"])
            self.assertIn("{{componentUrnForUrl}}", text)
            self.assertIn("absent", text)
            fail, clear = recipes()[key]["values"]
            threshold = arguments["threshold"]
            comparator = {"GT": lambda value: value > threshold,
                          "GTE": lambda value: value >= threshold,
                          "LT": lambda value: value < threshold}[arguments["comparator"]]
            self.assertTrue(comparator(fail), key)
            self.assertFalse(comparator(clear), key)

    @unittest.skipUnless(os.environ.get("AI_PROMETHEUS_IMAGE"), "Set AI_PROMETHEUS_IMAGE for query evaluation")
    def test_all_monitor_queries_in_failing_recovering_and_no_data_states(self):
        result = run_promql_cases(matrix_cases())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_freshness_observation_and_service_mapping_contract(self):
        monitor = BY_ID[PREFIX + "genai-metric-stream-active"]
        args = monitor["arguments"]
        self.assertEqual((monitor["intervalSeconds"], args["comparator"], args["threshold"],
                          args["failureState"]), (60, "GT", 300, "DEVIATING"))
        mapping = BY_ID["urn:stackpack:suse-ai:otel-component-mapping:services-metrics"]
        self.assertEqual(mapping["expireAfter"], 900_000)
        urn = args["urnTemplate"].replace("${service_namespace}", "ai").replace("${service_name}", "ui")
        for cluster in ("east", "west"):
            resource = {"service.namespace": "ai", "service.name": "ui", "k8s.cluster.name": cluster}
            for metric in ("gen_ai.client.operation.duration", "gen_ai.client.token.usage"):
                with self.subTest(metric=metric, cluster=cluster):
                    service = component(record("METRICS", resource=resource, metric=metric), "otel service")
                    self.assertEqual(service["identifier"], urn)
        # More than one source can maintain this service. Only duration enrolls its freshness check.
        query = promql.parse(args["metric"]["query"])
        self.assertEqual({s.name for s in walk(query) if isinstance(s, promql.VectorSelector)},
                         {"gen_ai_client_operation_duration_seconds_count"})

    @unittest.skipUnless(os.environ.get("AI_PROMETHEUS_IMAGE"), "Set AI_PROMETHEUS_IMAGE for query evaluation")
    def test_observed_duration_lifecycle(self):
        duration = "gen_ai_client_operation_duration_seconds_count"
        tokens = "gen_ai_client_token_usage_tokens_count"
        producer = {**MODEL, "gen_ai_provider_name": "ollama",
                    "otel_scope_name": "suse.ai.open_webui.ollama",
                    "service_instance_id": "pod-1", "k8s_cluster_name": "cluster-a"}

        def row(metric, values="1+0x30", **tags):
            series = point(metric, 1, **{**producer, **tags})
            series["values"] = values
            return series

        def age(when, seconds=None, identity=IDENTITY):
            return {"monitor": "genai-metric-stream-active", "eval_time": when,
                    "samples": [] if seconds is None else [{"labels": labels(identity), "value": seconds}]}

        def silent(when, instance=None, **tags):
            target = {**producer, "service_instance_id": instance, **tags}
            keys = ("k8s_cluster_name", "service_instance_id", "otel_scope_name", "gen_ai_provider_name",
                    "gen_ai_request_model", "server_address", "server_port")
            return {"presentation": "telemetry-freshness", "metric": "suse_ai_freshness_silent_client_targets",
                    "eval_time": when, "samples": [] if instance is None else [
                        {"labels": labels({k: target[k] for k in keys if target[k] != ""}), "value": 1}]}

        def errors(value, when="20m"):
            return {"monitor": "model-usage-errors", "monitor_tags": {"gen_ai.provider.name": "ollama"},
                    "eval_time": when, "samples": [] if value is None else [
                        {"labels": labels({**IDENTITY, "gen_ai_request_model": MODEL["gen_ai_request_model"]}),
                         "value": value}]}

        cases = [
            {"name": "Token-only, trace, reachability, excluded and unidentified callers",
             "series": [row(tokens), row("gen_ai_client_token_usage_count", gen_ai_token_type="output"),
                        point("up", 1),
                        point("otel_span_calls_total", 1), row(duration, suse_ai_managed="false"),
                        row(duration, service_namespace=""), row(duration, service_name="")],
             "checks": [age("0m"), age("10m"), age("25m")]},
            {"name": "Both streams stop after an off-grid duration sample; lookback cannot renew it",
             "interval": "1s",
             "series": [row(duration, "_x7 0"), row(tokens, "_x7 3 stale")],
             "checks": [age("6s"), age("7s", 0), age("306s999ms", 299.999),
                        age("307s", 300), age("307s1ms", 300.001), age("906s999ms", 899.999),
                        age("907s"), age("907s1ms")]},
            {"name": "Sample and stale marker between timestamp steps still enroll and expire",
             "interval": "1s", "series": [row(duration, "_x7 0 stale")],
             # The hidden sample is fresh but not yet seen by a 1m step: the floor shows 300.
             "checks": [age("6s"), age("7s", 0), age("8s", 300),
                        age("307s", 300), age("307s1ms", 307.001), age("906s999ms", 900), age("907s")]},
            {"name": "Both streams marked stale; counter restarts before and after expiry",
             "series": [row(duration, "7 stale _x5 0 stale _x14 0"), row(tokens, "3 stale")],
             "checks": [age("6m", 360), age("7m", 0), age("21m59s", 899),
                        age("22m"), age("23m", 0)]},
            {"name": "Continuous tokens cannot extend a previously observed duration",
             "series": [row(tokens), row(duration, "9+0x2 stale _x20 9")],
             "checks": [age("7m", 300), age("8m", 360), age("16m59s", 899),
                        age("17m"), age("23m"), age("24m", 0)]},
            {"name": "Rolling replacement: the new instance keeps the caller fresh",
             "series": [row(duration, "1 1 stale"), row(duration, "_ 1+0x30", service_instance_id="pod-2")],
             # Presentations reject millisecond ranges, so the diagnostic lists a source at exactly 300s.
             "checks": [age("6m", 0), age("10m", 0), age("16m", 0), silent("5m59s"), silent("6m", "pod-1"),
                        silent("16m")]},
            {"name": "HPA scale-down: the remaining instance keeps the caller fresh",
             "series": [row(duration), row(duration, "1+0x3 stale", service_instance_id="pod-2")],
             "checks": [age("9m", 0), silent("9m", "pod-2"), silent("19m")]},
            {"name": "A completed job beside a healthy instance leaves the caller fresh",
             "series": [row(duration, service_instance_id="server"),
                        row(duration, "0 1 stale", service_instance_id="job-7", otel_scope_name="batch")],
             "checks": [age("7m", 0), silent("7m", "job-7", otel_scope_name="batch")]},
            {"name": "A sole completed job and a total loss are the same evidence",
             "series": [row(duration, "0 1 stale", service_instance_id="job-7")],
             "checks": [age("6m", 300), age("6m1s", 301), age("15m59s", 899), age("16m")]},
            {"name": "Continuous tokens and a sibling target: only duration keeps the caller fresh",
             "series": [row(tokens), row(duration, "1 stale"), row(duration, server_address="other")],
             "checks": [age("6m", 0), age("15m", 0), silent("6m", "pod-1")]},
            {"name": "Fresh idle zero has no model error ratio",
             "series": [row(duration, "0+0x30")], "checks": [age("20m", 0), errors(None)]},
            {"name": "Fresh duration across failed calls and subsequent successful calls",
             "series": [row(duration, "0+60x20 1200+0x10", error_type="TimeoutError"),
                        row(duration, "0+0x20 60+60x9")],
             "checks": [age("20m", 0), errors(1), age("26m", 0), errors(0, "26m")]},
            {"name": "Fresh same-target duration recovers across outcome and scrape labels",
             "series": [row(duration, "1 stale", error_type="TimeoutError"),
                        row(duration, "_x7 0", job="replacement")],
             "checks": [age("6m", 360), age("7m", 0)]},
            {"name": "A missing port is listed as its own silent target",
             "series": [row(duration, "1 stale", server_port=""), row(duration)],
             "checks": [age("6m", 0), silent("6m", "pod-1", server_port="")]},
        ]
        # Replicas, models and endpoints change with rollouts and restarts; they stay diagnostic.
        for dimension in ("server_address", "server_port", "gen_ai_request_model",
                          "service_instance_id", "otel_scope_name", "gen_ai_provider_name"):
            cases.append({"name": "A sibling differing in " + dimension + " keeps the caller fresh",
                          "series": [row(duration, "1 stale"), row(duration, **{dimension: "other"})],
                          "checks": [age("6m", 0), age("14m59s", 59), silent("6m", "pod-1")]})
        cases.append({"name": "A silent cluster is not hidden by another cluster",
                      "series": [row(duration, "1 stale"), row(duration, k8s_cluster_name="other")],
                      "checks": [age("6m", 360), age("14m59s", 899), age("15m", 0)]})
        for dimension in ("service_namespace", "service_name"):
            other = {**IDENTITY, dimension: "other"}
            check = age("6m", 360)
            check["samples"] += age("6m", 0, other)["samples"]
            cases.append({"name": "Distinct service attachment by " + dimension,
                          "series": [row(duration, "1 stale"), row(duration, **other)],
                          "checks": [check, age("15m", 0, other)]})
        result = run_promql_cases(cases)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(os.environ.get("AI_PROMETHEUS_IMAGE"), "Set AI_PROMETHEUS_IMAGE for query evaluation")
    def test_periodic_sources_enroll_deviate_expire_and_recover_independently(self):
        scrape = "product-scrape-freshness"
        runtime = "product-exporter-freshness"
        probe = "http-probe-freshness"
        gpu = "gpu-telemetry-freshness"
        node = {"k8s_cluster_name": "east", "k8s_node_name": "worker"}
        cases = []

        def check(key, when, count, owner=IDENTITY):
            samples = [] if count is None else [{"labels": labels(owner), "value": count}]
            return {"monitor": key, "eval_time": when, "samples": samples}

        def enroll(name, key, sample, owner=IDENTITY):
            cases.append({
                "name": name, "interval": "1s", "series": [{**sample, "values": "_x7 0 stale _x903 1"}],
                "checks": [check(key, "6s", None, owner), check(key, "7s", 0, owner),
                           check(key, "307s", 0, owner), check(key, "307s1ms", 1, owner),
                           check(key, "906s999ms", 1, owner), check(key, "907s", None, owner),
                           check(key, "911s", None, owner), check(key, "912s", 0, owner),
                           check(key, "16m", 0, owner)]})

        for product in ("kserve", "kubeflow-pipelines", "litellm", "milvus", "qdrant", "vllm"):
            enroll(product + " scrape result", scrape, point("up", 0, product))
        for product, metric in (("ollama", "ollama_api_up"), ("elasticsearch", "elasticsearch_cluster_health"),
                                ("opensearch", "elasticsearch_cluster_health"), ("qdrant", "memory_active_bytes"),
                                ("vllm", "vllm:num_requests_waiting"), ("vllm", "vllm_num_requests_waiting")):
            enroll(product + " " + metric, runtime, point(metric, 0, product))
        enroll("Identified AI endpoint probe", probe, point("httpcheck_status", 0, suse_ai_observation_kind="http-probe"))
        enroll("Model Registry receiver", probe, point("httpcheck_status", 0, "kubeflow-model-registry"))
        enroll("Physical GPU utilization", gpu, point("DCGM_FI_DEV_GPU_UTIL", 0, identity=node, UUID="GPU-a"), node)
        enroll("Renamed GPU utilization ratio", gpu,
               point("DCGM_FI_DEV_GPU_UTIL_RATIO", 0, identity=node, UUID="GPU-a"), node)

        def listed(metric, when, *rows, alias=None):
            check = {"presentation": "telemetry-freshness", "metric": "suse_ai_freshness_silent_" + metric,
                     "eval_time": when, "samples": [{"labels": labels(row), "value": 1} for row in rows]}
            if alias:
                check["query_alias"] = alias
            return check

        # Labels that change with a rollout, a job alias, a Pod IP or a probe URL stay out of the scope.
        for key, metric, product, first, sibling in (
            (scrape, "up", "milvus", {"instance": "10.0.0.1:9091"}, {"instance": "10.0.0.2:9091"}),
            (scrape, "up", "milvus", {"service_instance_id": "10.0.0.1:9091"}, {"service_instance_id": "10.0.0.2:9091"}),
            (scrape, "up", "kserve", {"job": "kserve-old"}, {"job": "kserve-renamed"}),
            (runtime, "ollama_api_up", "ollama", {"service_instance_id": "a"}, {"service_instance_id": "b"}),
            (runtime, "elasticsearch_cluster_health", "opensearch", {"elasticsearch_cluster_name": "a"},
             {"elasticsearch_cluster_name": "b"}),
            (probe, "httpcheck_status", "kubeflow-model-registry", {"http_url": "http://10.0.0.1/a"},
             {"http_url": "http://10.0.0.2/a"}),
            (probe, "httpcheck_status", "kubeflow-model-registry", {"service_instance_id": "collector-a"},
             {"service_instance_id": "collector-b"}),
        ):
            stopped = point(metric, 1, product, **first)
            live = point(metric, 0, product, **sibling)
            cases.append({"name": key + " replacement with a changed " + next(iter(sibling)) + " keeps the scope fresh",
                          "series": [{**stopped, "values": "1 stale"}, live],
                          "checks": [check(key, "6m", 0), check(key, "14m", 0)]})
        for key, metric, product in ((scrape, "up", "milvus"), (runtime, "memory_active_bytes", "qdrant"),
                                     (probe, "httpcheck_status", "kubeflow-model-registry")):
            cases.append({"name": key + " counts a silent cluster beside a live one",
                          "series": [{**point(metric, 1, product, k8s_cluster_name="a"), "values": "1 stale"},
                                     point(metric, 0, product, k8s_cluster_name="b")],
                          "checks": [check(key, "6m", 1), check(key, "15m", 0)]})
        cases.append({"name": "gpu-telemetry-freshness counts a missing physical GPU beside a live one",
                      "series": [{**point("DCGM_FI_DEV_GPU_UTIL", 1, identity=node, UUID="GPU-a"), "values": "1 stale"},
                                 point("DCGM_FI_DEV_GPU_UTIL", 0, identity=node, UUID="GPU-b")],
                      "checks": [check(gpu, "6m", 1, node), check(gpu, "15m", 0, node)]})

        rendered = {"k8s_cluster_name": "cluster-a", "k8s_node_name": "component-name"}
        cases.append({"name": "The node diagnostic names the silent physical GPU",
                      "series": [{**point("DCGM_FI_DEV_GPU_UTIL", 1, identity=rendered, UUID="GPU-a"), "values": "1 stale"},
                                 point("DCGM_FI_DEV_GPU_UTIL_RATIO", 0, identity=rendered, UUID="GPU-b")],
                      "checks": [{"presentation": "gpu-nodes", "metric": "suse_ai_common_node_gpu_silent", "eval_time": "6m",
                                  "samples": [{"labels": labels({"UUID": "GPU-a"}), "value": 1}]},
                                 {"presentation": "gpu-nodes", "metric": "suse_ai_common_node_gpu_silent", "eval_time": "15m",
                                  "samples": []}]})

        # Runtime replicas with independent scrape inventory.
        def qdrant(metric, replica, values="1+0x20"):
            return {**point(metric, 1, "qdrant", service_instance_id=replica, k8s_cluster_name="c"), "values": values}

        replica = {**IDENTITY, "k8s_cluster_name": "c", "suse_ai_product": "qdrant", "service_instance_id": "a"}
        cases.append({"name": "A still-scraped replica that stopped its own gauge is counted beside a live sibling",
                      "series": [qdrant("up", "a"), qdrant("up", "b"), qdrant("memory_active_bytes", "a", "1 stale"),
                                 qdrant("memory_active_bytes", "b")],
                      "checks": [check(runtime, "5m", 0), check(runtime, "5m1ms", 1), check(runtime, "14m", 1),
                                 check(runtime, "15m", 0),
                                 listed("runtime_replicas", "6m", {k: replica[k] for k in
                                        ("k8s_cluster_name", "suse_ai_product", "service_instance_id")}),
                                 listed("runtime_replicas", "6m", {k: replica[k] for k in
                                        ("k8s_cluster_name", "suse_ai_product", "service_instance_id")},
                                        alias="still scraped: ${suse_ai_product} ${service_instance_id}")]})
        cases.append({"name": "A replica that never emitted the gauge is not enrolled by a sibling",
                      "series": [qdrant("up", "a"), qdrant("up", "b"), qdrant("memory_active_bytes", "b")],
                      "checks": [check(runtime, "6m", 0), check(runtime, "20m", 0)]})
        cases.append({"name": "Rolling replacement ends the retired replica's inventory with it",
                      "series": [qdrant("up", "a", "1 stale"), qdrant("memory_active_bytes", "a", "1 stale"),
                                 qdrant("up", "b"), qdrant("memory_active_bytes", "b")],
                      "checks": [check(runtime, "6m", 0), check(runtime, "14m", 0),
                                 listed("runtime_replicas", "6m", alias="still scraped: ${suse_ai_product} ${service_instance_id}")]})
        cases.append({"name": "Removal from discovery stops a partial result at the stale marker",
                      "series": [qdrant("up", "a", "1+0x6 stale"), qdrant("memory_active_bytes", "a", "1 stale"),
                                 qdrant("up", "b"), qdrant("memory_active_bytes", "b")],
                      "checks": [check(runtime, "6m", 1), check(runtime, "7m", 0)]})
        cases.append({"name": "A failed scrape is not inventory for a missing gauge",
                      "series": [qdrant("up", "a", "1 0+0x20"), qdrant("memory_active_bytes", "a", "1 stale"),
                                 qdrant("up", "b"), qdrant("memory_active_bytes", "b")],
                      "checks": [check(runtime, "6m", 0)]})
        cases.append({"name": "A whole silent runtime scope counts once while its scrapes continue",
                      "series": [qdrant("up", "a"), qdrant("up", "b"), qdrant("memory_active_bytes", "a", "1 stale"),
                                 qdrant("memory_active_bytes", "b", "1 stale")],
                      "checks": [check(runtime, "6m", 1), check(runtime, "15m", None)]})
        cases.append({"name": "A missing instance ID is never taken as a distinct live replica",
                      "series": [qdrant("up", ""), qdrant("memory_active_bytes", "", "1 stale"),
                                 qdrant("up", "b"), qdrant("memory_active_bytes", "b")],
                      "checks": [check(runtime, "6m", 0),
                                 listed("runtime_replicas", "6m", alias="still scraped: ${suse_ai_product} ${service_instance_id}")]})
        cases.append({"name": "A fresh zero Ollama API result is current evidence",
                      "series": [point("up", 1, "ollama"), point("ollama_api_up", 0, "ollama")],
                      "checks": [check(runtime, "6m", 0)]})

        def switched(key, before, after):
            cases.append({"name": key + " continues across changing sample labels or metric spelling",
                          "series": [{**before, "values": "1 stale"}, {**after, "values": "_ 0+0x20"}],
                          "checks": [check(key, "6m", 0)]})

        switched(runtime, point("elasticsearch_cluster_health", 1, "opensearch", status="green"),
                 point("elasticsearch_cluster_health", 1, "opensearch", status="red"))
        switched(runtime, point("vllm_num_requests_waiting", 1, "vllm"), point("vllm:num_requests_waiting", 0, "vllm"))
        switched(probe, point("httpcheck_status", 1, "kubeflow-model-registry", http_status_code="200"),
                 point("httpcheck_status", 0, "kubeflow-model-registry", http_status_code="503"))
        cases.append({
            "name": "GPU freshness switches from legacy percent to renamed ratio without a false alert",
            "interval": "1m",
            "series": [{**point("DCGM_FI_DEV_GPU_UTIL", 1, identity=node, UUID="GPU-a"),
                        "values": "1 stale"},
                       {**point("DCGM_FI_DEV_GPU_UTIL_RATIO", 0, identity=node, UUID="GPU-a"),
                        "values": "_ 0+0x20"}],
            "checks": [check(gpu, "6m", 0, node), check(gpu, "15m", 0, node)]})
        cases.append({
            "name": "Overlapping GPU utilization families count once per physical GPU",
            "interval": "1s",
            "series": [
                {**point("DCGM_FI_DEV_GPU_UTIL", 0, identity=node, UUID="GPU-a",
                         DCGM_FI_DRIVER_VERSION="615"), "values": "0 stale"},
                {**point("DCGM_FI_DEV_GPU_UTIL_RATIO", 0, identity=node, UUID="GPU-a",
                         DCGM_FI_SYSTEM_DRIVER_VERSION="615"), "values": "0 stale"}],
            "checks": [check(gpu, "6m", 1, node), check(gpu, "907s", None, node)]})
        cases.append({
            "name": "A genuine stop of both GPU utilization families expires after fifteen minutes",
            "interval": "1s",
            "series": [
                {**point("DCGM_FI_DEV_GPU_UTIL", 0, identity=node, UUID="GPU-a"), "values": "0 stale"},
                {**point("DCGM_FI_DEV_GPU_UTIL_RATIO", 0, identity=node, UUID="GPU-a"),
                 "values": "0 stale"}],
            "checks": [check(gpu, "6s", 0, node), check(gpu, "300s", 0, node),
                       check(gpu, "300s1ms", 1, node), check(gpu, "899s999ms", 1, node),
                       check(gpu, "900s", None, node)]})
        # Without inventory a retired scrape target only appears in the diagnostic.
        cases.append({"name": "Rolling replacement, scale-down and a completed job keep the scrape scope fresh",
                      "series": [{**point("up", 1, "milvus", service_instance_id="old"), "values": "1 stale"},
                                 {**point("up", 1, "milvus", service_instance_id="new"), "values": "_ 1+0x20"},
                                 {**point("up", 1, "milvus", service_instance_id="scaled"), "values": "1 1 stale"},
                                 {**point("up", 1, "milvus", service_instance_id="job", job="batch"), "values": "1 1 stale"}],
                      "checks": [check(scrape, "6m", 0), check(scrape, "14m", 0),
                                 listed("scrape_targets", "5m59s", {"suse_ai_product": "milvus", "service_instance_id": "old"}),
                                 listed("scrape_targets", "7m", *({"suse_ai_product": "milvus", "service_instance_id": i, **extra}
                                        for i, extra in (("job", {"job": "batch"}), ("old", {}), ("scaled", {})))),
                                 listed("scrape_targets", "16m")]})
        cases.append({"name": "A silent probe endpoint beside a live one is listed",
                      "series": [{**point("httpcheck_status", 1, "kubeflow-model-registry", http_url="/a", http_method="GET"),
                                  "values": "1 stale"},
                                 point("httpcheck_status", 1, "kubeflow-model-registry", http_url="/b", http_method="GET")],
                      "checks": [check(probe, "6m", 0),
                                 listed("probe_endpoints", "6m", {"http_method": "GET", "http_url": "/a"})]})
        cases.append({"name": "A DCGM exporter restart keeps the physical GPU fresh",
                      "series": [{**point("DCGM_FI_DEV_GPU_UTIL", 0, identity=node, UUID="GPU-a", pod="dcgm-1",
                                          Hostname="dcgm-1"), "values": "0 stale"},
                                 {**point("DCGM_FI_DEV_GPU_UTIL", 0, identity=node, UUID="GPU-a", pod="dcgm-2",
                                          Hostname="dcgm-2"), "values": "_x2 0+0x20"}],
                      "checks": [check(gpu, "6m", 0, node), check(gpu, "15m", 0, node)]})
        cases.append({"name": "A successful Qdrant scrape cannot renew the runtime gauge",
                      "series": [point("up", 1, "qdrant"), {**point("memory_active_bytes", 1, "qdrant"), "values": "1 stale"}],
                      "checks": [check(scrape, "6m", 0), check(runtime, "6m", 1)]})
        other_service = {**IDENTITY, "service_namespace": "other"}
        counts = check(scrape, "6m", 1)
        counts["samples"] += check(scrape, "6m", 0, other_service)["samples"]
        cases.append({"name": "Count a silent scope once, only on its owning service",
                      "series": [{**point("up", 1, "milvus", instance=i), "values": "1 stale"} for i in ("a", "b")] +
                                [point("up", 1, "milvus", identity=other_service)],
                      "checks": [counts, check(scrape, "15m", 0, other_service)]})
        cases.append({"name": "Only identified sources and explicit AI probes enroll",
                      "series": [point("up", 1, "unrelated"), point("up", 1, "kserve", suse_ai_managed="false"),
                                 point("ollama_api_up", 1, "qdrant"), point("up", 1, "milvus", service_name=""),
                                 point("httpcheck_status", 1), point("http_server_duration_milliseconds_count", 10, "mlflow"),
                                 point("DCGM_FI_DEV_GPU_UTIL", 1, identity=node),
                                 point("DCGM_FI_DEV_GPU_UTIL", 1, identity=node, UUID="GPU-a", GPU_I_ID="2")],
                      "checks": [check(key, "6m", None) for key in (scrape, runtime, probe, gpu)]})
        result = run_promql_cases(cases)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(os.environ.get("AI_PROMETHEUS_IMAGE"), "Set AI_PROMETHEUS_IMAGE for query evaluation")
    def test_application_reliability_covers_background_work_without_inventing_idle_health(self):
        def check(value):
            return {"monitor": "application-span-error-ratio", "samples": [] if value is None else [
                {"labels": labels(IDENTITY), "value": value}]}

        cases = []
        for kind in ("SPAN_KIND_CLIENT", "SPAN_KIND_INTERNAL", "SPAN_KIND_SERVER"):
            cases.append({"name": "Observed " + kind + " failures",
                          "series": [point("otel_span_calls_total", 6, counter=True, span_kind=kind, status_code="STATUS_CODE_ERROR"),
                                     point("otel_span_calls_total", 54, counter=True, span_kind=kind, status_code="STATUS_CODE_OK")],
                          "checks": [check(0.1)]})
        cases.extend([
            {"name": "Observed successful operations without an error series", "series": [
                point("otel_span_calls_total", 60, counter=True, status_code="STATUS_CODE_OK")], "checks": [check(0)]},
            {"name": "Idle counters supply no health assertion", "series": [
                point("otel_span_calls_total", 5, status_code="STATUS_CODE_OK")], "checks": [check(None)]},
            {"name": "Unrelated services and namespaces cannot supply health", "series": [
                point("otel_span_calls_total", 60, counter=True, identity={**IDENTITY, "service_name": "other"}),
                point("otel_span_calls_total", 60, counter=True, identity={**IDENTITY, "service_namespace": "other"})],
             "checks": [check(None)]},
        ])
        result = run_promql_cases(cases)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(os.environ.get("AI_PROMETHEUS_IMAGE"), "Set AI_PROMETHEUS_IMAGE for query evaluation")
    def test_ollama_health_requires_fresh_model_evidence_and_preserves_idle_availability(self):
        identity = {**IDENTITY, "k8s_cluster_name": "cluster-a", "service_instance_id": "pod-a"}

        def row(metric, values="1+0x20", **dimensions):
            result = point(metric, 1, identity={**identity, **dimensions})
            result["values"] = values
            return result

        def check(value, when="5m"):
            return {"monitor": "ollama-model-unavailable", "eval_time": when,
                    "samples": [] if value is None else [{"labels": labels({
                        **IDENTITY, "k8s_cluster_name": "cluster-a", "model": "llama3"}), "value": value}]}

        cases = [
            {"name": "Loaded and unloaded models remain available; API failure, deletion and recovery are distinct",
             "series": [row("ollama_api_up", "1 1 0 1 1"),
                        row("ollama_model_loaded", "1 0 _ _ 0", model="llama3")],
             "checks": [check(value, f"{minute}m") for minute, value in enumerate([1, 1, 0, 0, 1])]},
            {"name": "Stale model samples cannot override a newer successful inventory without that model",
             "series": [row("ollama_api_up"), row("ollama_model_loaded", "1 _x20", model="llama3")],
             "checks": [check(0)]},
            {"name": "Model telemetry without an API observation cannot assert health",
             "series": [row("ollama_model_loaded", model="llama3")], "checks": [check(None)]},
            {"name": "No telemetry is not healthy or unhealthy", "series": [], "checks": [check(None)]},
            {"name": "Both health and failure observations expire after two minutes",
             "series": [row("ollama_api_up", "1 0"), row("ollama_model_loaded", "0", model="llama3")],
             "checks": [check(1, "0m"), check(0, "1m"), check(None, "3m")]},
            {"name": "Newest failed scraper cannot be masked by an older success for the same replica",
             "series": [row("ollama_api_up", "1 1 1 1 _ _", job="old"),
                        row("ollama_model_loaded", "1 1 1 1 _ _", job="old", model="llama3"),
                        row("ollama_api_up", "_ _ _ _ 0 0", job="new")],
             "checks": [check(0)]},
            {"name": "One observed available replica serves the model even if another fails",
             "series": [row("ollama_api_up", "0+0x20"), row("ollama_api_up", service_instance_id="pod-b"),
                        row("ollama_model_loaded", "0+0x20", model="llama3", service_instance_id="pod-b")],
             "checks": [check(1)]},
            {"name": "Another replica reporting another model does not rescue this unavailable model",
             "series": [row("ollama_api_up", "0+0x20"), row("ollama_api_up", service_instance_id="pod-b"),
                        row("ollama_model_loaded", model="other", service_instance_id="pod-b")],
             "checks": [check(0)]},
        ]
        for dimension in ("k8s_cluster_name", "service_namespace", "service_name"):
            cases.append({"name": "Unrelated " + dimension + " cannot supply model health",
                          "series": [row("ollama_api_up", **{dimension: "other"}),
                                     row("ollama_model_loaded", model="llama3", **{dimension: "other"})],
                          "checks": [check(None)]})
        # Clusterless inventory is supported without selecting another cluster.
        data = record("METRICS", resource={"service.name": IDENTITY["service_name"],
                      "service.namespace": IDENTITY["service_namespace"]},
                      metric="ollama_model_info", attributes={"model": "llama3"})
        model_tags = component(data, "genai served model")["tags"]
        cases.append({"name": "A model without a cluster label only observes clusterless telemetry",
                      "series": [row("ollama_api_up", k8s_cluster_name=""),
                                 row("ollama_model_loaded", "0+0x20", model="llama3", k8s_cluster_name=""),
                                 row("ollama_api_up", "0+0x20", k8s_cluster_name="other")],
                      "checks": [{"monitor": "ollama-model-unavailable", "monitor_tags": model_tags,
                                  "samples": [{"labels": labels({**IDENTITY, "model": "llama3"}), "value": 1}]}]})
        result = run_promql_cases(cases)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
