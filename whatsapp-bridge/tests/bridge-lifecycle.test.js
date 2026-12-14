'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const { createBridge, DisconnectReason } = require('../index');

function createMockSocket(options = {}) {
    const ev = new EventEmitter();
    const endMode = options.endMode || 'void'; // 'void' mimics real Baileys sock.end()
    const groups = options.groups || {
        '120363426881135941@g.us': {
            id: '120363426881135941@g.us',
            subject: 'Crm Testing',
            participants: [{ id: '919999999999@s.whatsapp.net' }]
        }
    };

    const sock = {
        ev,
        endCalledCount: 0,
        end: () => {
            sock.endCalledCount += 1;
            if (endMode === 'promise') {
                return Promise.resolve();
            }
            if (endMode === 'reject') {
                return Promise.reject(new Error('socket end failed'));
            }
            if (endMode === 'throw') {
                throw new Error('sync end error');
            }
            // Baileys 6.7.22 returns undefined (void)
            return undefined;
        },
        groupFetchAllParticipating: async () => groups,
        sendMessage: async () => ({ key: { id: 'mock-msg-id' } }),
        sendPresenceUpdate: async () => {},
        onWhatsApp: async () => [{ exists: true }]
    };
    return sock;
}

function boomError(statusCode, message) {
    const err = new Error(message);
    err.output = { statusCode };
    return err;
}

function makeTempWorkspace(t) {
    const rootDir = fs.mkdtempSync(path.join(os.tmpdir(), 'wa-bridge-test-'));
    const authDir = path.join(rootDir, 'auth_info');
    fs.mkdirSync(authDir, { recursive: true });
    t.after(() => {
        fs.rmSync(rootDir, { recursive: true, force: true });
    });
    return {
        rootDir,
        authDir,
        lidMapPath: path.join(rootDir, 'lid_map.json'),
        processedIdsPath: path.join(rootDir, 'processed_ids.json')
    };
}

async function createTestHarness(t, opts = {}) {
    const dirs = makeTempWorkspace(t);
    const createdSockets = [];
    const socketConfigs = [];
    const logs = [];
    const qrRendered = [];

    let credsState = opts.creds ? JSON.parse(JSON.stringify(opts.creds)) : { registered: false };
    const saveCredsCalls = [];

    if (opts.writeCredsFile && credsState) {
        fs.writeFileSync(path.join(dirs.authDir, 'creds.json'), JSON.stringify(credsState), 'utf8');
    }
    if (opts.extraAuthFiles) {
        for (const [name, content] of Object.entries(opts.extraAuthFiles)) {
            fs.writeFileSync(path.join(dirs.authDir, name), content, 'utf8');
        }
    }

    const bridge = createBridge({
        port: 0,
        authDir: dirs.authDir,
        lidMapPath: dirs.lidMapPath,
        processedIdsPath: dirs.processedIdsPath,
        quietLogs: true,
        onLog: (entry) => logs.push(entry),
        qrFirstTimeoutMs: opts.qrFirstTimeoutMs || 60000,
        qrSubsequentTimeoutMs: opts.qrSubsequentTimeoutMs || 20000,
        restartRequiredDelayMs: opts.restartRequiredDelayMs !== undefined ? opts.restartRequiredDelayMs : 15,
        reconnectDelayFn: opts.reconnectDelayFn || (() => 20),
        signalBackoffFn: opts.signalBackoffFn || (() => 20),
        qrcode: {
            generate: (qr) => qrRendered.push(qr)
        },
        fetchLatestBaileysVersion: opts.fetchLatestBaileysVersion || (async () => ({ version: [2, 3000, 1015901307], isLatest: true })),
        makeCacheableSignalKeyStore: (keys) => keys,
        useMultiFileAuthState: opts.useMultiFileAuthState || (async (folder) => {
            const credsFile = path.join(folder, 'creds.json');
            if (fs.existsSync(credsFile)) {
                credsState = JSON.parse(fs.readFileSync(credsFile, 'utf8'));
            }
            return {
                state: {
                    creds: credsState,
                    keys: {
                        get: async () => ({}),
                        set: async () => {}
                    }
                },
                saveCreds: async () => {
                    saveCredsCalls.push(Date.now());
                    fs.writeFileSync(credsFile, JSON.stringify(credsState), 'utf8');
                }
            };
        }),
        makeWASocket: (cfg) => {
            socketConfigs.push(cfg);
            const idx = createdSockets.length;
            const sock = createMockSocket(
                typeof opts.socketOptions === 'function' ? opts.socketOptions(idx) : (opts.socketOptions || {})
            );
            createdSockets.push(sock);
            return sock;
        }
    });

    await bridge.start({ connect: false });
    const address = bridge.getState();
    assert.ok(address.readinessState.httpRunning);

    const serverUrl = await new Promise((resolve) => {
        const srv = bridge.app.listen(0, () => {
            const { port } = srv.address();
            t.after(() => new Promise((res) => srv.close(res)));
            resolve(`http://127.0.0.1:${port}`);
        });
    });

    t.after(async () => {
        await bridge.stop();
    });

    async function getJson(route) {
        const res = await fetch(`${serverUrl}${route}`);
        return { statusCode: res.status, body: await res.json() };
    }

    return {
        bridge,
        dirs,
        createdSockets,
        socketConfigs,
        logs,
        qrRendered,
        saveCredsCalls,
        getCredsState: () => credsState,
        setCredsState: (next) => {
            Object.assign(credsState, next);
        },
        getJson,
        serverUrl
    };
}

