import assert from 'node:assert/strict';
import {execFile} from 'node:child_process';
import {mkdtemp, readFile, rm} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import path from 'node:path';
import {promisify} from 'node:util';
import {fileURLToPath} from 'node:url';

const run = promisify(execFile);
const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const folder = await mkdtemp(path.join(tmpdir(), 'anylist-frontend-verification-'));
const output = path.join(folder, 'plan.json');
try {
  const {stdout} = await run(process.execPath, [
    path.join(root, 'scripts', 'verify_frontend.mjs'), '--dry-run', '--family', 'browse', '--output', output,
  ], {cwd: root});
  const plan = JSON.parse(await readFile(output, 'utf8'));
  assert.match(stdout, /anylist-frontend-verification/);
  assert.equal(plan.mode, 'dry-run');
  assert.equal(plan.summary.status, 'planned');
  assert.equal(plan.summary.cases, 2);
  assert.deepEqual(plan.routes, [{route: '/browse', family: 'browse'}]);
  console.log('Frontend verification dry-run self-test passed.');
} finally {
  await rm(folder, {recursive: true, force: true});
}
