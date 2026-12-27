"""仓库审计发现的 Java 提取和 Maven 可见性回归。"""
import pytest

from dda.discover import walk
from dda.maven import MavenIndex
from dda.pipeline import run_scan


def put(root, name, source):
    target = root / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source, encoding="utf-8")


def project(root, contract, enable="@EnableFeignClients", configuration=""):
    put(root, "src/main/resources/application.yml", "spring.application.name: consumer\n")
    put(root, "src/main/java/app/Main.java", f"""package app;
{enable} class Main {{
    @Autowired Remote client;
    String run() {{ return client.read(); }}
}}
{contract}
{configuration}
""")


def feign_edge(root):
    return next(edge for edge in run_scan(root).ctx.graph.edges.values() if edge.kind == "FEIGN")


@pytest.mark.parametrize("unit,amount,expected", [
    ("MICROSECONDS", 1000, 1), ("NANOSECONDS", 1000000, 1),
    ("HOURS", 1, 3600000), ("DAYS", 1, 86400000),
])
def test_request_options_timeunit_matches_complete_unit(work_tmp, unit, amount, expected):
    project(work_tmp, '@FeignClient(name="remote", configuration=Opts.class) interface Remote { @GetMapping("/read") String read(); }', configuration=f"""
class Opts {{ @Bean Request.Options options() {{
    return new Request.Options({amount}, TimeUnit.{unit}, {amount * 2}, TimeUnit.{unit}, true);
}} }}
""")
    edge = feign_edge(work_tmp)
    assert edge.timeout.connect.interval.hi == pytest.approx(expected)
    assert edge.timeout.read.interval.hi == pytest.approx(expected * 2)


def test_feign_inheritance_keeps_overloads_and_overrides_only_matching_signature(work_tmp):
    project(work_tmp, """
interface Parent {
    @GetMapping("/parent-read") String read();
    @GetMapping("/lookup") String lookup(String key); @PostMapping("/old-lookup") String lookup(int key);
}
@FeignClient(name="remote") interface Remote extends Parent {
    @PostMapping("/new-lookup") String lookup(int renamed);
}
""")
    edge = feign_edge(work_tmp)
    assert edge.binding_status == "RESOLVED"
    assert {(ep.method, ep.path) for ep in edge.endpoints} == {
        ("GET", "/parent-read"), ("GET", "/lookup"), ("POST", "/new-lookup"),
    }
    assert any(ep.evidence.key == "Parent.read" for ep in edge.endpoints)


def test_feign_diamond_inheritance_does_not_duplicate_shared_method(work_tmp):
    project(work_tmp, """
interface Base { @GetMapping("/read") String read(); }
interface Left extends Base {}
interface Right extends Base {}
@FeignClient(name="remote") interface Remote extends Left, Right {}
""")
    edge = feign_edge(work_tmp)
    assert [(ep.method, ep.path) for ep in edge.endpoints] == [("GET", "/read")]
    assert not edge.analysis_gaps


@pytest.mark.parametrize("parents,description", [
    ("interface Parent extends Remote {}", "循环"),
    ("", "无法"),
    ("interface Parent<T> { @GetMapping(\"/other\") String other(T key); }", "泛型"),
])
def test_feign_inheritance_gaps_keep_known_endpoints_and_mark_unknown(work_tmp, parents, description):
    parent = "Parent<String>" if "<T>" in parents else "Parent"
    project(work_tmp, f"""
{parents}
@FeignClient(name="remote") interface Remote extends {parent} {{
    @GetMapping("/read") String read();
}}
""")
    edge = feign_edge(work_tmp)
    assert ("GET", "/read") in {(ep.method, ep.path) for ep in edge.endpoints}
    assert edge.binding_status == "UNKNOWN"
    assert any(description in gap for gap in edge.analysis_gaps)


def test_feign_default_configuration_keeps_default_package_scan(work_tmp):
    project(work_tmp, '@FeignClient(name="remote") interface Remote { @GetMapping("/read") String read(); }',
            enable="@EnableFeignClients(defaultConfiguration=Opts.class)", configuration="class Opts {}")
    assert feign_edge(work_tmp).binding_status == "RESOLVED"


@pytest.mark.parametrize("group,artifact,excluded", [
    ("sample", "*", True), ("*", "leaf", True), ("*", "*", True),
    ("other", "*", False), ("sample", "other", False),
])
def test_maven_visibility_and_dependency_checks_share_exclusion_semantics(work_tmp, group, artifact, excluded):
    def pom(name, deps=""):
        return f"<project><modelVersion>4.0.0</modelVersion><groupId>sample</groupId><artifactId>{name}</artifactId><version>1</version>{deps}</project>"

    def dependency(name, extra=""):
        return f"<dependencies><dependency><groupId>sample</groupId><artifactId>{name}</artifactId><version>1</version>{extra}</dependency></dependencies>"

    put(work_tmp, "leaf/pom.xml", pom("leaf"))
    put(work_tmp, "middle/pom.xml", pom("middle", dependency("leaf")))
    exclusions = f"<exclusions><exclusion><groupId>{group}</groupId><artifactId>{artifact}</artifactId></exclusion></exclusions>"
    put(work_tmp, "consumer/pom.xml", pom("consumer", dependency("middle", exclusions)))
    index = MavenIndex(walk(work_tmp, [])[0])
    assert ("leaf" in index.visible("consumer")) is not excluded
    assert index.has_dependency("consumer", {"leaf"}) is not excluded
