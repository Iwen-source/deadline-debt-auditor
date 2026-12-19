"""共享预算、不确定默认值和输入完整性回归。"""
from __future__ import annotations

import pytest

from dda import defaults
from dda.calculator import compute_chain
from dda.config import load_config
from dda.graph import Graph
from dda.interval import INF, Interval
from dda.loaders import LoadError, load_yaml
from dda.model import Chain, Edge, Node, RetryPolicy, SourceKind, TimeoutPolicy, TimeValue


def test_shared_deadline_limits_retries_and_backoff():
    graph = Graph()
    graph.add_node(Node("fe:web", "FE", "web"))
    graph.add_node(Node("ext:api", "EXT", "api", work=TimeValue(Interval.unknown(), SourceKind.UNKNOWN)))
    edge = Edge("request", "fe:web", "ext:api", "FE_SVC", "api",
                timeout=TimeoutPolicy(total_deadline=TimeValue(Interval.exact(1000), SourceKind.EXPLICIT)),
                retries=[RetryPolicy("axios-retry", Interval.exact(3), [Interval.exact(200)],
                                     False, False, {"GET"}, "HIGH", SourceKind.EXPLICIT)])
    graph.add_edge(edge)
    chain = Chain("shared", "fe:web", ["fe:web", "ext:api"], ["request"], "IDEMPOTENT")
    metric = compute_chain(chain, graph)
    assert metric.user_worst.hi == 1000
    assert metric.amplification.lo == 1 and metric.amplification.hi == 3
    edge.timeout = TimeoutPolicy(total_per_attempt=TimeValue(Interval.exact(1000), SourceKind.EXPLICIT))
    assert compute_chain(chain, graph).user_worst.hi == 3400


def test_unverified_default_does_not_become_a_proven_timeout():
    value = defaults.time_value("feign.options.read")
    assert value.source == SourceKind.UNKNOWN
    assert value.interval.lo == 0 and value.interval.hi == INF
    assert "60000" in value.evidence[0].raw


@pytest.mark.parametrize("text", [
    "thresholds: {margin_ratio: 1}",
    "thresholds: {max_depth: -1}",
    "local_ms: {order: -3}",
    "local_ops: {order: {db: 1.5}}",
    "p99_ms: {client: .nan}",
    "suppress: [{rule: X, reason: ''}]\nthresholds: []",
    "- invalid-root",
])
def test_invalid_project_configuration_is_rejected(work_tmp, text):
    file = work_tmp / ".dda.yml"
    file.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError):
        load_config(file)


def test_duplicate_yaml_is_not_silently_overwritten():
    with pytest.raises(LoadError):
        load_yaml("spring:\n  application: {name: first}\nspring:\n  application: {name: second}\n", "application.yml")


def test_fallback_rejects_unsupported_flow_yaml():
    with pytest.raises(LoadError):
        load_yaml("spring: {application: {name: order}}\n", "application.yml", force_fallback=True)
