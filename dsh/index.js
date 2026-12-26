// DSH 适配器只注册技能；扫描与依赖安装由用户授权后的 Agent 工作流执行。
import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const PACKAGE_DIR = dirname(dirname(fileURLToPath(import.meta.url)))
const FRONTMATTER = /^\uFEFF?---\r?\n([\s\S]*?)\r?\n---\r?\n?/u
const registered = new WeakSet()

export const name = 'deadline-debt-auditor'
export const inject = ['skills']

const SKILL_REL_PATH = ['skills', 'deadline-debt-auditor', 'SKILL.md']

function parseFrontmatter(block) {
  const meta = {}
  const lines = block.split(/\r?\n/u)
  let currentKey = null
  let blockStyle = null
  let buf = []

  const flush = () => {
    if (!currentKey) return
    const raw = blockStyle === '|'
      ? buf.join('\n').trim()
      : buf.map(s => s.trim()).filter(Boolean).join(' ').trim()
    meta[currentKey] = raw
    currentKey = null
    blockStyle = null
    buf = []
  }

  for (const line of lines) {
    if (currentKey && (/^\s+/u.test(line) || line.trim() === '')) {
      buf.push(line.replace(/^\s+/u, ''))
      continue
    }
    flush()
    const field = /^(name|description):\s*(.*)$/u.exec(line)
    if (!field) continue
    const [, key, rest] = field
    const trimmed = rest.trim()
    if (/^[>|][+-]?$/u.test(trimmed)) {
      currentKey = key
      blockStyle = trimmed[0]
      buf = []
    } else if (trimmed === '') {
      currentKey = key
      blockStyle = '>'
      buf = []
    } else {
      const unquoted = trimmed.length >= 2 && (
        (trimmed.startsWith('"') && trimmed.endsWith('"')) ||
        (trimmed.startsWith("'") && trimmed.endsWith("'"))
      ) ? trimmed.slice(1, -1) : trimmed
      meta[key] = unquoted
    }
  }
  flush()
  return meta
}

export function loadSkill(packageDir = PACKAGE_DIR) {
  const skillPath = resolve(packageDir, ...SKILL_REL_PATH)
  const text = readFileSync(skillPath, 'utf8')
  const match = FRONTMATTER.exec(text)
  if (!match) throw new Error('SKILL.md 缺少 frontmatter')
  const meta = parseFrontmatter(match[1])
  if (meta.name !== name || !meta.description) throw new Error('SKILL.md 名称或描述无效')
  const root = resolve(packageDir).replaceAll('\\', '/')
  const location = `本次安装的 Skill 根目录（JSON 字符串）：${JSON.stringify(root)}。\n` +
    '下文 <skill_dir>、scripts/、references/ 和 requirements.txt 均相对此目录；业务项目是单独的扫描目标。\n' +
    '需要 Python 3.10+ 及 requirements.txt 中的依赖。先核验解释器和依赖，再使用宿主授权的虚拟环境安装；不能把插件注册成功当成引擎已可运行。\n\n'
  return {
    name,
    description: meta.description,
    whenToUse: meta.description,
    source: 'custom',
    path: skillPath,
    resourceBase: { kind: 'directory', path: resolve(packageDir) },
    invocation: { modelInvocable: true, userInvocable: true },
    content: location + text.slice(match[0].length),
  }
}

export function apply(ctx) {
  if (!ctx?.skills || typeof ctx.skills.register !== 'function') {
    ctx?.logger?.error?.('[deadline-debt-auditor] 宿主缺少 skills.register，技能未注册')
    return
  }
  if (registered.has(ctx.skills)) return
  try {
    ctx.skills.register(loadSkill())
    registered.add(ctx.skills)
    // 宿主热重载会保留注册表；销毁时释放本适配器的幂等记录。
    ctx.effect?.(() => () => registered.delete(ctx.skills))
  } catch (error) {
    ctx.logger?.error?.(`[deadline-debt-auditor] 技能注册失败：${error.message}`)
  }
}
