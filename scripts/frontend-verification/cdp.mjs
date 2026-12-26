import fs from 'node:fs/promises';

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

export async function connectToCdp(cdpFile) {
  const endpoint = (await fs.readFile(cdpFile, 'utf8')).trim().replace(/^\uFEFF/, '');
  if (!endpoint) throw new Error(`CDP endpoint file is empty: ${cdpFile}`);
  const socket = new WebSocket(endpoint);
  await new Promise((resolve, reject) => {
    socket.addEventListener('open', resolve, {once: true});
    socket.addEventListener('error', reject, {once: true});
  });
  let nextId = 0;
  const pending = new Map();
  const events = [];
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
  });
  const call = (method, params = {}, sessionId) => new Promise((resolve, reject) => {
    const id = ++nextId;
    pending.set(id, {resolve, reject});
    socket.send(JSON.stringify({id, method, params, ...(sessionId ? {sessionId} : {})}));
  });
  const {targetInfos = []} = await call('Target.getTargets');
  const target = targetInfos.find(item => item.type === 'page');
  if (!target) throw new Error('The isolated browser needs an open page tab.');
  const {sessionId} = await call('Target.attachToTarget', {targetId: target.targetId, flatten: true});
  const sessionCall = (method, params = {}) => call(method, params, sessionId);
  return {
    socket,
    target,
    events,
    call: sessionCall,
    async evaluate(expression) {
      const result = await sessionCall('Runtime.evaluate', {
        expression, returnByValue: true, awaitPromise: true,
      });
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
    close() { socket.close(); },
  };
}

export {sleep};
