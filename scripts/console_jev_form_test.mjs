import test from 'node:test';
import assert from 'node:assert/strict';
import {
  emptyJevService, validateJevService, changeJevToken,
  credentialModelSource, changedJevFields, isKeyOnlyChange,
  nonSecretServiceBody, serviceDraft, isDirty,
} from '../router/console/jev-form.js';

test('changing a JEV credential clears model and never requires auto', () => {
  const before = {...emptyJevService(), token_id: 2, model: 'jev-a'};
  const next = changeJevToken(before, 7);
  assert.equal(next.token_id, 7);
  assert.equal(next.model, '');
  const source = credentialModelSource({
    models: [{id: 'jev-b', tokens: [7]}],
    tokens: [{id: 7, ok: true, auto: false}], failures: [],
  });
  assert.equal(source.ok, true);
  assert.deepEqual(source.models.map(item => item.id), ['jev-b']);
});

test('v7 projection fields are validated without token_id or base_url writes', () => {
  const value = {...emptyJevService(), id: 'bad id', token_id: 0,
    input_tokens: 4096, context_tokens: 1024};
  assert.deepEqual(validateJevService(value), [
    'id', 'token_id', 'model', 'window',
  ]);
  assert.deepEqual(changedJevFields(
    {...value, token_id: 2}, {...value, token_id: 3}), ['token_id']);
});

test('a complete draft passes every validation branch', () => {
  const value = {...emptyJevService(), id: 'jev-main', token_id: 12,
    model: 'd1-2b'};
  assert.deepEqual(validateJevService(value), []);
});

test('timeout and state_template have their own errors', () => {
  const base = {...emptyJevService(), id: 'a', token_id: 1, model: 'm'};
  assert.deepEqual(validateJevService({...base, timeout_seconds: 0}), ['timeout']);
  assert.deepEqual(validateJevService({...base, timeout_seconds: 121}), ['timeout']);
  assert.deepEqual(validateJevService({...base, state_template: '{question}'}),
    ['state_template']);
  assert.deepEqual(validateJevService({...base, state_template: '{request} {request}'}),
    ['state_template']);
});

test('window boundaries match the server (input <= context, hard limits)', () => {
  const base = {...emptyJevService(), id: 'a', token_id: 1, model: 'm'};
  assert.deepEqual(validateJevService({...base, input_tokens: 255}), ['window']);
  assert.deepEqual(validateJevService({...base, context_tokens: 511}), ['window']);
  assert.deepEqual(validateJevService({
    ...base, input_tokens: 256, context_tokens: 512}), []);
  assert.deepEqual(validateJevService({
    ...base, input_tokens: 131073, context_tokens: 131073}), ['window']);
});

test('credentialModelSource never returns a partial union as a source', () => {
  const failed = credentialModelSource({
    models: [{id: 'm1', tokens: [3]}],
    tokens: [{id: 3, ok: false}],
    failures: [{token_id: 3, code: 'token_not_found'}],
  });
  assert.equal(failed.ok, false);
  assert.equal(failed.reason, 'failures');
  assert.deepEqual(failed.models, []);
  const unavailable = credentialModelSource({models: [], tokens: [], failures: []});
  assert.equal(unavailable.ok, false);
  assert.equal(unavailable.reason, 'unavailable');
});

test('nonSecretServiceBody drops every non-catalog field', () => {
  const body = nonSecretServiceBody({
    ...emptyJevService(), id: 'x', token_id: 3, model: 'm',
    base_url: 'http://evil.test', key_env: 'SECRET', api_key: 'leak',
  });
  assert.deepEqual(Object.keys(body).sort(), [
    'context_tokens', 'id', 'input_tokens', 'model',
    'state_template', 'timeout_seconds', 'token_id',
  ]);
  assert.equal('base_url' in body, false);
  assert.equal('api_key' in body, false);
});

test('key-only changes are distinguished from graph-synced changes', () => {
  const saved = {...emptyJevService(), id: 'a', token_id: 2, model: 'm'};
  assert.deepEqual(changedJevFields(saved, {...saved, token_id: 3}), ['token_id']);
  assert.equal(isKeyOnlyChange(saved, {...saved, token_id: 3}), true);
  assert.equal(isKeyOnlyChange(saved, {...saved, model: 'm2'}), false);
  assert.equal(isKeyOnlyChange(saved, {...saved}), false);
  assert.deepEqual(changedJevFields(saved, {...saved, model: 'm2', input_tokens: 2048}),
    ['model', 'input_tokens']);
});

test('serviceDraft projects the catalog row and dirty compares only catalog fields', () => {
  const saved = serviceDraft({
    id: 'a', token_id: 2, base_url: 'http://tf.test', model: 'm',
    timeout_seconds: 10, state_template: '{request}',
    input_tokens: 1024, context_tokens: 4096, revision: 'ignored',
  });
  assert.deepEqual(saved, {
    id: 'a', token_id: 2, model: 'm', timeout_seconds: 10,
    state_template: '{request}',
    input_tokens: 1024, context_tokens: 4096,
  });
  assert.equal(isDirty(saved, saved), false);
  assert.equal(isDirty({...saved, model: 'other'}, saved), true);
  assert.equal(isDirty(null, saved), false);
});
