import assert from 'node:assert/strict'
import { mkdtemp, readFile, rm } from 'node:fs/promises'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'

import {
  Config,
  createRuntime,
  extractHandoffSummary,
  writeHandoffDocument,
} from '../adapters/deepseek-harness/index.js'

function makeHarness(bridge, overrides = {}) {
  const calls = []
  const contexts = []
  const effects = []
  const cwd = overrides.cwd
  const sessionId = overrides.sessionId || 'old-session'
  const workspace = {
    id: 'workspace-1',
    title: 'Project',
    path: cwd,
    sessionIds: [sessionId],
  }
  const agent = {
    status: overrides.agentStatus || 'running',
    ctx: {
      inject(deps, callback) {
        assert.deepEqual(deps, ['systemPrompt'])
        return callback({
          systemPrompt: {
            context(value) {
              contexts.push(value)
              return () => {}
            },
          },
        })
      },
    },
  }
  const ctx = {
    logger: {
      info() {},
      warn() {},
    },
    agents: {
      get(id) {
        return id === sessionId && overrides.noAgent ? undefined : agent
      },
    },
    workspaceRegistry: {
      list: () => overrides.noWorkspace ? [] : [workspace],
    },
    sessionController: {
      async create(request) {
        calls.push(['create', request])
        if (overrides.createError) throw overrides.createError
        return { sessionId: 'new-session' }
      },
      async selectModel(request) {
        calls.push(['selectModel', request])
        throw new Error('selectModel should not be called by default')
      },
      async rename(request) {
        calls.push(['rename', request])
        return { title: request.title, seq: 1 }
      },
      async prompt(request, signal) {
        calls.push(['prompt', request, Boolean(signal)])
        if (overrides.promptError) throw overrides.promptError
        return { accepted: true }
      },
      async cancel(request) {
        calls.push(['cancel', request])
        return { accepted: true }
      },
    },
    effect(fn, label) {
      effects.push({ fn, label })
    },
  }
  return { ctx, calls, contexts, effects, workspace }
}

function makeSession(cwd, overrides = {}) {
  return {
    id: overrides.id || 'old-session',
    header: {
      cwd,
      origin: overrides.origin,
      model: 'test-model',
    },
    snapshotEvents() {
      return [
        { type: 'turn/start', data: { turn: 1 } },
        {
          type: 'user/message',
          data: {
            source: { kind: 'user' },
            content: [{ type: 'text', text: 'Finish the release and verify the package.' }],
          },
        },
        { type: 'step/start', data: { turn: 1, step: 1 } },
        {
          type: 'tool/call',
          data: {
            name: 'apply_patch',
            arguments: '{"file_path":"C:/project/package.json"}',
          },
        },
        {
          type: 'assistant/message',
          data: { message: { content: 'Package metadata is ready; tests remain.' } },
        },
        { type: 'turn/end', data: { turn: 1, reason: 'completed' } },
      ]
    },
  }
}

