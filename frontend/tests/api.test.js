import test from 'node:test';
import assert from 'node:assert/strict';
import { ApiError, createApiClient } from '../src/api.js';

const response = (value, status = 200) => new Response(JSON.stringify(value), { status });
const tickets = [{ request_id: 'PHL-1' }, { request_id: 'PHL-2' }, { request_id: 'PHL-3' }];
const prediction = (ticket) => ({ request_id: ticket.request_id, delay_probability: 0.6, risk_band: 'Elevated' });

test('batch validation isolates rejected tickets and retries only valid records', async () => {
  const requests = [];
  const api = createApiClient({ fetchImpl: async (_, options) => {
    const payload = JSON.parse(options.body);
    requests.push(payload);
    return requests.length === 1 ? response({ detail: [
      { loc: ['body', 'tickets', 0, 'agency_responsible'], msg: 'Unsupported department' },
      { loc: ['body', 'tickets', 2, 'zipcode'], msg: 'Unsupported ZIP' },
    ] }, 422) : response({ predictions: payload.tickets.map(prediction) });
  } });
  const result = await api.scoreTickets(tickets);
  assert.deepEqual(requests[1].tickets, [tickets[1]]);
  assert.equal(requests[1].include_explanation, false);
  assert.equal(result.predictions.get('PHL-2').delay_probability, 0.6);
  assert.match(result.errors.get('PHL-1'), /Department/);
  assert.match(result.errors.get('PHL-3'), /ZIP/);
});

test('batch errors with no valid row index stop instead of looping or dropping tickets', async () => {
  let calls = 0;
  const api = createApiClient({ fetchImpl: async () => {
    calls++;
    return response({ detail: [{ loc: ['body'], msg: 'Invalid batch' }] }, 422);
  } });
  await assert.rejects(api.scoreTickets(tickets), (error) => error instanceof ApiError && error.status === 422);
  assert.equal(calls, 1);
});

test('a completely rejected batch returns individual errors without fabricated scores', async () => {
  const api = createApiClient({ fetchImpl: async () => response({ detail: [
    { loc: ['body', 'tickets', 0, 'agency_responsible'], msg: 'Unsupported department' },
  ] }, 422) });
  const result = await api.scoreTickets([tickets[0]]);
  assert.equal(result.predictions.size, 0);
  assert.equal(result.errors.size, 1);
});

test('incomplete predictions are rejected', async () => {
  const api = createApiClient({ fetchImpl: async () => response({ predictions: [] }) });
  await assert.rejects(api.scoreTickets(tickets), /incomplete prediction/);
});

test('large batches are split to respect the server limit', async () => {
  const sizes = [];
  const api = createApiClient({ fetchImpl: async (_, options) => {
    const payload = JSON.parse(options.body);
    sizes.push(payload.tickets.length);
    return response({ predictions: payload.tickets.map(prediction) });
  } });
  const inputs = Array.from({ length: 1001 }, (_, i) => ({ request_id: `PHL-${i}` }));
  const result = await api.scoreTickets(inputs);
  assert.deepEqual(sizes, [1000, 1]);
  assert.equal(result.predictions.size, 1001);
});

test('ticket loading requests only the selected page', async () => {
  const urls = [];
  const api = createApiClient({ fetchImpl: async (url) => {
    urls.push(url);
    return response({ total: 80000, tickets: [{ ticket: tickets[0] }] });
  } });
  const result = await api.getTickets({ page: 3, pageSize: 25, status: 'open' });
  assert.equal(result.total, 80000);
  assert.equal(result.tickets.length, 1);
  assert.match(urls[0], /limit=25&offset=75&status=open$/);
});

test('base URLs and ticket IDs are composed safely', async () => {
  let observed;
  const api = createApiClient({ baseUrl: 'https://api.example/', fetchImpl: async (url) => { observed = url; return response({}); } });
  await api.getRecord('PHL-1/extra');
  assert.equal(observed, 'https://api.example/api/v1/tickets/PHL-1%2Fextra');
});

test('site password is sent on every API request after unlock', async () => {
  let sent;
  const api = createApiClient({ password: 'test-site-password', fetchImpl: async (url, options) => {
    sent = { url, headers: options.headers };
    return response({ access: 'granted' });
  } });
  await api.checkAccess();
  assert.equal(sent.url, '/api/v1/access');
  assert.equal(sent.headers['X-App-Password'], 'test-site-password');
});

test('network errors produce an actionable message', async () => {
  const api = createApiClient({ fetchImpl: async () => { throw new TypeError('Failed to fetch'); } });
  await assert.rejects(api.getTickets(), /backend is running/);
});

const untilAborted = (_, { signal }) => new Promise((resolve, reject) => {
  const rejectAbort = () => reject(new DOMException('Aborted', 'AbortError'));
  if (signal.aborted) rejectAbort();
  else signal.addEventListener('abort', rejectAbort, { once: true });
});

test('timeouts are reported separately from navigation cancellation', async () => {
  const api = createApiClient({ fetchImpl: untilAborted, timeoutMs: 10 });
  await assert.rejects(api.getTickets(), /too long/);
  const controller = new AbortController();
  const pending = api.getTickets({ signal: controller.signal });
  controller.abort();
  await assert.rejects(pending, (error) => error.name === 'AbortError');
});

test('askPolicy sends the question with ticket context and validates the answer shape', async () => {
  let sent;
  const answer = { status: 'answered', answer: 'Text. [1]', closest_sources: [],
    citations: [{ number: 1, source: { url: 'https://www.phila.gov/x/' } }] };
  const api = createApiClient({ fetchImpl: async (url, options) => { sent = { url, body: JSON.parse(options.body) }; return response(answer); } });
  const result = await api.askPolicy({ question: '  How long?  ', ticket: { id: 'PHL-9', category: 'Abandoned Vehicle', dept: 'Police Department' } });
  assert.equal(sent.url, '/api/v1/policy/answer');
  assert.deepEqual(sent.body, { question: 'How long?', request_id: 'PHL-9', service_name: 'Abandoned Vehicle', agency_responsible: 'Police Department' });
  assert.equal(result.status, 'answered');
});

test('askPolicy rejects malformed policy responses', async () => {
  const api = createApiClient({ fetchImpl: async () => response({ status: 'made_up', citations: [], closest_sources: [] }) });
  await assert.rejects(api.askPolicy({ question: 'status?' }), (error) => error instanceof ApiError && /incomplete/.test(error.message));
});
