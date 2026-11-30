/**
 * DeepSeek Harness adapter for Turn Guard.
 *
 * The Python core remains the single source of truth for rules, counters and
 * persisted job state. This module supplies the Harness-specific lifecycle:
 * it forwards committed turn boundaries, then performs a native handoff when
 * the core asks for one.
 */

import { spawn } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import { constants as fsConstants } from 'node:fs'
import { access, mkdir, writeFile } from 'node:fs/promises'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const ADAPTER_DIR = path.dirname(fileURLToPath(import.meta.url))
const PACKAGE_ROOT = path.resolve(ADAPTER_DIR, '..', '..')
const DEFAULT_DATA_HOME = path.join(process.env.DSH_HOME || path.join(os.homedir(), '.dsh'), 'turn-guard')
const SUPPORTED_ACTIONS = new Set(['notify', 'handoff'])
const initializationTasks = new Map()

export const name = 'agent-turn-guard'
export const inject = ['sessionController', 'workspaceRegistry', 'agents', 'systemPrompt']

export const Config = {
  '~standard': {
    version: 1,
    vendor: 'agent-turn-guard',
    validate(value) {
      const raw = value && typeof value === 'object' && !Array.isArray(value) ? value : {}
      const issues = []
      const string = (key, fallback) => {
        const candidate = raw[key] === undefined ? fallback : raw[key]
        if (typeof candidate !== 'string') {
          issues.push({ message: `${key} must be a string`, path: [key] })
          return fallback
        }
        return candidate.trim()
      }
      const positiveInteger = (key, fallback) => {
        const candidate = raw[key] === undefined ? fallback : Number(raw[key])
        if (!Number.isSafeInteger(candidate) || candidate < 1) {
          issues.push({ message: `${key} must be a positive integer`, path: [key] })
          return fallback
        }
        return candidate
      }

      const capabilities = raw.capabilities === undefined
        ? ['notify', 'handoff']
        : raw.capabilities
      if (!Array.isArray(capabilities) || capabilities.some((item) => typeof item !== 'string')) {
        issues.push({ message: 'capabilities must be an array of action names', path: ['capabilities'] })
      } else {
        for (const action of capabilities) {
          if (!SUPPORTED_ACTIONS.has(action)) {
            issues.push({
              message: `capabilities contains unsupported action: ${action}`,
              path: ['capabilities'],
            })
          }
        }
      }

      const handoffDir = string('handoffDir', '.turn-guard/handoffs')
      if (path.isAbsolute(handoffDir) || handoffDir.split(/[\\/]+/).includes('..')) {
        issues.push({
          message: 'handoffDir must be a relative path inside the project',
          path: ['handoffDir'],
        })
      }

      const handoffProvider = string('handoffProvider', '')
      const handoffModel = string('handoffModel', '')
      const handoffReasoningEffort = string('handoffReasoningEffort', '')
      if ((handoffProvider === '') !== (handoffModel === '')) {
        issues.push({
          message: 'handoffProvider and handoffModel must be set together',
          path: ['handoffModel'],
        })
      }

      const resolved = {
        turnGuardRoot: string('turnGuardRoot', ''),
        python: string('python', process.env.DSH_PYTHON
          || (process.platform === 'win32' ? 'python' : 'python3')),
        configPath: string('configPath', ''),
        capabilities: Array.isArray(capabilities)
          ? Array.from(new Set(capabilities))
          : ['notify', 'handoff'],
        handoffDir,
        handoffProvider,
        handoffModel,
        handoffReasoningEffort,
        bridgeTimeoutMs: positiveInteger('bridgeTimeoutMs', 30_000),
      }
      return issues.length ? { issues } : { value: resolved }
    },
  },
}

function resolveConfig(raw) {
  const result = Config['~standard'].validate(raw ?? {})
  if (result.issues) {
    throw new Error(result.issues.map((issue) => issue.message).join('; '))
  }
  return {
    ...result.value,
    turnGuardRoot: result.value.turnGuardRoot
      ? path.resolve(result.value.turnGuardRoot)
      : PACKAGE_ROOT,
    configPath: result.value.configPath
      ? path.resolve(result.value.configPath)
      : path.join(DEFAULT_DATA_HOME, 'config.json'),
  }
}

function log(ctx, level, message) {
  const logger = ctx.logger?.[level]
  if (typeof logger === 'function') {
    logger.call(ctx.logger, `[Turn Guard] ${message}`)
  } else if (level === 'warn') {
    console.warn(`[Turn Guard] ${message}`)
  } else {
    console.log(`[Turn Guard] ${message}`)
  }
}

