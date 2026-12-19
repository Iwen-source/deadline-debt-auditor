"""部署关联必须由用户显式提供，远程配置不能静默作为已知输入。"""
import pytest

from dda.config import load_config
from dda.pipeline import run_scan


@pytest.mark.parametrize('value', ['[]', '{web: target}', '{web: {"*": target}}', '{web: {"/api": ""}}'])
def test_invalid_frontend_deployment_mapping_is_rejected(work_tmp, value):
    file = work_tmp / 'audit.yml'
    file.write_text('frontend_targets: ' + value, encoding='utf-8')
    with pytest.raises(ValueError, match='frontend_targets'):
        load_config(file)


@pytest.mark.parametrize('entry', ['"optional:configserver:http://localhost:8888"',
                                 '["optional:nacos:shared.yml", "optional:configserver:http://localhost:8888"]'])
def test_config_server_import_is_a_scoped_gap(work_tmp, entry):
    resources = work_tmp / 'app/src/main/resources'
    resources.mkdir(parents=True)
    (resources / 'application.yml').write_text(
        'spring:\n  application: {name: catalog}\n  config:\n    import: ' + entry + '\n', encoding='utf-8')
    result = run_scan(work_tmp)
    assert any(u.kind == 'REMOTE_CONFIG' and 'Config Server' in u.message
               and u.impact == 'svc:catalog' for u in result.ctx.unresolved)