const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

test('1. QR generation does not mean authenticated and removes deprecated printQRInTerminal', async (t) => {
    const h = await createTestHarness(t);
    const sock = await h.bridge.connectToWhatsApp('test');

    assert.equal(h.socketConfigs[0].printQRInTerminal, undefined);

    const secretQrPayload = '2@SECRET_QR_TOKEN_NEVER_LOG_OR_EXPOSE';
    sock.ev.emit('connection.update', { qr: secretQrPayload });
    await delay(10);

    const { statusCode, body } = await h.getJson('/status');
    assert.equal(statusCode, 200);
    assert.equal(body.status, 'disconnected');
    assert.equal(body.authenticated, false);
    assert.equal(body.credentials_loaded, false);
    assert.equal(body.fresh_qr_linked, false);
    assert.equal(body.pairing_completed, false);
    assert.equal(body.qr_pending, true);
    assert.equal(body.qr_expired, false);
    assert.equal(body.qr_state, 'pending');
    assert.equal(body.qr_generation, 1);
    assert.equal(body.socket_connected, false);
    assert.equal(body.groups_loaded, false);
    assert.equal(body.session_ready, false);
    assert.equal(body.bridge_ready, false);

    assert.deepEqual(h.qrRendered, [secretQrPayload]);
    assert.equal(JSON.stringify(body).includes(secretQrPayload), false);
    assert.equal(JSON.stringify(h.logs).includes(secretQrPayload), false);
});

test('2. QR expiry (408 QR refs attempts ended) does not create multiple sockets', async (t) => {
    const h = await createTestHarness(t, { qrFirstTimeoutMs: 40, qrSubsequentTimeoutMs: 25 });
    const sock = await h.bridge.connectToWhatsApp('test');

    sock.ev.emit('connection.update', { qr: 'qr-ref-1' });
    await delay(10);
    sock.ev.emit('connection.update', { qr: 'qr-ref-2' });
    await delay(10);

    // Baileys emits 408 when all QR refs are exhausted
    sock.ev.emit('connection.update', {
        connection: 'close',
        lastDisconnect: { error: boomError(DisconnectReason.timedOut, 'QR refs attempts ended') }
    });
    await delay(80);

    assert.equal(h.createdSockets.length, 1);
    const { body } = await h.getJson('/status');
    assert.equal(body.qr_pending, false);
    assert.equal(body.qr_expired, true);
    assert.equal(body.qr_state, 'expired');
    assert.equal(body.reconnecting, false);
    assert.equal(body.fresh_qr_linked, false);
    assert.equal(body.authenticated, false);
    assert.equal(body.bridge_ready, false);

    assert.ok(h.logs.some((l) => l.event === 'QR_REPLACED'));
    assert.ok(h.logs.some((l) => l.event === 'QR_EXPIRED'));
});

