import test from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { mkdtempSync, rmSync, readFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve, sep } from 'node:path';
import { randomBytes, createHash, createHmac } from 'node:crypto';
import { openStore } from '../store.mjs';
import { connectedBrazilianAccountPhone, createGateway } from '../gateway.mjs';
import { createConnection } from '../connection.mjs';

test('sanitized diagnostics persist, expire, remain bounded and distinguish message traces', () => {
  const dir = mkdtempSync(join(tmpdir(), 'dacot-wa-'));
  const key = randomBytes(32), path = join(dir, 'state.sqlite');
  try {
    let store = openStore(path, key);
    const first = 'a'.repeat(16), second = 'b'.repeat(16);
    assert.equal(store.recordOutboundDiagnostic(first, 'submitted', 'pn', 1000), true);
    assert.equal(store.recordOutboundDiagnostic(first, 'error', 'pn', 1001), true);
    assert.equal(store.recordOutboundDiagnostic(second, 'delivery_ack', 'lid', 1002), true);
    assert.equal(store.recordOutboundDiagnostic(first, 'arbitrary', 'pn', 1003), false);
    const diagnosticId = 'same-id', sessionId = 'session';
    const expectedTrace = createHmac('sha256', key).update('outbound-diagnostic').update('\0')
      .update(`${sessionId}\n${diagnosticId}`).digest('hex').slice(0, 16);
    assert.equal(store.outboundDiagnosticTrace({ id: diagnosticId, fromMe: true, remoteJid: 'a@s.whatsapp.net' }, sessionId), expectedTrace);
    // Baileys 6.7.24 emits direct receipt updates with fromMe=false and can
    // normalize the recipient from PN to LID. Both must retain the trace.
    assert.equal(store.outboundDiagnosticTrace({ id: diagnosticId, fromMe: false, remoteJid: 'b@lid' }, sessionId), expectedTrace);
    assert.notEqual(store.outboundDiagnosticTrace({ id: diagnosticId, fromMe: false }, 'other-session'), expectedTrace);
    assert.notEqual(store.outboundDiagnosticTrace({ id: 'different-id', fromMe: false }, sessionId), expectedTrace);
    store.close();
    assert.equal(readFileSync(path).includes(Buffer.from('5511912345678')), false);
    store = openStore(path, key);
    assert.deepEqual(store.recentOutboundDiagnostics(first, 1003).map(row => row.event), ['error', 'submitted']);
    assert.deepEqual(store.recentOutboundDiagnostics(second, 1003).map(row => row.event), ['delivery_ack']);
    for (let index = 0; index < 520; index++) store.recordOutboundDiagnostic(second, 'read', 'pn', 2000 + index);
    assert.equal(store.recentOutboundDiagnostics(null, 2600).length, 1);
    assert.deepEqual(store.recentOutboundDiagnostics(first, 86400000 + 1003), []);
    store.close();
  } finally { removeTestDirectory(dir); }
});

test('signed diagnostic lookup rejects unauthorized and replayed requests', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'dacot-wa-'));
  try {
    const store = openStore(join(dir, 'state.sqlite'), randomBytes(32));
    const secret = 'x'.repeat(32), trace = 'a'.repeat(16);
    store.recordOutboundDiagnostic(trace, 'submitted', 'pn');
    const gateway = createGateway({ secret, adminSecret: 'y'.repeat(32),
      frontendOrigin: 'https://hub.example.test', connection: { state: 'open' }, store });
    const path = `/internal/outbound-diagnostics?trace=${trace}`;
    const id = 'diagnostic-request-id-1234', timestamp = String(Math.floor(Date.now() / 1000));
    const signature = createHmac('sha256', secret).update(`GET\n${path}\n${timestamp}\n${id}`).digest('hex');
    const request = { method: 'GET', path, id, timestamp, signature, rawBody: Buffer.alloc(0), authorization: `Bearer ${secret}` };
    assert.equal((await gateway.handle({ ...request, authorization: 'Bearer invalid' })).status, 401);
    assert.equal((await gateway.handle({ ...request, signature: '0'.repeat(64) })).status, 401);
    const result = await gateway.handle(request);
    assert.equal(result.status, 200);
    assert.deepEqual(result.body.events.map(row => row.event), ['submitted']);
    assert.equal((await gateway.handle(request)).status, 409);
    store.close();
  } finally { removeTestDirectory(dir); }
});

