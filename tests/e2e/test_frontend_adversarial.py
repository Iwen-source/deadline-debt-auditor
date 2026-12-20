"""独立负例挑战：未知必须披露，同时简单已知语义仍应精确。"""
import pytest

from dda.pipeline import run_scan
from dda.solver import solve_for_chains


def scan(root, body):
    web = root / 'browser'
    (web / 'src').mkdir(parents=True)
    (web / 'package.json').write_text('{"name":"review-app","dependencies":{"axios":"1"}}', encoding='utf-8')
    (web / 'src/http.ts').write_text("import axios from 'axios';\nconst api=axios.create({baseURL:'http://localhost:8179',timeout:1000});\n" + body, encoding='utf-8')
    resources = root / 'service/src/main/resources'
    resources.mkdir(parents=True)
    (resources / 'application.yml').write_text('server: {port: 8179}\nspring:\n  application: {name: backend}\n', encoding='utf-8')
    return run_scan(root, deterministic=True)


def requests(result, endpoint='/probe'):
    return [edge for edge in result.ctx.graph.edges.values() if any(ep.path==endpoint for ep in edge.endpoints)]


def precise_or_disclosed(result, expected, endpoint='/probe'):
    edges = requests(result, endpoint)
    assert edges, '不能静默丢掉请求'
    for edge in edges:
        tv = edge.timeout.total_per_attempt
        if tv.interval.lo == tv.interval.hi and tv.source.value != 'UNKNOWN':
            assert tv.interval.hi == expected
        else:
            assert result.json_data['scan_status'] == 'partial'


def test_block_lexical_shadow_does_not_escape(work_tmp):
    r = scan(work_tmp, "let wait=2100; { const wait=9300; } api.get('/probe',{timeout:wait});")
    precise_or_disclosed(r, 2100)


def test_augmented_assignment_is_not_plain_assignment(work_tmp):
    r = scan(work_tmp, "let wait=2100; wait *= 3; api.get('/probe',{timeout:wait});")
    precise_or_disclosed(r, 6300)


def test_conditional_object_mutation_does_not_become_certain(work_tmp):
    r = scan(work_tmp, "const opts={timeout:2100}; if(runtimeFlag){opts.timeout=9300;} api.get('/probe',opts);")
    edges = requests(r)
    assert edges
    assert all(e.timeout.total_per_attempt.source.value=='UNKNOWN' or
               (e.timeout.total_per_attempt.interval.lo<=2100 and e.timeout.total_per_attempt.interval.hi>=9300)
               for e in edges)


@pytest.mark.parametrize('expression,expected', [('0 || 7200',7200), ('null ?? 7200',7200), ('0 ?? 7200',float('inf'))])
def test_known_logical_defaults_keep_javascript_semantics(work_tmp,expression,expected):
    r=scan(work_tmp,f"api.get('/probe',{{timeout:{expression}}});")
    edges=requests(r)
    assert edges and all(e.timeout.total_per_attempt.interval.hi==expected for e in edges)


@pytest.mark.parametrize('expression', ['runtimeWait || 7200', 'runtimeWait ?? 7200'])
def test_unknown_default_left_operand_is_not_fallback_literal(work_tmp,expression):
    r=scan(work_tmp,f"api.get('/probe',{{timeout:{expression}}});")
    edges=requests(r)
    assert edges and all(e.timeout.total_per_attempt.source.value=='UNKNOWN' for e in edges)
    assert r.json_data['scan_status']=='partial'


def test_known_spread_order_keeps_last_property(work_tmp):
    r=scan(work_tmp,"const opts={timeout:7200};api.get('/probe',{...opts,timeout:5100});api.get('/other',{timeout:5100,...opts});")
    assert all(e.timeout.total_per_attempt.interval.hi==5100 for e in requests(r)) and requests(r)
    assert all(e.timeout.total_per_attempt.interval.hi==7200 for e in requests(r,'/other')) and requests(r,'/other')