test('3. Successful pairing changes the correct state', async (t) => {
    const h = await createTestHarness(t);
    const sock1 = await h.bridge.connectToWhatsApp('test');

    sock1.ev.emit('connection.update', { qr: 'qr-to-scan' });
    await delay(10);

    // Simulate Baileys pair-success: updates creds + emits isNewLogin: true, then 515 restartRequired
    h.setCredsState({ me: { id: '919876543210@s.whatsapp.net', name: 'CRM Bot' }, registered: true });
    sock1.ev.emit('creds.update', h.getCredsState());
    sock1.ev.emit('connection.update', { isNewLogin: true, qr: undefined });
    await delay(10);

    let res = await h.getJson('/status');
    assert.equal(res.body.pairing_completed, true);
    assert.equal(res.body.qr_pending, false);
    assert.equal(res.body.qr_state, 'paired');
    assert.equal(res.body.fresh_qr_linked, true);
    assert.equal(res.body.authenticated, true);
    assert.equal(res.body.socket_connected, false);
    assert.equal(res.body.bridge_ready, false);

    // Baileys restarts stream with 515 after pairing
    sock1.ev.emit('connection.update', {
        connection: 'close',
        lastDisconnect: { error: boomError(DisconnectReason.restartRequired, 'Stream Errored (restart required)') }
    });
    await delay(40);

    assert.equal(h.createdSockets.length, 2);
    const sock2 = h.createdSockets[1];
    sock2.ev.emit('connection.update', { connection: 'open' });
    await delay(20);

    res = await h.getJson('/status');
    assert.equal(res.body.status, 'connected');
    assert.equal(res.body.credentials_loaded, true);
    assert.equal(res.body.authenticated, true);
    assert.equal(res.body.pairing_completed, true);
    assert.equal(res.body.fresh_qr_linked, true);
    assert.equal(res.body.socket_connected, true);
    assert.equal(res.body.groups_loaded, true);
    assert.equal(res.body.session_ready, true);
    assert.equal(res.body.bridge_ready, true);
    assert.equal(res.body.groupId, '120363426881135941@g.us');
});

test('4. Socket close resets readiness', async (t) => {
    const h = await createTestHarness(t, {
        creds: { me: { id: '919876543210@s.whatsapp.net' }, registered: true },
        writeCredsFile: true,
        reconnectDelayFn: () => 5000
    });

    const sock = await h.bridge.connectToWhatsApp('test');
    sock.ev.emit('connection.update', { connection: 'open' });
    await delay(20);

    let res = await h.getJson('/status');
    assert.equal(res.body.bridge_ready, true);
    assert.equal(res.body.socket_connected, true);
    assert.equal(res.body.groups_loaded, true);
    assert.equal(res.body.session_ready, true);

    sock.ev.emit('connection.update', {
        connection: 'close',
        lastDisconnect: { error: boomError(DisconnectReason.connectionClosed, 'Connection Terminated') }
    });
    await delay(15);

    res = await h.getJson('/status');
    assert.equal(res.body.status, 'disconnected');
    assert.equal(res.body.bridge_ready, false);
    assert.equal(res.body.socket_connected, false);
    assert.equal(res.body.groups_loaded, false);
    assert.equal(res.body.session_ready, false);
    assert.equal(res.body.groupId, null);
    assert.equal(res.body.reconnecting, true);
});

