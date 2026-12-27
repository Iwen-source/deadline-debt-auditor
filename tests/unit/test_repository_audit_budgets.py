"""审计回归：混合方法调用链、互斥重试策略与资源零超时。"""
from __future__ import annotations

import pytest

from dda.calculator import compute_chain
from dda.chains import build_chains
from dda.graph import Graph
from dda.interval import INF, Interval
from dda.model import Edge, Endpoint, Node, RetryPolicy, SourceKind, TimeoutPolicy, TimeValue
from dda.pipeline import run_scan


def _graph() -> Graph:
    graph = Graph()
    for name, kind in (("web", "FE"), ("order", "SVC"), ("remote", "SVC")):
        graph.add_node(Node(name, kind, name))
    graph.add_edge(Edge("entry", "web", "order", "FE_SVC", "write", [Endpoint("POST", "/write")]))
    graph.add_edge(Edge(
        "downstream", "order", "remote", "FEIGN", "remote", [Endpoint("GET", "/read")],
        timeout=TimeoutPolicy(total_per_attempt=TimeValue(Interval.exact(100), SourceKind.EXPLICIT)),
        retries=[RetryPolicy("read-retry", Interval.exact(3), [Interval.exact(10)], False, False,
                             {"GET"}, "HIGH", SourceKind.EXPLICIT)],
    ))
    return graph


def test_post_entry_keeps_get_downstream_and_its_retry():
    graph = _graph()
    chains, _ = build_chains(graph)
    assert len(chains) == 1
    chain = chains[0]
    assert chain.method_class == "NON_IDEMPOTENT"
    assert chain.edges == ["entry", "downstream"]
    metrics = compute_chain(chain, graph)
    assert metrics.edges[1].attempts == Interval.exact(3)
    assert metrics.edges[1].observed.hi == 320


def test_alternative_endpoints_keep_slow_backoff_without_multiplying_policies():
    graph = _graph()
    edge = graph.edges["downstream"]
    edge.endpoints.append(Endpoint("GET", "/slow"))
    edge.retries[0].endpoints = ["GET /read"]
    edge.retries.append(RetryPolicy(
        "slow-retry", Interval.exact(2), [Interval.exact(1000)], False, False,
        {"GET"}, "HIGH", SourceKind.EXPLICIT, endpoints=["GET /slow"],
    ))
    chain = next(c for c in build_chains(graph)[0] if c.edges == ["entry", "downstream"])
    metrics = compute_chain(chain, graph)
    assert metrics.edges[1].attempts.lo == 2
    assert metrics.edges[1].attempts.hi == 3
    assert metrics.edges[1].observed.lo == 320
    assert metrics.edges[1].observed.hi == 1200
    assert metrics.amplification.hi == 3


@pytest.mark.parametrize("endpoints", [[], [Endpoint(None, "/read"), Endpoint(None, "/slow")]])
def test_unknown_methods_keep_endpoint_retry_scopes_mutually_exclusive(endpoints):
    graph = _graph()
    edge = graph.edges["downstream"]
    edge.endpoints = endpoints
    edge.retries[0].endpoints = ["GET /read"]
    edge.retries[0].attempts = Interval.exact(2)
    edge.retries.append(RetryPolicy(
        "slow-retry", Interval.exact(3), [Interval.exact(1000)], False, False,
        {"GET"}, "HIGH", SourceKind.EXPLICIT, endpoints=["GET /slow"],
    ))
    chain = next(c for c in build_chains(graph)[0] if c.edges == ["entry", "downstream"])
    metrics = compute_chain(chain, graph)
    assert metrics.edges[1].attempts.lo == 1
    assert metrics.edges[1].attempts.hi == 3
    assert metrics.edges[1].observed.hi == 2300
    assert metrics.amplification.hi == 3


def test_any_method_scope_applies_to_matching_path():
    graph = _graph()
    edge = graph.edges["downstream"]
    edge.retries[0].endpoints = ["ANY /read"]
    chain = build_chains(graph)[0][0]
    assert compute_chain(chain, graph).edges[1].attempts.hi == 3


def test_gateway_forwarding_preserves_concrete_frontend_method():
    graph = _graph()
    graph.nodes["order"].kind = "GW"
    graph.edges["entry"].kind = "FE_GW"
    graph.edges["entry"].endpoints = [Endpoint("GET", "/read")]
    edge = graph.edges["downstream"]
    edge.kind = "GW_SVC"
    edge.endpoints = [Endpoint(None, "/**")]
    edge.retries[0].applies_to_methods = {"HEAD"}
    chain = build_chains(graph)[0][0]
    assert compute_chain(chain, graph).edges[1].attempts.hi == 1


@pytest.mark.parametrize("method,method_class", [("HEAD", "IDEMPOTENT"), ("PROPFIND", "NON_IDEMPOTENT")])
def test_gateway_path_only_route_counts_declared_retry_methods(work_tmp, method, method_class):
    resources = work_tmp / "gateway/src/main/resources"
    resources.mkdir(parents=True)
    (resources / "application.yml").write_text("""spring:
  application: {name: gateway}
  cloud:
    gateway:
      httpclient: {connect-timeout: 100, response-timeout: 1s}
      routes:
        - id: remote
          uri: http://remote
          predicates: [Path=/**]
          filters:
            - name: Retry
              args: {retries: 2, methods: [METHOD]}
""".replace("METHOD", method), encoding="utf-8")
    result = run_scan(work_tmp)
    by_method = {chain.method_class: result.metrics_map[chain.id] for chain in result.chains}
    assert by_method[method_class].edges[0].attempts.lo == 1
    assert by_method[method_class].edges[0].attempts.hi == 3
    other = "NON_IDEMPOTENT" if method_class == "IDEMPOTENT" else "IDEMPOTENT"
    assert by_method[other].edges[0].attempts.hi == 1


def test_zero_resource_timeouts_follow_framework_semantics(work_tmp):
    resource = work_tmp / "svc/src/main/resources"
    resource.mkdir(parents=True)
    (resource / "application.yml").write_text(
        "spring:\n  application: {name: svc}\n  datasource:\n"
        "    url: jdbc:mysql://localhost/db\n    hikari: {connection-timeout: 0}\n"
        "  data:\n    redis: {timeout: 0s}\n"
        "mybatis:\n  configuration:\n    default-statement-timeout: 0\n", encoding="utf-8",
    )
    result = run_scan(work_tmp, deterministic=True)
    parts = result.ctx.resource_parts
    assert parts["res:svc/db"]["hikari"].interval.hi == 2147483647
    assert parts["res:svc/db"]["statement"].interval.lo == INF
    assert parts["res:svc/redis"]["redis"].interval.lo == INF
    assert any(f.rule == "UNBOUNDED_WAIT" for f in result.findings)
