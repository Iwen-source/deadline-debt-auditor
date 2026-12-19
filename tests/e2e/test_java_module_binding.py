"""仓内 Maven 与共享 Java 类型的通用行为验收。"""
import pytest

from dda.pipeline import run_scan


def put(root, name, text):
    p = root / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def pom(artifact, body="", parent=""):
    return f'<project><modelVersion>4.0.0</modelVersion>{parent}<groupId>sample</groupId><artifactId>{artifact}</artifactId><version>1</version>{body}</project>'


def service(root, name, deps="", source="", port=8000):
    put(root, f"{name}/pom.xml", pom(name, deps))
    put(root, f"{name}/src/main/resources/application.yml", f"spring:\n  application: {{name: {name}}}\n  cloud:\n    openfeign:\n      client:\n        config:\n          remote: {{connectTimeout: 123, readTimeout: 4567}}\nserver: {{port: {port}}}\n")
    if source:
        put(root, f"{name}/src/main/java/app/Main.java", source)


@pytest.mark.parametrize("lib,caller,alias", [("contracts", "sales", "remote"), ("shared-api", "billing", "clientAlias")])
def test_shared_feign_bound_to_actual_consumer(work_tmp, lib, caller, alias):
    put(work_tmp, f"{lib}/pom.xml", pom(lib))
    put(work_tmp, f"{lib}/src/main/java/api/Remote.java", '''package api;
import org.springframework.cloud.openfeign.FeignClient;
@FeignClient(name="remote") public interface Remote { @GetMapping("/x") String read(); }
''')
    dep = f'<dependencies><dependency><groupId>sample</groupId><artifactId>{lib}</artifactId><version>1</version></dependency></dependencies>'
    service(work_tmp, caller, dep, f'''package app;
import api.Remote;
@EnableFeignClients(basePackages="api") @SpringBootApplication class Main {{
 private final Remote {alias}; Main(Remote injected) {{ this.{alias}=injected; }}
 String run() {{ return {alias}.read(); }}
}}''')
    service(work_tmp, "unused", dep, '@EnableFeignClients(basePackages="api") class Main {}', 8001)
    service(work_tmp, "remote", port=9000)
    r = run_scan(work_tmp)
    edges = [e for e in r.ctx.graph.edges.values() if e.kind == "FEIGN"]
    assert len(edges) == 1
    assert edges[0].caller == f"svc:{caller}"
    assert edges[0].timeout.read.interval.hi == 4567
    assert edges[0].binding_status == "RESOLVED"
    assert edges[0].request_scope == "api.Remote"
    assert lib not in r.ctx.services


def test_nested_parent_versions_are_module_scoped(work_tmp):
    for group, version in [("one", "2023.0.1"), ("two", "2024.0.0")]:
        put(work_tmp, f"{group}/pom.xml", pom(group, f'<properties><cloud.version>{version}</cloud.version></properties><dependencyManagement><dependencies><dependency><artifactId>spring-cloud-dependencies</artifactId><version>${{cloud.version}}</version></dependency></dependencies></dependencyManagement>'))
        parent = f'<parent><groupId>sample</groupId><artifactId>{group}</artifactId><version>1</version></parent>'
        put(work_tmp, f"{group}/worker/pom.xml", pom("worker", parent=parent))
        put(work_tmp, f"{group}/worker/src/main/resources/application.yml", f"spring.application.name: {group}-worker\n")
    r = run_scan(work_tmp)
    assert r.ctx.module_versions["one/worker"].spring_cloud == "2023.0.1"
    assert r.ctx.module_versions["two/worker"].spring_cloud == "2024.0.0"
    assert r.ctx.versions.spring_cloud is None


def test_duplicate_ports_never_choose_first(work_tmp):
    service(work_tmp, "a")
    service(work_tmp, "b")
    r = run_scan(work_tmp)
    assert r.ctx.service_by_port(8000) is None


