import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { ActivityLine } from '../types'

// What agent-kit did in the background for this window (messages it was given, changes others made to its
// memory or to-dos, answers a fork of its session gave), refreshed every few seconds while the pane is open.
// The lines come from `agent-kit activity --session <id>`; nothing is read while the pane is closed.

const PANE = 'agent-kit-activity'
const lines = atom({ plugin: 'agent-kit-pane', key: 'lines' } as const, [] as ActivityLine[], { shape: 'lines-1' })
const isOpen = atom({ plugin: 'agent-kit-pane', key: 'isOpen' } as const, false, { shape: 'open-1' })
let timer: { cancel: () => void } | undefined

// The checkout's own CLI when the plugin is read from it, else the command init links into ~/.local/bin, else PATH.
async function cli($: EngineInterface): Promise<string[]> {
  const home = (await $.env.get('HOME')) ?? ''
  return [`${$.plugin.root}/../../bin/agent-kit`, `${home}/.local/bin/agent-kit`, 'agent-kit']
}

async function refresh($: EngineInterface) {
  const id = await $.session.id()
  let text = ''
  for (const exe of await cli($)) {
    try {
      const ran = await $.process.run([exe, 'activity', '--session', id, '--limit', '60'], { timeoutMs: 10000 })
      if (ran.exitCode === 0) {
        text = ran.stdout
        break
      }
      text = `agent-kit activity failed: ${ran.stderr.slice(-200)}`
    } catch (err) {
      text = `agent-kit not found (${exe}): run agent-kit init`
    }
  }
  await update($, lines, () => text.split('\n').filter((x: string) => x.trim()))
}

async function openPane($: EngineInterface) {
  await update($, isOpen, () => true)
  await refresh($)
  await $.ui.open({ id: PANE, title: 'agent-kit background' })
  timer?.cancel()
  timer = $.clock.every(3000, () => refresh($))
}

async function closePane($: EngineInterface) {
  await update($, isOpen, () => false)
  timer?.cancel()
  timer = undefined
  await $.ui.close({ id: PANE })
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    await $.command.register({ name: 'agent-kit-pane', description: 'Open or close the agent-kit background pane' })
    if (await read($, isOpen)) {
      await openPane($) // it was open before a reload: keep it open
    }
    return next(e)
  })

  on('command.run', { command: 'agent-kit-pane' }, async $ => {
    if (await read($, isOpen)) {
      await closePane($)
      return { text: 'agent-kit pane closed.' }
    }
    await openPane($)
    return { text: 'agent-kit pane opened: background activity of this window.' }
  })

  on('ui.close', { id: PANE }, async ($, e, next) => {
    timer?.cancel()
    timer = undefined
    await update($, isOpen, () => false)
    return next(e)
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Text } = $.ui.resolve(e)
    const all = await read($, lines)
    const room = Math.max(1, (e.viewport?.rows ?? 24) - 4)
    return (
      <Box flexDirection="column">
        {all.length === 0 && <Text dimColor>Nothing in the background yet.</Text>}
        {all.slice(-room).map(line => (
          <Text>{line}</Text>
        ))}
      </Box>
    )
  })
}