test('5. Duplicate reconnect triggers do not create overlapping sockets', async (t) => {
    let releaseVersionFetch;
    let versionCalls = 0;
    const h = await createTestHarness(t, {
        creds: { me: { id: '919876543210@s.whatsapp.net' }, registered: true },
        writeCredsFile: true,
        fetchLatestBaileysVersion: () => {
            versionCalls += 1;
            if (versionCalls === 1) {
                return new Promise((resolve) => {
                    releaseVersionFetch = () => resolve({ version: [2, 3000, 1015901307], isLatest: true });
                });
            }
            return Promise.resolve({ version: [2, 3000, 1015901307], isLatest: true });
        }
    });

    // Trigger overlapping connectToWhatsApp calls while first is still awaiting fetchLatestBaileysVersion
    const p1 = h.bridge.connectToWhatsApp('trigger-1');
    const p2 = h.bridge.connectToWhatsApp('trigger-2');
    const p3 = h.bridge.connectToWhatsApp('trigger-3');

    await delay(10);
    releaseVersionFetch();
    const [s1, s2, s3] = await Promise.all([p1, p2, p3]);

    assert.equal(h.createdSockets.length, 1);
    assert.strictEqual(s1, s2);
    assert.strictEqual(s2, s3);

    // Also ensure multiple scheduleReconnect calls keep only one timer
    h.bridge.scheduleReconnect(25, 'reason-a');
    h.bridge.scheduleReconnect(25, 'reason-b');
    await delay(60);

    assert.equal(h.createdSockets.length, 2);
});

test('6. badSession does not silently delete authentication files', async (t) => {
    const originalCreds = JSON.stringify({ me: { id: '919876543210@s.whatsapp.net' }, registered: true });
    const h = await createTestHarness(t, {
        creds: JSON.parse(originalCreds),
        writeCredsFile: true,
        extraAuthFiles: {
            'session-919876543210.0.json': '{"session":"data"}',
            'pre-key-1.json': '{"key":"data"}'
        },
        reconnectDelayFn: () => 5000
    });

    const sock = await h.bridge.connectToWhatsApp('test');
    sock.ev.emit('connection.update', {
        connection: 'close',
        lastDisconnect: { error: boomError(DisconnectReason.badSession, 'Stream Errored (unknown)') }
    });
    await delay(20);

    const credsPath = path.join(h.dirs.authDir, 'creds.json');
    assert.equal(fs.existsSync(credsPath), true);
    assert.equal(fs.readFileSync(credsPath, 'utf8'), originalCreds);
    assert.equal(fs.existsSync(path.join(h.dirs.authDir, 'session-919876543210.0.json')), true);
    assert.equal(fs.existsSync(path.join(h.dirs.authDir, 'pre-key-1.json')), true);
    assert.ok(h.logs.some((l) => l.event === 'BAD_SESSION_DETECTED' && l.credentials_preserved === true));
});

test('7. Signal recovery does not automatically destroy credentials', async (t) => {
    const originalCreds = JSON.stringify({ me: { id: '919876543210@s.whatsapp.net' }, registered: true });
    const h = await createTestHarness(t, {
        creds: JSON.parse(originalCreds),
        writeCredsFile: true,
        extraAuthFiles: {
            'session-1.json': '{"s":1}'
        },
        signalBackoffFn: () => 10
    });

    await h.bridge.connectToWhatsApp('test');

    // Exceed MAX_SIGNAL_ATTEMPTS (3) with repeated global Signal errors
    for (let i = 0; i < 5; i++) {
        h.bridge.handleSignalError(null, 'Bad MAC');
        await delay(25);
    }

    const credsPath = path.join(h.dirs.authDir, 'creds.json');
    assert.equal(fs.existsSync(credsPath), true);
    assert.equal(fs.readFileSync(credsPath, 'utf8'), originalCreds);
    assert.equal(fs.existsSync(path.join(h.dirs.authDir, 'session-1.json')), true);

    const state = h.bridge.getState();
    assert.equal(state.readinessState.sessionReady, false);
    assert.equal(state.hasReconnectTimer, false);
    assert.ok(h.logs.some((l) => l.event === 'SIGNAL_RECOVERY_MAX_ATTEMPTS_REACHED' && l.credentials_preserved === true));
});

