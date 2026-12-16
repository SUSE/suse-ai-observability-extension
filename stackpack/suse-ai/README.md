# SUSE AI Observability

StackPacks 2.0 implementation of the SUSE AI extension. AI settings compose with
the Open Telemetry StackPack on its existing services and service instances.
Named agents, requested models, and served vLLM and Ollama models have their own scoped
identities. Kubernetes GPU charts extend existing pods and nodes.

The package contains independent `settings/genai`, `settings/products`, and
`settings/gpu` modules. Only the installed products that emit the corresponding
telemetry receive product presentations. OpenLIT and OpenLLMetry compatibility
transforms are included in the
[`Collector examples`](../../examples/suse-ai/).

Optional HTTP endpoint checks use the resource attribute
`suse.ai.observation.kind=http-probe` on an explicitly classified AI service.
The endpoint charts and availability monitor report observed HTTP 2xx status and
probe duration, not inference request success or latency. Per-pod probes must use
the actual pod UID as `service.instance.id`; cluster-wide product metrics must not
be assigned to an arbitrary pod. Missing probe telemetry remains missing data.

Ollama runtime charts consume `ollama_api_up`, `ollama_loaded_models`, and
`ollama_model_{size_bytes,vram_bytes,context_length}` from an optional exporter of
the local `/api/ps` response. These values describe loaded model copies, reported
memory residency and context length; request and token charts still require
GenAI instrumentation. Runtime model values are shown only for a successful,
current API observation. These exporter metrics are separate from Ollama's
HTTP endpoint checks.

With the inventory-capable exporter and StackPack 3.0.0, `ollama_model_info` from
`/api/tags` adds available models to the Models page, with a link to the hosting
Ollama service.
Idle unloading does not remove them. Models and serving relations expire after
15 minutes without an inventory observation (deletion or sustained API failure).
Ollama IDs include cluster when present and preserve model tags such as `:latest`.
Native service IDs still omit cluster; use distinct logical namespaces for
same-named services in different clusters. Ordinary colons and slashes are valid,
but embedded field separators such as `:service/` retain the documented collision
limitation in the example README.

Open a model for its product charts: Ollama reports loaded state, disk size,
VRAM, loaded allocation and context; vLLM retains its latency, scheduler, cache
and token charts. Shared tables show component health and identity; product
metrics stay on the appropriate component. Client-side
requests and latency stay on caller model-usage views: model names and endpoint
strings alone do not establish a verified serving-service identity.

### Reading model connections

The arrow **inference service → served model** means **serves model**. For example,
`ollama → llama3.2:latest` places the model below its serving engine in topology.
Earlier previews reversed this edge to inherit engine health; models now receive
health from their own product checks instead.

Ollama model availability combines `ollama_model_loaded` with `ollama_api_up` from
the same fresh runtime snapshot. Both loaded and available-but-unloaded models
are healthy. A failed API or a model missing from every observed replica's latest
inventory is unhealthy. Samples older than two minutes produce no check, so
missing telemetry cannot assert health. This measures inventory availability,
not inference correctness or latency. vLLM models keep their direct latency
checks. Agents retain their separate hosting-service health inheritance.

Model highlights show **Served by** and **Hosting inference service** links. Existing
model and service identities are retained when upgrading between these previews.

### Telemetry freshness

The first sample from a source starts its freshness check. A sample with value
zero renews it. Checks run every minute. More than five minutes of silence
produces a deviation. After fifteen minutes the evidence expires. The collection
interval plus delivery delay should stay below five minutes, including when the
workload is idle.

Each check alerts on a stable scope, not on individual replicas: the service and
cluster, plus the product for scrapes and runtime gauges. Replica, Pod IP, job,
probe URL, model and endpoint labels change with rollouts, scale-downs, restarts
and completed jobs, so any source in the scope keeps it fresh. A whole scope going
silent deviates; a single silent replica does not, unless independent inventory
shows that it is still running:

- A runtime replica counts on its own when it emitted the runtime gauge itself
  within fifteen minutes, has not in the last five, and its own scrape is
  currently up. A replica that never emitted the gauge is never enrolled. Removal
  from discovery ends the scrape inventory at its stale marker, or after the
  backend lookback without one. OpenSearch and Elasticsearch cluster health has
  no scrape inventory and is checked per scope only.
