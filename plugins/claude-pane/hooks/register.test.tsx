import { expect, test } from 'claude-code/testing'

const PANE = {
  plugin: 'agent-kit-pane',
  component: 'Pane',
  requestId: 'agent-kit-activity',
  props: { title: 'agent-kit background', isFocused: false, bodyColumns: 60, placement: 'dock',
           scroll: { offset: 0, bodyRows: 20 }, view: {} },
} as const

const RUN = { command: 'agent-kit-pane', args: '', origin: { kind: 'composer' },
              presentation: { isFullscreen: false, columns: 120 } } as const

test('the command opens the pane with this window\'s activity, and closes it again', async ($, on) => {
  const ran: string[][] = []
  let opened = 0
  let closed = 0
  on('command.register', () => ({ value: { command: 'agent-kit-pane' } }))
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('session.id', () => ({ value: 'sess-1' }))
  on('env.get', () => ({ value: '/home/someone' }))
  on('process.run', (_, e) => {
    ran.push([...e.argv])
    if ((e.argv[0] ?? '').includes('/../../bin/')) {
      throw new Error('ENOENT')  // installed from a marketplace cache: the checkout's bin is not next to it
    }
    return { value: { exitCode: 0, stdout: '11-28 03:10 notice  governance changed your build-host.md\n', stderr: '',
                      isStdoutTruncated: false, isStderrTruncated: false } }
  })
  on('ui.open', () => { opened += 1; return { value: { isPlaced: true } } })
  on('ui.close', () => { closed += 1; return { value: undefined } })
  on('clock.every', () => ({ value: undefined }))

  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  const first = await $.command.run(RUN)
  expect(first.text).toContain('opened')
  expect(opened).toBe(1)
  expect(ran[0]?.slice(1)).toEqual(['activity', '--session', 'sess-1', '--limit', '60'])
  expect(ran[1]?.[0]).toBe('/home/someone/.local/bin/agent-kit')  // the linked CLI when the checkout is not next to the plugin
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  const row = await ui.find({ type: 'Text', text: /build-host/ })
  expect(row?.text).toContain('governance changed')
  await ui.unmount()
  const second = await $.command.run(RUN)
  expect(second.text).toContain('closed')
  expect(closed).toBe(1)
})