function removeTestDirectory(dir) {
  const root = resolve(tmpdir()) + sep;
  const target = resolve(dir);
  if (!target.startsWith(root) || !target.slice(root.length).startsWith('dacot-wa-'))
    throw new Error('Invalid temporary test directory');
  rmSync(target, { recursive: true, force: true });
}

test('encrypted auth persists and idempotency survives restart', () => {
  const dir = mkdtempSync(join(tmpdir(), 'dacot-wa-'));
  try {
    const key = randomBytes(32), path = join(dir, 'state.sqlite');
    let store = openStore(path, key);
    store.setMany({ creds: 'test-sensitive-session-value' });
    assert.equal(store.reserve('request-one', 'payload', '+5511912345678'), 'new');
    store.complete('request-one', 'accepted');
    store.close();
    assert.equal(readFileSync(path).includes(Buffer.from('test-sensitive-session-value')), false);
    store = openStore(path, key);
    assert.equal(store.get('creds'), 'test-sensitive-session-value');
    assert.equal(store.reserve('request-one', 'payload', '+5511912345678'), 'accepted');
    assert.equal(store.reserve('request-one', 'other', '+5511912345678'), 'conflict');
    store.clearAuth();
    assert.equal(store.get('creds'), null);
    assert.equal(store.reserve('request-one', 'payload', '+5511912345678'), 'accepted');
    store.close();
  } finally { removeTestDirectory(dir); }
});

test('encrypted outbound retry cache is recipient and session bound across restart', () => {
  const dir = mkdtempSync(join(tmpdir(), 'dacot-wa-'));
  const key = randomBytes(32), path = join(dir, 'state.sqlite');
  const messageKey = { remoteJid: '5511912345678@s.whatsapp.net', id: 'outbound-message-1', fromMe: true };
  const sessionId = '5511987654321:1@s.whatsapp.net';
  const serialized = JSON.stringify({ conversation: 'retry-sensitive-message' });
  try {
    let store = openStore(path, key);
    store.rememberOutboundMessage(messageKey, sessionId, serialized, 2000, 1000);
    assert.equal(store.getOutboundMessage(messageKey, sessionId, 1500), serialized);
    assert.match(store.outboundMessageTrace(messageKey, sessionId, 1500), /^[a-f0-9]{16}$/);
    assert.equal(store.outboundMessageTrace({ ...messageKey, id: 'unknown' }, sessionId, 1500), null);
    assert.equal(store.getOutboundMessage({ ...messageKey, participant: '5511912345678:3@s.whatsapp.net' }, sessionId, 1500), serialized);
    assert.equal(store.getOutboundMessage({ ...messageKey, id: 'unknown' }, sessionId, 1500), null);
    assert.equal(store.getOutboundMessage({ ...messageKey, remoteJid: '5511988888888@s.whatsapp.net' }, sessionId, 1500), null);
    assert.equal(store.getOutboundMessage(messageKey, '5511987654321:2@s.whatsapp.net', 1500), null);
    assert.equal(store.getOutboundMessage({ ...messageKey, fromMe: false }, sessionId, 1500), null);
    store.close();
    assert.equal(readFileSync(path).includes(Buffer.from('retry-sensitive-message')), false);
    store = openStore(path, key);
    assert.equal(store.getOutboundMessage(messageKey, sessionId, 1500), serialized);
    assert.match(store.outboundMessageTrace(messageKey, sessionId, 1500), /^[a-f0-9]{16}$/);
    assert.equal(store.cleanup(2000), 1);
    assert.equal(store.getOutboundMessage(messageKey, sessionId, 2000), null);
    assert.equal(store.outboundMessageTrace(messageKey, sessionId, 2000), null);
    for (let index = 0; index < 256; index++) {
      store.rememberOutboundMessage({ ...messageKey, id: `bounded-${index}` }, sessionId, serialized, 5000, 3000);
    }
    assert.throws(() => store.rememberOutboundMessage({ ...messageKey, id: 'bounded-overflow' }, sessionId, serialized, 5000, 3000),
      /Outbound retry cache full/);
    assert.equal(store.cleanup(5000), 256);
    store.close();
  } finally { removeTestDirectory(dir); }
});