test('handoff writes a document, creates one session, prompts it, and stops the old turn', async () => {
  const cwd = await mkdtemp(path.join(os.tmpdir(), 'turn-guard-dsh-'))
  try {
    const payloads = []
    const first = {
      decision: 'block',
      turnGuard: {
        jobId: 'job-1',
        ruleId: 'default',
        action: 'handoff',
        threshold: 95,
      },
    }
    const bridge = async (payload) => {
      payloads.push(payload)
      return payloads.length === 1 ? first : { continue: false }
    }
    const harness = makeHarness(bridge, { cwd })
    const runtime = createRuntime(harness.ctx, {
      configPath: path.join(cwd, 'config.json'),
      handoffDir: '.turn-guard/handoffs',
    }, { bridge })

    await runtime.handleEvent(makeSession(cwd), {
      type: 'turn/end',
      seq: 8,
      data: { turn: 3, reason: 'completed' },
    })

    assert.deepEqual(payloads[0].capabilities, ['notify', 'handoff'])
    assert.equal(payloads[0].turn_id, 'old-session:3')
    assert.deepEqual(harness.calls.map(([name]) => name), [
      'create',
      'rename',
      'prompt',
      'cancel',
    ])
    assert.deepEqual(harness.calls[0][1], { workspaceId: 'workspace-1' })
    assert.equal(harness.calls[2][1].sessionId, 'new-session')
    assert.equal(harness.calls[2][1].mode, 'queue')
    assert.equal(harness.calls[3][1].sessionId, 'old-session')
    assert.match(harness.contexts[0].text, /new-session/)
    assert.match(harness.contexts[0].text, /Stop advancing/)

    const prompt = harness.calls[2][1].content[0].text
    const documentPath = prompt.match(/Read `([^`]+)`/)?.[1]
    assert.ok(documentPath)
    const document = await readFile(documentPath, 'utf8')
    assert.match(document, /Finish the release/)
    assert.match(document, /package\.json/)

    assert.equal(payloads.length, 2)
    assert.equal(payloads[1].stop_hook_active, true)
    assert.match(payloads[1].assistant_output, /<turn-guard-summary:job-1>/)
    assert.match(
      payloads[1].assistant_output,
      /"status":"created","sessionId":"new-session"/,
    )
  } finally {
    await rm(cwd, { recursive: true, force: true })
  }
})

test('notification output never creates a session', async () => {
  const cwd = await mkdtemp(path.join(os.tmpdir(), 'turn-guard-dsh-'))
  try {
    const harness = makeHarness(async () => ({
      systemMessage: '[Turn Guard] Completed 80 turns',
    }), { cwd })
    const runtime = createRuntime(harness.ctx, {
      configPath: path.join(cwd, 'config.json'),
    }, {
      bridge: async (payload) => ({
        systemMessage: `[Turn Guard] Completed ${payload.turn_id} turns`,
      }),
    })

    await runtime.handleEvent(makeSession(cwd), {
      type: 'turn/end',
      seq: 2,
      data: { turn: 80 },
    })
    assert.deepEqual(harness.calls, [])
  } finally {
    await rm(cwd, { recursive: true, force: true })
  }
})

test('assistant messages count model requests and tool results can start a handoff', async () => {
  const cwd = await mkdtemp(path.join(os.tmpdir(), 'turn-guard-dsh-'))
  try {
    const payloads = []
    const bridge = async (payload) => {
      payloads.push(payload)
      if (payloads.length === 2) {
        return {
          turnGuard: {
            jobId: 'model-job',
            ruleId: 'model-turn-guard',
            action: 'handoff',
            threshold: 80,
          },
        }
      }
      return {}
    }
    const harness = makeHarness(bridge, { cwd })
    const runtime = createRuntime(harness.ctx, {
      configPath: path.join(cwd, 'config.json'),
    }, { bridge })
    const session = makeSession(cwd)

    await runtime.handleEvent(session, {
      type: 'assistant/message',
      seq: 21,
      data: { turn: 1, attempt: 1 },
    })
    await runtime.handleEvent(session, {
      type: 'tool/result',
      seq: 22,
      data: { turn: 1, step: 1 },
    })

    assert.equal(payloads[0].event_type, 'model_request_completed')
    assert.equal(payloads[0].request_id, '21')
    assert.equal(payloads[0].turn_id, 'old-session:1')
    assert.equal(payloads[1].event_type, 'tool_completed')
    assert.equal(payloads[2].event_type, 'turn_completed')
    assert.equal(payloads[2].stop_hook_active, true)
    assert.deepEqual(harness.calls.map(([name]) => name), [
      'create',
      'rename',
      'prompt',
      'cancel',
    ])
  } finally {
    await rm(cwd, { recursive: true, force: true })
  }
})

test('subagent sessions are excluded before the bridge is called', async () => {
  const cwd = await mkdtemp(path.join(os.tmpdir(), 'turn-guard-dsh-'))
  try {
    let bridgeCalls = 0
    const harness = makeHarness(async () => {
      bridgeCalls += 1
      return {}
    }, { cwd })
    const runtime = createRuntime(harness.ctx, {
      configPath: path.join(cwd, 'config.json'),
    }, {
      bridge: async () => {
        bridgeCalls += 1
        return {}
      },
    })

    await runtime.handleEvent(makeSession(cwd, { origin: 'subagent' }), {
      type: 'turn/end',
      seq: 2,
      data: { turn: 1 },
    })
    assert.equal(bridgeCalls, 0)
  } finally {
    await rm(cwd, { recursive: true, force: true })
  }
})

test('create failure is reported as unavailable instead of a false success', async () => {
  const cwd = await mkdtemp(path.join(os.tmpdir(), 'turn-guard-dsh-'))
  try {
    const payloads = []
    const bridge = async (payload) => {
      payloads.push(payload)
      if (payloads.length === 1) {
        return {
          turnGuard: {
            jobId: 'job-failed',
            ruleId: 'default',
            action: 'handoff',
            threshold: 95,
          },
        }
      }
      return {}
    }
    const harness = makeHarness(bridge, {
      cwd,
      createError: new Error('workspace unavailable'),
    })
    const runtime = createRuntime(harness.ctx, {
      configPath: path.join(cwd, 'config.json'),
    }, { bridge })

    await runtime.handleEvent(makeSession(cwd), {
      type: 'turn/end',
      seq: 3,
      data: { turn: 4 },
    })

    assert.deepEqual(harness.calls.map(([name]) => name), ['create'])
    assert.equal(payloads.length, 2)
    assert.match(payloads[1].assistant_output, /"status":"unavailable"/)
    assert.match(payloads[1].assistant_output, /workspace unavailable/)
    assert.doesNotMatch(payloads[1].assistant_output, /"status":"created"/)
  } finally {
    await rm(cwd, { recursive: true, force: true })
  }
})

test('summary extraction and document writing stay inside the project', async () => {
  const cwd = await mkdtemp(path.join(os.tmpdir(), 'turn-guard-dsh-'))
  try {
    const summary = extractHandoffSummary(makeSession(cwd), 'source-session')
    assert.equal(summary.objective, 'Finish the release and verify the package.')
    assert.deepEqual(summary.files, ['C:/project/package.json'])

    const chained = makeSession(cwd)
    chained.snapshotEvents = () => [{
      type: 'user/message',
      data: {
        source: { kind: 'user' },
        content: [{
          type: 'text',
          text: 'Turn Guard created this conversation from a completed handoff. Read `old.md` and continue.',
        }],
      },
    }, {
      type: 'user/message',
      data: {
        source: { kind: 'user' },
        content: [{ type: 'text', text: 'Continue the real product task.' }],
      },
    }]
    assert.equal(
      extractHandoffSummary(chained, 'chained-session').objective,
      'Continue the real product task.',
    )

    const document = await writeHandoffDocument(cwd, '.turn-guard/handoffs', summary, 'source-session')
    assert.equal(path.relative(cwd, document).startsWith('.turn-guard'), true)
    await assert.rejects(
      writeHandoffDocument(cwd, '../escape', summary, 'source-session'),
      /escapes the project directory/,
    )
  } finally {
    await rm(cwd, { recursive: true, force: true })
  }
})

test('config accepts supported actions and rejects unsafe or incomplete settings', () => {
  const valid = Config['~standard'].validate({})
  assert.equal(valid.issues, undefined)
  assert.deepEqual(valid.value.capabilities, ['notify', 'handoff'])

  assert.ok(Config['~standard'].validate({
    capabilities: ['notify', 'compact'],
  }).issues)
  assert.ok(Config['~standard'].validate({
    capabilities: 42,
  }).issues)
  assert.ok(Config['~standard'].validate({
    capabilities: 42,
  }).issues)
  assert.ok(Config['~standard'].validate({
    handoffDir: '../outside',
  }).issues)
  assert.ok(Config['~standard'].validate({
    handoffProvider: 'deepseek',
  }).issues)
})
