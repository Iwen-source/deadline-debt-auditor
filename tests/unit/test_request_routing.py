"""前端请求只能接入与其路径和方法相容的网关路由。"""
import pytest

from dda.chains import build_chains
from dda.graph import Graph
from dda.model import Edge, Endpoint, Node


def graph_for(path, method="GET"):
    graph = Graph()
    for node in [Node("fe:web", "FE", "web"), Node("gw:edge", "GW", "edge"),
                 Node("svc:catalog", "SVC", "catalog"), Node("svc:billing", "SVC", "billing")]:
        graph.add_node(node)
    graph.add_edge(Edge("request", "fe:web", "gw:edge", "FE_GW", "api",
                        endpoints=[Endpoint(method, path)], request_scope="load"))
    graph.add_edge(Edge("catalog", "gw:edge", "svc:catalog", "GW_SVC", "catalog",
                        endpoints=[Endpoint("GET", "/api/catalog/**")]))
    graph.add_edge(Edge("billing", "gw:edge", "svc:billing", "GW_SVC", "billing",
                        endpoints=[Endpoint("POST", "/api/billing/**")]))
    return graph


@pytest.mark.parametrize("path,method,target", [
    ("/api/catalog/items/one", "GET", "svc:catalog"),
    ("/api/catalog", "GET", "svc:catalog"),
    ("/api/billing/payments", "POST", "svc:billing"),
])
def test_request_path_and_method_select_route(path, method, target):
    graph = graph_for(path, method)
    chains, _ = build_chains(graph)
    assert {c.nodes[-1] for c in chains} == {target}


@pytest.mark.parametrize("path,method", [("/other", "GET"), ("/api/catalog/items", "POST")])
def test_unmatched_route_stops_with_gap(path, method):
    chains, _ = build_chains(graph_for(path, method))
    assert chains
    assert all(c.nodes[-1] == "gw:edge" for c in chains)
    assert all(c.analysis_gaps for c in chains)


def test_route_ids_never_fall_back_to_all_routes():
    graph = graph_for("/api/catalog/items")
    graph.edges["request"].route_ids = ["missing"]
    chains, _ = build_chains(graph)
    assert all(c.nodes[-1] == "gw:edge" for c in chains)
    assert all(c.analysis_gaps for c in chains)


def test_path_variables_and_single_wildcard():
    graph = graph_for("/api/catalog/abc")
    graph.edges["catalog"].endpoints = [Endpoint("GET", "/api/catalog/{sku}")]
    chains, _ = build_chains(graph)
    assert {c.nodes[-1] for c in chains} == {"svc:catalog"}
    graph.edges["request"].endpoints[0].path += "/extra"
    chains, _ = build_chains(graph)
    assert all(c.nodes[-1] == "gw:edge" and c.analysis_gaps for c in chains)


def test_overlapping_routes_are_explicit_alternatives():
    graph = graph_for('/api/catalog/items')
    graph.edges['billing'].endpoints = [Endpoint('GET', '/api/**')]
    chains, _ = build_chains(graph)
    assert {c.nodes[-1] for c in chains} == {'svc:catalog', 'svc:billing'}
    assert all(c.analysis_gaps for c in chains)