test('persistent SQLite lease prevents a second sender and expires safely', () => {
  const dir = mkdtempSync(join(tmpdir(), 'dacot-wa-'));
  const path = join(dir, 'state.sqlite'), key = randomBytes(32);
  const first = openStore(path, key), second = openStore(path, key);
  try {
    const owner = '11111111-1111-4111-8111-111111111111';
    const other = '22222222-2222-4222-8222-222222222222';
    assert.equal(first.acquireServiceLease(owner, 1000, 60000), true);
    assert.equal(second.acquireServiceLease(other, 2000, 60000), false);
    assert.equal(first.renewServiceLease(owner, 3000, 60000), true);
    assert.equal(second.acquireServiceLease(other, 63001, 60000), true);
    assert.equal(first.releaseServiceLease(owner), false);
    assert.equal(second.releaseServiceLease(other), true);
  } finally { first.close(); second.close(); removeTestDirectory(dir); }
});

test('connected account identity exposes only a validated Brazilian phone JID', () => {
  assert.equal(connectedBrazilianAccountPhone('5511912345678@s.whatsapp.net'), '+5511912345678');
  assert.equal(connectedBrazilianAccountPhone('5511912345678:23@s.whatsapp.net'), '+5511912345678');
  assert.equal(connectedBrazilianAccountPhone('123456789@lid'), null);
  assert.equal(connectedBrazilianAccountPhone('12025550123@s.whatsapp.net'), null);
  assert.equal(connectedBrazilianAccountPhone('not-a-jid'), null);
  assert.equal(connectedBrazilianAccountPhone(null), null);
});

test('gateway rejects unauthenticated requests and does not resend accepted or indeterminate requests', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'dacot-wa-'));
  try {
    const store = openStore(join(dir, 'state.sqlite'), randomBytes(32));
    let sends = 0;
    const purposes = [];
    const connection = { state: 'open', send: async (_number, _text, _expiresAt, purpose) => { sends++; purposes.push(purpose); } };
    const secret = 'x'.repeat(32);
    const adminSecret = 'y'.repeat(32);
    const pairingSecret = 'z'.repeat(32);
    const gateway = createGateway({ secret, adminSecret, pairingSecret, frontendOrigin: 'https://hub.example.test', connection, store });
    const token = 'a'.repeat(43);
    const request = { method: 'POST', path: '/internal/auth-messages', authorization: `Bearer ${secret}`, id: createHash('sha256').update(token).digest('hex'),
      body: { destination: '+5511912345678', purpose: 'recovery', link: `https://hub.example.test/reset-password?token=${'a'.repeat(43)}` } };
    request.rawBody = Buffer.from(JSON.stringify(request.body));
    request.timestamp = String(Math.floor(Date.now() / 1000));
    request.signature = createHmac('sha256', secret).update(request.timestamp + '.').update(request.rawBody).digest('hex');
    assert.equal((await gateway.handle({ ...request, authorization: 'Bearer wrong' })).status, 401);
    assert.equal((await gateway.handle({ ...request, timestamp: '1000000000' })).status, 401);
    assert.equal((await gateway.handle({ ...request, signature: '0'.repeat(64) })).status, 401);
    assert.equal((await gateway.handle({ ...request, id: 'another-id' })).status, 400);
    assert.equal((await gateway.handle({ method: 'GET', path: '/internal/pairing', authorization: `Bearer ${secret}` })).status, 401);
    assert.equal((await gateway.handle({ method: 'GET', path: '/internal/status', authorization: `Bearer ${adminSecret}` })).status, 200);
    assert.equal((await gateway.handle(request)).status, 202);
    assert.equal((await gateway.handle(request)).status, 202);
    assert.equal(sends, 1);
    const confirmationToken = 'c'.repeat(43);
    const confirmation = { ...request, id: createHash('sha256').update(confirmationToken).digest('hex'),
      body: { destination: '+5511912345678', purpose: 'contact_confirmation',
        link: `https://hub.example.test/confirm-owner-whatsapp?token=${confirmationToken}` } };
    confirmation.rawBody = Buffer.from(JSON.stringify(confirmation.body));
    confirmation.signature = createHmac('sha256', secret).update(confirmation.timestamp + '.').update(confirmation.rawBody).digest('hex');
    assert.equal((await gateway.handle(confirmation)).status, 202);
    assert.equal(sends, 2);
    assert.deepEqual(purposes, ['recovery', 'contact_confirmation']);
    connection.send = async () => { sends++; throw new Error('test'); };
    const secondToken = 'b'.repeat(43);
    const second = { ...request, id: createHash('sha256').update(secondToken).digest('hex'), body: { ...request.body, link: `https://hub.example.test/reset-password?token=${secondToken}` } };
    second.rawBody = Buffer.from(JSON.stringify(second.body));
    second.signature = createHmac('sha256', secret).update(second.timestamp + '.').update(second.rawBody).digest('hex');
    assert.equal((await gateway.handle(second)).status, 503);
    assert.equal((await gateway.handle(second)).status, 409);
    assert.equal(sends, 3);
    connection.state = 'disconnected';
    assert.equal((await gateway.handle({ ...request })).status, 503);
    store.close();
  } finally { removeTestDirectory(dir); }
});