def test_unknown_spread_followed_by_literal_can_keep_timeout_but_not_target(work_tmp):
    r=scan(work_tmp,"api.get('/probe',{...runtimeOptions,timeout:5100});")
    edges=requests(r)
    assert edges and all(e.timeout.total_per_attempt.interval.hi==5100 for e in edges)
    assert all(e.binding_status!='RESOLVED' for e in edges)


def test_missing_argument_uses_default_but_unknown_argument_does_not(work_tmp):
    r=scan(work_tmp,"function load(path,opts={timeout:7200}){return api.get(path,opts);}load('/probe');load('/other',runtimeOptions);")
    assert requests(r) and all(e.timeout.total_per_attempt.interval.hi==7200 for e in requests(r))
    assert requests(r,'/other') and all(e.timeout.total_per_attempt.source.value=='UNKNOWN' for e in requests(r,'/other'))


def test_batch_loop_with_catch_is_not_failure_retry(work_tmp):
    r=scan(work_tmp,"async function batch(){for(let i=0;i<3;i++){try{await api.post('/batch',{item:i});}catch(e){logFailure(e);}}}batch();")
    edges=requests(r,'/batch')
    assert edges
    assert not any(policy.mechanism=='loop-retry' and not policy.attempts.has_inf for e in edges for policy in e.retries)
    assert r.json_data['scan_status']=='partial'  # 尚未建模批次/循环，也不能称扫描完整。


def test_object_method_override_is_preserved(work_tmp):
    r=scan(work_tmp,"const repository={load(opts){return api.get('/probe',opts);}};repository.load({timeout:7200});")
    edges=requests(r)
    assert edges and all(e.timeout.total_per_attempt.interval.hi==7200 for e in edges)


def test_unknown_await_in_catch_is_not_literal_backoff(work_tmp):
    r=scan(work_tmp,"async function load(){for(let i=0;i<3;i++){try{return await api.get('/probe');}catch(e){await auditFailure(300);}}}load();")
    edges=requests(r)
    assert edges
    assert not any(delay.is_exact and delay.hi==300 for e in edges for policy in e.retries for delay in policy.backoff_ms)
    assert r.json_data['scan_status']=='partial'


def test_unknown_short_circuit_keeps_conditional_request_or_reports_gap(work_tmp):
    r=scan(work_tmp,"runtimeFlag && api.get('/conditional',{timeout:7200});")
    assert requests(r,'/conditional') or any(u.kind in ('DYNAMIC_CODE','UNSUPPORTED_CONTROL_FLOW')
        and ('条件' in u.message or '短路' in u.message) for u in r.ctx.unresolved)


def test_request_after_unconditional_return_is_not_proven_live(work_tmp):
    r=scan(work_tmp,"function load(){return api.get('/probe',{timeout:7200});api.get('/dead',{timeout:9300});}load();")
    assert requests(r) and all(e.timeout.total_per_attempt.interval.hi==7200 for e in requests(r))
    assert not requests(r,'/dead') or all(e.analysis_gaps for e in requests(r,'/dead'))


def test_unmodeled_batch_taints_its_solver_chain_but_not_independent_request(work_tmp):
    r=scan(work_tmp,"async function batch(){for(let i=0;i<3;i++){try{await api.post('/batch',{item:i});}catch(e){logFailure(e);}}}batch();api.get('/probe');")
    solutions={s.chain_id:s for s in solve_for_chains(r.ctx,r.chains,r.metrics_map,2000)}
    status={ep.path:solutions[c.id].status for c in r.chains if c.id in solutions
            for edge_id in c.edges for ep in r.ctx.graph.edges[edge_id].endpoints}
    assert status['/batch']=='INSUFFICIENT_EVIDENCE'
    assert status['/probe']=='CANDIDATE'


