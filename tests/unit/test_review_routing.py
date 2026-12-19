"""独立审查发现的路由证明与遍历预算缺口。"""
from dda.chains import build_chains
from dda.graph import Graph
from dda.model import Edge, Node
from dda.pipeline import run_scan


def put(root, file, text):
    path = root / file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


def gateway(root, predicates):
    put(root, 'gateway/src/main/resources/application.yml', '''spring:
  application: {name: edge}
  cloud:
    gateway:
      httpclient: {connect-timeout: 100, response-timeout: 2s}
      routes:
        - id: constrained
          uri: lb://service
          predicates:
''' + predicates)
    put(root, 'service/src/main/resources/application.yml', 'spring.application.name: service\n')


def test_long_form_regex_path_does_not_become_unconstrained_segment(work_tmp):
    gateway(work_tmp, '''            - name: Path
              args:
                patterns: '/items/{id:[0-9]+}'
''')
    result = run_scan(work_tmp)
    route = next(e for e in result.ctx.graph.edges.values() if e.kind == 'GW_SVC')
    assert route.analysis_gaps, '长格式正则Path不能被降成任意字符串且仍然声称精确'


def test_repeated_method_predicates_cannot_be_flattened_to_or(work_tmp):
    gateway(work_tmp, '''            - Path=/items/**
            - Method=GET
            - Method=POST
''')
    result = run_scan(work_tmp)
    route = next(e for e in result.ctx.graph.edges.values() if e.kind == 'GW_SVC')
    assert route.analysis_gaps, '同一路由多个谓词是AND；不支持交集时必须标明缺口'


def test_max_chains_also_limits_path_enumeration_work():
    graph = Graph()
    graph.add_node(Node('fe:web', 'FE', 'web'))
    previous = ['fe:web']
    for depth in range(9):
        current = [f'svc:{depth}-{index}' for index in range(2)]
        for node in current:
            graph.add_node(Node(node, 'SVC', node))
            for parent in previous:
                graph.add_edge(Edge(f'{parent}->{node}', parent, node, 'CALL', 'call'))
        previous = current
    calls = 0
    original = graph.out_edges

    def counted(node):
        nonlocal calls
        calls += 1
        return original(node)

    graph.out_edges = counted
    chains, truncated = build_chains(graph, max_depth=10, max_chains=1)
    assert len(chains) == 1
    assert truncated > 0
    assert calls < 128, f'max_chains=1时仍枚举全部指数路径，out_edges调用{calls}次'