test('integration status is authenticated, replay-safe, and exposes only sanitized state', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'dacot-wa-'));
  try {
    const store = openStore(join(dir, 'state.sqlite'), randomBytes(32));
    const secret = 'x'.repeat(32), adminSecret = 'y'.repeat(32), pairingSecret = 'z'.repeat(32);
    const connection = { state: 'open', accountId: () => '5511912345678:4@s.whatsapp.net' };
    const gateway = createGateway({ secret, adminSecret, pairingSecret, pairingEnabled: false,
      frontendOrigin: 'https://hub.example.test', connection, store });
    const request = (id) => {
      const timestamp = String(Math.floor(Date.now() / 1000));
      const signed = `GET\n/internal/integration-status\n${timestamp}\n${id}`;
      return { method: 'GET', path: '/internal/integration-status', authorization: `Bearer ${secret}`,
        id, rawBody: Buffer.alloc(0), timestamp,
        signature: createHmac('sha256', secret).update(signed).digest('hex') };
    };
    const first = request('integration-status-request-one');
    assert.equal((await gateway.handle({ ...first, authorization: `Bearer ${adminSecret}` })).status, 401);
    assert.equal((await gateway.handle({ ...first, signature: '0'.repeat(64) })).status, 401);
    assert.equal((await gateway.handle({ ...first, method: 'POST' })).status, 400);
    assert.deepEqual(await gateway.handle(first), {
      status: 200,
      body: {
        connection_state: 'open',
        pairing_self_service_enabled: false,
        account_switch_available: false,
        connected_account_phone: '+5511912345678',
      },
    });
    assert.equal((await gateway.handle(first)).status, 409);
    for (const [index, state] of ['connecting', 'pairing', 'disconnected', 'logged_out', 'error', 'stopped', 'disabled'].entries()) {
      connection.state = state;
      const response = await gateway.handle(request(`integration-status-request-${index + 20}`));
      assert.deepEqual(response.body, {
        connection_state: state,
        pairing_self_service_enabled: false,
        account_switch_available: false,
        connected_account_phone: null,
      });
      assert.equal(Object.keys(response.body).length, 4);
    }
    store.close();
  } finally { removeTestDirectory(dir); }
});

test('pairing-code delegation is opt-in, separately signed, replay-safe, and never needs the admin secret', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'dacot-wa-'));
  try {
    const store = openStore(join(dir, 'state.sqlite'), randomBytes(32));
    const secret = 'x'.repeat(32), adminSecret = 'y'.repeat(32), pairingSecret = 'z'.repeat(32);
    let calls = 0;
    const connection = { state: 'pairing', requestPairingCode: async () => { calls++; return 'ABCD1234'; } };
    const gateway = createGateway({ secret, adminSecret, pairingSecret, pairingEnabled: true,
      frontendOrigin: 'https://hub.example.test', connection, store });
    const body = { destination: '5511912345678' };
    const rawBody = Buffer.from(JSON.stringify(body));
    const timestamp = String(Math.floor(Date.now() / 1000));
    const request = { method: 'POST', path: '/internal/pairing/code', authorization: `Bearer ${pairingSecret}`,
      id: 'pairing-request-one', body, rawBody, timestamp,
      signature: createHmac('sha256', pairingSecret).update(timestamp + '.').update(rawBody).digest('hex') };
    assert.equal((await gateway.handle({ ...request, authorization: `Bearer ${adminSecret}` })).status, 401);
    assert.equal((await gateway.handle({ ...request, signature: '0'.repeat(64) })).status, 401);
    const accepted = await gateway.handle(request);
    assert.deepEqual(accepted, { status: 202, body: { code: 'ABCD1234' } });
    assert.equal((await gateway.handle(request)).status, 409);
    assert.equal(calls, 1);
    const disabled = createGateway({ secret, adminSecret, pairingEnabled: false,
      frontendOrigin: 'https://hub.example.test', connection, store });
    assert.equal((await disabled.handle(request)).status, 404);
    store.close();
  } finally { removeTestDirectory(dir); }
});

