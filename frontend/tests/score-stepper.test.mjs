import test from 'node:test';
import assert from 'node:assert/strict';
import { nextStepperValue, normalizeScoreInput } from '../src/lib/scoreStepper.ts';

test('score input accepts one decimal digit with either separator', () => {
  assert.equal(normalizeScoreInput('7.3'), '7.3');
  assert.equal(normalizeScoreInput('7,3'), '7.3');
  assert.equal(normalizeScoreInput('10'), '10');
  assert.equal(normalizeScoreInput('10.0'), '10.0');
  assert.equal(normalizeScoreInput('7.'), '7.');
});

test('score input rejects extra precision and out-of-range digits', () => {
  assert.equal(normalizeScoreInput('7.12'), null);
  assert.equal(normalizeScoreInput('0.15'), null);
  assert.equal(normalizeScoreInput('100'), null);
  assert.equal(normalizeScoreInput('10.1'), null);
});

test('score buttons remain half-point increments', () => {
  assert.equal(nextStepperValue(7.3, 1, 0.5, 0, 10), 7.5);
  assert.equal(nextStepperValue(7.3, -1, 0.5, 0, 10), 7);
  assert.equal(nextStepperValue(10, 1, 0.5, 0, 10), 10);
});