- GPUs are checked per physical UUID on their Kubernetes node. The UUID survives
  DCGM exporter restarts and the utilization metric rename.

Every silent source stays visible in the **Telemetry freshness** metrics of the
service, service instance or GPU node. One series per source last seen five to
fifteen minutes ago names the replica, target, endpoint or GPU. Retired replicas
appear there too, because there is no desired-state inventory.

When every source of a scope has been silent for fifteen minutes, its query returns
no observation, so the check contributes no health state rather than a healthy one.
A sole completed job and a total outage look the same in this telemetry. A new
sample restores a healthy result. Use an availability check for a sustained
outage. The fifteen-minute window matches the expiry of the metric-derived
service components.

The client duration monitor keeps its threshold in seconds. It checks the
default five-minute boundary directly. If a series goes stale between
one-minute evaluations, the chart can show 300 seconds for a newer sample.
After five minutes of silence the estimated age can be up to one minute high.
Custom thresholds can therefore fire early. A threshold
of fifteen minutes or more outlasts the evidence window.

| Source | Periodic signal | Where to look |
| --- | --- | --- |
| Instrumented GenAI client, including Open WebUI with the Ollama filter | GenAI client operation duration count, exported periodically even when idle | Calling service, per cluster |
| Prometheus scrapes for KServe, Kubeflow Pipelines, LiteLLM, Milvus, Qdrant and vLLM | `up` for the identified product | Scraped service, per cluster and product |
| Ollama, OpenSearch/Elasticsearch, Qdrant and vLLM runtimes | Respectively `ollama_api_up`, `elasticsearch_cluster_health`, `memory_active_bytes` and `vllm:num_requests_waiting` (also `vllm_num_requests_waiting`) | Product service, per cluster and product; scraped replicas with inventory |
| Configured AI endpoint probes, including the profiles for MCPO, MLflow, Ollama, OpenSearch and Kubeflow Model Registry | `httpcheck_status` from any endpoint | Probed service, per cluster |
| NVIDIA DCGM | `DCGM_FI_DEV_GPU_UTIL` or `DCGM_FI_DEV_GPU_UTIL_RATIO` for each physical GPU UUID | Kubernetes node |

A fresh `up=0` or failed HTTP status confirms delivery of a failure observation.
Kubeflow Pipelines scrape availability and HTTP endpoint availability have
separate checks for those values. Traffic, token counts, model
activity and traces can have natural gaps. A request on the client and a scrape
on the server renew their respective checks independently.

### Package validation

From the public extension repository root, install test dependencies and run:

```sh
python3 -m venv .resources/native-tests
.resources/native-tests/bin/pip install -r tests/requirements.txt
CONTAINER_RUNTIME=docker task stackpack-test PYTHON=.resources/native-tests/bin/python
CONTAINER_RUNTIME=docker task stackpack-validate
task stackpack-package
```

The Taskfile uses immutable validator, Collector and Prometheus pins from
[`scripts/ci/stackpack-images.env`](../../scripts/ci/stackpack-images.env).
Podman is also supported with `CONTAINER_RUNTIME=podman`. Backend tests are
separately enabled with `AI_LIVE_TESTS=1` and the documented fixture environment.

The release artifact is `dist/suse-ai-3.1.0.sts`, accompanied by `SHA256SUMS`.
Packaging uses a plain ZIP with sorted entries, fixed timestamps and permissions.
It needs GNU coreutils/findutils and Info-ZIP, with no CLI or network access.
For comparison, CLI 3.9.2 can package the same file contents:

```sh
STS_EXPERIMENTAL_STACKPACKS=1 sts stackpack package -d stackpack/suse-ai -f /tmp/suse-ai-cli.sts
```

The first public native extension release was 3.0.0. Its original native settings came from
StackVista/suse-stackpacks 34c1246 (upstream package version 3.0.1).
See the [release and migration record](../../knowledge/NATIVE_STACKPACK_RELEASE.md)
for the exact import inventory, adaptations and setup-container contract.
Use CLI 3.9.2 for setup. Packaging and offline validation do not establish runtime
compatibility with every 2.11 release. Validate topology and metric behavior on
the target instance before retiring the custom topology exporter.