test('account switch controls require their own HMAC secret, are replay-safe, and expose only candidate state/code', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'dacot-wa-'));
  try {
    const store = openStore(join(dir, 'state.sqlite'), randomBytes(32));
    const secret = 'x'.repeat(32), adminSecret = 'y'.repeat(32), pairingSecret = 'z'.repeat(32), switchSecret = 'w'.repeat(32);
    const calls = [];
    const controller = {
      available: () => true,
      prepare: ({ operationId, requestedPhone }) => { calls.push(['prepare', operationId, requestedPhone]); return { state: 'connecting', expiresAt: 12345 }; },
      status: () => ({ state: 'ready', expiresAt: 12345 }),
      requestPairingCode: async () => 'ABCD1234', cancel: () => true, promote: () => ({ status: 'promoted' }),
    };
    const gateway = createGateway({ secret, adminSecret, pairingSecret, switchSecret, switchController: controller,
      frontendOrigin: 'https://hub.example.test', connection: { state: 'open' }, store });
    const operationId = 'a'.repeat(48);
    const request = (action, id, body = {}) => {
      const path = `/internal/account-switch/${operationId}/${action}`;
      const method = action === 'status' ? 'GET' : 'POST';
      const rawBody = method === 'GET' ? Buffer.alloc(0) : Buffer.from(JSON.stringify(body));
      const timestamp = String(Math.floor(Date.now() / 1000));
      const digest = createHash('sha256').update(rawBody).digest('hex');
      const signed = `${method}\n${path}\n${timestamp}\n${id}\n${digest}`;
      return { method, path, id, body: method === 'GET' ? null : body, rawBody, timestamp,
        authorization: `Bearer ${switchSecret}`, signature: createHmac('sha256', switchSecret).update(signed).digest('hex') };
    };
    const prepared = request('prepare', 'switch-request-one-1234', { phone: '+5511912345678' });
    assert.equal((await gateway.handle({ ...prepared, authorization: `Bearer ${secret}` })).status, 401);
    assert.equal((await gateway.handle({ ...prepared, signature: '0'.repeat(64) })).status, 401);
    assert.deepEqual(await gateway.handle(prepared), { status: 202, body: { state: 'connecting', expires_at: 12345 } });
    assert.equal((await gateway.handle(prepared)).status, 409);
    assert.deepEqual(calls, [['prepare', operationId, '+5511912345678']]);
    const status = await gateway.handle(request('status', 'switch-request-two-1234'));
    assert.deepEqual(status, { status: 200, body: { state: 'ready', expires_at: 12345 } });
    const code = await gateway.handle(request('code', 'switch-request-three-12'));
    assert.deepEqual(code, { status: 202, body: { code: 'ABCD1234', state: 'ready', expires_at: 12345 } });
    const promote = await gateway.handle(request('promote', 'switch-request-four-123', { confirm: true }));
    assert.deepEqual(promote, { status: 200, body: { state: 'promoted' } });
    store.close();
  } finally { removeTestDirectory(dir); }
});

test('storage failure stops the connection without reconnecting', () => {
  const events = new EventEmitter(), scheduled = [];
  const socket = { ev: events, end() { events.emit('connection.update', { connection: 'close' }); } };
  const connection = createConnection({ makeSocket: () => socket,
    auth: { state: {}, saveCreds() { throw new Error('synthetic'); } }, logger: {}, loggedOutCode: 401,
    schedule: fn => scheduled.push(fn) });
  events.emit('creds.update');
  assert.equal(connection.state, 'error');
  assert.equal(scheduled.length, 0);
});

