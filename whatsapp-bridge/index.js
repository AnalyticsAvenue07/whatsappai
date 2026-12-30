/**
 * WhatsApp Bridge — Analytics Avenue Avy System
 *
 * FIX-1: messages.upsert type=notify filter — only process real-time messages
 * FIX-2: LID routing — only use @lid if lid IS in lidToPhone map
 * FIX-3: Persistent dedup IDs (processed_ids.json) — survives restarts
 * FIX-4: Signal session recovery with proper cleanup ordering + exponential backoff
 * FIX-6: Bridge NEVER sends reply — always returns {status:"received"}
 * SEC-4: HTML/script sanitization on message content
 * TRACE-1: request_id propagated on every log line
 */

// Nodemon auto-restart trigger

'use strict';

const express = require('express');
const cors = require('cors');
const {
    default: makeWASocket,
    useMultiFileAuthState,
    DisconnectReason,
    Browsers,
    fetchLatestBaileysVersion,
    makeCacheableSignalKeyStore,
} = require('@whiskeysockets/baileys');
const qrcode = require('qrcode-terminal');
const pino = require('pino');
const NodeCache = require('node-cache');
const fs = require('fs');
const path = require('path');
const os = require('os');
const crypto = require('crypto');
require('dotenv').config({ path: path.join(__dirname, '.env'), override: true });

const DEFAULT_TARGET_GROUP_NAME = process.env.GROUP_NAME || 'Crm Testing';
const LOCK_FILE_PATH = path.join(__dirname, '.bridge.lock');
const CONTAINER_ID = process.env.HOSTNAME || os.hostname();
const PID = process.pid;

function acquireLock(lockFilePath = LOCK_FILE_PATH) {
    try {
        if (fs.existsSync(lockFilePath)) {
            const existingPid = parseInt(fs.readFileSync(lockFilePath, 'utf8'), 10);
            if (existingPid && existingPid !== process.pid) {
                try {
                    // Check if the process is actually running
                    process.kill(existingPid, 0);
                    console.error(`❌ [SINGLETON_LOCK] FATAL: Another bridge process (PID ${existingPid}) is running. Exiting.`);
                    process.exit(1);
                } catch (e) {
                    console.log(`⚠️ [SINGLETON_LOCK] Stale lock file found for PID ${existingPid}. Overwriting...`);
                }
            }
        }
        fs.writeFileSync(lockFilePath, process.pid.toString(), 'utf8');
        console.log(`🔒 [SINGLETON_LOCK] Lock acquired for PID ${process.pid}`);
    } catch (e) {
        console.error(`⚠️ [SINGLETON_LOCK_FAILED] Error acquiring lock: ${e.message}`);
    }
}

function releaseLock(lockFilePath = LOCK_FILE_PATH) {
    try {
        if (fs.existsSync(lockFilePath)) {
            const existingPid = parseInt(fs.readFileSync(lockFilePath, 'utf8'), 10);
            if (existingPid === process.pid) {
                fs.unlinkSync(lockFilePath);
                console.log(`🔓 [SINGLETON_LOCK] Lock released for PID ${process.pid}`);
            }
        }
    } catch (e) {
        console.error(`⚠️ [SINGLETON_LOCK_FAILED] Error releasing lock: ${e.message}`);
    }
}

function getCodeHash() {
    try {
        const filePath = path.join(__dirname, 'index.js');
        if (fs.existsSync(filePath)) {
            const fileBuffer = fs.readFileSync(filePath);
            const hashSum = crypto.createHash('sha256');
            hashSum.update(fileBuffer);
            return hashSum.digest('hex');
        }
    } catch (e) {
        // ignore
    }
    return 'unknown';
}

// ─── Sanitize message content (XSS / injection prevention) ───────────────────
function sanitizeText(text) {
    if (!text || typeof text !== 'string') return '';
    return text
        .slice(0, 1000)
        .replace(/<[^>]*>/g, '')    // strip HTML tags
        .replace(/[\x00-\x08\x0B-\x0C\x0E-\x1F\x7F]/g, '') // strip control chars
        .trim();
}

function getSessionIdFromJid(jid) {
    if (!jid || typeof jid !== 'string') return null;
    const [rawUser] = jid.split('@');
    if (!rawUser) return null;
    const [user, device] = rawUser.split(':');
    const deviceId = device ? parseInt(device, 10) : 0;
    return `${user}.${deviceId}`;
}

// ─── Unwrap and extract helpers ───────────────────────────────────────────────
function getRawMessageContent(message) {
    if (!message) return null;
    let content = message;
    if (content.ephemeralMessage) content = content.ephemeralMessage.message;
    if (content.viewOnceMessage) content = content.viewOnceMessage.message;
    if (content.viewOnceMessageV2) content = content.viewOnceMessageV2.message;
    if (content.viewOnceMessageV2Extension) content = content.viewOnceMessageV2Extension.message;
    if (content.documentWithCaptionMessage) content = content.documentWithCaptionMessage.message;
    return content;
}

function extractMessageText(msg) {
    if (!msg.message) return '';
    const content = getRawMessageContent(msg.message);
    if (!content) return '';
    return (
        content.conversation ||
        content.extendedTextMessage?.text ||
        content.imageMessage?.caption ||
        content.videoMessage?.caption ||
        content.documentMessage?.caption ||
        content.buttonsResponseMessage?.selectedDisplayText ||
        content.templateButtonReplyMessage?.selectedId ||
        content.listResponseMessage?.title ||
        ''
    );
}

/**
 * Backup all authentication files from authDir into a timestamped backup directory.
 * Never logs credential contents, tokens, or private keys.
 */
function backupAuthState(authDir, backupParentDir = null) {
    if (!authDir || !fs.existsSync(authDir)) {
        return { backupDir: null, copiedFiles: 0 };
    }
    const parent = backupParentDir || path.dirname(authDir);
    const base = path.basename(authDir);
    const backupDir = path.join(parent, `${base}_backup_${Date.now()}`);
    fs.mkdirSync(backupDir, { recursive: true });

    const entries = fs.readdirSync(authDir);
    let copiedFiles = 0;
    for (const entry of entries) {
        const src = path.join(authDir, entry);
        const stat = fs.statSync(src);
        if (stat.isFile()) {
            fs.copyFileSync(src, path.join(backupDir, entry));
            copiedFiles++;
        }
    }
    return { backupDir, copiedFiles };
}

/**
 * Create an isolated WhatsApp bridge instance with controllable dependencies.
 * Allows safe unit/integration testing without touching real WhatsApp or /app/auth_info.
 */