function textOf(content) {
  if (typeof content === 'string') return content
  if (!Array.isArray(content)) return ''
  return content
    .map((part) => {
      if (typeof part === 'string') return part
      if (part && typeof part.text === 'string') return part.text
      if (part && typeof part.content === 'string') return part.content
      return ''
    })
    .filter(Boolean)
    .join('\n')
}

function trimText(value, limit) {
  const clean = String(value ?? '').replace(/\r/g, '').trim()
  return clean.length > limit ? `${clean.slice(0, limit)} ...` : clean
}

function isResumptionPrompt(value) {
  const text = String(value ?? '')
  return /Turn Guard created this conversation|handoff document|交接存档|PROJECT_STATE/i.test(text)
    && /read|continue|verify|读取|继续|核对/i.test(text)
}

function pathValuesFromArguments(args) {
  const values = []
  if (typeof args === 'string') {
    for (const match of args.matchAll(/"(?:file_path|path|target|filename|file)"\s*:\s*"([^"]{1,260})"/g)) {
      values.push(match[1])
    }
    return values
  }
  if (!args || typeof args !== 'object') return values
  for (const key of ['file_path', 'path', 'target', 'filename', 'file']) {
    if (typeof args[key] === 'string') values.push(args[key])
  }
  return values
}

export function extractHandoffSummary(session, sessionId) {
  const events = typeof session?.snapshotEvents === 'function' ? session.snapshotEvents() : []
  const userPrompts = []
  const assistantMessages = []
  const files = new Set()
  const tools = new Map()
  let turns = 0
  let steps = 0

  for (const event of events) {
    const data = event?.data ?? {}
    if (event?.type === 'user/message' && data.source?.kind === 'user') {
      const text = trimText(textOf(data.content), 1_200)
      if (text && !isResumptionPrompt(text)) userPrompts.push(text)
    } else if (event?.type === 'assistant/message') {
      const text = trimText(textOf(data.message?.content), 1_000)
      if (text) assistantMessages.push(text)
    } else if (event?.type === 'tool/call') {
      const tool = String(data.name || 'unknown')
      tools.set(tool, (tools.get(tool) || 0) + 1)
      for (const value of pathValuesFromArguments(data.arguments)) files.add(value)
    } else if (event?.type === 'turn/start') {
      turns += 1
    } else if (event?.type === 'step/start') {
      steps += 1
    }
  }

  const objective = userPrompts[0] || '(The session log contains no explicit user objective.)'
  const latestInstructions = userPrompts.slice(1).slice(-6)
  const recentAssistant = assistantMessages.slice(-4)
  const toolSummary = [...tools.entries()]
    .sort((a, b) => b[1] - a[1])
    .slice(0, 8)
    .map(([tool, count]) => `${tool} (${count})`)

  return {
    objective,
    latestInstructions,
    recentAssistant,
    files: [...files].slice(0, 24),
    tools: toolSummary,
    turns,
    steps,
    sessionId,
    markdown: [
      '# Turn Guard handoff',
      '',
      `- Source session: \`${sessionId}\``,
      `- Created: ${new Date().toISOString()}`,
      `- Observed turns / steps: ${turns} / ${steps}`,
      '',
      '## Objective',
      '',
      objective,
      '',
      '## Latest user instructions',
      '',
      ...(latestInstructions.length ? latestInstructions.map((item) => `- ${item}`) : ['- None recorded.']),
      '',
      '## Recent assistant results',
      '',
      ...(recentAssistant.length ? recentAssistant.map((item) => `- ${item}`) : ['- None recorded.']),
      '',
      '## Files referenced by tools',
      '',
      ...(files.size ? [...files].slice(0, 24).map((item) => `- \`${item}\``) : ['- None recorded.']),
      '',
      '## Tool activity',
      '',
      ...(toolSummary.length ? toolSummary.map((item) => `- ${item}`) : ['- None recorded.']),
      '',
      '## Next step',
      '',
      'Read the project files and verify the actual state before continuing. Do not repeat work already completed.',
      '',
    ].join('\n'),
  }
}