test('8. Logged-out handling is distinct from transient disconnects', async (t) => {
    const h = await createTestHarness(t, {
        creds: { me: { id: '919876543210@s.whatsapp.net' }, registered: true },
        writeCredsFile: true,
        reconnectDelayFn: () => 25
    });

    // Transient disconnect schedules reconnect
    const sock1 = await h.bridge.connectToWhatsApp('test');
    sock1.ev.emit('connection.update', {
        connection: 'close',
        lastDisconnect: { error: boomError(DisconnectReason.connectionLost, 'Connection was lost') }
    });
    await delay(10);
    let res = await h.getJson('/status');
    assert.equal(res.body.logged_out, false);
    assert.equal(res.body.reconnecting, true);

    await delay(40);
    assert.equal(h.createdSockets.length, 2);

    // Logged out (401) stops reconnects, clears auth readiness, preserves files
    const sock2 = h.createdSockets[1];
    sock2.ev.emit('connection.update', {
        connection: 'close',
        lastDisconnect: { error: boomError(DisconnectReason.loggedOut, 'Intentional Logout') }
    });
    await delay(50);

    assert.equal(h.createdSockets.length, 2);
    res = await h.getJson('/status');
    assert.equal(res.body.logged_out, true);
    assert.equal(res.body.reconnecting, false);
    assert.equal(res.body.authenticated, false);
    assert.equal(res.body.credentials_loaded, false);
    assert.equal(res.body.bridge_ready, false);
    assert.equal(fs.existsSync(path.join(h.dirs.authDir, 'creds.json')), true);
});

test('9. Health endpoint reports disconnected state correctly', async (t) => {
    const h = await createTestHarness(t);

    const { statusCode, body } = await h.getJson('/health');
    assert.equal(statusCode, 200);
    assert.equal(body.status, 'degraded');
    assert.equal(body.connected, false);
    assert.equal(body.bridge_ready, false);
    assert.equal(body.fresh_qr_linked, false);
    assert.equal(body.authenticated, false);
    assert.equal(body.credentials_loaded, false);
    assert.equal(body.socket_connected, false);
    assert.equal(body.groups_loaded, false);
    assert.equal(body.session_ready, false);
});

test('10. Successful reconnection restores readiness and group loading', async (t) => {
    const h = await createTestHarness(t, {
        creds: { me: { id: '919876543210@s.whatsapp.net' }, registered: true },
        writeCredsFile: true,
        reconnectDelayFn: () => 20
    });

    const sock1 = await h.bridge.connectToWhatsApp('test');
    sock1.ev.emit('connection.update', { connection: 'open' });
    await delay(15);

    let res = await h.getJson('/status');
    assert.equal(res.body.bridge_ready, true);

    // Simulate transient drop
    sock1.ev.emit('connection.update', {
        connection: 'close',
        lastDisconnect: { error: boomError(DisconnectReason.connectionClosed, 'Connection Terminated') }
    });
    await delay(5);

    res = await h.getJson('/status');
    assert.equal(res.body.bridge_ready, false);
    assert.equal(res.body.groups_loaded, false);

    // Wait for reconnect timer to create socket 2, then open socket 2
    await delay(40);
    assert.equal(h.createdSockets.length, 2);
    const sock2 = h.createdSockets[1];
    sock2.ev.emit('connection.update', { connection: 'open' });
    await delay(20);

    res = await h.getJson('/status');
    assert.equal(res.body.status, 'connected');
    assert.equal(res.body.bridge_ready, true);
    assert.equal(res.body.socket_connected, true);
    assert.equal(res.body.groups_loaded, true);
    assert.equal(res.body.session_ready, true);
    assert.equal(res.body.groupId, '120363426881135941@g.us');

    const health = await h.getJson('/health');
    assert.equal(health.body.status, 'healthy');
    assert.equal(health.body.connected, true);
    assert.equal(health.body.bridge_ready, true);
});