@pytest.mark.parametrize("reference", ['Names.DEST', 'DEST'])
def test_constant_target_and_composed_registration(work_tmp, reference):
    put(work_tmp, "contracts/pom.xml", pom("contracts"))
    put(work_tmp, "contracts/src/main/java/api/Names.java", 'package api; public interface Names { String DEST = "re" + "mote"; }')
    static = "import static api.Names.DEST;" if reference == "DEST" else ""
    put(work_tmp, "contracts/src/main/java/api/Remote.java", f'''package api;
{static}
@FeignClient(value={reference}) public interface Remote {{ @GetMapping("/x") String read(); }}''')
    put(work_tmp, "contracts/src/main/java/api/EnableClients.java", '''package api;
@EnableFeignClients public @interface EnableClients {
 @AliasFor(annotation=EnableFeignClients.class, attribute="basePackages") String[] packages() default {"api"};
}''')
    dep = '<dependencies><dependency><groupId>sample</groupId><artifactId>contracts</artifactId><version>1</version></dependency></dependencies>'
    service(work_tmp, "consumer", dep, '''package app;
import api.*;
@EnableClients class Main { @Autowired Remote alias; String run() { return alias.read(); } }''')
    service(work_tmp, "remote", port=9000)
    r = run_scan(work_tmp)
    edge = next(e for e in r.ctx.graph.edges.values() if e.kind == "FEIGN")
    assert edge.callee == "svc:remote"
    assert edge.binding_status == "RESOLVED"


@pytest.mark.parametrize("scope", ["test", "compile"])
def test_test_dependency_or_management_does_not_activate_shared_client(work_tmp, scope):
    put(work_tmp, "lib/pom.xml", pom("lib"))
    put(work_tmp, "lib/src/main/java/api/Remote.java", 'package api; @FeignClient("remote") interface Remote { @GetMapping("/x") String x(); }')
    dep = f'<dependencies><dependency><groupId>sample</groupId><artifactId>lib</artifactId><version>1</version><scope>{scope}</scope></dependency></dependencies>'
    if scope == "compile":
        dep = "<dependencyManagement>" + dep + "</dependencyManagement>"
    service(work_tmp, "consumer", dep, 'package app; import api.*; @EnableFeignClients(basePackages="api") class Main { @Autowired Remote r; String x() { return r.x(); } }')
    r = run_scan(work_tmp)
    assert not any(e.kind == "FEIGN" for e in r.ctx.graph.edges.values())


def test_same_name_import_and_shadowing_do_not_mix_retries(work_tmp):
    service(work_tmp, "consumer", source='''package app;
import a.Remote;
@EnableFeignClients(basePackages={"a","b"}) class Main {
 @Autowired Remote client;
 @Retry(name="r") String run() { return client.x(); }
 @Retry(name="r") String shadow(b.Remote client) { return client.x(); }
}''')
    for package in ("a", "b"):
        put(work_tmp, f"consumer/src/main/java/{package}/Remote.java", f'package {package}; @FeignClient("remote") interface Remote {{ @GetMapping("/{package}") String x(); }}')
    r = run_scan(work_tmp)
    retried = [e for e in r.ctx.graph.edges.values() if e.kind == "FEIGN" and e.retries]
    assert len(retried) == 1
    assert retried[0].request_scope == "a.Remote"
    assert any(u.kind == "UNMATCHED" and "shadow" in u.message for u in r.ctx.unresolved)


@pytest.mark.parametrize("relative", ["<relativePath/>", "<relativePath>../pom.xml</relativePath>"])
def test_parent_path_does_not_override_coordinate_semantics(work_tmp, relative):
    put(work_tmp, "pom.xml", pom("wrong-parent", '<properties><cloud.version>bad</cloud.version></properties><dependencyManagement><dependencies><dependency><artifactId>spring-cloud-dependencies</artifactId><version>${cloud.version}</version></dependency></dependencies></dependencyManagement>'))
    parent = f'<parent><groupId>sample</groupId><artifactId>different-parent</artifactId><version>1</version>{relative}</parent>'
    put(work_tmp, "child/pom.xml", pom("child", parent=parent))
    put(work_tmp, "child/src/main/resources/application.yml", "spring.application.name: child\n")
    r = run_scan(work_tmp)
    assert r.ctx.module_versions["child"].spring_cloud is None


def test_unknown_target_expression_never_becomes_literal_external_service(work_tmp):
    service(work_tmp, "consumer", source='''package app;
@EnableFeignClients class Main { @Autowired Remote client; String run() { return client.x(); } }
@FeignClient(name=RuntimeNames.resolve()) interface Remote { @GetMapping("/x") String x(); }
''')
    r = run_scan(work_tmp)
    assert not any("RuntimeNames" in n.name for n in r.ctx.graph.nodes.values())
    assert any(u.kind == "FEIGN_TARGET_UNKNOWN" for u in r.ctx.unresolved)