export async function writeHandoffDocument(cwd, relativeDir, summary, sessionId) {
  const targetDir = path.resolve(cwd, relativeDir)
  const relative = path.relative(cwd, targetDir)
  if (relative.startsWith('..') || path.isAbsolute(relative)) {
    throw new Error('Handoff directory escapes the project directory')
  }
  await mkdir(targetDir, { recursive: true })
  const stamp = new Date().toISOString().replace(/[:.]/g, '-')
  const safeSession = String(sessionId).replace(/[^A-Za-z0-9_-]/g, '-').slice(0, 48)
  const nonce = randomUUID().slice(0, 8)
  const target = path.join(targetDir, `${safeSession}-${stamp}-${nonce}.md`)
  await writeFile(target, summary.markdown, { encoding: 'utf8', flag: 'wx' })
  return target
}

function findWorkspace(ctx, sessionId) {
  try {
    return ctx.workspaceRegistry.list().find((workspace) => workspace.sessionIds.includes(sessionId))
  } catch {
    return undefined
  }
}

function sessionCwd(ctx, session, workspace) {
  try {
    const directory = ctx.get?.('workingDirectory')?.get?.(session)
    if (typeof directory === 'string' && directory.trim()) return directory
  } catch {
    // Optional service; fall through to durable header and Workspace path.
  }
  return session?.header?.cwd || workspace?.path
}

function continuationPrompt(documentPath, sessionId) {
  return [
    'Turn Guard created this conversation from a completed handoff.',
    `Read \`${documentPath}\` before making changes.`,
    'Verify the document against the current project files, then continue only the unfinished work.',
    'Do not repeat completed work or guess missing state.',
    `The source session ID is \`${sessionId}\` if a precise detail needs to be checked.`,
  ].join('\n')
}

function notifyOldSession(ctx, sessionId, notice) {
  const agent = ctx.agents?.get?.(sessionId)
  if (!agent?.ctx || typeof agent.ctx.inject !== 'function') return false
  try {
    const disposer = agent.ctx.inject(['systemPrompt'], (scope) => scope.systemPrompt.context({
      name: 'agent-turn-guard:handoff-notice',
      order: 900,
      text: notice,
      interpolate: false,
      required: true,
    }))
    if (typeof disposer === 'function' && typeof ctx.effect === 'function') {
      ctx.effect(() => disposer, `agent-turn-guard.notice.${sessionId}`)
    }
    return true
  } catch (error) {
    log(ctx, 'warn', `Unable to register the old-session notice: ${String(error)}`)
    return false
  }
}

async function cancelOldSession(ctx, sessionId) {
  const agent = ctx.agents?.get?.(sessionId)
  if (!agent) return 'already-idle'
  if (agent.status !== undefined && agent.status !== 'running') return 'already-idle'
  if (typeof ctx.sessionController?.cancel !== 'function') return 'unsupported'
  try {
    await ctx.sessionController.cancel({ sessionId })
    return 'cancelled'
  } catch (error) {
    const code = String(error?.code || error?.name || '')
    if (/not-found/i.test(code)) return 'already-idle'
    log(ctx, 'warn', `Unable to cancel the old session: ${String(error)}`)
    return 'failed'
  }
}

async function applySelection(ctx, sessionId, config) {
  if (!config.handoffProvider || !config.handoffModel) return 'default'
  if (typeof ctx.sessionController?.selectModel !== 'function') return 'unsupported'
  try {
    await ctx.sessionController.selectModel({
      sessionId,
      provider: config.handoffProvider,
      model: config.handoffModel,
      ...(config.handoffReasoningEffort
        ? { reasoningEffort: config.handoffReasoningEffort }
        : {}),
    })
    return 'selected'
  } catch (error) {
    log(ctx, 'warn', `Unable to select the handoff model: ${String(error)}`)
    return 'failed'
  }
}

