"""扫描范围、外部输入和 Diff 环境的行为回归。"""
import json
import subprocess
from pathlib import Path
from dda.cli import main
from dda.pipeline import run_scan


def write(root, rel, text):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def init(root):
    for cmd in (["init"], ["config", "user.name", "tester"], ["config", "user.email", "test@example.invalid"], ["add", "."], ["commit", "-m", "baseline"]):
        subprocess.run(["git", "-C", str(root), *cmd], check=True, capture_output=True)


def service(root):
    write(root, "svc/src/main/resources/application.yml", "spring:\n  application:\n    name: svc\n  data:\n    redis:\n      timeout: 1s\n")


def test_diff_distinguishes_multiple_resource_findings(work_tmp):
    config = "spring.application.name: svc\nmybatis.configuration.default-statement-timeout: 3000\n"
    write(work_tmp, "svc/src/main/resources/application.yml", config)
    init(work_tmp)
    write(work_tmp, "svc/src/main/resources/application.yml", config + "spring.data.redis.timeout: 3\n")
    out = work_tmp / ".dda/out"
    assert main(["diff", str(work_tmp), "--base", "HEAD", "--out", str(out)]) >= 1
    data = json.loads((out / "diff.json").read_text(encoding="utf-8"))
    assert any(f["rule"] == "UNIT_SUSPICIOUS" for f in data["new_findings"])


def test_unmapped_explicit_snapshot_makes_scan_partial(work_tmp):
    fixture = Path(__file__).resolve().parents[1] / "fixtures/fx-healthy"
    extra = work_tmp / "unknown-service.yml"
    extra.write_text("spring: [unclosed", encoding="utf-8")
    result = run_scan(fixture, extra_configs=[extra])
    assert result.json_data["scan_status"] == "partial"
    assert any(u.kind == "UNMAPPED_EXTRA_CONFIG" for u in result.ctx.unresolved)
    assert result.exit_code >= 1


def test_invalid_inputs_and_empty_scan(work_tmp):
    empty = work_tmp / "empty"
    empty.mkdir()
    assert run_scan(empty).exit_code == 1
    service(work_tmp)
    for tail in (["--entry", "missing"], ["--slo", "0"], ["--slo", "-1"]):
        assert main(["scan", str(work_tmp), *tail, "--out", str(work_tmp / "report")]) == 3
    write(work_tmp, "svc/src/main/resources/application.yml", "spring: [unclosed")
    broken = run_scan(work_tmp)
    assert broken.exit_code >= 1
    evidence_ids = {e["id"] for e in broken.json_data["evidence"]}
    assert all(e in evidence_ids for u in broken.json_data["unresolved"] for e in u["evidence"])
    assert sum(u.kind == "PARSE_ERROR" for u in broken.ctx.unresolved) == 1


def test_external_config_stable_evidence(work_tmp):
    repo = work_tmp / "repo"
    service(repo)
    extra = work_tmp / "external/svc.yml"
    write(work_tmp, "external/svc.yml", "spring.data.redis.timeout: 2s\n")
    res = run_scan(repo, extra_configs=[extra], deterministic=True)
    evidence = json.dumps(res.json_data, ensure_ascii=False)
    assert "extra-config:0/svc.yml" in evidence
    assert str(work_tmp).replace("\\", "/") not in evidence
    assert all(m.user_worst.hi == 2000 for m in res.metrics_map.values())


def test_diff_all_profiles_and_format_validation(work_tmp):
    service(work_tmp)
    write(work_tmp, "svc/src/main/resources/application-prod.yml", "spring.data.redis.timeout: 1s\n")
    init(work_tmp)
    write(work_tmp, "svc/src/main/resources/application-prod.yml", "spring.data.redis.timeout: 20s\n")
    out = work_tmp / ".dda/out"
    assert main(["diff", str(work_tmp), "--base", "HEAD", "--all-profiles", "--slo", "5000", "--out", str(out)]) == 2
    data = json.loads((out / "diff.json").read_text(encoding="utf-8"))
    assert data["profiles"]["prod"]["slo_breached"]
    assert "default" in data["profiles"]
    assert main(["diff", str(work_tmp), "--base", "HEAD", "--format", "banana", "--out", str(out)]) == 3


