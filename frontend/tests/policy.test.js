import test from 'node:test';
import assert from 'node:assert/strict';
import { citationParts, policyStatusLabels, suggestedQuestions } from '../src/policy.js';

test('suggested questions lead with the ticket category and always include general questions', () => {
  const questions = suggestedQuestions('Abandoned Vehicle');
  assert.match(questions[0], /abandoned vehicle/i);
  assert.equal(questions.length, 3);
  assert.equal(suggestedQuestions('Unknown Category').length, 2);
});

test('citationParts splits answer text and citation markers', () => {
  assert.deepEqual(citationParts('One fact. [1] Two. [2]'), [
    { text: 'One fact. ' }, { cite: 1 }, { text: ' Two. ' }, { cite: 2 },
  ]);
  assert.deepEqual(citationParts(''), []);
});

test('every backend status has a label', () => {
  for (const status of ['answered', 'not_found', 'unsupported', 'out_of_scope']) assert.ok(policyStatusLabels[status]);
});