export async function performHandoff(ctx, session, config) {
  const oldSessionId = session?.id
  if (!oldSessionId) throw new Error('Session has no stable id')
  if (session.header?.origin === 'subagent') throw new Error('Subagent sessions do not start handoffs')

  const workspace = findWorkspace(ctx, oldSessionId)
  if (!workspace) throw new Error('Session is not attached to a Workspace')
  const cwd = sessionCwd(ctx, session, workspace)
  if (!cwd) throw new Error('Session has no project directory')

  const summary = extractHandoffSummary(session, oldSessionId)
  const documentPath = await writeHandoffDocument(
    cwd,
    config.handoffDir,
    summary,
    oldSessionId,
  )

  const created = await ctx.sessionController.create({ workspaceId: workspace.id })
  const newSessionId = created?.sessionId
  if (typeof newSessionId !== 'string' || !newSessionId) {
    throw new Error('sessionController.create returned no sessionId')
  }

  const selection = await applySelection(ctx, newSessionId, config)

  if (typeof ctx.sessionController.rename === 'function') {
    const baseTitle = workspace.title || 'Handoff'
    const title = `${baseTitle} - Turn Guard`.slice(0, 60)
    try {
      await ctx.sessionController.rename({ sessionId: newSessionId, title })
    } catch (error) {
      log(ctx, 'warn', `Unable to rename the new session: ${String(error)}`)
    }
  }

  const requestId = randomUUID()
  await ctx.sessionController.prompt({
    requestId,
    sessionId: newSessionId,
    mode: 'queue',
    content: [{ type: 'text', text: continuationPrompt(documentPath, oldSessionId) }],
  }, new AbortController().signal)

  const notice = [
    '[Turn Guard] This task has moved to a new conversation in the same Workspace.',
    `New session: ${newSessionId}`,
    `Handoff document: ${documentPath}`,
    'Stop advancing the original task and do not modify files in this session.',
  ].join('\n')
  const noticed = notifyOldSession(ctx, oldSessionId, notice)
  const stopped = await cancelOldSession(ctx, oldSessionId)

  return {
    sessionId: newSessionId,
    documentPath,
    requestId,
    selection,
    noticed,
    stopped,
    summary: summary.markdown,
  }
}

async function ensureInitialized(config) {
  const pending = initializationTasks.get(config.configPath)
  if (pending) return pending
  const task = (async () => {
    try {
      await access(config.configPath, fsConstants.F_OK)
      return
    } catch {
      // The adapter initializes only its own default/shared config path.
    }
    await mkdir(path.dirname(config.configPath), { recursive: true })
    await runPython(config, ['init'])
  })()
  initializationTasks.set(config.configPath, task)
  try {
    await task
  } finally {
    initializationTasks.delete(config.configPath)
  }
}

function runPython(config, args) {
  return new Promise((resolve, reject) => {
    const runtime = path.join(config.turnGuardRoot, 'turn_guard.py')
    const child = spawn(config.python, ['-B', runtime, '--config', config.configPath, ...args], {
      cwd: config.turnGuardRoot,
      windowsHide: true,
      env: {
        ...process.env,
        PYTHONDONTWRITEBYTECODE: '1',
        TURN_GUARD_HOME: path.dirname(config.configPath),
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    })
    let stdout = ''
    let stderr = ''
    let settled = false
    const finish = (error) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      if (error) reject(error)
      else resolve(stdout)
    }
    const timer = setTimeout(() => {
      child.kill()
      finish(new Error(`Python bridge timed out after ${config.bridgeTimeoutMs}ms`))
    }, config.bridgeTimeoutMs)
    child.stdout.setEncoding('utf8')
    child.stderr.setEncoding('utf8')
    child.stdout.on('data', (chunk) => { stdout += chunk })
    child.stderr.on('data', (chunk) => { stderr += chunk })
    child.once('error', (error) => finish(error))
    child.once('close', (code) => {
      if (code !== 0) {
        finish(new Error(stderr.trim() || `Python bridge exited with code ${code}`))
      } else {
        finish()
      }
    })
  })
}

async function invokeBridge(config, payload) {
  await ensureInitialized(config)
  return new Promise((resolve, reject) => {
    const runtime = path.join(config.turnGuardRoot, 'turn_guard.py')
    const child = spawn(config.python, ['-B', runtime, '--config', config.configPath, 'event'], {
      cwd: config.turnGuardRoot,
      windowsHide: true,
      env: {
        ...process.env,
        PYTHONDONTWRITEBYTECODE: '1',
        TURN_GUARD_HOME: path.dirname(config.configPath),
      },
      stdio: ['pipe', 'pipe', 'pipe'],
    })
    let stdout = ''
    let stderr = ''
    let settled = false
    const finish = (error, value) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      if (error) reject(error)
      else resolve(value)
    }
    const timer = setTimeout(() => {
      child.kill()
      finish(new Error(`Python bridge timed out after ${config.bridgeTimeoutMs}ms`))
    }, config.bridgeTimeoutMs)
    child.stdout.setEncoding('utf8')
    child.stderr.setEncoding('utf8')
    child.stdout.on('data', (chunk) => { stdout += chunk })
    child.stderr.on('data', (chunk) => { stderr += chunk })
    child.once('error', (error) => finish(error))
    child.once('close', (code) => {
      if (code !== 0) {
        finish(new Error(stderr.trim() || `Python bridge exited with code ${code}`))
        return
      }
      try {
        finish(undefined, JSON.parse(stdout || '{}'))
      } catch (error) {
        finish(new Error(`Python bridge returned invalid JSON: ${String(error)}`))
      }
    })
    child.stdin.end(JSON.stringify(payload))
  })
}

