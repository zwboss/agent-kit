import { clean, string, timestamp, UUID_SID } from './store.mjs';

const LOOPBACK_ADDRESS = /^(?:127\.0\.0\.1|localhost|\[::1\]):([0-9]{1,5})$/i;
const SERVICE = '/product.v1.ConversationService/';
const TIMEOUT_MS = 1500;
const TTL_MS = 10_000;
const GET_LIMIT = 10;

function project(conversation) {
  return {
    title: clean(conversation.annotations?.title, 120),
    summary: clean(conversation.state?.summary, 120),
    runState: string(conversation.state?.runState),
    updateTime: timestamp(conversation.state?.updateTime),
  };
}

export function createConversationClient({ env = process.env, fetch = globalThis.fetch, now = Date.now } = {}) {
  const address = string(env.ANTIGRAVITY_LS_ADDRESS);
  const token = string(env.ANTIGRAVITY_CSRF_TOKEN);
  const port = Number(LOOPBACK_ADDRESS.exec(address)?.[1]);
  if (!(port >= 1 && port <= 65535) || !token.trim()) return null;
  const endpoint = 'http://' + address + SERVICE;
  const headers = {
    'Content-Type': 'application/json',
    'Connect-Protocol-Version': '1',
    'x-antigravity-csrf-token': token,
  };
  let cache = new Map();
  let expiresAt = -Infinity;
  let inFlight = null;

  async function rpc(method, payload, signal) {
    const response = await fetch(endpoint + method, {
      method: 'POST', headers, body: JSON.stringify(payload), signal, redirect: 'error',
    });
    if (!response.ok) {
      await response.body?.cancel();
      if (method === 'GetConversation' && response.status === 404) return null;
      throw new Error('ConversationService request failed');
    }
    return response.json();
  }

  async function refresh(boundIds) {
    // Share one deadline between the first page and the concurrent lookups.
    const signal = AbortSignal.timeout(TIMEOUT_MS);
    const page = await rpc('ListConversations', { pageSize: 100, includeArchived: false }, signal);
    if (!page || typeof page !== 'object' || Array.isArray(page) ||
        (page.conversations !== undefined && !Array.isArray(page.conversations))) {
      throw new Error('Invalid ConversationService response');
    }
    const conversations = new Map();
    for (const conversation of page.conversations ?? []) {
      const id = string(conversation?.id);
      if (id) conversations.set(id, project(conversation));
    }
    const missing = [...new Set(boundIds)]
      .filter(id => typeof id === 'string' && UUID_SID.test(id) && !conversations.has(id))
      .slice(0, GET_LIMIT);
    await Promise.all(missing.map(async id => {
      try {
        const conversation = await rpc('GetConversation', { conversationId: id }, signal);
        if (conversation?.id === id) conversations.set(id, project(conversation));
        else if (conversation !== null) throw new Error('Invalid ConversationService response');
      } catch {
        if (cache.has(id)) conversations.set(id, cache.get(id));
      }
    }));
    cache = conversations;
  }

  return {
    getConversations(boundIds = []) {
      // A host failure must not delay the panel. Its next poll sees the latest completed refresh.
      if (!inFlight && now() >= expiresAt) {
        inFlight = refresh(boundIds).catch(() => {}).finally(() => {
          expiresAt = now() + TTL_MS;
          inFlight = null;
        });
      }
      return cache;
    },
  };
}
