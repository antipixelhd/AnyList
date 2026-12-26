import fs from 'node:fs/promises';
import path from 'node:path';

export function parseWidths(value = '1440x900,390x844') {
  return value.split(',').map(part => {
    const match = /^(\d+)x(\d+)$/.exec(part.trim());
    if (!match) throw new Error(`Invalid viewport ${part}. Use WIDTHxHEIGHT.`);
    return {width: Number(match[1]), height: Number(match[2])};
  });
}

export async function writeJson(file, value) {
  await fs.mkdir(path.dirname(file), {recursive: true});
  await fs.writeFile(file, `${JSON.stringify(value, null, 2)}\n`, 'utf8');
}

export function summarize(results) {
  const checks = results.flatMap(result => result.checks || []);
  const failures = checks.filter(check => check.status === 'failed');
  const skipped = checks.filter(check => check.status === 'skipped');
  return {
    status: failures.length ? 'failed' : 'passed',
    cases: results.length,
    checks: checks.length,
    failures: failures.length,
    skipped: skipped.length,
  };
}