test('Baileys retry callback returns only the original cached transaction and does not resend it', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'dacot-wa-'));
  const store = openStore(join(dir, 'state.sqlite'), randomBytes(32));
  const events = new EventEmitter();
  const sessionId = '5511987654321:1@s.whatsapp.net';
  const messageKey = { remoteJid: '5511912345678@s.whatsapp.net', id: 'outbound-message-2', fromMe: true };
  let socketConfig, sends = 0, connection;
  const outboundEvents = [];
  const socket = {
    ev: events, user: { id: sessionId }, end() {},
    async sendMessage(remoteJid, { text }) {
      sends++;
      return { key: { ...messageKey, remoteJid }, message: { conversation: text } };
    },
  };
  try {
    connection = createConnection({
      makeSocket: config => { socketConfig = config; return socket; },
      auth: { state: { creds: { me: { id: sessionId } } }, saveCreds() {}, reset() {} }, logger: {}, loggedOutCode: 401,
      getMessage: async key => {
        const serialized = store.getOutboundMessage(key, connection.accountId());
        return serialized === null ? undefined : JSON.parse(serialized);
      },
      retainMessage: async (key, activeSessionId, message, expiresAt) =>
        store.rememberOutboundMessage(key, activeSessionId, JSON.stringify(message), expiresAt),
      onOutboundEvent: event => outboundEvents.push(event),
    });
    events.emit('connection.update', { connection: 'open' });
    await connection.send('+5511912345678', 'transactional retry body', Date.now() + 60000);
    assert.equal(sends, 1);
    assert.equal(socketConfig.maxMsgRetryCount, 3);
    assert.deepEqual(await socketConfig.getMessage(messageKey), { conversation: 'transactional retry body' });
    assert.equal(await socketConfig.getMessage({ ...messageKey, remoteJid: '5511988888888@s.whatsapp.net' }), undefined);
    // In 6.7.24 an own-device retry may put the original chat in remoteJid
    // and the requesting own device in participant.
    assert.equal(await socketConfig.getMessage({ ...messageKey, participant: sessionId }), undefined);
    // Direct receipt keys in Baileys 6.7.24 can be marked fromMe=false.
    events.emit('messages.update', [{ key: { ...messageKey, fromMe: false, remoteJid: '5511912345678@lid' }, update: { status: 2 } }]);
    assert.deepEqual(outboundEvents.map(({ kind, status }) => [kind, status]), [
      ['submitted', undefined], ['retry_requested', undefined], ['retry_served', undefined],
      ['retry_requested', undefined], ['retry_unavailable', undefined],
      ['retry_requested', undefined], ['retry_unavailable', undefined], ['status', 2],
    ]);
    assert.equal(outboundEvents[5].details.retryScope, 'own_account');
    assert.equal(outboundEvents[3].details.retryScope, 'unknown');
    assert.equal(sends, 1, 'retrieving a retry must not initiate another confirmation request');
  } finally { connection?.stop(); store.close(); removeTestDirectory(dir); }
});

test('own-copy observations preserve the Baileys payload and stay with their overlapping sends', async () => {
  const events = new EventEmitter();
  const submissions = new Map();
  const observed = [];
  const ownNumber = '5511987654321';
  const otherNumber = '5511912345678';
  const ownBase = `${ownNumber}@s.whatsapp.net`;
  const ownDevice = `${ownNumber}:3@s.whatsapp.net`;
  let socketConfig;
  const socket = {
    ev: events, user: { id: ownDevice }, end() {},
    async sendMessage(remoteJid, { text }) {
      await new Promise(resolve => submissions.set(remoteJid, resolve));
      const message = { conversation: text };
      const copy = { deviceSentMessage: { destinationJid: remoteJid, message } };
      const candidates = remoteJid === ownBase ? [ownBase, ownDevice, ownDevice] : [ownBase, ownDevice, '123456789:2@lid', 'unrecognized'];
      assert.equal(socketConfig.patchMessageBeforeSending(copy, candidates), copy);
      assert.equal(socketConfig.patchMessageBeforeSending(message, [remoteJid]), message);
      return { key: { id: remoteJid === ownBase ? 'self-message' : 'other-message', remoteJid }, message };
    },
  };
  const connection = createConnection({
    makeSocket: config => { socketConfig = config; return socket; },
    auth: { state: { creds: { me: { id: ownDevice } } }, saveCreds() {} }, logger: {}, loggedOutCode: 401,
    onOutboundEvent: ({ kind, key, details }) => { if (kind === 'submitted') observed.push([key.id, details]); },
  });
  try {
    events.emit('connection.update', { connection: 'open' });
    const self = connection.send(`+${ownNumber}`, 'self text', Date.now() + 60000, 'contact_confirmation');
    const other = connection.send(`+${otherNumber}`, 'other text', Date.now() + 60000, 'recovery');
    submissions.get(`${otherNumber}@s.whatsapp.net`)();
    await other;
    submissions.get(ownBase)();
    await self;
    assert.deepEqual(observed.map(([id, { purpose, destinationScope, copies }]) => [id, purpose, destinationScope, copies]), [
      ['other-message', 'recovery', 'other_account', { total: 4, distinct: 4, pn: 2, lid: 1, unknown: 1, base: true }],
      ['self-message', 'contact_confirmation', 'own_account', { total: 3, distinct: 2, pn: 3, lid: 0, unknown: 0, base: true }],
    ]);
  } finally { connection.stop(); }
});