function createBridge(options = {}) {
    const TARGET_GROUP_NAME = options.targetGroupName || DEFAULT_TARGET_GROUP_NAME;
    const PORT = options.port !== undefined ? options.port : (process.env.PORT || 3001);
    const authDir = options.authDir || path.join(__dirname, 'auth_info');
    const LID_MAP_PATH = options.lidMapPath || path.join(__dirname, 'lid_map.json');
    const PROCESSED_IDS_PATH = options.processedIdsPath || path.join(__dirname, 'processed_ids.json');

    const makeWASocketImpl = options.makeWASocket || makeWASocket;
    const useMultiFileAuthStateImpl = options.useMultiFileAuthState || useMultiFileAuthState;
    const fetchLatestBaileysVersionImpl = options.fetchLatestBaileysVersion || fetchLatestBaileysVersion;
    const makeCacheableSignalKeyStoreImpl = options.makeCacheableSignalKeyStore || makeCacheableSignalKeyStore;
    const qrcodeGenerator = options.qrcode || qrcode;
    const fetchImpl = options.fetch || global.fetch;

    // Baileys 6.7.22 verified defaults (lib/Socket/socket.js lines 464 & 478)
    const QR_FIRST_TIMEOUT_MS = options.qrFirstTimeoutMs || 60000;
    const QR_SUBSEQUENT_TIMEOUT_MS = options.qrSubsequentTimeoutMs || 20000;
    const RESTART_REQUIRED_DELAY_MS = options.restartRequiredDelayMs !== undefined ? options.restartRequiredDelayMs : 1000;
    const reconnectDelayFn = typeof options.reconnectDelayFn === 'function' ? options.reconnectDelayFn : null;
    const signalBackoffFn = typeof options.signalBackoffFn === 'function' ? options.signalBackoffFn : null;
    const quietLogs = Boolean(options.quietLogs);
    const onLog = typeof options.onLog === 'function' ? options.onLog : null;

    function logInfo(...args) {
        if (!quietLogs) console.log(...args);
    }
    function logWarn(...args) {
        if (!quietLogs) console.warn(...args);
    }
    function logError(...args) {
        if (!quietLogs) console.error(...args);
    }

    function logStructured(event, details = {}) {
        const logObj = {
            timestamp: new Date().toISOString(),
            container_id: CONTAINER_ID,
            pid: PID,
            event: event,
            ...details
        };
        if (onLog) {
            try { onLog(logObj); } catch (_) { /* ignore */ }
        }
        if (!quietLogs) {
            console.log(JSON.stringify(logObj));
        }
    }

    // ─── In-memory processed message cache (10 min TTL) ───────────────────────
    const processedMessagesCache = new NodeCache({ stdTTL: 600 });
    const decryptionFailures = new NodeCache({ stdTTL: 600 });
    const inFlightMessages = new Set();

    // ─── Failed Messages Buffer and Retry Worker ──────────────────────────────
    const failedMessagesBuffer = [];
    let retryWorkerRunning = false;
    let retryWorkerInterval = null;

    async function processRetryBuffer() {
        if (retryWorkerRunning) return;
        if (failedMessagesBuffer.length === 0) return;

        retryWorkerRunning = true;
        const now = Date.now();

        for (let i = failedMessagesBuffer.length - 1; i >= 0; i--) {
            const item = failedMessagesBuffer[i];
            if (now < item.nextRetryTime) continue;

            item.attempts++;
            logInfo(`\n🔄 [RETRY_BUFFER] Attempting retry ${item.attempts}/5 for msgId=${item.msgId} | reqId=${item.reqId}`);

            try {
                const backendUrl = process.env.BACKEND_URL || 'http://localhost:8000';
                const endpoint = `${backendUrl}/webhooks/whatsapp/incoming`;

                const response = await fetchImpl(endpoint, {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/json',
                        'X-Bridge-Request-Id': item.reqId,
                    },
                    body: JSON.stringify(item.payload)
                });

                if (response.ok) {
                    await response.json();
                    logInfo(`\n✅ [RETRY_BUFFER_SUCCESS] successfully forwarded msgId=${item.msgId} to backend.`);
                    if (item.msgId !== 'unknown') {
                        processedMessagesCache.set(item.msgId, true);
                        persistentProcessedIds.add(item.msgId);
                        _processedIdTimestamps[item.msgId] = Date.now();
                    }
                    failedMessagesBuffer.splice(i, 1);
                } else {
                    const errorBody = await response.text().catch(() => '(unreadable)');
                    logError(`\n❌ [RETRY_BUFFER_ERROR] status=${response.status} for msgId=${item.msgId} | body=${errorBody.substring(0, 200)}`);
                    updateRetryTime(item);
                }
            } catch (error) {
                logError(`\n❌ [RETRY_BUFFER_FETCH_FAILED] for msgId=${item.msgId} | error=${error.message}`);
                updateRetryTime(item);
            }
        }

        retryWorkerRunning = false;
    }

    function updateRetryTime(item) {
        if (item.attempts >= 5) {
            logError(`\n🚨 [RETRY_BUFFER_MAX_FAILED] msgId=${item.msgId} permanently failed after 5 retries. Dropping message.`);
            const index = failedMessagesBuffer.indexOf(item);
            if (index > -1) failedMessagesBuffer.splice(index, 1);
        } else {
            const backoff = 5000 * Math.pow(2, item.attempts);
            item.nextRetryTime = Date.now() + backoff;
            logInfo(`ℹ️ [RETRY_BUFFER_BACKOFF] msgId=${item.msgId} rescheduled in ${backoff / 1000}s.`);
        }
    }

    // ─── Persistent dedup file (survives restarts, LRU-capped at 10,000 entries) ──
    const MAX_PERSISTENT_IDS = 10000;
    let persistentProcessedIds = new Set();
    const _processedIdTimestamps = {};
    let _persistIdsTimer = null;

    function loadPersistentIds() {
        try {
            if (fs.existsSync(PROCESSED_IDS_PATH)) {
                const raw = fs.readFileSync(PROCESSED_IDS_PATH, 'utf8');
                const arr = JSON.parse(raw);
                persistentProcessedIds = new Set(Array.isArray(arr) ? arr.slice(-MAX_PERSISTENT_IDS) : []);
                logInfo(`📋 [DEDUP_LOADED] | persistent_ids=${persistentProcessedIds.size}`);
            }
        } catch (e) {
            logWarn(`⚠️  [DEDUP_LOAD_ERROR] | error=${e.message}`);
        }
    }

    function savePersistentIds() {
        if (_persistIdsTimer) clearTimeout(_persistIdsTimer);
        _persistIdsTimer = setTimeout(() => {
            _persistIdsTimer = null;
            try {
                const now = Date.now();
                const TTL_MS = 24 * 60 * 60 * 1000;
                for (const [id, ts] of Object.entries(_processedIdTimestamps)) {
                    if (now - ts > TTL_MS) {
                        persistentProcessedIds.delete(id);
                        delete _processedIdTimestamps[id];
                    }
                }
                const arr = [...persistentProcessedIds].slice(-MAX_PERSISTENT_IDS);
                fs.writeFileSync(PROCESSED_IDS_PATH, JSON.stringify(arr), 'utf8');
            } catch (e) {
                logWarn(`⚠️  [DEDUP_SAVE_ERROR] | error=${e.message}`);
            }
        }, 3000);
        if (typeof _persistIdsTimer.unref === 'function') _persistIdsTimer.unref();
    }

    function isMessageProcessed(msgId) {
        return processedMessagesCache.has(msgId) || persistentProcessedIds.has(msgId);
    }

    function markMessageProcessed(msgId) {
        processedMessagesCache.set(msgId, true);
        persistentProcessedIds.add(msgId);
        _processedIdTimestamps[msgId] = Date.now();
        if (persistentProcessedIds.size > MAX_PERSISTENT_IDS) {
            const first = persistentProcessedIds.values().next().value;
            persistentProcessedIds.delete(first);
            delete _processedIdTimestamps[first];
        }
        savePersistentIds();
    }

    // ─── Express app & state ──────────────────────────────────────────────────
    const app = express();
    app.use(cors());
    app.use(express.json());

    let sock = null;
    let httpServer = null;
    let isConnected = false;
    let isShuttingDown = false;
    let isLoggedOut = false;
    let groupId = null;
    let authKeys = null;
    let currentAuthCreds = null;
    let freshQrLinked = false;
    let freshQrTime = 0;

    // Lifecycle & concurrency guards
    let connectionGeneration = 0;
    let activeConnectPromise = null;
    let cleanupPromise = null;
    let reconnectTimer = null;
    let reconnectTimerGeneration = null;
    let reconnectReason = null;
    let qrExpiryTimer = null;
    let qrCountInAttempt = 0;

    // Disconnect diagnostics
    let lastDisconnectCode = null;
    let lastDisconnectReason = null;
    let lastDisconnectAt = null;
    let lastStreamError = false;

    const qrState = {
        status: 'idle', // 'idle' | 'pending' | 'expired' | 'paired'
        generation: 0,
        generatedAt: null,
        expiresAt: null,
        expiredAt: null,
        pairedAt: null,
    };

    function isFreshQrLinked() {
        if (freshQrLinked) {
            if (Date.now() - freshQrTime > 3600000) { // 1 hour warmup window
                freshQrLinked = false;
            }
        }
        return freshQrLinked;
    }

    const readinessState = {
        httpRunning: false,
        credsFileExists: false,
        credentialsLoaded: false,
        authenticated: false,
        pairingCompleted: false,
        qrPending: false,
        qrExpired: false,
        socketConnected: false,
        groupsLoaded: false,
        lidMapLoaded: false,
        sessionReady: false,
        bridgeReady: false
    };

    function computeBridgeReady() {
        return Boolean(
            readinessState.httpRunning &&
            readinessState.credentialsLoaded &&
            readinessState.authenticated &&
            readinessState.socketConnected &&
            readinessState.groupsLoaded &&
            readinessState.sessionReady &&
            !isLoggedOut
        );
    }

    function updateReadiness(key, value) {
        if (readinessState[key] !== value) {
            readinessState[key] = value;
            const wasReady = readinessState.bridgeReady;
            readinessState.bridgeReady = computeBridgeReady();

            logStructured('READINESS_TRANSITION', {
                key: key,
                value: value,
                state: { ...readinessState },
                bridge_ready: readinessState.bridgeReady
            });

            if (readinessState.bridgeReady !== wasReady) {
                logInfo(`\n📢 [BRIDGE_READY_CHANGE] Bridge is now ${readinessState.bridgeReady ? 'READY' : 'NOT READY'}!`);
            }
        } else {
            const nextReady = computeBridgeReady();
            if (readinessState.bridgeReady !== nextReady) {
                readinessState.bridgeReady = nextReady;
            }
        }
    }

    function hasPairedCredentials() {
        return Boolean(currentAuthCreds && currentAuthCreds.me && currentAuthCreds.me.id);
    }

    function clearQrExpiryTimer() {
        if (qrExpiryTimer) {
            clearTimeout(qrExpiryTimer);
            qrExpiryTimer = null;
        }
    }

    function clearReconnectTimer() {
        if (reconnectTimer) {
            clearTimeout(reconnectTimer);
            reconnectTimer = null;
            reconnectTimerGeneration = null;
            reconnectReason = null;
        }
    }

    function scheduleQrExpiryTimer(expectedQrGeneration, ttlMs) {
        clearQrExpiryTimer();
        qrExpiryTimer = setTimeout(() => {
            qrExpiryTimer = null;
            if (isShuttingDown) return;
            if (qrState.generation !== expectedQrGeneration) return;
            if (qrState.status !== 'pending') return;

            qrState.status = 'expired';
            qrState.expiredAt = Date.now();
            updateReadiness('qrPending', false);
            updateReadiness('qrExpired', true);

            logStructured('QR_EXPIRED', {
                qr_generation: qrState.generation,
                qr_generated_at: qrState.generatedAt ? new Date(qrState.generatedAt).toISOString() : null,
                qr_expires_at: qrState.expiresAt ? new Date(qrState.expiresAt).toISOString() : null,
                qr_expired_at: new Date(qrState.expiredAt).toISOString(),
                reason: 'qr_ttl_elapsed'
            });
            logWarn(`⌛ [QR_EXPIRED] QR generation ${qrState.generation} expired without scan.`);
        }, ttlMs);
        if (typeof qrExpiryTimer.unref === 'function') qrExpiryTimer.unref();
    }

    /**
     * Central single-timer reconnect scheduler.
     * Ensures at most one reconnect timer exists at any time and stale callbacks
     * from superseded generations cannot create a socket.
     */
    function scheduleReconnect(delayMs, reason = 'disconnect', details = {}) {
        if (isShuttingDown) {
            logStructured('RECONNECT_SKIPPED_SHUTDOWN', { reason });
            return false;
        }
        if (isLoggedOut) {
            logStructured('RECONNECT_SKIPPED_LOGGED_OUT', { reason });
            return false;
        }

        // Replace any older pending reconnect timer so only one reconnect timer exists at a time.
        if (reconnectTimer) {
            logStructured('RECONNECT_TIMER_REPLACED', {
                previous_reason: reconnectReason,
                new_reason: reason,
                connection_generation: connectionGeneration
            });
            clearReconnectTimer();
        }

        const scheduledGeneration = connectionGeneration;
        const safeDelay = Math.max(0, Number(delayMs) || 0);
        reconnectTimerGeneration = scheduledGeneration;
        reconnectReason = reason;

        logStructured('BAILEYS_RECONNECT_SCHEDULED', {
            connectionAttempts: connectionAttempts,
            waitTimeMs: safeDelay,
            reason: reason,
            connection_generation: scheduledGeneration,
            ...details
        });

        reconnectTimer = setTimeout(() => {
            reconnectTimer = null;
            reconnectTimerGeneration = null;
            reconnectReason = null;

            if (isShuttingDown || isLoggedOut) return;
            if (scheduledGeneration !== connectionGeneration) {
                logStructured('STALE_RECONNECT_IGNORED', {
                    scheduled_generation: scheduledGeneration,
                    current_generation: connectionGeneration,
                    reason
                });
                return;
            }

            connectToWhatsApp(`reconnect:${reason}`).catch((err) => {
                logError(`❌ [RECONNECT_CALLBACK_ERROR] ${err.message}`);
            });
        }, safeDelay);

        if (typeof reconnectTimer.unref === 'function') reconnectTimer.unref();
        return true;
    }

    const resolvedGroupIds = {};

    async function resolveGroupByName(name) {
        if (!sock || !isConnected) {
            throw new Error('WhatsApp not connected');
        }
        const target = String(name || '').trim().toLowerCase();
        if (!target) return null;
        try {
            const groups = await sock.groupFetchAllParticipating();
            const groupList = Object.values(groups);
            for (const group of groupList) {
                if (String(group.subject || '').trim().toLowerCase() === target) {
                    return group.id;
                }
            }
        } catch (e) {
            logError('[DYNAMIC_GROUP_LOOKUP_ERROR]', e.message);
        }
        return null;
    }

    // ─── Connection state & backoff ───────────────────────────────────────────
    let connectionAttempts = 0;
    let signalErrorAttempts = 0;
    const MAX_ATTEMPTS = Infinity;
    const MAX_SIGNAL_ATTEMPTS = 3;

    // ─── LID → Phone mapping table ────────────────────────────────────────────
    let lidToPhone = {};

    function initLidMap() {
        try {
            if (fs.existsSync(LID_MAP_PATH)) {
                const raw = fs.readFileSync(LID_MAP_PATH, 'utf8');
                lidToPhone = JSON.parse(raw);
                logInfo(`📋 [LID_MAP_LOADED] | entries=${Object.keys(lidToPhone).length}`);
            }
            updateReadiness('lidMapLoaded', true);
        } catch (e) {
            logWarn(`⚠️  [LID_MAP_LOAD_ERROR] | error=${e.message}`);
            lidToPhone = {};
            updateReadiness('lidMapLoaded', true);
        }
    }
    initLidMap();

    let _persistTimer = null;
    function persistLidMap() {
        if (_persistTimer) clearTimeout(_persistTimer);
        _persistTimer = setTimeout(() => {
            _persistTimer = null;
            try {
                fs.writeFileSync(LID_MAP_PATH, JSON.stringify(lidToPhone, null, 2), 'utf8');
            } catch (e) {
                logWarn(`⚠️  [LID_MAP_PERSIST_ERROR] | error=${e.message}`);
            }
        }, 5000);
        if (typeof _persistTimer.unref === 'function') _persistTimer.unref();
    }

    function storeLidMapping(lid, phone) {
        if (!lid || !phone) return;
        const cleanLid = lid.includes('@') ? lid.split('@')[0] : lid;
        let cleanPhone = phone.includes('@') ? phone.split('@')[0] : phone;
        cleanPhone = cleanPhone.replace(/[^0-9]/g, '');
        if (cleanPhone.length === 10 && cleanPhone[0] !== '0') {
            cleanPhone = '91' + cleanPhone;
        }
        if (!cleanLid || !cleanPhone) return;
        if (lidToPhone[cleanLid] !== cleanPhone) {
            lidToPhone[cleanLid] = cleanPhone;
            logInfo(`🗺️  [LID_MAPPED] | lid=${cleanLid} → phone=${cleanPhone}`);
            persistLidMap();
        }
    }

    function resolveIdentity(msg) {
        const remoteJid = msg.key?.remoteJid || '';
        const isLid = remoteJid.endsWith('@lid');
        const lid = isLid ? remoteJid.split('@')[0] : '';

        const senderPn = msg.senderPn || msg.key?.senderPn || null;
        if (senderPn) {
            let phone = senderPn.replace(/[^0-9]/g, '');
            if (phone.length === 10) phone = '91' + phone;
            if (phone) {
                if (lid) storeLidMapping(lid, phone);
                return { phone, method: 'senderPn', lid };
            }
        }

        const remoteJidAlt = msg.key?.remoteJidAlt || null;
        if (remoteJidAlt && !remoteJidAlt.endsWith('@lid')) {
            let phone = remoteJidAlt.split('@')[0].replace(/[^0-9]/g, '');
            if (phone.length === 10) phone = '91' + phone;
            if (phone) {
                if (lid) storeLidMapping(lid, phone);
                return { phone, method: 'remoteJidAlt', lid };
            }
        }

        if (lid && lidToPhone[lid]) {
            return { phone: lidToPhone[lid], method: 'lidMap', lid };
        }

        if (!isLid && remoteJid) {
            let raw = remoteJid.split('@')[0].replace(/[^0-9]/g, '');
            if (raw.length === 10) raw = '91' + raw;
            if (raw) {
                logInfo(
                    `[RESOLVE_FALLBACK] | jid=${remoteJid} | phone=${raw} | ` +
                    `reason=jid_strip_fallback | lid=${lid || 'none'} | ` +
                    'note=LID not in lidToPhone map — using JID number as fallback'
                );
                return { phone: raw, method: 'jidExtract', lid: '' };
            }
        }

        return { phone: '', method: 'unknown', lid };
    }

    // ─── Auth directory ───────────────────────────────────────────────────────
    if (!fs.existsSync(authDir)) {
        fs.mkdirSync(authDir, { recursive: true });
    }

    // ─── Session helpers & recovery ───────────────────────────────────────────
    async function clearSpecificSession(jid) {
        if (!jid) return;
        if (!authKeys) {
            logWarn(`⚠️  [SESSION_RECOVERY] Unable to clear session for ${jid}: keys store not initialized yet.`);
            return;
        }
        try {
            const sessionIdsToClear = new Set();
            const mainSessionId = getSessionIdFromJid(jid);
            if (mainSessionId) sessionIdsToClear.add(mainSessionId);

            const [rawUser, domain] = jid.split('@');
            const [user] = rawUser.split(':');

            if (domain === 'lid') {
                const phone = lidToPhone[user];
                if (phone) sessionIdsToClear.add(`${phone}.0`);
            } else if (domain === 's.whatsapp.net') {
                const lid = Object.keys(lidToPhone).find(k => lidToPhone[k] === user);
                if (lid) sessionIdsToClear.add(`${lid}.0`);
            }

            for (const sessionId of sessionIdsToClear) {
                logInfo(`\n🧹 [SESSION_RECOVERY] Clearing session & identity cache/file for JID/LID (sessionId: ${sessionId})...`);
                await authKeys.set({
                    'session': { [sessionId]: null },
                    'identity': { [sessionId]: null }
                });
            }
            logInfo(`✅ [SESSION_RECOVERY] Session and identity cleared for ${jid} and linked identities.`);
        } catch (e) {
            logError(`⚠️  [SESSION_RECOVERY_FAILED] Error clearing session for ${jid}: ${e.message}`);
        }
    }

    /**
     * Explicit operator-authorized destructive recovery.
     * Never invoked automatically on disconnect, badSession, or Signal error.
     */
    async function performAuthorizedAuthReset({ authorized = false, operator = 'unknown', reason = '' } = {}) {
        if (authorized !== true) {
            throw new Error('OPERATOR_AUTHORIZATION_REQUIRED: Refusing to delete authentication state without explicit operator authorization.');
        }

        clearReconnectTimer();
        clearQrExpiryTimer();
        await cleanup();

        const backupResult = backupAuthState(authDir);
        let deletedCount = 0;
        if (fs.existsSync(authDir)) {
            const files = fs.readdirSync(authDir);
            for (const file of files) {
                const filePath = path.join(authDir, file);
                if (fs.statSync(filePath).isFile()) {
                    fs.unlinkSync(filePath);
                    deletedCount++;
                }
            }
        }

        currentAuthCreds = null;
        authKeys = null;
        freshQrLinked = false;
        freshQrTime = 0;
        isLoggedOut = false;
        qrState.status = 'idle';
        qrState.generatedAt = null;
        qrState.expiresAt = null;
        qrState.expiredAt = null;
        qrState.pairedAt = null;

        updateReadiness('credsFileExists', false);
        updateReadiness('credentialsLoaded', false);
        updateReadiness('authenticated', false);
        updateReadiness('pairingCompleted', false);
        updateReadiness('qrPending', false);
        updateReadiness('qrExpired', false);
        updateReadiness('sessionReady', false);

        logStructured('AUTHORIZED_AUTH_RESET', {
            operator,
            reason,
            backup_dir: backupResult.backupDir,
            backed_up_files: backupResult.copiedFiles,
            deleted_files: deletedCount
        });

        return {
            ...backupResult,
            deletedFiles: deletedCount
        };
    }

    // ─── Cleanup (idempotent & safe on void or Promise sock.end()) ───────────
    async function cleanup() {
        if (cleanupPromise) {
            return cleanupPromise;
        }

        cleanupPromise = (async () => {
            clearQrExpiryTimer();
            const oldSock = sock;
            sock = null;

            isConnected = false;
            groupId = null;
            updateReadiness('socketConnected', false);
            updateReadiness('groupsLoaded', false);
            updateReadiness('sessionReady', false);

            if (oldSock) {
                try {
                    if (oldSock.ev && typeof oldSock.ev.removeAllListeners === 'function') {
                        oldSock.ev.removeAllListeners();
                    }
                    if (typeof oldSock.end === 'function') {
                        await Promise.resolve(oldSock.end()).catch(() => {});
                    }
                } catch (e) {
                    // Ignore cleanup errors on already-closed socket
                }
            }
        })().finally(() => {
            cleanupPromise = null;
        });

        return cleanupPromise;
    }

    // ─── FIX-2: Send message — only use @lid if number IS in lidToPhone map ───
    async function sendMessage(to, message, correlationId = '', queueEventId = '') {
        if (!sock || !isConnected) {
            throw new Error('WhatsApp not connected');
        }

        try {
            let jid = to;

            if (to === 'group' && groupId) {
                jid = groupId;
            } else if (to === 'group' && !groupId) {
                throw new Error('Group not found');
            } else if (!to.includes('@') && !to.includes(':')) {
                let cleanNumber = to.replace(/[^0-9]/g, '');
                if (cleanNumber.length === 10) {
                    cleanNumber = '91' + cleanNumber;
                }
                if (lidToPhone[cleanNumber]) {
                    jid = `${cleanNumber}@lid`;
                } else {
                    jid = `${cleanNumber}@s.whatsapp.net`;
                }
            }

            logStructured('SEND_MESSAGE_START', {
                correlation_id: correlationId,
                queue_event_id: queueEventId,
                jid: jid,
                chars: message.length
            });

            const options = {};
            if (queueEventId) {
                const hash = crypto.createHash('md5').update(message).digest('hex').substring(0, 8).toUpperCase();
                options.messageId = `AA${queueEventId}H${hash}`;
            } else if (correlationId) {
                const hash = crypto.createHash('md5').update(message).digest('hex').substring(0, 8).toUpperCase();
                options.messageId = `AC${correlationId.substring(0, 8).replace(/[^A-Za-z0-9]/g, '')}H${hash}`;
            }

            const result = await sock.sendMessage(jid, { text: message }, options);
            jidSignalErrors.delete(to);
            jidSignalErrors.delete(jid);

            logStructured('SEND_MESSAGE_SUCCESS', {
                correlation_id: correlationId,
                queue_event_id: queueEventId,
                jid: jid,
                messageId: result.key.id
            });

            logInfo(
                `\n✅ [MESSAGE_SENT]` +
                ` | timestamp=${new Date().toISOString()}` +
                ` | correlationId=${correlationId}` +
                ` | jid=${jid}` +
                ` | messageId=${result.key.id}` +
                ` | chars=${message.length}`
            );
            logInfo(`\n[WHATSAPP_ACCEPTED] | correlation_id=${correlationId} | jid=${jid} | messageId=${result.key.id}`);
            return { success: true, messageId: result.key.id, accepted: true };
        } catch (error) {
            logError(
                `\n❌ [MESSAGE_FAILED]` +
                ` | timestamp=${new Date().toISOString()}` +
                ` | correlationId=${correlationId}` +
                ` | to=${to}` +
                ` | error=${error.message}`
            );

            logStructured('SEND_MESSAGE_FAILED', {
                correlation_id: correlationId,
                queue_event_id: queueEventId,
                to: to,
                error: error.message
            });

            const isSignalError = (
                error.message.includes('Bad MAC') ||
                error.message.includes('MessageCounterError') ||
                error.message.includes('No matching sessions') ||
                error.message.includes('session')
            );
            if (isSignalError) {
                logError(`⚠️ [SIGNAL_ERROR_ON_SEND] Initiating session recovery for JID: ${to}...`);
                handleSignalError(to, error.message);
            }
            throw error;
        }
    }

    // Track consecutive Signal desync errors (Bad MAC, etc.) per JID
    const jidSignalErrors = new Map();
    const MAX_CONSECUTIVE_SIGNAL_ERRORS = 3;
    const recoveryLocks = new Map();

    async function runLockedRecovery(failedJid, shouldClear) {
        if (recoveryLocks.get(failedJid)) {
            logInfo(`⏳ [SIGNAL_RECOVERY] Skip recovery for JID: ${failedJid} — recovery already in progress`);
            return;
        }
        recoveryLocks.set(failedJid, true);

        try {
            logInfo(`\n🔄 [SIGNAL_RECOVERY] Starting local recovery for JID=${failedJid} | shouldClear=${shouldClear}`);
            if (shouldClear) {
                await clearSpecificSession(failedJid);
            }

            if (sock && isConnected) {
                logInfo(`📡 [SIGNAL_RECOVERY] Fetching new prekeys / querying JID: ${failedJid}`);
                try {
                    const check = await sock.onWhatsApp(failedJid);
                    if (check && check.length > 0) {
                        logInfo(`📡 [SIGNAL_RECOVERY] Prekeys refreshed for JID: ${failedJid}`);
                    }
                } catch (err) {
                    logWarn(`⚠️ [SIGNAL_RECOVERY] onWhatsApp check failed: ${err.message}`);
                }
            }
            logStructured('SESSION_REBUILT', { jid: failedJid, status: 'success' });
            logInfo(`✅ [SIGNAL_RECOVERY_COMPLETE] Resumed session for JID: ${failedJid}`);
        } catch (err) {
            logError(`⚠️ [SIGNAL_RECOVERY_FAILED] Error rebuilding session for JID ${failedJid}: ${err.message}`);
        } finally {
            recoveryLocks.delete(failedJid);
        }
    }

    function handleSignalError(failedJid = null, errorMsg = 'Unknown error') {
        if (!failedJid) {
            logError('⚠️ [SIGNAL_ERROR_GLOBAL] Scheduling global reconnection backoff (credentials preserved)...');
            logStructured('RECOVERY_REASON', { jid: 'all', reason: errorMsg });
            scheduleSignalRecovery(null, false);
            return;
        }

        const currentErrors = (jidSignalErrors.get(failedJid) || 0) + 1;
        jidSignalErrors.set(failedJid, currentErrors);
        logWarn(`⚠️ [SIGNAL_ERROR_OBSERVED] | JID=${failedJid} | consecutive_errors=${currentErrors}/${MAX_CONSECUTIVE_SIGNAL_ERRORS}`);
        logStructured('RECOVERY_REASON', { jid: failedJid, reason: errorMsg, errors: currentErrors });

        if (currentErrors >= MAX_CONSECUTIVE_SIGNAL_ERRORS) {
            logError(`🚨 [SIGNAL_ERROR_THRESHOLD_REACHED] Clearing peer session and scheduling recovery for JID: ${failedJid}`);
            jidSignalErrors.delete(failedJid);
            scheduleSignalRecovery(failedJid, true);
        } else {
            logInfo(`ℹ️ [SIGNAL_ERROR_RETRY_FLOW] Retrying send / reconnect without clearing session for JID ${failedJid}...`);
            scheduleSignalRecovery(failedJid, false);
        }
    }

    function scheduleSignalRecovery(failedJid = null, shouldClear = false) {
        if (failedJid) {
            const t = setTimeout(() => {
                runLockedRecovery(failedJid, shouldClear).catch((err) => {
                    logError(`⚠️ [SIGNAL_RECOVERY_UNHANDLED] ${err.message}`);
                });
            }, 100);
            if (typeof t.unref === 'function') t.unref();
            return;
        }

        // Global Signal desync recovery: NEVER wipe creds.json automatically!
        updateReadiness('sessionReady', false);
        signalErrorAttempts++;

        if (signalErrorAttempts > MAX_SIGNAL_ATTEMPTS) {
            logError(
                '❌ [SIGNAL_RECOVERY_MAX_ATTEMPTS] Too many consecutive Signal errors. ' +
                'Preserving auth_info/creds.json and pausing automatic Signal reconnects; operator review required.'
            );
            logStructured('SIGNAL_RECOVERY_MAX_ATTEMPTS_REACHED', {
                signal_error_attempts: signalErrorAttempts,
                max_signal_attempts: MAX_SIGNAL_ATTEMPTS,
                credentials_preserved: true,
                operator_recovery_required: true
            });
            clearReconnectTimer();
            return;
        }

        const backoffMs = signalBackoffFn
            ? signalBackoffFn(signalErrorAttempts)
            : Math.min(5000 * Math.pow(2, signalErrorAttempts - 1), 120000);

        logError(
            `⚠️ [SIGNAL_RECOVERY_SCHEDULED] | attempt=${signalErrorAttempts}/${MAX_SIGNAL_ATTEMPTS} | backoff=${backoffMs}ms | JID=all | credentials_preserved=true`
        );

        scheduleReconnect(backoffMs, 'signal_recovery', {
            signal_error_attempts: signalErrorAttempts,
            shouldClear: Boolean(shouldClear)
        });
    }

    // ─── Find group ───────────────────────────────────────────────────────────
    async function findGroup(expectedGen = connectionGeneration) {
        if (!sock || !isConnected || expectedGen !== connectionGeneration) {
            return;
        }
        try {
            const groups = await sock.groupFetchAllParticipating();
            if (expectedGen !== connectionGeneration || !isConnected || !sock) {
                logStructured('GROUP_LOOKUP_STALE_ABORTED', {
                    expected_generation: expectedGen,
                    current_generation: connectionGeneration
                });
                return;
            }
            let found = false;
            logInfo('\n📋 [GROUP_LOOKUP] Scanning all participating groups...');
            const groupList = Object.values(groups || {});
            if (groupList.length === 0) {
                logInfo('[GROUP_LOOKUP] No groups found.');
            }
            for (const group of groupList) {
                logInfo(`   • Found group: "${group.subject}" (id=${group.id})`);
                resolvedGroupIds[group.subject] = group.id;
                if (group.subject === TARGET_GROUP_NAME) {
                    groupId = group.id;
                    found = true;
                    logInfo(
                        `\n✅ [GROUP_FOUND]` +
                        ` | timestamp=${new Date().toISOString()}` +
                        ` | group="${TARGET_GROUP_NAME}"` +
                        ` | id=${groupId}`
                    );
                }
            }
            if (!found) {
                logInfo(
                    `\n⚠️  [GROUP_NOT_FOUND]` +
                    ` | searched_for="${TARGET_GROUP_NAME}"` +
                    ` | available=${groupList.map(g => g.subject).join(', ') || 'none'}`
                );
            }
            updateReadiness('groupsLoaded', true);
        } catch (error) {
            logError('[GROUP_LOOKUP_ERROR]', error.message);
            updateReadiness('groupsLoaded', false);
        }
    }

    // ─── Startup message DISABLED (group protection policy) ──────────────────
    async function sendStartupMessage() {
        logInfo('ℹ️  Startup group message DISABLED (group protection policy).');
    }

    // ─── Handle incoming message ──────────────────────────────────────────────
    async function handleIncomingMessage(msg) {
        const recvTs = new Date().toISOString();
        const reqId = `br_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
        const msgId = msg.key.id || 'unknown';

        logInfo(`\n[INBOUND_RECEIVED] | req_id=${reqId} | msgId=${msgId} | timestamp=${recvTs}`);

        try {
            if (msgId !== 'unknown' && isMessageProcessed(msgId)) {
                logInfo(`\n⏭️  [DEDUP_CHECK] | req_id=${reqId} | msgId=${msgId} | status=DUPLICATE | action=SKIPPED`);
                return;
            }

            if (msgId !== 'unknown' && inFlightMessages.has(msgId)) {
                logInfo(`\n⏭️  [DEDUP_CHECK] | req_id=${reqId} | msgId=${msgId} | status=IN_FLIGHT | action=SKIPPED`);
                return;
            }

            if (msgId !== 'unknown') {
                inFlightMessages.add(msgId);
            }

            const msgTimestamp = msg.messageTimestamp;
            if (msgTimestamp) {
                const nowSec = Math.floor(Date.now() / 1000);
                const ageSec = nowSec - msgTimestamp;
                if (ageSec > 300) {
                    logInfo(
                        `\n⏳ [DEDUP_CHECK] | req_id=${reqId} | msgId=${msgId}` +
                        ` | reason=history_sync_old_message | age=${ageSec}s | action=SKIPPED`
                    );
                    if (msgId !== 'unknown') inFlightMessages.delete(msgId);
                    return;
                }
            }

            if (msg.key?.remoteJid === 'status@broadcast') {
                logInfo(`\n[DEDUP_CHECK] | req_id=${reqId} | msgId=${msgId} | reason=status_broadcast | action=SKIPPED`);
                if (msgId !== 'unknown') inFlightMessages.delete(msgId);
                return;
            }

            const rawContent = extractMessageText(msg);
            if (!rawContent) {
                logInfo(`\n[DEDUP_CHECK] | req_id=${reqId} | msgId=${msgId} | reason=empty_raw_content | action=SKIPPED`);
                if (msgId !== 'unknown') inFlightMessages.delete(msgId);
                return;
            }

            const messageContent = sanitizeText(rawContent);
            if (!messageContent) {
                logInfo(`\n[DEDUP_CHECK] | req_id=${reqId} | msgId=${msgId} | reason=empty_sanitized_content | action=SKIPPED`);
                if (msgId !== 'unknown') inFlightMessages.delete(msgId);
                return;
            }

            const from = msg.key.remoteJid;
            const sender = msg.pushName || 'Unknown';
            const isGroup = from.endsWith('@g.us');

            if (isGroup) {
                logInfo(
                    `\n[DEDUP_CHECK] | req_id=${reqId} | msgId=${msgId} | reason=group_message | action=DROPPED_AT_BRIDGE`
                );
                if (msgId !== 'unknown') inFlightMessages.delete(msgId);
                return;
            }

            const { phone, method: resolveMethod, lid } = resolveIdentity(msg);

            logInfo(`\n[INBOUND_NORMALIZED] | req_id=${reqId} | msgId=${msgId} | jid=${from} | phone=${phone || 'UNRESOLVED'} | sender=${sender}`);

            logInfo(
                `\n📩 [MESSAGE_RECEIVED]` +
                ` | req_id=${reqId}` +
                ` | timestamp=${recvTs}` +
                ` | jid=${from}` +
                ` | lid=${lid || 'N/A'}` +
                ` | phone=${phone || 'UNRESOLVED'}` +
                ` | resolve_method=${resolveMethod}` +
                ` | sender=${sender}` +
                ` | msgId=${msgId}` +
                ` | chars=${messageContent.length}` +
                ` | preview="${messageContent.substring(0, 80).replace(/\n/g, ' ')}"`
            );

            if (resolveMethod === 'unknown' || !phone) {
                logWarn(
                    `\n⚠️  [IDENTITY_UNRESOLVED]` +
                    ` | req_id=${reqId}` +
                    ` | jid=${from}` +
                    ` | sender=${sender}` +
                    ` | action=logging_raw_msg_for_diagnosis`
                );
                logWarn('[RAW_BAILEYS_MESSAGE]\n' + JSON.stringify({
                    key: msg.key,
                    senderPn: msg.senderPn,
                    pushName: msg.pushName,
                    messageTimestamp: msg.messageTimestamp,
                    broadcast: msg.broadcast
                }, null, 2));
            }

            const forwardPayload = {
                from: from,
                phone: phone || '',
                lid: lid || '',
                message_id: msgId,
                message: messageContent,
                sender: sender,
                isGroup: false,
                resolve_method: resolveMethod,
                timestamp: recvTs,
                request_id: reqId,
            };

            try {
                const backendUrl = process.env.BACKEND_URL || 'http://localhost:8000';
                const endpoint = `${backendUrl}/webhooks/whatsapp/incoming`;

                logStructured('BACKEND_FORWARDING_START', {
                    correlation_id: reqId,
                    endpoint: endpoint,
                    phone: phone || '',
                    jid: from
                });

                logInfo(`\n[WEBHOOK_SENT] | req_id=${reqId} | msgId=${msgId} | endpoint=${endpoint} | phone=${phone || 'UNRESOLVED'}`);

                const response = await fetchImpl(endpoint, {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/json',
                        'X-Bridge-Request-Id': reqId,
                    },
                    body: JSON.stringify(forwardPayload)
                });

                if (!response.ok) {
                    const errorBody = await response.text().catch(() => '(unreadable)');
                    logStructured('BACKEND_FORWARDING_FAILED', {
                        correlation_id: reqId,
                        status: response.status,
                        statusText: response.statusText,
                        error: errorBody.substring(0, 200)
                    });
                    logError(
                        `\n❌ [BACKEND_ERROR]` +
                        ` | req_id=${reqId}` +
                        ` | from=${from}` +
                        ` | phone=${phone}` +
                        ` | status=${response.status}` +
                        ` | statusText=${response.statusText}` +
                        ` | body=${errorBody.substring(0, 200)}`
                    );

                    failedMessagesBuffer.push({
                        payload: forwardPayload,
                        attempts: 0,
                        nextRetryTime: Date.now() + 5000,
                        msgId: msgId,
                        reqId: reqId
                    });

                    if (msgId !== 'unknown') inFlightMessages.delete(msgId);
                    return;
                }

                const data = await response.json();

                if (msgId !== 'unknown') {
                    markMessageProcessed(msgId);
                }

                logStructured('BACKEND_FORWARDING_SUCCESS', {
                    correlation_id: reqId,
                    status: response.status,
                    ai_status: data.status || 'unknown'
                });

                logInfo(
                    `\n✅ [BACKEND_RESPONSE]` +
                    ` | req_id=${reqId}` +
                    ` | timestamp=${new Date().toISOString()}` +
                    ` | from=${from}` +
                    ` | status=${data.status || 'unknown'}`
                );

                if (data.reply) {
                    logWarn(
                        `\n⚠️  [BRIDGE_REPLY_SUPPRESSED]` +
                        ` | req_id=${reqId}` +
                        ` | from=${from}` +
                        ` | reason=backend_must_send_via_outbound_queue_not_bridge_reply`
                    );
                } else {
                    logInfo(
                        `\nℹ️  [AI_PROCESSING_ASYNC]` +
                        ` | req_id=${reqId}` +
                        ` | from=${from}` +
                        ` | note=AI processes asynchronously — reply sent by backend outbound queue`
                    );
                }
            } catch (error) {
                logStructured('BACKEND_FORWARDING_FAILED', {
                    correlation_id: reqId,
                    error: error.message
                });
                logError(
                    `\n❌ [BACKEND_FORWARD_FAILED]` +
                    ` | req_id=${reqId}` +
                    ` | timestamp=${new Date().toISOString()}` +
                    ` | from=${from}` +
                    ` | error=${error.message}`
                );

                failedMessagesBuffer.push({
                    payload: forwardPayload,
                    attempts: 0,
                    nextRetryTime: Date.now() + 5000,
                    msgId: msgId,
                    reqId: reqId
                });
            } finally {
                if (msgId !== 'unknown') {
                    inFlightMessages.delete(msgId);
                }
            }
        } catch (error) {
            logError(
                `\n❌ [HANDLE_MESSAGE_ERROR]` +
                ` | req_id=${reqId}` +
                ` | timestamp=${new Date().toISOString()}` +
                ` | error=${error.message}`
            );
            if (msgId !== 'unknown') {
                inFlightMessages.delete(msgId);
            }
        }
    }

    // ─── Main connection function (single-flight + generation guarded) ────────
    async function connectToWhatsApp(trigger = 'manual') {
        if (isShuttingDown) {
            logStructured('CONNECTION_INIT_SKIPPED_SHUTDOWN', { trigger });
            return null;
        }

        // Single-flight guard: never allow overlapping socket initializations
        if (activeConnectPromise) {
            logStructured('CONNECTION_INIT_SKIPPED_IN_FLIGHT', {
                trigger,
                connection_generation: connectionGeneration
            });
            return activeConnectPromise;
        }

        activeConnectPromise = (async () => {
            clearReconnectTimer();
            connectionGeneration += 1;
            const myGen = connectionGeneration;

            await cleanup();
            if (isShuttingDown || myGen !== connectionGeneration) {
                return null;
            }

            qrCountInAttempt = 0;
            isLoggedOut = false;

            logInfo(`🔄 Initializing WhatsApp connection... (generation=${myGen}, trigger=${trigger})`);
            logStructured('CONNECTION_INIT_START', {
                generation: myGen,
                trigger
            });

            try {
                const { version } = await fetchLatestBaileysVersionImpl();
                if (isShuttingDown || myGen !== connectionGeneration) return null;

                logInfo(`📱 Using WhatsApp version: ${version.join('.')}`);

                const customLogger = pino({
                    level: 'error'
                }, {
                    write: (msg) => {
                        if (!quietLogs) process.stdout.write(msg);
                        try {
                            const logObj = JSON.parse(msg);
                            const errMessage = logObj.err?.message || '';
                            const errStack = logObj.err?.stack || '';
                            const logMsg = logObj.msg || '';

                            const isFromMe = logObj.key?.fromMe === true;
                            const hasSignalError = !isFromMe && (
                                errMessage.includes('Bad MAC') ||
                                errMessage.includes('MessageCounterError') ||
                                errMessage.includes('No matching sessions') ||
                                errMessage.includes('failed to decrypt') ||
                                errMessage.includes('decryption') ||
                                errStack.includes('Bad MAC') ||
                                errStack.includes('MessageCounterError') ||
                                errStack.includes('No matching sessions') ||
                                errStack.includes('failed to decrypt') ||
                                errStack.includes('decryption') ||
                                logMsg.includes('Bad MAC') ||
                                logMsg.includes('MessageCounterError') ||
                                logMsg.includes('No matching sessions') ||
                                logMsg.includes('failed to decrypt') ||
                                logMsg.includes('decryption')
                            );

                            if (hasSignalError) {
                                const failedJid = logObj.key?.participant || logObj.key?.remoteJid || null;
                                const msgId = logObj.key?.id;
                                if (msgId && failedJid) {
                                    decryptionFailures.set(msgId, failedJid);
                                    logInfo(`\n📥 [LOGGER_MONITOR] Logged decryption failure for msgId: ${msgId}, JID: ${failedJid}`);
                                }
                            }
                        } catch (e) {
                            // Ignore JSON parsing errors
                        }
                    }
                });

                const { state, saveCreds } = await useMultiFileAuthStateImpl(authDir);
                if (isShuttingDown || myGen !== connectionGeneration) return null;

                currentAuthCreds = state.creds;
                authKeys = makeCacheableSignalKeyStoreImpl(state.keys, customLogger);

                const credsPath = path.join(authDir, 'creds.json');
                const credsFileExists = fs.existsSync(credsPath);
                const pairedIdentity = hasPairedCredentials();

                updateReadiness('credsFileExists', credsFileExists);
                updateReadiness('credentialsLoaded', pairedIdentity);
                updateReadiness('authenticated', pairedIdentity);
                if (pairedIdentity) {
                    updateReadiness('pairingCompleted', true);
                }

                const msgRetryCounterCache = new NodeCache();

                // Cancel any stray timer scheduled during async setup before attaching new socket
                clearReconnectTimer();

                const mySock = makeWASocketImpl({
                    auth: {
                        creds: state.creds,
                        keys: authKeys
                    },
                    version: version,
                    browser: Browsers.macOS('Desktop'),
                    msgRetryCounterCache,
                    logger: customLogger,
                    connectTimeoutMs: 60000,
                    defaultQueryTimeoutMs: 60000,
                    keepAliveIntervalMs: 10000,
                    generateHighQualityLinkPreview: false,
                    patchMessageBeforeSending: (message) => message,
                    syncFullHistory: false,
                    markOnlineOnConnect: false
                });

                sock = mySock;

                // ── Connection updates ────────────────────────────────────
                mySock.ev.on('connection.update', async (update) => {
                    if (isShuttingDown || myGen !== connectionGeneration || sock !== mySock) {
                        logStructured('STALE_SOCKET_EVENT_IGNORED', {
                            event: 'connection.update',
                            event_generation: myGen,
                            current_generation: connectionGeneration
                        });
                        return;
                    }

                    const { connection, lastDisconnect, qr, isNewLogin } = update;

                    if (typeof qr === 'string' && qr.length > 0) {
                        const previousStatus = qrState.status;
                        const previousGen = qrState.generation;
                        if (previousStatus === 'pending' && previousGen > 0) {
                            logStructured('QR_REPLACED', {
                                previous_qr_generation: previousGen,
                                next_qr_generation: previousGen + 1,
                                connection_generation: myGen
                            });
                        }

                        qrCountInAttempt += 1;
                        qrState.generation += 1;
                        const now = Date.now();
                        const ttlMs = qrCountInAttempt === 1 ? QR_FIRST_TIMEOUT_MS : QR_SUBSEQUENT_TIMEOUT_MS;
                        qrState.status = 'pending';
                        qrState.generatedAt = now;
                        qrState.expiresAt = now + ttlMs;
                        qrState.expiredAt = null;

                        // Generating a QR means waiting for scan — NEVER authenticated or linked
                        updateReadiness('qrPending', true);
                        updateReadiness('qrExpired', false);

                        logStructured('QR_GENERATED', {
                            qr_generation: qrState.generation,
                            qr_sequence_in_attempt: qrCountInAttempt,
                            qr_generated_at: new Date(qrState.generatedAt).toISOString(),
                            qr_expires_at: new Date(qrState.expiresAt).toISOString(),
                            ttl_ms: ttlMs,
                            connection_generation: myGen
                        });

                        scheduleQrExpiryTimer(qrState.generation, ttlMs);

                        if (!quietLogs) {
                            console.log('\n📱 SCAN THIS QR CODE WITH YOUR WHATSAPP:\n');
                            qrcodeGenerator.generate(qr, { small: true });
                            console.log('\n💡 Tip: Open WhatsApp > Linked Devices > Link a Device\n');
                        } else {
                            // Still invoke custom QR renderer in tests if provided
                            if (options.qrcode && typeof options.qrcode.generate === 'function') {
                                options.qrcode.generate(qr, { small: true });
                            }
                        }
                    }

                    if (isNewLogin === true) {
                        clearQrExpiryTimer();
                        qrState.status = 'paired';
                        qrState.pairedAt = Date.now();
                        freshQrLinked = true;
                        freshQrTime = Date.now();
                        updateReadiness('qrPending', false);
                        updateReadiness('qrExpired', false);
                        updateReadiness('pairingCompleted', true);
                        updateReadiness('credentialsLoaded', hasPairedCredentials() || true);
                        updateReadiness('authenticated', true);

                        logStructured('QR_PAIRING_COMPLETED', {
                            qr_generation: qrState.generation,
                            qr_paired_at: new Date(qrState.pairedAt).toISOString(),
                            connection_generation: myGen
                        });
                        logInfo('✅ [QR_PAIRING_COMPLETED] Device paired successfully; awaiting socket open...');
                    }

                    if (connection === 'open') {
                        clearQrExpiryTimer();
                        clearReconnectTimer();
                        isConnected = true;
                        isLoggedOut = false;
                        lastDisconnectCode = null;
                        lastDisconnectReason = null;
                        lastStreamError = false;

                        if (qrState.status === 'pending') {
                            qrState.status = 'paired';
                            qrState.pairedAt = Date.now();
                            freshQrLinked = true;
                            freshQrTime = Date.now();
                            logStructured('QR_PAIRING_COMPLETED', {
                                qr_generation: qrState.generation,
                                qr_paired_at: new Date(qrState.pairedAt).toISOString(),
                                connection_generation: myGen,
                                source: 'connection_open'
                            });
                        }

                        updateReadiness('qrPending', false);
                        updateReadiness('qrExpired', false);
                        updateReadiness('pairingCompleted', true);
                        updateReadiness('credentialsLoaded', true);
                        updateReadiness('authenticated', true);
                        updateReadiness('sessionReady', true);
                        updateReadiness('socketConnected', true);

                        connectionAttempts = 0;
                        signalErrorAttempts = 0;
                        jidSignalErrors.clear();
                        logStructured('BAILEYS_CONNECTION_OPEN', {
                            status: 'connected',
                            generation: myGen
                        });
                        logInfo('\n✅ WhatsApp connected successfully!\n');

                        logInfo('🧹 [GROUP_CACHE] Clearing group ID cache on connection open...');
                        for (const prop of Object.keys(resolvedGroupIds)) {
                            delete resolvedGroupIds[prop];
                        }
                        groupId = null;

                        await findGroup(myGen);
                    }

                    if (connection === 'close') {
                        isConnected = false;
                        groupId = null;
                        updateReadiness('socketConnected', false);
                        updateReadiness('groupsLoaded', false);
                        updateReadiness('sessionReady', false);

                        const errorObj = lastDisconnect?.error;
                        const statusCode = errorObj?.output?.statusCode;
                        const errorMessage = errorObj?.message || '';
                        const errorStack = errorObj?.stack || '';

                        lastDisconnectCode = statusCode ?? null;
                        lastDisconnectReason = errorMessage || null;
                        lastDisconnectAt = new Date().toISOString();

                        const isSignalError = (
                            errorMessage.includes('Bad MAC') ||
                            errorMessage.includes('MessageCounterError') ||
                            errorMessage.includes('No matching sessions') ||
                            errorMessage.includes('session') ||
                            errorStack.includes('Bad MAC') ||
                            errorStack.includes('MessageCounterError') ||
                            errorStack.includes('No matching sessions')
                        );
                        lastStreamError = Boolean(isSignalError || errorMessage.includes('Stream Errored'));

                        const isQrTimeout = (
                            statusCode === DisconnectReason.timedOut &&
                            (
                                errorMessage.includes('QR refs attempts ended') ||
                                qrState.status === 'pending' ||
                                !hasPairedCredentials()
                            )
                        );

                        const willAutoRetry =
                            statusCode !== DisconnectReason.loggedOut &&
                            !isQrTimeout;

                        const nextAttemptNum = connectionAttempts + 1;
                        const nextWaitMs = willAutoRetry
                            ? (
                                statusCode === DisconnectReason.restartRequired
                                    ? RESTART_REQUIRED_DELAY_MS
                                    : (reconnectDelayFn
                                        ? reconnectDelayFn(nextAttemptNum, statusCode)
                                        : Math.min(5000 * Math.min(nextAttemptNum, 12), 300000))
                            )
                            : 0;

                        logStructured('BAILEYS_CONNECTION_CLOSE', {
                            status: 'disconnected',
                            statusCode: statusCode,
                            errorMessage: errorMessage,
                            connectionAttempts: connectionAttempts,
                            generation: myGen,
                            willRetry: willAutoRetry,
                            nextRetryInMs: nextWaitMs,
                            credentials_preserved: true
                        });
                        logInfo(
                            `\n❌ Connection closed. Code: ${statusCode} | Error: ${errorMessage} | ` +
                            `attempt=${connectionAttempts} | willRetry=${willAutoRetry} | ` +
                            `nextRetryIn=${nextWaitMs / 1000}s`
                        );

                        // 1. Confirmed logout (401): hard stop, preserve files for operator inspection
                        if (statusCode === DisconnectReason.loggedOut) {
                            clearQrExpiryTimer();
                            clearReconnectTimer();
                            isLoggedOut = true;
                            freshQrLinked = false;
                            updateReadiness('authenticated', false);
                            updateReadiness('credentialsLoaded', false);
                            updateReadiness('pairingCompleted', false);
                            updateReadiness('qrPending', false);
                            await cleanup();
                            logInfo('🔐 Logged out (401). Preserving auth_info for operator inspection; manual backup & re-pairing required.');
                            logStructured('BAILEYS_LOGGED_OUT', {
                                action: 'operator_backup_and_repair_required',
                                credentials_preserved: true,
                                generation: myGen
                            });
                            return;
                        }

                        // 2. QR pairing timeout (408 QR refs attempts ended / unpaired timeout):
                        //    Mark QR expired and stop uncontrolled reconnect/QR loop.
                        if (isQrTimeout) {
                            clearQrExpiryTimer();
                            clearReconnectTimer();
                            qrState.status = 'expired';
                            qrState.expiredAt = Date.now();
                            freshQrLinked = false;
                            updateReadiness('qrPending', false);
                            updateReadiness('qrExpired', true);
                            await cleanup();
                            logStructured('QR_EXPIRED', {
                                qr_generation: qrState.generation,
                                qr_generated_at: qrState.generatedAt ? new Date(qrState.generatedAt).toISOString() : null,
                                qr_expired_at: new Date(qrState.expiredAt).toISOString(),
                                statusCode: statusCode,
                                reason: errorMessage || 'qr_timeout',
                                generation: myGen,
                                willRetry: false
                            });
                            logWarn('⌛ [QR_PAIRING_TIMEOUT] QR refs attempts ended. Stopping automatic QR reconnect loop; operator pairing trigger required.');
                            return;
                        }

                        // 3. Signal protocol errors: preserve credentials, unified backoff
                        if (isSignalError) {
                            logError('⚠️ [SIGNAL_ERROR_DETECTED] Scheduling recovery with exponential backoff (credentials preserved)...');
                            handleSignalError(null, errorMessage);
                            return;
                        }

                        // 4. badSession (500): NEVER delete creds.json automatically!
                        if (statusCode === DisconnectReason.badSession) {
                            logError(
                                `❌ [BAD_SESSION_DETECTED] Baileys reports badSession (code=${statusCode}, msg="${errorMessage}"). ` +
                                'Preserving creds.json and auth_info; scheduling controlled backoff reconnect.'
                            );
                            logStructured('BAD_SESSION_DETECTED', {
                                statusCode,
                                errorMessage,
                                credentials_preserved: true,
                                generation: myGen
                            });
                        }

                        // 5. restartRequired (515): expected right after QR pairing; reconnect promptly
                        if (statusCode === DisconnectReason.restartRequired) {
                            logInfo('🔄 [RESTART_REQUIRED] Restarting stream to complete session initialization...');
                            scheduleReconnect(RESTART_REQUIRED_DELAY_MS, 'restart_required', { statusCode });
                            return;
                        }

                        // 6. Other transient disconnects: single exponential backoff reconnect
                        connectionAttempts++;
                        const waitTime = reconnectDelayFn
                            ? reconnectDelayFn(connectionAttempts, statusCode)
                            : Math.min(5000 * Math.min(connectionAttempts, 12), 300000);
                        const logFn = connectionAttempts > 10 ? logWarn : logInfo;
                        logFn(`🔄 Reconnecting in ${waitTime / 1000}s... (Attempt ${connectionAttempts})`);
                        scheduleReconnect(waitTime, statusCode === DisconnectReason.badSession ? 'bad_session_backoff' : 'transient_disconnect', {
                            statusCode,
                            connectionAttempts
                        });
                    }
                });

                // ── Credentials update + pre-key health check ─────────────
                mySock.ev.on('creds.update', async () => {
                    if (isShuttingDown || myGen !== connectionGeneration || sock !== mySock) return;
                    await saveCreds();
                    try {
                        const credsNowExists = fs.existsSync(path.join(authDir, 'creds.json'));
                        updateReadiness('credsFileExists', credsNowExists);
                        if (hasPairedCredentials()) {
                            updateReadiness('credentialsLoaded', true);
                            updateReadiness('authenticated', !isLoggedOut);
                        }

                        const preKeyFiles = fs.existsSync(authDir)
                            ? fs.readdirSync(authDir).filter(f => f.startsWith('pre-key-')).length
                            : -1;
                        if (preKeyFiles !== -1 && preKeyFiles < 10) {
                            logWarn(
                                `⚠️ [PREKEY_LOW] | pre_key_count=${preKeyFiles} | ` +
                                'threshold=10 | action=MONITOR | note=Pre-key count critically low, ' +
                                'session refresh may fail for new contacts. Consider restarting the bridge.'
                            );
                            logStructured('PREKEY_LOW', { pre_key_count: preKeyFiles, threshold: 10 });
                        }
                    } catch (_pkErr) {
                        // Pre-key check is best-effort — never let it crash credentials save
                    }
                });

                // ── Contacts upsert — populate LID → Phone map ────────────
                mySock.ev.on('contacts.upsert', (contacts) => {
                    if (isShuttingDown || myGen !== connectionGeneration || sock !== mySock) return;
                    let newMappings = 0;
                    for (const contact of contacts) {
                        const id = contact.id || '';
                        const contactLid = contact.lid || '';
                        if (contactLid && id && !id.endsWith('@lid') && !id.endsWith('@g.us')) {
                            storeLidMapping(contactLid, id);
                            newMappings++;
                        }
                    }
                    if (newMappings > 0) {
                        logInfo(
                            `\n🗺️  [CONTACTS_SYNCED]` +
                            ` | total_contacts=${contacts.length}` +
                            ` | new_lid_mappings=${newMappings}` +
                            ` | map_size=${Object.keys(lidToPhone).length}`
                        );
                    }
                });

                // ── messages.upsert ───────────────────────────────────────
                mySock.ev.on('messages.upsert', async ({ messages, type }) => {
                    if (isShuttingDown || myGen !== connectionGeneration || sock !== mySock) return;
                    logInfo(`\n📥 [UPSERT_ENTER] | type=${type} | count=${messages.length}`);

                    if (type !== 'notify' && type !== 'append') {
                        logInfo(
                            `\n⏭️  [UPSERT_EXIT] | type=${type} | count=${messages.length} | reason=unsupported_upsert_type | action=SKIPPED`
                        );
                        return;
                    }

                    for (const msg of messages) {
                        const tempMsgId = msg.key?.id || 'unknown';
                        logInfo(`\n🔍 [MESSAGE_PROCESS_ENTER] | msgId=${tempMsgId} | type=${type}`);

                        if (msg.key?.fromMe) {
                            logInfo(`\n⏭️  [MESSAGE_PROCESS_EXIT] | msgId=${tempMsgId} | reason=fromMe | action=SKIPPED`);
                            continue;
                        }

                        if (type === 'notify' && tempMsgId !== 'unknown' && decryptionFailures.has(tempMsgId)) {
                            const failedJid = decryptionFailures.get(tempMsgId);
                            logError(`\n⚠️ [UPSERT_MONITOR] Real-time message ${tempMsgId} failed decryption. Triggering session recovery for JID: ${failedJid}...`);
                            decryptionFailures.del(tempMsgId);
                            handleSignalError(failedJid);
                        }

                        if (tempMsgId !== 'unknown') {
                            decryptionFailures.del(tempMsgId);
                        }

                        const content = getRawMessageContent(msg.message);
                        if (!content) {
                            logInfo(`\n⏭️  [MESSAGE_PROCESS_EXIT] | msgId=${tempMsgId} | reason=empty_unwrapped_message | action=SKIPPED`);
                            continue;
                        }

                        await handleIncomingMessage(msg);
                        if (msg.key?.remoteJid) {
                            jidSignalErrors.delete(msg.key.remoteJid);
                        }
                        logInfo(`\n✅ [MESSAGE_PROCESS_EXIT] | msgId=${tempMsgId} | status=processed`);
                    }
                    logInfo(`\n📥 [UPSERT_EXIT] | type=${type} | status=completed`);
                });

                return mySock;
            } catch (error) {
                logError('Fatal connection error:', error);
                logStructured('CONNECTION_INIT_ERROR', {
                    generation: myGen,
                    error: error.message
                });
                if (!isShuttingDown && !isLoggedOut && connectionAttempts < MAX_ATTEMPTS) {
                    connectionAttempts++;
                    const waitTime = reconnectDelayFn
                        ? reconnectDelayFn(connectionAttempts, 'init_error')
                        : Math.min(10000 * connectionAttempts, 60000);
                    logInfo(`🔄 Retrying in ${waitTime / 1000}s...`);
                    scheduleReconnect(waitTime, 'init_error', { error: error.message });
                }
                return null;
            }
        })().finally(() => {
            activeConnectPromise = null;
        });

        return activeConnectPromise;
    }

    // ─── API Routes ───────────────────────────────────────────────────────────

    logStructured('ROUTE_REGISTERED', { method: 'GET', path: '/status' });
    app.get('/status', (req, res) => {
        res.json({
            status: isConnected ? 'connected' : 'disconnected',
            bridge_ready: readinessState.bridgeReady,
            fresh_qr_linked: isFreshQrLinked(),
            http_running: readinessState.httpRunning,
            creds_file_exists: readinessState.credsFileExists,
            credentials_loaded: readinessState.credentialsLoaded,
            authenticated: readinessState.authenticated,
            pairing_completed: readinessState.pairingCompleted,
            qr_pending: readinessState.qrPending,
            qr_expired: readinessState.qrExpired,
            qr_state: qrState.status,
            qr_generation: qrState.generation,
            qr_generated_at: qrState.generatedAt ? new Date(qrState.generatedAt).toISOString() : null,
            qr_expires_at: qrState.expiresAt ? new Date(qrState.expiresAt).toISOString() : null,
            socket_connected: readinessState.socketConnected,
            groups_loaded: readinessState.groupsLoaded,
            lid_map_loaded: readinessState.lidMapLoaded,
            session_ready: readinessState.sessionReady,
            reconnecting: Boolean(reconnectTimer),
            logged_out: isLoggedOut,
            stream_error: lastStreamError,
            last_disconnect_code: lastDisconnectCode,
            last_disconnect_reason: lastDisconnectReason,
            last_disconnect_at: lastDisconnectAt,
            connection_generation: connectionGeneration,
            groupId: groupId,
            groupName: TARGET_GROUP_NAME,
            uptime: process.uptime(),
            lid_map_size: Object.keys(lidToPhone).length,
            persistent_dedup_ids: persistentProcessedIds.size,
            connection_attempts: connectionAttempts,
            signal_error_attempts: signalErrorAttempts,
            code_hash: getCodeHash(),
        });
    });

    logStructured('ROUTE_REGISTERED', { method: 'GET', path: '/groups' });
    app.get('/groups', async (req, res) => {
        if (!isConnected || !sock) {
            return res.status(503).json({ error: 'WhatsApp not connected', code: 'AUTH_SESSION_FAILED' });
        }
        try {
            const groups = await sock.groupFetchAllParticipating();
            const groupList = Object.values(groups).map(g => ({
                id: g.id,
                subject: g.subject,
                participantCount: g.participants?.length || 0,
            }));
            res.json({ groups: groupList, count: groupList.length });
        } catch (error) {
            res.status(500).json({ error: error.message, code: 'BAILEYS_SEND_FAILED' });
        }
    });

    logStructured('ROUTE_REGISTERED', { method: 'GET', path: '/lid-map' });
    app.get('/lid-map', (req, res) => {
        res.json({
            lid_map: lidToPhone,
            count: Object.keys(lidToPhone).length
        });
    });

    logStructured('ROUTE_REGISTERED', { method: 'POST', path: '/send' });
    app.post('/send', async (req, res) => {
        const correlationId = req.headers['x-correlation-id'] || req.headers['x-request-id'] || '';
        const queueEventId = req.headers['x-queue-event-id'] || '';

        logStructured('SEND_REQUEST_RECEIVED', {
            correlation_id: correlationId,
            queue_event_id: queueEventId,
            to: req.body.to || 'group',
            group_name: req.body.group_name || '',
            message_length: req.body.message ? req.body.message.length : 0
        });

        try {
            const { to, message, group_name, group_jid, groupId: bodyGroupId } = req.body;
            const requestedGroupJid = (typeof group_jid === 'string' && group_jid.endsWith('@g.us'))
                ? group_jid.trim()
                : ((typeof bodyGroupId === 'string' && bodyGroupId.endsWith('@g.us')) ? bodyGroupId.trim() : null);

            logStructured('SEND_PAYLOAD_PARSED', {
                correlation_id: correlationId,
                queue_event_id: queueEventId,
                to: to || null,
                group_name: group_name || null,
                message_length: message ? message.length : 0
            });

            if (!readinessState.bridgeReady || !sock) {
                const notReadyReason = Object.keys(readinessState)
                    .filter(k => k !== 'bridgeReady' && !readinessState[k])
                    .join(', ') || 'WhatsApp not connected';
                logStructured('SEND_REQUEST_FAILED', {
                    correlation_id: correlationId,
                    queue_event_id: queueEventId,
                    status: 503,
                    code: 'AUTH_SESSION_FAILED',
                    reason: `Bridge not ready: ${notReadyReason}`
                });
                const body = { error: `WhatsApp not connected (${notReadyReason})`, code: 'AUTH_SESSION_FAILED' };
                logStructured('SEND_RESPONSE_SENT', {
                    correlation_id: correlationId,
                    queue_event_id: queueEventId,
                    status: 503,
                    body: body
                });
                return res.status(503).json(body);
            }

            if (!message) {
                logStructured('SEND_REQUEST_FAILED', {
                    correlation_id: correlationId,
                    queue_event_id: queueEventId,
                    status: 400,
                    code: 'PAYLOAD_VALIDATION_FAILED',
                    reason: 'message is required'
                });
                const body = { error: 'message is required', code: 'PAYLOAD_VALIDATION_FAILED' };
                logStructured('SEND_RESPONSE_SENT', {
                    correlation_id: correlationId,
                    queue_event_id: queueEventId,
                    status: 400,
                    body: body
                });
                return res.status(400).json(body);
            }

            let result;
            if (group_name || requestedGroupJid) {
                const lookupKey = String(group_name || requestedGroupJid).trim();
                const cacheKey = lookupKey.toLowerCase();
                logStructured('SEND_GROUP_RESOLUTION_START', {
                    correlation_id: correlationId,
                    queue_event_id: queueEventId,
                    group_name: group_name || null,
                    requested_group_jid: requestedGroupJid || null,
                });

                let resolvedJid = resolvedGroupIds[cacheKey] || null;
                if (!resolvedJid && requestedGroupJid) {
                    try {
                        const participating = await sock.groupFetchAllParticipating();
                        if (participating && participating[requestedGroupJid]) {
                            resolvedJid = requestedGroupJid;
                        } else {
                            logWarn(`⚠️ [GROUP_JID_STALE] Requested JID ${requestedGroupJid} not in participating groups; falling back to name lookup.`);
                        }
                    } catch (lookupErr) {
                        logError('[GROUP_JID_VERIFY_ERROR]', lookupErr.message);
                    }
                }
                if (!resolvedJid && group_name) {
                    resolvedJid = await resolveGroupByName(group_name);
                }
                if (resolvedJid) {
                    resolvedGroupIds[cacheKey] = resolvedJid;
                    if (group_name && group_name.trim().toLowerCase() === TARGET_GROUP_NAME.trim().toLowerCase()) {
                        groupId = resolvedJid;
                    }
                }

                logStructured('SEND_GROUP_RESOLUTION_RESULT', {
                    correlation_id: correlationId,
                    queue_event_id: queueEventId,
                    group_name: group_name || null,
                    resolved_jid: resolvedJid || null
                });

                if (!resolvedJid) {
                    logStructured('SEND_REQUEST_FAILED', {
                        correlation_id: correlationId,
                        queue_event_id: queueEventId,
                        status: 404,
                        code: 'GROUP_NOT_FOUND',
                        reason: `Group "${lookupKey}" not found.`
                    });
                    const body = { error: `Group "${lookupKey}" not found.`, code: 'GROUP_NOT_FOUND' };
                    logStructured('SEND_RESPONSE_SENT', {
                        correlation_id: correlationId,
                        queue_event_id: queueEventId,
                        status: 404,
                        body: body
                    });
                    return res.status(404).json(body);
                }

                result = await sendMessage(resolvedJid, message, correlationId, queueEventId);
            } else if (to) {
                result = await sendMessage(to, message, correlationId, queueEventId);
            } else {
                logStructured('SEND_REQUEST_FAILED', {
                    correlation_id: correlationId,
                    queue_event_id: queueEventId,
                    status: 400,
                    code: 'PAYLOAD_VALIDATION_FAILED',
                    reason: '"to" or "group_name" is required'
                });
                const body = { error: '"to" or "group_name" is required', code: 'PAYLOAD_VALIDATION_FAILED' };
                logStructured('SEND_RESPONSE_SENT', {
                    correlation_id: correlationId,
                    queue_event_id: queueEventId,
                    status: 400,
                    body: body
                });
                return res.status(400).json(body);
            }

            logStructured('SEND_REQUEST_SUCCESS', {
                correlation_id: correlationId,
                queue_event_id: queueEventId,
                status: 200,
                messageId: result.messageId
            });

            const successBody = { success: true, ...result };
            logStructured('SEND_RESPONSE_SENT', {
                correlation_id: correlationId,
                queue_event_id: queueEventId,
                status: 200,
                body: successBody
            });
            res.json(successBody);
        } catch (error) {
            const isSignalError = (
                error.message.includes('Bad MAC') ||
                error.message.includes('MessageCounterError') ||
                error.message.includes('No matching sessions') ||
                error.message.includes('session')
            );
            const errCode = isSignalError ? 'AUTH_SESSION_FAILED' : 'BAILEYS_SEND_FAILED';

            logStructured('SEND_REQUEST_FAILED', {
                correlation_id: correlationId,
                queue_event_id: queueEventId,
                status: 500,
                code: errCode,
                reason: error.message
            });

            const errorBody = { error: error.message, code: errCode };
            logStructured('SEND_RESPONSE_SENT', {
                correlation_id: correlationId,
                queue_event_id: queueEventId,
                status: 500,
                body: errorBody
            });
            res.status(500).json(errorBody);
        }
    });

    logStructured('ROUTE_REGISTERED', { method: 'POST', path: '/typing' });
    app.post('/typing', async (req, res) => {
        const correlationId = req.headers['x-correlation-id'] || req.headers['x-request-id'] || '';
        try {
            const { to, phone, is_typing } = req.body;
            const target = to || phone;
            if (!target || !sock || !isConnected) {
                return res.json({ success: false, reason: 'socket_not_connected_or_empty_target' });
            }
            let jid = target;
            if (!jid.includes('@')) {
                const clean = jid.replace(/\D/g, '');
                jid = `${clean}@s.whatsapp.net`;
            }
            const presence = is_typing === false ? 'paused' : 'composing';
            await sock.sendPresenceUpdate(presence, jid);
            logStructured('TYPING_INDICATOR_SENT', { correlation_id: correlationId, jid, presence });
            res.json({ success: true, presence });
        } catch (err) {
            logStructured('TYPING_INDICATOR_ERROR', { correlation_id: correlationId, error: err.message });
            res.json({ success: false, error: err.message });
        }
    });

    logStructured('ROUTE_REGISTERED', { method: 'GET', path: '/health' });
    app.get('/health', (req, res) => {
        res.json({
            status: readinessState.bridgeReady ? 'healthy' : 'degraded',
            connected: isConnected,
            bridge_ready: readinessState.bridgeReady,
            http_running: readinessState.httpRunning,
            credentials_loaded: readinessState.credentialsLoaded,
            authenticated: readinessState.authenticated,
            pairing_completed: readinessState.pairingCompleted,
            qr_pending: readinessState.qrPending,
            qr_expired: readinessState.qrExpired,
            qr_state: qrState.status,
            socket_connected: readinessState.socketConnected,
            groups_loaded: readinessState.groupsLoaded,
            session_ready: readinessState.sessionReady,
            reconnecting: Boolean(reconnectTimer),
            logged_out: isLoggedOut,
            fresh_qr_linked: isFreshQrLinked(),
            uptime_seconds: Math.floor(process.uptime()),
            lid_map_size: Object.keys(lidToPhone).length,
            dedup_cache_size: processedMessagesCache.keys().length,
            dedup_persistent_size: persistentProcessedIds.size,
            connection_attempts: connectionAttempts,
            signal_error_attempts: signalErrorAttempts,
            code_hash: getCodeHash(),
        });
    });

    app.use((req, res) => {
        logStructured('ROUTE_NOT_FOUND', {
            method: req.method,
            path: req.path,
            status: 404
        });
        res.status(404).json({ error: 'Route not found', code: 'ROUTE_404' });
    });

    function startHttpServer(listenPort = PORT) {
        return new Promise((resolve) => {
            if (httpServer) {
                resolve(httpServer);
                return;
            }
            httpServer = app.listen(listenPort, () => {
                updateReadiness('httpRunning', true);
                resolve(httpServer);
            });
        });
    }

    async function start({ connect = true } = {}) {
        isShuttingDown = false;
        loadPersistentIds();
        if (!retryWorkerInterval) {
            retryWorkerInterval = setInterval(processRetryBuffer, 5000);
            if (typeof retryWorkerInterval.unref === 'function') retryWorkerInterval.unref();
        }
        await startHttpServer(PORT);

        const actualPort = httpServer?.address()?.port || PORT;
        logStructured('BRIDGE_STARTUP', {
            message: `WhatsApp Bridge running on http://localhost:${actualPort}`,
            port: actualPort,
            status_endpoint: `http://localhost:${actualPort}/status`,
            groups_endpoint: `http://localhost:${actualPort}/groups`,
            lid_map_endpoint: `http://localhost:${actualPort}/lid-map`,
            health_endpoint: `http://localhost:${actualPort}/health`
        });

        logInfo(`\n🚀 WhatsApp Bridge running on http://localhost:${actualPort}`);
        logInfo(`📱 Status endpoint: http://localhost:${actualPort}/status`);
        logInfo(`👥 Groups endpoint: http://localhost:${actualPort}/groups`);
        logInfo(`🗺️  LID map: http://localhost:${actualPort}/lid-map`);
        logInfo(`❤️  Health: http://localhost:${actualPort}/health`);

        if (connect) {
            logInfo('\n🔄 Starting WhatsApp connection...\n');
            await connectToWhatsApp('startup');
        }
        return httpServer;
    }

    async function stop() {
        isShuttingDown = true;
        clearReconnectTimer();
        clearQrExpiryTimer();
        if (retryWorkerInterval) {
            clearInterval(retryWorkerInterval);
            retryWorkerInterval = null;
        }
        if (_persistTimer) {
            clearTimeout(_persistTimer);
            _persistTimer = null;
        }
        if (_persistIdsTimer) {
            clearTimeout(_persistIdsTimer);
            _persistIdsTimer = null;
        }

        await cleanup();

        if (httpServer) {
            await new Promise((resolve) => {
                httpServer.close(() => resolve());
            });
            httpServer = null;
        }
        updateReadiness('httpRunning', false);
    }

    return {
        app,
        start,
        stop,
        startHttpServer,
        connectToWhatsApp,
        cleanup,
        scheduleReconnect,
        clearReconnectTimer,
        handleSignalError,
        backupAuthState: () => backupAuthState(authDir),
        performAuthorizedAuthReset,
        getState: () => ({
            sock,
            isConnected,
            isLoggedOut,
            isShuttingDown,
            groupId,
            connectionGeneration,
            connectionAttempts,
            signalErrorAttempts,
            hasReconnectTimer: Boolean(reconnectTimer),
            qrState: { ...qrState },
            readinessState: { ...readinessState },
            freshQrLinked: isFreshQrLinked(),
        }),
    };
}