def test_dynamic_explicit_url_cannot_fall_back_to_service_name(work_tmp):
    service(work_tmp, "consumer", source='''package app;
@EnableFeignClients class Main { @Autowired Remote client; String run() { return client.x(); } }
@FeignClient(name="remote", url=Settings.location()) interface Remote { @GetMapping("/x") String x(); }
''')
    service(work_tmp, "remote", port=9000)
    r = run_scan(work_tmp)
    edge = next(e for e in r.ctx.graph.edges.values() if e.kind == "FEIGN")
    assert edge.callee != "svc:remote"
    assert edge.binding_status == "UNKNOWN"
    assert any("url" in gap for gap in edge.analysis_gaps)


def test_duplicate_fully_qualified_types_are_diagnosed(work_tmp):
    for name in ("one", "two"):
        put(work_tmp, f"{name}/pom.xml", pom(name))
        put(work_tmp, f"{name}/src/main/java/api/Remote.java", 'package api; @FeignClient("remote") interface Remote { @GetMapping("/x") String x(); }')
    deps = '<dependencies>' + ''.join(f'<dependency><groupId>sample</groupId><artifactId>{name}</artifactId><version>1</version></dependency>' for name in ("one", "two")) + '</dependencies>'
    service(work_tmp, "consumer", deps, 'package app; import api.Remote; @EnableFeignClients(basePackages="api") class Main { @Autowired Remote r; String run() { return r.x(); } }')
    r = run_scan(work_tmp)
    assert not any(e.kind == "FEIGN" for e in r.ctx.graph.edges.values())
    assert any("重复Java全限定类型" in u.message for u in r.ctx.unresolved)


@pytest.mark.parametrize("optional,exclude,expected", [(False, False, True), (True, False, False), (False, True, False)])
def test_transitive_dependencies_respect_optional_and_exclusions(work_tmp, optional, exclude, expected):
    from dda.discover import walk
    from dda.maven import MavenIndex
    leaf = '<dependency><groupId>sample</groupId><artifactId>leaf</artifactId><version>1</version>' + ('<optional>true</optional>' if optional else '') + '</dependency>'
    put(work_tmp, 'leaf/pom.xml', pom('leaf'))
    put(work_tmp, 'middle/pom.xml', pom('middle', '<dependencies>' + leaf + '</dependencies>'))
    excluded = '<exclusions><exclusion><groupId>sample</groupId><artifactId>leaf</artifactId></exclusion></exclusions>' if exclude else ''
    put(work_tmp, 'consumer/pom.xml', pom('consumer', '<dependencies><dependency><groupId>sample</groupId><artifactId>middle</artifactId><version>1</version>' + excluded + '</dependency></dependencies>'))
    modules, _ = walk(work_tmp, [])
    assert ('leaf' in MavenIndex(modules).visible('consumer')) == expected


def test_parent_cycle_is_reported_without_recursion_failure(work_tmp):
    for name, other in [('one', 'two'), ('two', 'one')]:
        parent = f'<parent><groupId>sample</groupId><artifactId>{other}</artifactId><version>1</version><relativePath>../{other}/pom.xml</relativePath></parent>'
        put(work_tmp, f'{name}/pom.xml', pom(name, parent=parent))
    r = run_scan(work_tmp)
    assert any(u.kind == 'MAVEN_MODEL_GAP' and '循环' in u.message for u in r.ctx.unresolved)


def test_shared_explicit_configuration_is_bound_by_full_type(work_tmp):
    put(work_tmp, 'lib/pom.xml', pom('lib'))
    put(work_tmp, 'lib/src/main/java/api/Remote.java', '''package api;
import selected.Opts;
@FeignClient(name="remote", configuration=Opts.class) interface Remote { @GetMapping("/x") String x(); }
''')
    for package, timeout in [('selected', 3700), ('unrelated', 9900)]:
        put(work_tmp, f'lib/src/main/java/{package}/Opts.java', f'''package {package};
@Configuration class Opts {{ @Bean Request.Options options() {{ return new Request.Options(700, {timeout}); }} }}''')
    dep = '<dependencies><dependency><groupId>sample</groupId><artifactId>lib</artifactId><version>1</version></dependency></dependencies>'
    service(work_tmp, 'consumer', dep, '''package app; import api.Remote;
@EnableFeignClients(basePackages="api") class Main { @Autowired Remote r; String run() { return r.x(); } }
''')
    # 没有显式调用方properties覆盖时，应使用所选共享配置；另包同名类不能污染。
    put(work_tmp, 'consumer/src/main/resources/application.yml', 'spring.application.name: consumer\n')
    r = run_scan(work_tmp)
    edge = next(e for e in r.ctx.graph.edges.values() if e.kind == 'FEIGN')
    assert edge.timeout.connect.interval.hi == 700
    assert edge.timeout.read.interval.hi == 3700