function resultMarkers(jobId, summary, receipt) {
  return [
    `<turn-guard-summary:${jobId}>`,
    summary,
    `</turn-guard-summary:${jobId}>`,
    `<turn-guard-result:${jobId}>`,
    JSON.stringify(receipt),
    `</turn-guard-result:${jobId}>`,
  ].join('\n')
}

export function createRuntime(ctx, rawConfig, options = {}) {
  const config = resolveConfig(rawConfig)
  const bridge = options.bridge || ((payload) => invokeBridge(config, payload))
  const chains = new Map()
  const disposed = new Set()

  const handleEvent = async (session, event) => {
    if (session?.header?.origin === 'subagent') return
    const sessionId = session?.id
    if (typeof sessionId !== 'string' || !sessionId) return
    const eventType = event?.type === 'turn/end'
      ? 'turn_completed'
      : event?.type === 'assistant/message'
        ? 'model_request_completed'
        : event?.type === 'tool/result'
          ? 'tool_completed'
          : undefined
    if (!eventType) return
    const stableEventId = String(event.seq ?? '')
    if (!stableEventId) {
      log(ctx, 'warn', `Ignoring ${event.type} without a stable sequence id`)
      return
    }
    const turn = event.data?.turn
    const turnId = Number.isSafeInteger(turn) && turn > 0
      ? `${sessionId}:${turn}`
      : `${sessionId}:event-${stableEventId}`

    const payload = {
      provider: 'deepseek-harness',
      event_type: eventType,
      session_id: sessionId,
      turn_id: turnId,
      request_id: eventType === 'model_request_completed' ? stableEventId : undefined,
      attempt_number: event.data?.attempt,
      capabilities: config.capabilities,
      cwd: session.header?.cwd,
      model: session.header?.model,
      is_subagent: false,
    }

    let output
    try {
      output = await bridge(payload)
    } catch (error) {
      log(ctx, 'warn', `Counter bridge failed: ${String(error)}`)
      return
    }
    if (output?.systemMessage) log(ctx, 'info', output.systemMessage)

    const request = output?.turnGuard
    if (request?.action !== 'handoff') return
    if (disposed.has(sessionId)) return

    let receipt
    let summary = 'Turn Guard could not create a continuation session.'
    try {
      const handoff = await performHandoff(ctx, session, config)
      summary = handoff.summary
      receipt = { status: 'created', sessionId: handoff.sessionId }
      log(
        ctx,
        'info',
        `Handoff ${request.jobId} created ${handoff.sessionId}; old session: ${handoff.stopped}`,
      )
    } catch (error) {
      const reason = String(error?.message || error)
      receipt = { status: 'unavailable', reason }
      log(ctx, 'warn', `Handoff ${request.jobId} failed: ${reason}`)
    }

    try {
      const completion = await bridge({
        ...payload,
        event_type: 'turn_completed',
        stop_hook_active: true,
        maintenance_active: true,
        assistant_output: resultMarkers(request.jobId, summary, receipt),
      })
      if (completion?.systemMessage) log(ctx, 'info', completion.systemMessage)
    } catch (error) {
      log(ctx, 'warn', `Unable to persist the handoff receipt: ${String(error)}`)
    }
  }

  return {
    config,
    handleEvent(session, event) {
      const sessionId = session?.id || '__unknown__'
      const previous = chains.get(sessionId) || Promise.resolve()
      const next = previous.catch(() => {}).then(() => handleEvent(session, event))
      chains.set(sessionId, next)
      return next.finally(() => {
        if (chains.get(sessionId) === next) chains.delete(sessionId)
      })
    },
    dispose() {
      for (const sessionId of chains.keys()) disposed.add(sessionId)
    },
  }
}

export function apply(ctx, rawConfig) {
  const runtime = createRuntime(ctx, rawConfig)
  const off = ctx.on('session/event', (session, event) => {
    void runtime.handleEvent(session, event)
  }, { global: true })
  ctx.effect(() => () => {
    if (typeof off === 'function') off()
    runtime.dispose()
  }, 'agent-turn-guard.runtime')
}

export const internals = {
  continuationPrompt,
  findWorkspace,
  invokeBridge,
  resultMarkers,
  runPython,
}
