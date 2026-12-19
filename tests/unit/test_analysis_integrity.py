"""不确定性必须限制受影响的结论，同时保留独立的已知事实。"""
from copy import deepcopy
from pathlib import Path
import pytest

from dda.calculator import active_retries, compute_chain
from dda.config import DEFAULTS
from dda.discover import VersionInfo
from dda.graph import ScanContext
from dda.interval import Interval
from dda.model import Chain, Edge, Endpoint, Node, RetryPolicy, SourceKind, TimeValue, TimeoutPolicy, Unresolved
from dda.rules import evaluate_rules
from dda.solver import solve_for_chains


def _context():
    ctx = ScanContext(Path('.'), deepcopy(DEFAULTS), VersionInfo())
    for label in ('a', 'b'):
        ctx.graph.add_node(Node(f'fe:{label}', 'FE', label))
        ctx.graph.add_node(Node(f'svc:{label}', 'SVC', label))
        ctx.graph.add_edge(Edge(label, f'fe:{label}', f'svc:{label}', 'FE_SVC', label,
            timeout=TimeoutPolicy(total_per_attempt=TimeValue(Interval.exact(500), SourceKind.EXPLICIT))))
    chains = [Chain(label, f'fe:{label}', [f'fe:{label}', f'svc:{label}'], [label], 'IDEMPOTENT') for label in ('a', 'b')]
    return ctx, chains


def test_unknown_retry_is_not_one_and_preserves_known_policies():
    ctx, chains = _context()
    edge = ctx.graph.edges['a']
    edge.retry_status = 'UNKNOWN'
    edge.retries = [RetryPolicy('known-layer', Interval.exact(3), [], False, False, None, 'HIGH', SourceKind.EXPLICIT)]
    before = edge.to_json()
    metric = compute_chain(chains[0], ctx.graph)
    assert metric.amplification.lo == 3
    assert metric.amplification.has_inf
    assert edge.to_json() == before  # 分析不能把未知策略回写污染输入。
    assert any(r.source == SourceKind.UNKNOWN for r in active_retries(edge, 'IDEMPOTENT'))


def test_ambiguous_relation_downgrades_only_affected_numeric_findings():
    ctx, chains = _context()
    ctx.graph.edges['a'].binding_status = 'AMBIGUOUS'
    for label in ('a', 'b'):
        ctx.graph.nodes[f'svc:{label}'].local_ms = Interval.exact(2000)
    metrics = {c.id: compute_chain(c, ctx.graph) for c in chains}
    findings = evaluate_rules(ctx, chains, metrics)
    affected = [f for f in findings if f.rule == 'BUDGET_OVERFLOW' and 'a' in f.edge_ids]
    known = [f for f in findings if f.rule == 'BUDGET_OVERFLOW' and 'b' in f.edge_ids]
    assert affected and all(not f.gate_eligible and f.certainty == 'POSSIBLE' and f.severity != 'HIGH' for f in affected)
    assert known and all(f.gate_eligible and f.certainty == 'DEFINITE' for f in known)


def test_solver_refuses_only_chain_with_unproven_scope():
    ctx, chains = _context()
    ctx.graph.edges['a'].analysis_gaps = ['动态 wrapper 无法确定调用次数']
    metrics = {c.id: compute_chain(c, ctx.graph) for c in chains}
    solutions = {s.chain_id: s for s in solve_for_chains(ctx, chains, metrics, 1000)}
    assert solutions['a'].status == 'INSUFFICIENT_EVIDENCE'
    assert not solutions['a'].edges
    assert solutions['a'].min_feasible_slo_ms is None
    assert solutions['b'].status == 'CANDIDATE'
    assert solutions['b'].edges


def test_explicit_scoped_diagnostic_prevents_precise_solver_advice():
    ctx, chains = _context()
    ctx.unresolved.append(Unresolved('BLINDSPOT', '未知异步下游', impact='svc:a'))
    metrics = {c.id: compute_chain(c, ctx.graph) for c in chains}
    solutions = {s.chain_id: s for s in solve_for_chains(ctx, chains, metrics, 1000)}
    assert solutions['a'].status == 'INSUFFICIENT_EVIDENCE'
    assert solutions['b'].status == 'CANDIDATE'


def _snapshot(ctx, chain):
    from dda.pipeline import ScanResult
    metric = compute_chain(chain, ctx.graph)
    return ScanResult(ctx, 'default', [chain], {chain.id: metric}, [], None, 0, 0, {}, '')


def test_diff_new_unknown_retry_is_analysis_regression_not_proven_slo_breach():
    from dda.diff import _compare_results
    base_ctx, chains = _context()
    head_ctx, _ = _context()
    head_ctx.graph.edges['a'].retry_status = 'UNKNOWN'
    head_ctx.unresolved.append(Unresolved('DYNAMIC_CODE', '循环退出条件未知', impact='a'))
    data, _, code = _compare_results('HEAD', 'unused', [], _snapshot(base_ctx, chains[0]),
                                    _snapshot(head_ctx, chains[0]), 1000, 'high')
    assert not data['slo_breached']
    assert code == 1
    assert data['analysis_regressions']
    assert data['possible_slo_breaches']


