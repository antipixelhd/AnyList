import fs from 'node:fs/promises';

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

export async function connectToCdp(cdpFile) {
  // PowerShell's `>` redirection writes UTF-16LE by default. The documented
  // Windows setup uses that redirection for the CDP endpoint file, so accept
  // both encodings before handing the value to WebSocket.
  const raw = await fs.readFile(cdpFile);
  const text = raw.length >= 2 && raw[0] === 0xff && raw[1] === 0xfe
    ? raw.toString('utf16le')
    : raw.toString('utf8');
  const endpoint = text.trim().replace(/^\uFEFF/, '');
  if (!endpoint) throw new Error(`CDP endpoint file is empty: ${cdpFile}`);
  const socket = new WebSocket(endpoint);
  await new Promise((resolve, reject) => {
    socket.addEventListener('open', resolve, {once: true});
    socket.addEventListener('error', reject, {once: true});
  });
  let nextId = 0;
  const pending = new Map();
  const events = [];
  const pageEventsBySession = new Map();
  socket.addEventListener('message', event => {
    const message = JSON.parse(event.data);
    if (message.id) {
      const request = pending.get(message.id);
      if (!request) return;
      pending.delete(message.id);
      if (message.error) request.reject(new Error(JSON.stringify(message.error)));
      else request.resolve(message.result);
      return;
    }
    events.push(message);
    if (message.sessionId) pageEventsBySession.get(message.sessionId)?.push(message);
  });
  const call = (method, params = {}, sessionId) => new Promise((resolve, reject) => {
    const id = ++nextId;
    pending.set(id, {resolve, reject});
    socket.send(JSON.stringify({id, method, params, ...(sessionId ? {sessionId} : {})}));
  });
  const {targetInfos = []} = await call('Target.getTargets');
  const initialTarget = targetInfos.find(item => item.type === 'page');
  if (!initialTarget) throw new Error('The isolated browser needs an open page tab.');
  const sessions = new Set();
  async function attach(targetId) {
    const {sessionId} = await call('Target.attachToTarget', {targetId, flatten: true});
    const pageEvents = [];
    pageEventsBySession.set(sessionId, pageEvents);
    sessions.add(sessionId);
    const sessionCall = (method, params = {}) => call(method, params, sessionId);
    return {
      targetId,
      events: pageEvents,
      async call(method, params = {}) { return sessionCall(method, params); },
      async evaluate(expression) {
        const result = await sessionCall('Runtime.evaluate', {expression, returnByValue: true, awaitPromise: true});
        if (result.exceptionDetails) throw new Error(JSON.stringify(result.exceptionDetails));
        return result.result?.value;
      },
      async waitFor(expression, timeoutMs = 20_000) {
        const deadline = Date.now() + timeoutMs;
        while (Date.now() < deadline) {
          if (await this.evaluate(expression)) return;
          await sleep(50);
        }
        throw new Error(`Timed out waiting for ${expression}`);
      },
      async close() {
        sessions.delete(sessionId);
        pageEventsBySession.delete(sessionId);
        await call('Target.closeTarget', {targetId}).catch(() => {});
      },
    };
  }
  const initialPage = await attach(initialTarget.targetId);
  return {
    socket,
    target: initialTarget,
    events,
    page: initialPage,
    call: (method, params = {}) => initialPage.call(method, params),
    evaluate: expression => initialPage.evaluate(expression),
    waitFor: (expression, timeoutMs) => initialPage.waitFor(expression, timeoutMs),
    createPage: async () => {
      const {targetId} = await call('Target.createTarget', {url: 'about:blank'});
      return attach(targetId);
    },
    async close() {
      await Promise.all([...sessions].map(sessionId => call('Target.detachFromTarget', {sessionId}).catch(() => {})));
      socket.close();
    },
  };
}

export {sleep};