test('own-device inspection is aggregate-only, refreshes once, and never sends a message', async () => {
  const events = new EventEmitter(), calls = [];
  const sessionId = '5511987654321:2@s.whatsapp.net';
  let sends = 0, saves = 0;
  const socket = {
    ev: events, user: { id: sessionId }, end() {},
    async sendMessage() { sends++; },
    async getUSyncDevices(jids, useCache, ignoreZeroDevices) {
      calls.push([jids, useCache, ignoreZeroDevices]);
      return useCache
        ? [{ user: '5511987654321', device: 3 }, { user: 'opaque', device: 2 }]
        : [{ user: '5511987654321', device: 3 }, { user: 'opaque', device: 2 }, { user: 'other', device: 1 }];
    },
  };
  const connection = createConnection({ makeSocket: () => socket,
    auth: { state: { creds: { me: { id: sessionId } } }, saveCreds() { saves++; }, reset() {} }, logger: {}, loggedOutCode: 401 });
  events.emit('connection.update', { connection: 'open' });
  const result = await connection.inspectOwnDevices();
  assert.deepEqual(result, {
    state: 'collected', base_own_copy_for_pn_direct: true,
    cache_probe: { total: 2, pn: 0, lid: 0, unknown: 2 },
    refreshed_probe: { total: 3, pn: 0, lid: 0, unknown: 3 },
    aggregate_changed: true, identity_difference: 'not_collected',
  });
  assert.deepEqual(calls, [[[sessionId], true, true], [[sessionId], false, true]]);
  assert.deepEqual(await connection.inspectOwnDevices(), result, 'only one pair of USync reads is allowed per socket');
  assert.equal(sends, 0);
  assert.equal(saves, 0);
  connection.stop();
});

test('own-device inspection endpoint requires the existing signed internal contract', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'dacot-wa-'));
  try {
    const store = openStore(join(dir, 'state.sqlite'), randomBytes(32));
    const secret = 'x'.repeat(32), path = '/internal/own-device-sync-diagnostics';
    let calls = 0;
    const gateway = createGateway({ secret, adminSecret: 'y'.repeat(32), frontendOrigin: 'https://hub.example.test',
      connection: { state: 'open', async inspectOwnDevices() { calls++; return { state: 'collected', base_own_copy_for_pn_direct: true,
        cache_probe: { total: 1, pn: 1, lid: 0, unknown: 0 }, refreshed_probe: { total: 1, pn: 1, lid: 0, unknown: 0 },
        aggregate_changed: false, identity_difference: 'not_collected' }; } }, store });
    const id = 'own-device-diagnostic-request', timestamp = String(Math.floor(Date.now() / 1000));
    const signature = createHmac('sha256', secret).update(`GET\n${path}\n${timestamp}\n${id}`).digest('hex');
    const request = { method: 'GET', path, id, timestamp, signature, rawBody: Buffer.alloc(0), authorization: `Bearer ${secret}` };
    assert.equal((await gateway.handle({ ...request, authorization: 'Bearer invalid' })).status, 401);
    assert.deepEqual(await gateway.handle(request), { status: 200, body: { state: 'collected', base_own_copy_for_pn_direct: true,
      cache_probe: { total: 1, pn: 1, lid: 0, unknown: 0 }, refreshed_probe: { total: 1, pn: 1, lid: 0, unknown: 0 },
      aggregate_changed: false, identity_difference: 'not_collected' } });
    assert.equal(calls, 1);
    assert.equal((await gateway.handle(request)).status, 409);
    store.close();
  } finally { removeTestDirectory(dir); }
});

test('a retry-cache storage failure leaves the auth-message request indeterminate', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'dacot-wa-'));
  try {
    const store = openStore(join(dir, 'state.sqlite'), randomBytes(32));
    const secret = 'x'.repeat(32), adminSecret = 'y'.repeat(32);
    let sends = 0;
    const connection = { state: 'open', async send() { sends++; throw new Error('retry cache unavailable'); } };
    const gateway = createGateway({ secret, adminSecret, frontendOrigin: 'https://hub.example.test', connection, store });
    const token = 'd'.repeat(43), body = {
      destination: '+5511912345678', purpose: 'contact_confirmation',
      link: `https://hub.example.test/confirm-owner-whatsapp?token=${token}`,
    };
    const rawBody = Buffer.from(JSON.stringify(body)), timestamp = String(Math.floor(Date.now() / 1000));
    const request = {
      method: 'POST', path: '/internal/auth-messages', authorization: `Bearer ${secret}`,
      id: createHash('sha256').update(token).digest('hex'), body, rawBody, timestamp,
      signature: createHmac('sha256', secret).update(timestamp + '.').update(rawBody).digest('hex'),
    };
    assert.deepEqual(await gateway.handle(request), { status: 503, body: { state: 'indeterminate' } });
    assert.equal((await gateway.handle(request)).status, 409);
    assert.equal(sends, 1);
    store.close();
  } finally { removeTestDirectory(dir); }
});

