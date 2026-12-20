"""P1 优化项回归测试（P1-3 起）。"""
from __future__ import annotations

from pathlib import Path

from dda import defaults
from dda.pipeline import run_scan


def _write(base: Path, rel: str, content: str) -> None:
    p = base / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


def test_p1_3_gateway_shorthand_retry_respects_verification_and_backoff_parse_error(work_tmp, monkeypatch):
    # 1. backoff 无法解析 -> 记 UNIT_ERROR gap 且退避为 UNKNOWN，不误报“无退避”
    repo_bad_bo = work_tmp / "gw-bad-bo"
    _write(repo_bad_bo, "gw/src/main/resources/application.yml", """
spring:
  application: {name: gw}
  cloud:
    gateway:
      httpclient: {connect-timeout: 500, response-timeout: 3s}
      routes:
        - id: r1
          uri: lb://order
          predicates: [Path=/api/**]
          filters:
            - name: Retry
              args:
                retries: 2
                backoff:
                  firstBackoff: not-a-duration
                  factor: 2
""")
    _write(repo_bad_bo, "order/src/main/resources/application.yml", "spring:\n  application: {name: order}\n")
    res_bo = run_scan(repo_bad_bo, deterministic=True)
    assert any(u.kind == "UNIT_ERROR" and "backoff" in u.message for u in res_bo.ctx.unresolved)
    gw_edge = next(e for e in res_bo.ctx.graph.edges.values() if e.kind == "GW_SVC")
    assert gw_edge.retries and gw_edge.retries[0].backoff_ms[0].has_inf
    assert not any(f.rule == "NO_BACKOFF_JITTER" and "无退避延迟" in f.message for f in res_bo.findings)

    # 2. 简写 Retry 在默认值未核实时降为 UNKNOWN（不走 defaults.raw 直取）
    repo_short = work_tmp / "gw-short"
    _write(repo_short, "gw/src/main/resources/application.yml", """
spring:
  application: {name: gw}
  cloud:
    gateway:
      httpclient: {connect-timeout: 500, response-timeout: 3s}
      routes:
        - id: r1
          uri: lb://order
          predicates: [Path=/api/**]
          filters: [Retry]
""")
    _write(repo_short, "order/src/main/resources/application.yml", "spring:\n  application: {name: order}\n")
    orig_tbl = defaults.table()
    patched = {k: (dict(v, status="unverified") if k == "gateway.retry.retries" else v) for k, v in orig_tbl.items()}
    monkeypatch.setattr(defaults, "table", lambda: patched)
    res_short = run_scan(repo_short, deterministic=True)
    gw_edge2 = next(e for e in res_short.ctx.graph.edges.values() if e.kind == "GW_SVC")
    assert gw_edge2.retries[0].attempts.has_inf
    assert any(u.kind == "UNVERIFIED_DEFAULT" for u in res_short.ctx.unresolved)
