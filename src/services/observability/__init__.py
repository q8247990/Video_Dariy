"""Observability read-model package.

Service-layer gauges surfaced by the operational ``GET /metrics``
endpoint. ``metrics_snapshot`` composes delivery-lag, task-recovery,
pending-backlog, analysis-checkpoint and frame-sampling counters as
read-only queries; the module imports only ``core`` / ``domain`` /
``models`` (never orchestration or other services) so it can be read
from the transport layer without pulling in the orchestration graph.
"""