def test_try_catch_shared_ui_helper_is_not_callback_retry(work_tmp):
    """本地降级反例：try/catch 均调用同一本地 UI helper，不构成对请求的 callback-retry。"""
    r = scan(
        work_tmp,
        """
function setStatus(msg) { return msg; }
function buildFallback() { return [{ id: 1 }]; }
async function generate() {
  try {
    setStatus('loading');
    const res = await api.post('/ai/schedule', {});
    setStatus('done');
    return res;
  } catch (err) {
    buildFallback();
    setStatus('fallback');
    return null;
  }
}
generate();
""",
    )
    edges = requests(r, '/ai/schedule')
    assert edges
    assert not any(p.mechanism == 'callback-retry' for e in edges for p in e.retries)


def test_try_catch_fallback_with_different_args_is_not_callback_retry(work_tmp):
    """不同参数降级反例：try 与 catch 调用同一封装但参数不同，不判为同一请求重试。"""
    r = scan(
        work_tmp,
        """
function fetchEndpoint(path) { return api.get(path); }
async function load() {
  try {
    return await fetchEndpoint('/primary');
  } catch (err) {
    return await fetchEndpoint('/fallback');
  }
}
load();
""",
    )
    primary = requests(r, '/primary')
    assert primary
    assert not any(p.mechanism == 'callback-retry' for e in primary for p in e.retries)


def test_for_of_candidate_and_failover_loops_are_not_loop_retry(work_tmp):
    """候选遍历与故障转移反例：for...of 遍历候选 ID 或候选地址，不判为 loop-retry。"""
    r = scan(
        work_tmp,
        """
async function probeCandidates(ids, hosts) {
  for (const id of ids) {
    try {
      const res = await api.get('/records/lookup', { params: { id } });
      if (res) return res;
    } catch {}
  }
  for (const host of hosts) {
    try {
      await api.get('/health', { params: { host } });
      return true;
    } catch (e) {
      if (e) return false;
    }
  }
  return false;
}
probeCandidates(['a', 'b'], ['h1', 'h2']);
""",
    )
    for ep in ('/records/lookup', '/health'):
        edges = requests(r, ep)
        assert edges
        assert not any(p.mechanism == 'loop-retry' for e in edges for p in e.retries)


def test_indexed_candidate_loop_with_empty_catch_is_not_loop_retry(work_tmp):
    """下标候选遍历反例：for (let i=0; i<list.length; i++) + 空 catch 不判为 loop-retry。"""
    r = scan(
        work_tmp,
        """
async function tryAll(list) {
  for (let i = 0; i < list.length; i++) {
    try {
      return await api.get('/candidate', { params: { item: list[i] } });
    } catch {}
  }
}
tryAll(['x', 'y']);
""",
    )
    edges = requests(r, '/candidate')
    assert edges
    assert not any(p.mechanism == 'loop-retry' for e in edges for p in e.retries)


def test_true_callback_retry_and_loop_retry_still_detected(work_tmp):
    """真重试正例：回调重调与计次 429 重试循环均须检出。"""
    r = scan(
        work_tmp,
        """
function pause(ms) { return new Promise(resolve => setTimeout(resolve, ms)); }
async function withRetry(executor) {
  try {
    return await executor();
  } catch (e) {
    if (!e) throw e;
    await pause(600);
    return executor();
  }
}
async function loopRetry() {
  for (let attempt = 0; attempt <= 2; attempt += 1) {
    try {
      return await api.get('/blob');
    } catch (e) {
      if (e?.response?.status !== 429 || attempt >= 2) throw e;
      await pause(300);
    }
  }
}
withRetry(() => api.post('/auth/login', {}));
loopRetry();
""",
    )
    login_edges = requests(r, '/auth/login')
    assert login_edges
    assert any(p.mechanism == 'callback-retry' and p.attempts.hi == 2 for e in login_edges for p in e.retries)
    blob_edges = requests(r, '/blob')
    assert blob_edges
    assert any(p.mechanism == 'loop-retry' and p.attempts.hi == 3 for e in blob_edges for p in e.retries)

