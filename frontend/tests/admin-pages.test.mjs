import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import path from 'node:path';
import {fileURLToPath} from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

test('user management page exposes searchable permission controls without rendering API keys', async () => {
  const source = await readFile(path.join(root, 'src/pages/admin/users.astro'), 'utf8');
  assert.match(source, /id="user-search"/);
  assert.match(source, /data-permission="admin"/);
  assert.match(source, /data-permission="games"/);
  assert.match(source, /data-permission-add-trigger/);
  assert.match(source, /permission-empty/);
  assert.match(source, /\/admin\/users\/\$\{id\}\/games-access/);
  assert.doesNotMatch(source, /item\.api_key/);
});

test('health dashboard points at the canonical machine-readable admin report', async () => {
  const source = await readFile(path.join(root, 'src/pages/admin/health.astro'), 'utf8');
  assert.match(source, /data-health-endpoint="\/api\/proxy\/admin\/health"/);
  assert.match(source, /id="health-status-label"/);
  assert.match(source, /id="health-check-list"/);
});