// ─── Production entrypoint ────────────────────────────────────────────────────
if (require.main === module) {
    acquireLock();
    const bridge = createBridge();

    const shutdown = async (signal) => {
        console.log(`\n\n🛑 Shutting down (${signal})...`);
        releaseLock();
        try {
            // NOTE: We intentionally do NOT send a shutdown message to the group.
            // The Crm Testing group is protected — only CRM_NOTIFICATION messages
            // are permitted. A bot-offline status message violates this policy.
            await bridge.stop();
        } catch (_) {
            // ignore shutdown error
        }
        process.exit(0);
    };

    process.on('SIGINT', () => shutdown('SIGINT'));
    process.on('SIGTERM', () => shutdown('SIGTERM'));
    process.on('exit', () => {
        releaseLock();
    });
    process.on('uncaughtException', (err) => {
        console.error('🔥 [UNCAUGHT_EXCEPTION] Prevented crash:', err.message, err.stack);
    });
    process.on('unhandledRejection', (reason) => {
        console.error('🔥 [UNHANDLED_REJECTION] Prevented crash:', reason);
    });

    bridge.start().catch((err) => {
        console.error('🔥 [BRIDGE_START_FAILED]', err);
    });
}

module.exports = {
    createBridge,
    backupAuthState,
    DisconnectReason,
    acquireLock,
    releaseLock,
    getCodeHash,
    sanitizeText,
    getSessionIdFromJid,
    getRawMessageContent,
    extractMessageText,
};