test('11. Old reconnect timers and stale socket events cannot replace a newer socket', async (t) => {
    const h = await createTestHarness(t, {
        creds: { me: { id: '919876543210@s.whatsapp.net' }, registered: true },
        writeCredsFile: true,
        reconnectDelayFn: () => 50
    });

    const sock1 = await h.bridge.connectToWhatsApp('initial');
    // Socket 1 schedules a reconnect timer
    h.bridge.scheduleReconnect(40, 'old-timer');

    // Before the old timer fires, a newer connection starts
    const sock2 = await h.bridge.connectToWhatsApp('newer-manual');
    assert.equal(h.createdSockets.length, 2);
    sock2.ev.emit('connection.update', { connection: 'open' });
    await delay(15);

    // Stale socket 1 emits a late close event
    sock1.ev.emit('connection.update', {
        connection: 'close',
        lastDisconnect: { error: boomError(DisconnectReason.connectionClosed, 'Late close') }
    });

    // Wait past the old timer window
    await delay(60);

    assert.equal(h.createdSockets.length, 2);
    const res = await h.getJson('/status');
    assert.equal(res.body.status, 'connected');
    assert.equal(res.body.bridge_ready, true);
    assert.strictEqual(h.bridge.getState().sock, sock2);
});

test('12. Cleanup is safe when invoked more than once and handles void/throwing sock.end()', async (t) => {
    const h = await createTestHarness(t, {
        socketOptions: (idx) => ({ endMode: idx === 0 ? 'void' : 'reject' })
    });

    // Cleanup when sock is null
    await h.bridge.cleanup();
    await h.bridge.cleanup();

    // Cleanup with void-returning sock.end() (real Baileys behavior)
    const sock1 = await h.bridge.connectToWhatsApp('test-void');
    await Promise.all([h.bridge.cleanup(), h.bridge.cleanup()]);
    await h.bridge.cleanup();
    assert.equal(sock1.endCalledCount, 1);
    assert.equal(h.bridge.getState().sock, null);

    // Cleanup with rejecting sock.end()
    const sock2 = await h.bridge.connectToWhatsApp('test-reject');
    await h.bridge.cleanup();
    await h.bridge.cleanup();
    assert.equal(sock2.endCalledCount, 1);
    assert.equal(h.bridge.getState().sock, null);
});

test('13. Authorized auth reset requires explicit authorization and backs up files first', async (t) => {
    const h = await createTestHarness(t, {
        creds: { me: { id: '919876543210@s.whatsapp.net' }, registered: true },
        writeCredsFile: true,
        extraAuthFiles: { 'session-1.json': '{"s":1}' }
    });

    await assert.rejects(
        () => h.bridge.performAuthorizedAuthReset({ authorized: false }),
        /OPERATOR_AUTHORIZATION_REQUIRED/
    );
    assert.equal(fs.existsSync(path.join(h.dirs.authDir, 'creds.json')), true);

    const result = await h.bridge.performAuthorizedAuthReset({
        authorized: true,
        operator: 'test-op',
        reason: 'unit-test'
    });
    assert.equal(result.copiedFiles, 2);
    assert.equal(result.deletedFiles, 2);
    assert.equal(fs.existsSync(path.join(result.backupDir, 'creds.json')), true);
    assert.equal(fs.existsSync(path.join(result.backupDir, 'session-1.json')), true);
    assert.equal(fs.existsSync(path.join(h.dirs.authDir, 'creds.json')), false);
});
