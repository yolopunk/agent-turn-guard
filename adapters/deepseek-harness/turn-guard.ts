/**
 * DeepSeek Harness / Cordis adapter for Turn Guard.
 *
 * This adapter observes the durable `session/event` feed and forwards each
 * committed `turn/end` to the agent-neutral Python bridge. It deliberately
 * advertises only actions that it can perform without guessing Harness APIs:
 * notify. A future adapter can add checkpoint, prompt gating, or handoff
 * once it owns those capabilities through the corresponding Cordis seams.
 */

import { spawn, type ChildProcessWithoutNullStreams } from 'node:child_process'
import { join } from 'node:path'

import type { Context } from '@deepseek-ai/cordis'
import Schema from '@deepseek-ai/schemastery'
import type {} from '@deepseek-ai/dsh-session'

export const name = 'turn-guard-deepseek-harness'

export const Config = Schema.object({
  /** Absolute checkout or installed package directory containing turn_guard.py. */
  turnGuardRoot: Schema.string(),
  /** Python executable visible to the Harness process. */
  python: Schema.string().default(process.platform === 'win32' ? 'python' : 'python3'),
  /** Optional shared config file. TURN_GUARD_HOME remains available for portable defaults. */
  configPath: Schema.string().default(''),
  /** Actions this adapter really implements. */
  capabilities: Schema.array(String).default(['notify']),
})

type AdapterConfig = ReturnType<typeof Config>
type HarnessSession = {
  id: string
  header?: { cwd?: string }
}
type SessionEvent = {
  type: string
  seq: number
  data: unknown
}

function invokeBridge(config: AdapterConfig, session: HarnessSession, event: SessionEvent) {
  if (event.type !== 'turn/end') return undefined
  const data = event.data as { turn?: unknown }
  if (!Number.isSafeInteger(data.turn)) return undefined

  const args = [
    '-B',
    join(config.turnGuardRoot, 'turn_guard.py'),
    ...(config.configPath ? ['--config', config.configPath] : []),
    'event',
  ]
  const child = spawn(config.python, args, {
    cwd: config.turnGuardRoot,
    windowsHide: true,
    stdio: ['pipe', 'pipe', 'pipe'],
  })
  let stdout = ''
  let stderr = ''
  child.stdout.setEncoding('utf8')
  child.stderr.setEncoding('utf8')
  child.stdout.on('data', (chunk: string) => { stdout += chunk })
  child.stderr.on('data', (chunk: string) => { stderr += chunk })
  child.on('error', (error) => {
    console.warn(`[Turn Guard] DeepSeek bridge failed to start: ${error.message}`)
  })
  child.on('close', (code) => {
    if (code !== 0) {
      console.warn(`[Turn Guard] DeepSeek bridge exited with ${code}: ${stderr.trim()}`)
      return
    }
    try {
      const result = JSON.parse(stdout) as {
        systemMessage?: string
        decision?: string
        reason?: string
      }
      if (result.systemMessage) console.log(result.systemMessage)
      if (result.decision === 'block') {
        console.warn(
          '[Turn Guard] A maintenance action is queued. This observer adapter cannot block or continue a Harness turn yet:',
          result.reason ?? '',
        )
      }
    } catch (error) {
      console.warn(`[Turn Guard] DeepSeek bridge returned invalid JSON: ${String(error)}`)
    }
  })

  child.stdin.end(JSON.stringify({
    provider: 'deepseek-harness',
    event_type: 'turn_completed',
    session_id: session.id,
    turn_id: `${session.id}:${data.turn}`,
    capabilities: config.capabilities,
    cwd: session.header?.cwd,
  }))
  return child
}

export function apply(ctx: Context, config: AdapterConfig) {
  const children = new Set<ChildProcessWithoutNullStreams>()
  ctx.effect(() => () => {
    for (const child of children) child.kill()
    children.clear()
  })
  ctx.on('session/event', (session: HarnessSession, event: SessionEvent) => {
    const child = invokeBridge(config, session, event)
    if (child) {
      children.add(child)
      child.once('close', () => children.delete(child))
    }
  })
}
