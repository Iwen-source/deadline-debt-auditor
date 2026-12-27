"""配置覆盖、受限解析与报告出口的行为回归。"""
from __future__ import annotations

import json

import pytest

from dda.cli import _write_outputs, main
from dda.config import load_config
from dda.loaders import LoadError, load_yaml
from dda.model import Evidence
from dda.pipeline import run_scan
from dda.props import build_property_set
from dda.redact import redact_text


def _write(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_report_dump_and_explain_hide_secrets(work_tmp, capsys):
    secret = "FAKE-CREDENTIAL-12345"
    _write(work_tmp, "svc/src/main/resources/application.yml",
           "spring:\n  application: {name: svc}\n  datasource:\n"
           f"    password: '{secret}'\n    url: 'jdbc:mysql://user:{secret}@host/db'\n")
    _write(work_tmp, "svc/src/main/java/Client.java",
           "import org.springframework.cloud.openfeign.FeignClient;\n"
           f'@FeignClient(name="down", url="http://user:{secret}@host:8080")\n'
           "interface Client {}\n")
    result = run_scan(work_tmp, deterministic=True)
    assert secret not in json.dumps(result.json_data)
    assert secret not in result.markdown
    assert secret not in json.dumps(Evidence("x", 1, "password", secret).to_json())
    main(["scan", str(work_tmp), "--dump-stage", "resolved"])
    assert secret not in capsys.readouterr().out
    edge = next(e for e in result.ctx.graph.edges.values() if e.kind == "FEIGN")
    main(["explain", str(work_tmp), "--edge", edge.id])
    assert secret not in capsys.readouterr().out


def test_redaction_preserves_scoped_feign_identity():
    identity = "svc:order-service->svc:product-service:com.demo.ProductClient@order-service/src/Order.java"
    assert redact_text(identity) == identity


@pytest.mark.parametrize("key", ["password", "service.clientToken", "VITE_API_KEY", "clientSecret"])
def test_evidence_hides_values_for_sensitive_keys(key):
    assert "FAKE-SECRET" not in json.dumps(Evidence("x", 1, key, "FAKE-SECRET").to_json())


def test_env_overrides_file_and_profile_lists_replace_per_document(work_tmp):
    resource = work_tmp / "src/main/resources"
    _write(resource, "application.yml",
           "read-timeout: 100\nvalue: '${READ_TIMEOUT:200}'\nitems: [a, b]\n"
           "---\nspring.config.activate.on-profile: prod\nitems: [prod]\n")
    props, *_ = build_property_set("svc", resource, work_tmp, "prod", [], {"READ_TIMEOUT": 5000})
    assert props.get("value").value == "5000"
    assert [item.value for item in props.list_values("items")] == ["prod"]


def test_nested_lists_preserve_siblings_and_empty_list_clears_lower_layer(work_tmp):
    resource = work_tmp / "src/main/resources"
    _write(resource, "application.yml", "routes:\n  - {id: old, methods: [GET, POST]}\n  - {id: stale}\nitems: [a]\n")
    _write(resource, "application-prod.yml", "routes:\n  - {id: first, methods: [GET, PUT]}\n  - {id: second, methods: [POST]}\nitems: []\n")
    props, *_ = build_property_set("svc", resource, work_tmp, "prod", [], {})
    assert props.get("routes[0].id").value == "first"
    assert props.get("routes[1].id").value == "second"
    assert [v.value for v in props.list_values("routes[0].methods")] == ["GET", "PUT"]
    assert props.list_values("items") == []


def test_yaml_expansion_is_bounded_and_regular_aliases_still_work():
    lines = ["a0: &a0 [x, x, x, x, x]"]
    for index in range(1, 7):
        lines.append(f"a{index}: &a{index} [" + ", ".join([f"*a{index - 1}"] * 5) + "]")
    with pytest.raises(LoadError, match="预算"):
        load_yaml("\n".join(lines), "aliases.yml")
    facts, _ = load_yaml("base: &b {timeout: 100}\nother: {<<: *b, timeout: 200}\n", "ok.yml")
    assert next(f.value for f in facts if f.key == "other.timeout") == "200"


@pytest.mark.parametrize("entry", ["{rule: X, reason: 123}", "{rule: X, edge: []}", "{reason: because}"])
def test_bad_suppression_fields_are_configuration_errors(work_tmp, entry):
    path = work_tmp / ".dda.yml"
    path.write_text("suppress: [" + entry + "]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="suppress"):
        load_config(path)


def test_unhandled_profile_features_are_reported_as_scoped_gaps(work_tmp):
    _write(work_tmp, "svc/src/main/resources/application.yml",
           "spring:\n  application: {name: svc}\n  profiles:\n    include: extra\n    group: {prod: [db, cache]}\n")
    result = run_scan(work_tmp, deterministic=True)
    assert any(u.kind == "BLINDSPOT" and "spring.profiles" in u.message
               and any(e.file.startswith("svc/") for e in u.evidence) for u in result.ctx.unresolved)


def test_output_symlink_cannot_overwrite_unrelated_file(work_tmp):
    victim = work_tmp / "original.txt"
    victim.write_text("original", encoding="utf-8")
    out = work_tmp / "out"
    out.mkdir()
    try:
        (out / "report.md").symlink_to(victim)
    except OSError as error:
        pytest.skip(f"当前环境无法创建符号链接: {error}")
    with pytest.raises(ValueError, match="符号链接"):
        _write_outputs(out, {"md"}, "overwritten", {})
    assert victim.read_text(encoding="utf-8") == "original"


def test_markdown_user_names_and_suppression_reason_cannot_break_structure(work_tmp):
    _write(work_tmp, "svc/src/main/resources/application.yml", "spring.application.name: 'svc|broken'\n")
    _write(work_tmp, "svc/src/main/java/Client.java",
           "import org.springframework.cloud.openfeign.FeignClient;\n"
           '@FeignClient(name="down", url="http://host:8080") interface Client {}\n')
    _write(work_tmp, ".dda.yml", 'suppress:\n  - rule: UNBOUNDED_WAIT\n    reason: "accepted\\n\\n# INJECTED"\n')
    result = run_scan(work_tmp, deterministic=True)
    assert "svc|broken" not in result.markdown
    assert "svc\\|broken" in result.markdown
    assert "\n# INJECTED" not in result.markdown
