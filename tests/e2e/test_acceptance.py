"""验收期望表对账测试（P0-2）：
1. 数值层精确对账（fx-acceptance）：锁定 5500 / 3000 / 2500 / 6000 / 6 及 ≠7500。
2. 证据层诚实度断言（fx-acceptance-raw）：无注解不建边/不挂重试，相对地址与手写拦截器保留 UNKNOWN + gap。
"""
from __future__ import annotations

import json
from pathlib import Path

from dda.cli import main as cli_main
from dda.pipeline import run_scan

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


def test_acceptance_five_numbers_reconciliation(work_tmp):
    """直接引用验收期望表五个数：Feign 5500 / 网关 3000 / 僵尸 2500 / 用户 6000 / 放大 6，且 ≠ 7500。"""
    out_dir = work_tmp / "out-acceptance"
    code = cli_main(["scan", str(FIXTURES / "fx-acceptance"), "--deterministic", "--out", str(out_dir)])
    assert code == 2
    data = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    assert data["schema_version"] == "1.4"

    m_idem = next(
        m for m in data["metrics"]
        if any(c["id"] == m["chain_id"] and c["method_class"] == "IDEMPOTENT" for c in data["chains"])
    )
    gw_edge = next(e for e in m_idem["edges"] if "gw:gateway->svc:order-service" in e["edge_id"])
    feign_edge = next(e for e in m_idem["edges"] if "svc:order-service->svc:product-service" in e["edge_id"])

    # 1. Feign 层调用方等待 5500ms（墙钟上界口径：3 * (500 + 1000) + 2 * 500）
    assert feign_edge["observed_wall"] == {"lo": 5500, "hi": 5500}
    # 2. 网关 3000ms 返回 504（慢服务端对齐口径：response-timeout）
    assert gw_edge["observed"] == {"lo": 3000, "hi": 3000}
    # 3. 网关僵尸时长 2500ms（5500 - 3000）
    assert gw_edge["zombie"] == {"lo": 2500, "hi": 2500}
    # 4. 用户总等待 6000ms（2 * 3000）
    assert m_idem["user_worst"] == {"lo": 6000, "hi": 6000}
    # 5. 重试放大 6 倍（前端 2 * Resilience4j 3）
    assert m_idem["amplification"] == {"lo": 6, "hi": 6}
    # 6. 禁止出现 7500ms 串行求和错误
    assert m_idem["user_worst"]["lo"] != 7500 and m_idem["user_worst"]["hi"] != 7500
    assert m_idem["user_worst_wall"]["lo"] != 7500 and m_idem["user_worst_wall"]["hi"] != 7500


def test_acceptance_raw_preserves_unknown_and_gaps():
    """原始形态场景：不放宽证据规则，显式断言 UNKNOWN 与 partial gap。"""
    res = run_scan(FIXTURES / "fx-acceptance-raw", deterministic=True)
    # 扫描状态必为 partial（相对地址目标未知 + 手写拦截器次数未知）
    assert res.exit_code == 1
    # 无 @FeignClient 时不凭空为 order-service -> product-service 或 payment-service 造边
    assert not any(e.kind == "FEIGN" for e in res.ctx.graph.edges.values())
    # 前端相对地址 /api 无 .dda.yml 时不作为 RESOLVED 显式绑定（由网关路由表匹配为 INFERRED 或保持 UNKNOWN），
    # 手写拦截器重试次数为 [1, ∞]
    fe_edges = [e for e in res.ctx.graph.edges.values() if e.kind in ("FE_GW", "FE_SVC")]
    assert len(fe_edges) >= 1
    assert all(e.binding_status != "RESOLVED" for e in fe_edges)
    assert any(e.binding_status == "INFERRED" for e in fe_edges)
    assert any(
        e.retry_status != "KNOWN" or any(r.attempts.hi == float("inf") for r in e.retries)
        for e in fe_edges
    )
    assert any(e.analysis_gaps for e in fe_edges) or len(res.ctx.unresolved) >= 1
