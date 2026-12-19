"""在独立进程验证大型语法树及 GC，原生扩展崩溃必须使检查失败。"""
import os
import subprocess
import sys

import pytest

from dda.pipeline import run_scan


@pytest.mark.parametrize('old_version', ['0.25.2', '0.26.0'])
def test_unvalidated_native_parser_is_rejected_before_scanning(work_tmp, monkeypatch, old_version):
    monkeypatch.setattr('dda.pipeline.version', lambda name: old_version)
    with pytest.raises(ValueError, match='requirements.txt'):
        run_scan(work_tmp)


@pytest.mark.parametrize('language', ['java', 'javascript', 'typescript'])
def test_large_tree_survives_gc_and_point_access(language):
    code = r'''
import gc, sys
from tree_sitter import Language, Parser
name = sys.argv[1]
if name == 'java':
    import tree_sitter_java as grammar
    language = grammar.language()
    body = '\n'.join(f'String m{i}(int value) {{ return "文本" + (value + {i}); }}' for i in range(600))
    source = ('class Generated {\n' + body + '\n}').encode()
elif name == 'typescript':
    import tree_sitter_typescript as grammar
    language = grammar.language_typescript()
    source = '\n'.join(f'export function item{i}(x:number):string {{ return "文本" + x; }}' for i in range(600)).encode()
else:
    import tree_sitter_javascript as grammar
    language = grammar.language()
    source = '\n'.join(f'export function item{i}(x) {{ return "文本" + (x + {i}); }}' for i in range(600)).encode()
parser = Parser(Language(language))
for repetition in range(3):
    tree = parser.parse(source)
    assert not tree.root_node.has_error
    stack = [tree.root_node]
    count = 0
    while stack:
        node = stack.pop()
        assert node.start_point.row <= node.end_point.row
        assert node.text is not None
        stack.extend(node.named_children)
        count += 1
        if count % 1000 == 0:
            gc.collect()
    assert count > 3000
    del tree, node, stack
    gc.collect()
print(name, 'native parser lifecycle passed')
'''
    result = subprocess.run([sys.executable, '-X', 'faulthandler', '-c', code, language],
                            capture_output=True, text=True, encoding='utf-8', timeout=30,
                            env=dict(os.environ, PYTHONUTF8='1', PYTHONDONTWRITEBYTECODE='1'))
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