test('retention preserves auth and replay records beyond all valid link lifetimes', () => {
  const dir = mkdtempSync(join(tmpdir(), 'dacot-wa-'));
  const store = openStore(join(dir, 'state.sqlite'), randomBytes(32));
  try {
    store.setMany({ creds: 'synthetic-session' });
    store.reserve('old-request', 'payload', '+5511912345678');
    store.complete('old-request', 'indeterminate');
    assert.equal(store.cleanup(Date.now() + 34 * 86400000), 0);
    assert.equal(store.reserve('old-request', 'payload', '+5511912345678'), 'indeterminate');
    assert.equal(store.cleanup(Date.now() + 36 * 86400000), 1);
    assert.equal(store.get('creds'), 'synthetic-session');
  } finally { store.close(); removeTestDirectory(dir); }
});

test('connection enters pairing, opens, reconnects, and stops on logout', async () => {
  const sockets = [], scheduled = [];
  const makeSocket = () => { const ev = new EventEmitter(); const socket = { ev, end() {}, sendMessage: async () => {} }; sockets.push(socket); return socket; };
  let resets = 0, saves = 0;
  const connection = createConnection({ makeSocket, auth: { state: {}, saveCreds() { saves++; }, reset() { resets++; } }, logger: {}, loggedOutCode: 401,
    schedule: (fn) => scheduled.push(fn) });
  sockets[0].ev.emit('connection.update', { qr: 'synthetic-qr' });
  assert.equal(connection.state, 'pairing');
  sockets[0].ev.emit('connection.update', { connection: 'open' });
  assert.equal(connection.state, 'open');
  assert.equal(connection.qr, null);
  sockets[0].ev.emit('connection.update', { connection: 'close' });
  assert.equal(connection.state, 'disconnected');
  scheduled.shift()();
  assert.equal(sockets.length, 2);
  sockets[1].ev.emit('connection.update', { connection: 'open' });
  assert.equal(connection.state, 'open');
  // A delayed close from the replaced socket must not report the healthy
  // replacement as disconnected or schedule a second reconnect.
  sockets[0].ev.emit('connection.update', { connection: 'close' });
  assert.equal(connection.state, 'open');
  assert.equal(scheduled.length, 0);
  sockets[1].ev.emit('connection.update', { connection: 'close', lastDisconnect: { error: { output: { statusCode: 401 } } } });
  assert.equal(connection.state, 'logged_out');
  assert.equal(scheduled.length, 0);
  assert.equal(connection.resetPairing(), true);
  assert.equal(resets, 1);
  assert.equal(sockets.length, 3);
  assert.equal(connection.resetPairing(), false);
  connection.stop();
  sockets[2].ev.emit('creds.update');
  assert.equal(saves, 0, 'a stopped candidate or active connection cannot rewrite cleared credentials');
});

test('reconnection ignores stale socket events and stops after eight retries', () => {
  const sockets = [], scheduled = [];
  const makeSocket = () => {
    const ev = new EventEmitter();
    const socket = { ev, end() {} };
    sockets.push(socket);
    return socket;
  };
  const connection = createConnection({ makeSocket,
    auth: { state: {}, saveCreds() {}, reset() {} }, logger: {}, loggedOutCode: 401,
    schedule: (fn, delay) => scheduled.push({ fn, delay }) });

  sockets[0].ev.emit('connection.update', { connection: 'close' });
  scheduled.shift().fn();
  sockets[0].ev.emit('connection.update', { connection: 'close' });
  assert.equal(scheduled.length, 0, 'a replaced socket cannot trigger another retry');

  for (let attempt = 0; attempt < 7; attempt++) {
    sockets.at(-1).ev.emit('connection.update', { connection: 'close' });
    assert.equal(scheduled.length, 1);
    scheduled.shift().fn();
  }
  sockets.at(-1).ev.emit('connection.update', { connection: 'close' });
  assert.equal(connection.state, 'error');
  assert.equal(scheduled.length, 0, 'retry loop must stop at eight attempts');
  connection.stop();
});