def test_diff_known_slo_regression_still_blocks():
    from dda.diff import _compare_results
    base_ctx, chains = _context()
    head_ctx, _ = _context()
    head_ctx.graph.edges['a'].timeout.total_per_attempt.interval = Interval.exact(1500)
    data, _, code = _compare_results('HEAD', 'unused', [], _snapshot(base_ctx, chains[0]),
                                    _snapshot(head_ctx, chains[0]), 1000, 'high')
    assert data['slo_breached']
    assert code == 2


def test_upstream_unknown_does_not_erase_proven_downstream_budget_fact():
    ctx, _ = _context()
    first = ctx.graph.edges['a']
    first.binding_status = 'UNKNOWN'
    downstream = Edge('internal', 'svc:a', 'svc:b', 'FEIGN', 'remote',
        timeout=TimeoutPolicy(total_per_attempt=TimeValue(Interval.exact(500), SourceKind.EXPLICIT)))
    ctx.graph.add_edge(downstream)
    ctx.graph.nodes['svc:b'].local_ms = Interval.exact(2000)
    chain = Chain('nested', 'fe:a', ['fe:a', 'svc:a', 'svc:b'], ['a', 'internal'], 'IDEMPOTENT')
    findings = evaluate_rules(ctx, [chain], {chain.id: compute_chain(chain, ctx.graph)})
    internal = [f for f in findings if f.rule == 'BUDGET_OVERFLOW' and f.edge_ids == ['internal']]
    assert internal and all(f.gate_eligible and f.certainty == 'DEFINITE' for f in internal)


@pytest.mark.parametrize('reverse', [False, True])
def test_known_overflow_witness_survives_uncertain_sibling_path(reverse):
    ctx, _ = _context()
    ctx.graph.add_node(Node('svc:c', 'SVC', 'c', local_ms=Interval.exact(2000)))
    ctx.graph.nodes['svc:b'].local_ms = Interval.exact(2000)
    for label, target, status in [('known', 'svc:b', 'RESOLVED'), ('unknown', 'svc:c', 'UNKNOWN')]:
        ctx.graph.add_edge(Edge(label, 'svc:a', target, 'FEIGN', label,
            timeout=TimeoutPolicy(total_per_attempt=TimeValue(Interval.exact(3000), SourceKind.EXPLICIT)),
            binding_status=status))
    chains = [Chain(label, 'fe:a', ['fe:a', 'svc:a', target], ['a', label], 'IDEMPOTENT')
              for label, target in [('known', 'svc:b'), ('unknown', 'svc:c')]]
    if reverse:
        chains.reverse()
    findings = evaluate_rules(ctx, chains, {c.id: compute_chain(c, ctx.graph) for c in chains})
    outer = [f for f in findings if f.rule == 'BUDGET_OVERFLOW' and f.edge_ids == ['a']]
    assert outer and all(f.gate_eligible and f.certainty == 'DEFINITE' for f in outer)


@pytest.mark.parametrize('unknown_backoff', [False, True])
@pytest.mark.parametrize('binding_status', ['RESOLVED', 'AMBIGUOUS'])
def test_known_write_retry_does_not_depend_on_unknown_timeout_or_sql(unknown_backoff, binding_status):
    ctx, chains = _context()
    edge=ctx.graph.edges['a']
    edge.binding_status=binding_status
    edge.endpoints=[Endpoint('POST','/submit')]
    edge.timeout.total_per_attempt=TimeValue(Interval.unknown(),SourceKind.UNKNOWN)
    edge.retries=[RetryPolicy('explicit-policy',Interval.exact(3),
        [Interval.unknown()] if unknown_backoff else [], False,False,None,'HIGH',SourceKind.EXPLICIT)]
    ctx.graph.add_node(Node('res:sql','RES','sql',work=TimeValue(Interval.unknown(),SourceKind.UNKNOWN)))
    ctx.graph.nodes['svc:a'].resources=['res:sql']
    chains[0].method_class='NON_IDEMPOTENT'
    findings=evaluate_rules(ctx,[chains[0]],{chains[0].id:compute_chain(chains[0],ctx.graph)})
    write=[f for f in findings if f.rule=='NON_IDEMPOTENT_RETRY']
    expected_certainty='DEFINITE' if binding_status=='RESOLVED' else 'POSSIBLE'
    assert write and all(f.certainty==expected_certainty and f.gate_eligible==(binding_status=='RESOLVED') for f in write)
    if not unknown_backoff:
        no_backoff=[f for f in findings if f.rule=='NO_BACKOFF_JITTER']
        assert no_backoff and all(f.certainty==expected_certainty and f.gate_eligible==(binding_status=='RESOLVED') for f in no_backoff)


def test_known_attempt_amplification_does_not_depend_on_unknown_work_duration():
    ctx, chains = _context()
    edge=ctx.graph.edges['a']
    edge.timeout.total_per_attempt=TimeValue(Interval.unknown(),SourceKind.UNKNOWN)
    edge.retries=[RetryPolicy('explicit-policy',Interval.exact(9),[Interval.unknown()],False,False,None,'HIGH',SourceKind.EXPLICIT)]
    ctx.graph.add_node(Node('res:sql','RES','sql',work=TimeValue(Interval.unknown(),SourceKind.UNKNOWN)))
    ctx.graph.nodes['svc:a'].resources=['res:sql']
    findings=evaluate_rules(ctx,[chains[0]],{chains[0].id:compute_chain(chains[0],ctx.graph)})
    amplification=[f for f in findings if f.rule=='RETRY_AMPLIFICATION']
    assert amplification and all(f.certainty=='DEFINITE' and f.gate_eligible for f in amplification)
