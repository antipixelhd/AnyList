import test from 'node:test';
import assert from 'node:assert/strict';
import { formatScoreInput, nextStepperValue, normalizeScoreInput, truncateScoreValue } from '../src/lib/scoreStepper.ts';

test('score input accepts one decimal digit with either separator', () => {
  assert.equal(normalizeScoreInput('7.3'), '7.3');
  assert.equal(normalizeScoreInput('7,3'), '7.3');
  assert.equal(normalizeScoreInput('10'), '10');
  assert.equal(normalizeScoreInput('10.0'), '10');
  assert.equal(normalizeScoreInput('7.'), '7');
  assert.equal(normalizeScoreInput('0.1'), '0.1');
  assert.equal(normalizeScoreInput('0,1'), '0.1');
});

test('score input truncates extra decimals beyond X.Y and clamps range', () => {
  assert.equal(truncateScoreValue('7.12'), 7.1);
  assert.equal(truncateScoreValue('7,399'), 7.3);
  assert.equal(truncateScoreValue('0.15'), 0.1);
  assert.equal(truncateScoreValue('0.05'), 0);
  assert.equal(truncateScoreValue('100'), 10);
  assert.equal(truncateScoreValue('10.9'), 10);
  assert.equal(formatScoreInput(truncateScoreValue('7,399')), '7.3');
});

test('score buttons remain half-point increments', () => {
  assert.equal(nextStepperValue(7.3, 1, 0.5, 0, 10), 7.5);
  assert.equal(nextStepperValue(7.3, -1, 0.5, 0, 10), 7);
  assert.equal(nextStepperValue(10, 1, 0.5, 0, 10), 10);
});
