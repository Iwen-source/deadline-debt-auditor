import assert from 'node:assert/strict'
import { execFileSync, spawnSync } from 'node:child_process'
import { mkdtempSync, mkdirSync, readFileSync, rmSync } from 'node:fs'
import { resolve, relative, isAbsolute, join } from 'node:path'
import { pathToFileURL } from 'node:url'
import test from 'node:test'
import { apply } from '../../dsh/index.js'

const root = resolve(import.meta.dirname, '../..')

test('注册一次技能，两个独立宿主均可加载，且声明真实引擎依赖', () => {
  const first = []
  const second = []
  const ctx = { skills: { register: skill => first.push(skill) } }
  apply(ctx)
  apply(ctx)
  apply({ skills: { register: skill => second.push(skill) } })
  assert.equal(first.length, 1)
  assert.equal(second.length, 1)
  assert.equal(first[0].name, 'deadline-debt-auditor')
  assert.equal(first[0].invocation.userInvocable, true)
  assert.equal(first[0].invocation.modelInvocable, true)
  assert.ok(first[0].content.includes(root.replaceAll('\\', '/')))
  assert.match(first[0].content, /Python 3\.10\+/u)
  assert.match(first[0].content, /requirements\.txt/u)
})

test('注册失败能报告错误并允许修复后重试', () => {
  const errors = []
  const ctx = { skills: { register() { throw new Error('注册失败') } }, logger: { error: value => errors.push(value) } }
  apply(ctx)
  assert.equal(errors.length, 1)
  let registered = false
  ctx.skills.register = () => { registered = true }
  apply(ctx)
  assert.ok(registered)
  apply({ logger: { error: value => errors.push(value) } })
  assert.equal(errors.length, 2)
})

test('真实 npm 包搬到含中文和空格的目录后，技能与 Python 报告均可用', async () => {
  const tempRoot = resolve(root, '.dda')
  mkdirSync(tempRoot, { recursive: true })
  const scratch = mkdtempSync(join(tempRoot, 'plugin-pack-'))
  try {
    assert.ok(process.env.npm_execpath, '使用 npm test 运行，以定位当前 npm CLI')
    const packed = JSON.parse(execFileSync(process.execPath, [process.env.npm_execpath,
      'pack', '--json', '--ignore-scripts', '--pack-destination', scratch,
      '--cache', resolve(root, '.cache/npm')], { cwd: root, encoding: 'utf8' }))[0]
    const files = new Set(packed.files.map(file => file.path))
    for (const required of ['skills/deadline-debt-auditor/SKILL.md', 'requirements.txt',
      'scripts/check_env.py', 'scripts/dda.py',
      'scripts/dda/js_analysis.py', 'scripts/dda/java_index.py', 'references/formulas.md',
      'dsh/index.js', 'cordis.patch.yml', '.claude-plugin/plugin.json', 'LICENSE']) {
      assert.ok(files.has(required), `安装包缺少 ${required}`)
    }
    assert.ok(!files.has('SKILL.md'), 'SKILL.md 应位于 skills/deadline-debt-auditor/ 而非包根目录')
    assert.ok(![...files].some(file => /(^|\/)(\.git|\.dda|node_modules|tests|__pycache__)(\/|$)|\.pyc$/u.test(file)))
    const destination = join(scratch, '安装 后的包')
    mkdirSync(destination)
    // Windows 系统 tar 的 ANSI 参数处理会损坏中文路径；通过工作目录和 stdin 传入。
    execFileSync('tar', ['-xzf', '-'], {
      cwd: destination, input: readFileSync(join(scratch, packed.filename)),
    })
    const installed = join(destination, 'package')
    const module = await import(pathToFileURL(join(installed, 'dsh/index.js')).href)
    const skill = module.loadSkill()
    assert.ok(skill.content.includes(installed.replaceAll('\\', '/')))
    assert.equal(skill.path, join(installed, 'skills', 'deadline-debt-auditor', 'SKILL.md'))
    assert.deepEqual(skill.resourceBase, { kind: 'directory', path: installed })
    const claudePlugin = JSON.parse(readFileSync(join(installed, '.claude-plugin/plugin.json'), 'utf8'))
    assert.deepEqual(claudePlugin.skills, ['./skills/'])
    const out = join(scratch, 'report')
    const result = spawnSync(process.env.DDA_TEST_PYTHON || 'python', [
      join(installed, 'scripts/dda.py'), 'scan', join(root, 'tests/fixtures/fx-basic'),
      '--deterministic', '--slo', '3000', '--out', out,
    ], { cwd: destination, encoding: 'utf8', env: { ...process.env, PYTHONDONTWRITEBYTECODE: '1' } })
    assert.equal(result.status, 2, result.stderr || result.stdout)
    const report = JSON.parse(readFileSync(join(out, 'report.json'), 'utf8'))
    assert.ok(report.findings.some(finding => finding.rule === 'BUDGET_OVERFLOW'))
    assert.ok(report.findings.some(finding => finding.rule === 'NON_IDEMPOTENT_RETRY'))
    assert.ok(readFileSync(join(out, 'report.md'), 'utf8').includes('BUDGET_OVERFLOW'))
    const manifest = JSON.parse(readFileSync(join(installed, 'package.json'), 'utf8'))
    assert.equal(manifest.version, JSON.parse(readFileSync(join(root, 'package.json'), 'utf8')).version)
    assert.equal(manifest.dsh.bundle.patch, './cordis.patch.yml')
  } finally {
    const within = relative(tempRoot, scratch)
    assert.ok(within && !within.startsWith('..') && !isAbsolute(within))
    rmSync(scratch, { recursive: true, force: true })
  }
})
