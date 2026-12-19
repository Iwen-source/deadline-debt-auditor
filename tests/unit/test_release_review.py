"""发布前独立审查：Java模型缺口必须限制实际受影响链。"""
from copy import deepcopy
from pathlib import Path

import pytest

from dda.calculator import compute_chain
from dda.config import DEFAULTS
from dda.discover import VersionInfo
from dda.graph import ScanContext
from dda.interval import Interval
from dda.model import Chain, Edge, Evidence, Node, SourceKind, TimeValue, TimeoutPolicy, Unresolved
from dda.solver import solve_for_chains
from dda.pipeline import run_scan


def put(root, name, text):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


def test_same_qualified_type_in_independent_modules_is_not_ambiguous(work_tmp):
    for name in ('one', 'two'):
        put(work_tmp, f'{name}/pom.xml', f'<project><groupId>demo</groupId><artifactId>{name}</artifactId><version>1</version></project>')
        put(work_tmp, f'{name}/src/main/resources/application.yml', f'spring.application.name: {name}\n')
        put(work_tmp, f'{name}/src/main/java/demo/Config.java', 'package demo; class Config {}')
    result = run_scan(work_tmp)
    assert not any('重复Java全限定类型' in gap.message for gap in result.ctx.unresolved)


def test_shared_module_model_gap_is_scoped_to_visible_consumer(work_tmp):
    put(work_tmp, 'lib/pom.xml', '<project><groupId>demo</groupId><artifactId>lib</artifactId><version>1</version><profiles><profile><id>alternate</id></profile></profiles></project>')
    for name in ('a', 'b', 'c'):
        dep = '<dependencies><dependency><groupId>demo</groupId><artifactId>lib</artifactId><version>1</version></dependency></dependencies>' if name in ('a', 'b') else ''
        put(work_tmp, f'{name}/pom.xml', f'<project><groupId>demo</groupId><artifactId>{name}</artifactId><version>1</version>{dep}</project>')
        put(work_tmp, f'{name}/src/main/resources/application.yml', f'spring.application.name: {name}\n')
    result = run_scan(work_tmp)
    gaps = [gap for gap in result.ctx.unresolved if gap.kind == 'MAVEN_MODEL_GAP']
    assert any(gap.impact == 'svc:a' for gap in gaps)
    assert any(gap.impact == 'svc:b' for gap in gaps)
    assert not any(gap.impact == 'svc:c' for gap in gaps)


def test_duplicate_service_names_keep_modules_and_resources_separate(work_tmp):
    for module, name, port, timeout in [('one', 'duplicate', 8101, 100),
                                       ('two', 'duplicate', 8102, 200),
                                       ('three', 'independent', 8103, 300)]:
        put(work_tmp, f'{module}/src/main/resources/application.yml',
            f'spring:\n  application: {{name: {name}}}\n  data:\n    redis: {{timeout: {timeout}ms}}\nserver: {{port: {port}}}\n')
    put(work_tmp, 'gateway/src/main/resources/application.yml', '''spring:
  application: {name: edge}
  cloud:
    gateway:
      httpclient: {connect-timeout: 100, response-timeout: 1s}
      routes:
        - id: duplicate-name
          uri: lb://duplicate
          predicates: [Path=/**]
server: {port: 8080}
''')
    put(work_tmp, 'web/package.json', '{"name":"web","dependencies":{"axios":"1"}}')
    put(work_tmp, 'web/src/client.js', "import axios from 'axios';\n" + '\n'.join(
        f"axios.get('http://localhost:{port}/probe',{{timeout:5000}});" for port in (8101, 8102, 8103, 8080)))
    result = run_scan(work_tmp)
    services = [svc for svc in result.ctx.services.values() if svc.name == 'duplicate']
    assert len(services) == 2
    assert len({svc.node_id for svc in services}) == 2
    assert {result.ctx.graph.nodes[result.ctx.graph.nodes[svc.node_id].resources[0]].work.interval.hi
            for svc in services} == {100, 200}
    assert len({result.ctx.graph.nodes[svc.node_id].resources[0] for svc in services}) == 2
    route = next(edge for edge in result.ctx.graph.edges.values() if edge.kind == 'GW_SVC')
    assert route.callee.startswith('ext:')
    assert route.binding_status == 'AMBIGUOUS'
    assert any(gap.kind == 'AMBIGUOUS_SERVICE' for gap in result.ctx.unresolved)
    direct_ids = {svc.node_id for svc in services} | {'svc:independent'}
    direct_chains = [chain for chain in result.chains if chain.nodes[-1] in direct_ids]
    assert len(direct_chains) == 3
    solutions = solve_for_chains(result.ctx, result.chains, result.metrics_map, 10000)
    assert all(solution.status == 'CANDIDATE' for solution in solutions
               if solution.chain_id in {chain.id for chain in direct_chains})
    assert any(solution.status == 'INSUFFICIENT_EVIDENCE' for solution in solutions)


@pytest.mark.parametrize('kind,file', [
    ('MAVEN_MODEL_GAP', 'service-a/pom.xml'),
    ('JAVA_PARSE_GAP', 'service-a/src/main/java/example/Calls.java'),
])
def test_java_model_diagnostics_scope_solver_without_disabling_other_service(kind, file):
    ctx = ScanContext(Path('.'), deepcopy(DEFAULTS), VersionInfo())
    chains = []
    for name in ('a', 'b'):
        ctx.graph.add_node(Node('fe:' + name, 'FE', name))
        ctx.graph.add_node(Node('svc:' + name, 'SVC', name, module_path='service-' + name))
        ctx.graph.add_edge(Edge(name, 'fe:' + name, 'svc:' + name, 'FE_SVC', 'api',
                               timeout=TimeoutPolicy(total_per_attempt=TimeValue(
                                   Interval.exact(500), SourceKind.EXPLICIT))))
        chains.append(Chain(name, 'fe:' + name, ['fe:' + name, 'svc:' + name], [name], 'IDEMPOTENT'))
    ctx.unresolved.append(Unresolved(kind, '模型缺口可能隐藏下游调用',
                                     [Evidence(file, 1, kind, 'synthetic source gap')]))
    metrics = {chain.id: compute_chain(chain, ctx.graph) for chain in chains}
    solutions = {item.chain_id: item for item in solve_for_chains(ctx, chains, metrics, 1000)}
    assert solutions['a'].status == 'INSUFFICIENT_EVIDENCE'
    assert not solutions['a'].edges
    assert solutions['b'].status == 'CANDIDATE'
