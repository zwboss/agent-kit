export type ActivityLine = string

declare module 'claude-code' {
  interface PluginState {
    'agent-kit-pane': { lines: Shaped<ActivityLine[]>; isOpen: Shaped<boolean> }
  }
}
