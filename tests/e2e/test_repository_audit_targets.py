"""带凭据 URL 的报告目标标识必须保持唯一且引用一致。"""
from __future__ import annotations

import json

import pytest

from dda.pipeline import run_scan


@pytest.mark.parametrize("kind", ["feign", "axios"])
def test_credentials_do_not_split_the_same_external_target(work_tmp, kind):
    resources = work_tmp / "svc/src/main/resources"
    resources.mkdir(parents=True)
    (resources / "application.yml").write_text("spring.application.name: svc\n", encoding="utf-8")
    if kind == "feign":
        source = work_tmp / "svc/src/main/java/Clients.java"
        content = (
            'import org.springframework.cloud.openfeign.FeignClient;\n'
            '@FeignClient(name="first", url="http://alice:fake-one@host:8123") interface First {}\n'
            '@FeignClient(name="second", url="http://bob:fake-two@host:8123") interface Second {}\n'
        )
        target = "ext:host:8123"
    else:
        web = work_tmp / "web"
        web.mkdir()
        (web / "package.json").write_text('{"name":"web","dependencies":{"axios":"1"}}', encoding="utf-8")
        source = web / "src/api.js"
        content = ("import axios from 'axios';\n"
                   "axios.get('http://alice:fake-one@host:8123/a');\n"
                   "axios.get('http://bob:fake-two@host:8123/b');\n")
        target = "ext:http://host:8123"
    source.parent.mkdir(parents=True)
    source.write_text(content, encoding="utf-8")
    report = run_scan(work_tmp, deterministic=True).json_data
    node_ids = [node["id"] for node in report["nodes"]]
    assert len(node_ids) == len(set(node_ids))
    assert target in node_ids
    assert {edge["callee"] for edge in report["edges"]} == {target}
    serialized = json.dumps(report)
    assert "fake-one" not in serialized and "fake-two" not in serialized