def test_diff_parse_failure_is_not_resolution(work_tmp):
    service(work_tmp)
    init(work_tmp)
    write(work_tmp, "svc/src/main/resources/application.yml", "spring: [unclosed")
    out = work_tmp / ".dda/out"
    assert main(["diff", str(work_tmp), "--base", "HEAD", "--out", str(out)]) >= 1
    data = json.loads((out / "diff.json").read_text(encoding="utf-8"))
    assert data["head_scan_status"] != "complete"
    assert not data["resolved_findings"]


def test_diff_uses_baseline_project_config(work_tmp):
    service(work_tmp)
    write(work_tmp, "audit.yml", "local_ms:\n  svc: 0\n")
    init(work_tmp)
    write(work_tmp, "audit.yml", "local_ms:\n  svc: 5000\n")
    out = work_tmp / ".dda/out"
    assert main(["diff", str(work_tmp), "--base", "HEAD", "--config", str(work_tmp / "audit.yml"), "--slo", "3000", "--out", str(out)]) == 2
    data = json.loads((out / "diff.json").read_text(encoding="utf-8"))
    assert data["slo_breached"]


def test_diff_external_override_and_explain_context(work_tmp):
    repo = work_tmp / "repo"
    service(repo)
    init(repo)
    extra = work_tmp / "external/svc.yml"
    write(work_tmp, "external/svc.yml", "spring.data.redis.timeout: 2s\n")
    write(repo, "README.md", "documentation only\n")
    out = repo / ".dda/out"
    assert main(["diff", str(repo), "--base", "HEAD", "--extra-config", str(extra), "--out", str(out), "--deterministic"]) == 1
    data = json.loads((out / "diff.json").read_text(encoding="utf-8"))
    assert data["shared_external_override"]
    assert main(["explain", str(repo), "--frontend-mode", "staging", "--entry", "svc", "--extra-config", str(extra), "--chain", run_scan(repo, extra_configs=[extra]).chains[0].id]) == 0


def test_diff_keeps_parallel_route_identity(work_tmp):
    write(work_tmp, "gw/src/main/resources/application.yml", """spring:
  application: {name: gw}
  cloud:
    gateway:
      httpclient: {connect-timeout: 100, response-timeout: 1s}
      routes:
        - id: first
          uri: lb://svc
        - id: second
          uri: lb://svc
""")
    write(work_tmp, "svc/src/main/resources/application.yml", "spring.application.name: svc\n")
    init(work_tmp)
    path = work_tmp / "gw/src/main/resources/application.yml"
    path.write_text(path.read_text(encoding="utf-8").replace("response-timeout: 1s", "response-timeout: 2s"), encoding="utf-8")
    out = work_tmp / ".dda/out"
    main(["diff", str(work_tmp), "--base", "HEAD", "--out", str(out)])
    data = json.loads((out / "diff.json").read_text(encoding="utf-8"))
    assert len(data["chain_deltas"]) == 4


def test_scan_all_profiles_preserves_full_reports(work_tmp):
    service(work_tmp)
    write(work_tmp, "svc/src/main/resources/application-prod.yml", "spring.data.redis.timeout: 2s\n")
    out = work_tmp / ".dda/out"
    assert main(["scan", str(work_tmp), "--all-profiles", "--out", str(out)]) == 1
    data = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert data["profiles"]["default"]["metrics"][0]["user_worst"]["hi"] == 1000
    assert data["profiles"]["prod"]["metrics"][0]["user_worst"]["hi"] == 2000
    assert "环境 prod" in (out / "report.md").read_text(encoding="utf-8")


def test_external_explicit_map_excludes_other_services(work_tmp):
    repo = work_tmp / "repo"
    service(repo)
    write(repo, ".dda.yml", "extra_config_map:\n  svc.yml: [other-service]\n")
    write(work_tmp, "external/svc.yml", "spring.data.redis.timeout: 9s\n")
    res = run_scan(repo, extra_configs=[work_tmp / "external"])
    assert all(m.user_worst.hi == 1000 for m in res.metrics_map.values())
