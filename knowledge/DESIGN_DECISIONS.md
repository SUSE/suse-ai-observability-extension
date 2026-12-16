# Design Decisions - SUSE AI Observability StackPack

This document records the architectural and implementation decisions made for the project.

## 1. Instrumentation Identity
*   **Decision**: We use `suse-ai` as the primary identifier for our instrumentation SDK/tool.
*   **Rationale**: Distinguish SUSE AI telemetry from other GenAI observability tools (like OpenLIT or OpenInference) while remaining compatible with OTel conventions.
*   **Application**: Set `telemetry.sdk.name: suse-ai` in all Resource Attributes.

## 2. Topology Identity (The `suse-ai:` Prefix)
*   **Decision**: Maintain the `suse-ai:` prefix for `externalId`s in the SUSE Observability graph.
*   **Rationale**: The sync engine requires a unique namespace to prevent "claim conflicts" with the standard OpenTelemetry StackPack. Changing this prefix would require a full topology migration. We treat `suse-ai:` as the "GenAI Observability Layer" namespace.

## 3. Dynamic Inference via Multiplexing
*   **Decision**: Use multiple `Sync` nodes in the `.sty` template to infer multiple components from a single OTel payload.
*   **Rationale**: A single physical service (e.g., a vLLM pod) acts as an Application, a GenAI System, and may host multiple Models. Standard OTel mapping only allows one component per payload. Multiplexing allows us to represent all these dimensions.

## 4. Resource-Level Aggregation
*   **Decision**: Aggregate low-cardinality metadata (like model names) from spans into Resource Attributes at the filter level.
*   **Rationale**: Topology components in SUSE Observability are primarily based on Resources. By moving model names to Resource Attributes, we enable the sync engine to dynamically create "Model" components that are linked to the "System" component.

## 5. View Grouping via Labels
*   **Decision**: Use labels (e.g., `suse.ai.managed:true`) rather than strict OTel `typeName`s for grouping components in UI views.
*   **Rationale**: Standard OTel components often share `typeName: service`. Labels allow us to create flexible, overlapping views (e.g., "All AI Systems" including both LLMs and Vector DBs).

## 6. Modular Provisioning
*   **Decision**: Split the StackPack into modular `.sty` files (`shared.sty`, `synchronization.sty`, etc.) included into a master `suse-ai.sty`.
*   **Rationale**: Ease of maintenance and debugging. 
*   **Implementation**: Provisioning imports `shared.sty` (for global URNs like Domains) and `suse-ai.sty` (for instance-specific nodes) sequentially.

## 7. Component Identity Promotion
*   **Decision**: Move name and type promotion logic from Handlebars templates into the Groovy `ComponentMappingFunction`.
*   **Rationale**: Keeps templates clean and allows for complex fallback logic (e.g., checking `suse.ai.component.name` then `service.name` then `externalId`) in a more readable script format.

## 8. 3.0 Component Model and Visual Identity (proposed)
*   **Decision**: Keep one merged component for AI workloads that are the same as their OTel service, contribute to it only through low-specificity overlays, model distinct concepts (served models, model usage, agents, tools, GPU devices) as own components with relations, and add an own domain, layers, icon family and operator-oriented monitors.
*   **Rationale**: 3.0 replaced the Open Telemetry StackPack's presentation for shared components and had no topology structure or consistent icons. SUSE Virtualization and SUSE AI Factory show the overlay and layering patterns.
*   **Details**: [DESIGN_V3_COMPONENT_MODEL.md](DESIGN_V3_COMPONENT_MODEL.md), including the spike that must validate overlay behavior first.

## 9. Telemetry Freshness Scopes
*   **Decision**: Freshness monitors alert on stable scopes: service and cluster for client duration and probes, plus the product for scrapes and runtime gauges. GPUs alert per physical UUID. Replica, Pod IP, job, probe URL, model and endpoint labels stay out of the alert and appear in the scoped **Telemetry freshness** diagnostics instead.
*   **Rationale**: Without desired-state inventory, a replica removed by a rollout, scale-down or completed job produces the same series as a running replica that stopped reporting. Per-replica alerts therefore degraded services for ten minutes after every rollout.
*   **Exception**: A scraped runtime replica (Ollama exporter, Qdrant, vLLM) counts on its own when it emitted the gauge itself in the last fifteen minutes, has not in the last five, and its own `up` sample with a non-empty instance ID is currently 1. The real Collector 0.156.0 emits `up` with the same resource identity as the scraped gauge and marks a removed gauge or target stale (`tests/suse-ai/test_runtime_inventory_collector.py`).
*   **Limits**: After fifteen minutes of total silence a check emits no result, so a sole completed job and an outage look the same. Units and thresholds are unchanged (seconds and 300 for client duration, counts and 0 elsewhere).
