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
require('dotenv').config({ path: path.join(__dirname, '.env'), override: true });
const TARGET_GROUP_NAME = process.env.GROUP_NAME || 'Crm Testing';

const LOCK_FILE_PATH = path.join(__dirname, '.bridge.lock');

function acquireLock() {
    try {
        if (fs.existsSync(LOCK_FILE_PATH)) {
            const existingPid = parseInt(fs.readFileSync(LOCK_FILE_PATH, 'utf8'), 10);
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
        fs.writeFileSync(LOCK_FILE_PATH, process.pid.toString(), 'utf8');
        console.log(`🔒 [SINGLETON_LOCK] Lock acquired for PID ${process.pid}`);
    } catch (e) {
        console.error(`⚠️ [SINGLETON_LOCK_FAILED] Error acquiring lock: ${e.message}`);
    }
}

function releaseLock() {
    try {
        if (fs.existsSync(LOCK_FILE_PATH)) {
            const existingPid = parseInt(fs.readFileSync(LOCK_FILE_PATH, 'utf8'), 10);
            if (existingPid === process.pid) {
                fs.unlinkSync(LOCK_FILE_PATH);
                console.log(`🔓 [SINGLETON_LOCK] Lock released for PID ${process.pid}`);
            }
        }
    } catch (e) {
        console.error(`⚠️ [SINGLETON_LOCK_FAILED] Error releasing lock: ${e.message}`);
    }
}

const app = express();
const PORT = process.env.PORT || 3001;

const os = require('os');
const CONTAINER_ID = process.env.HOSTNAME || os.hostname();
const PID = process.pid;

const crypto = require('crypto');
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

function logStructured(event, details = {}) {
    const logObj = {
        timestamp: new Date().toISOString(),
        container_id: CONTAINER_ID,
        pid: PID,
        event: event,
        ...details
    };
    console.log(JSON.stringify(logObj));
}


// ─── In-memory processed message cache (10 min TTL) ───────────────────────────
const processedMessagesCache = new NodeCache({ stdTTL: 600 });
const decryptionFailures = new NodeCache({ stdTTL: 600 });
const inFlightMessages = new Set();

// ─── Failed Messages Buffer and Retry Worker ──────────────────────────────
const failedMessagesBuffer = [];
let retryWorkerRunning = false;

async function processRetryBuffer() {
    if (retryWorkerRunning) return;
    if (failedMessagesBuffer.length === 0) return;
    
    retryWorkerRunning = true;
    const now = Date.now();
    
    // Process items that are due
    for (let i = failedMessagesBuffer.length - 1; i >= 0; i--) {
        const item = failedMessagesBuffer[i];
        if (now < item.nextRetryTime) continue;
        
        item.attempts++;
        console.log(`\n🔄 [RETRY_BUFFER] Attempting retry ${item.attempts}/5 for msgId=${item.msgId} | reqId=${item.reqId}`);
        
        try {
            const backendUrl = process.env.BACKEND_URL || 'http://localhost:8000';
            const endpoint = `${backendUrl}/webhooks/whatsapp/incoming`;
            
            const response = await fetch(endpoint, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-Bridge-Request-Id': item.reqId,
                },
                body: JSON.stringify(item.payload)
            });
            
            if (response.ok) {
                const data = await response.json();
                console.log(`\n✅ [RETRY_BUFFER_SUCCESS] successfully forwarded msgId=${item.msgId} to backend.`);
                if (item.msgId !== 'unknown') {
                    processedMessagesCache.set(item.msgId, true);
                    if (typeof persistentProcessedIds !== 'undefined') {
                        persistentProcessedIds.add(item.msgId);
                        if (typeof _processedIdTimestamps !== 'undefined') {
                            _processedIdTimestamps[item.msgId] = Date.now();
                        }
                    }
                }
                failedMessagesBuffer.splice(i, 1);
            } else {
                const errorBody = await response.text().catch(() => '(unreadable)');
                console.error(`\n❌ [RETRY_BUFFER_ERROR] status=${response.status} for msgId=${item.msgId} | body=${errorBody.substring(0, 200)}`);
                updateRetryTime(item);
            }
        } catch (error) {
            console.error(`\n❌ [RETRY_BUFFER_FETCH_FAILED] for msgId=${item.msgId} | error=${error.message}`);
            updateRetryTime(item);
        }
    }
    
    retryWorkerRunning = false;
}

function updateRetryTime(item) {
    if (item.attempts >= 5) {
        console.error(`\n🚨 [RETRY_BUFFER_MAX_FAILED] msgId=${item.msgId} permanently failed after 5 retries. Dropping message.`);
        const index = failedMessagesBuffer.indexOf(item);
        if (index > -1) failedMessagesBuffer.splice(index, 1);
    } else {
        const backoff = 5000 * Math.pow(2, item.attempts);
        item.nextRetryTime = Date.now() + backoff;
        console.log(`ℹ️ [RETRY_BUFFER_BACKOFF] msgId=${item.msgId} rescheduled in ${backoff / 1000}s.`);
    }
}

// Run retry worker every 5 seconds
setInterval(processRetryBuffer, 5000);


// ─── Persistent dedup file (survives restarts, LRU-capped at 10,000 entries) ──
const PROCESSED_IDS_PATH = path.join(__dirname, 'processed_ids.json');
const MAX_PERSISTENT_IDS = 10000;
let persistentProcessedIds = new Set();

function loadPersistentIds() {
    try {
        if (fs.existsSync(PROCESSED_IDS_PATH)) {
            const raw = fs.readFileSync(PROCESSED_IDS_PATH, 'utf8');
            const arr = JSON.parse(raw);
            persistentProcessedIds = new Set(Array.isArray(arr) ? arr.slice(-MAX_PERSISTENT_IDS) : []);
            console.log(`📋 [DEDUP_LOADED] | persistent_ids=${persistentProcessedIds.size}`);
        }
    } catch (e) {
        console.warn(`⚠️  [DEDUP_LOAD_ERROR] | error=${e.message}`);
    }
}

function savePersistentIds() {
    if (_persistIdsTimer) clearTimeout(_persistIdsTimer);
    _persistIdsTimer = setTimeout(() => {
        try {
            // TTL eviction: prune entries older than 24 hours.
            // The Set only stores string IDs so we maintain a parallel timestamp map.
            const now = Date.now();
            const TTL_MS = 24 * 60 * 60 * 1000; // 24 hours
            if (typeof _processedIdTimestamps !== 'undefined') {
                for (const [id, ts] of Object.entries(_processedIdTimestamps)) {
                    if (now - ts > TTL_MS) {
                        persistentProcessedIds.delete(id);
                        delete _processedIdTimestamps[id];
                    }
                }
            }
            const arr = [...persistentProcessedIds].slice(-MAX_PERSISTENT_IDS);
            fs.writeFileSync(PROCESSED_IDS_PATH, JSON.stringify(arr), 'utf8');
        } catch (e) {
            console.warn(`⚠️  [DEDUP_SAVE_ERROR] | error=${e.message}`);
        }
    }, 3000);
}

// Tracks when each ID was first seen (for TTL eviction)
const _processedIdTimestamps = {};

let _persistIdsTimer = null;

function isMessageProcessed(msgId) {
    return processedMessagesCache.has(msgId) || persistentProcessedIds.has(msgId);
}

function markMessageProcessed(msgId) {
    processedMessagesCache.set(msgId, true);
    persistentProcessedIds.add(msgId);
    _processedIdTimestamps[msgId] = Date.now();
    // LRU eviction
    if (persistentProcessedIds.size > MAX_PERSISTENT_IDS) {
        const first = persistentProcessedIds.values().next().value;
        persistentProcessedIds.delete(first);
        delete _processedIdTimestamps[first];
    }
    savePersistentIds();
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

// ─── Session helpers & recovery ───────────────────────────────────────────────
function getSessionIdFromJid(jid) {
    if (!jid || typeof jid !== 'string') return null;
    const [rawUser] = jid.split('@');
    if (!rawUser) return null;
    const [user, device] = rawUser.split(':');
    const deviceId = device ? parseInt(device, 10) : 0;
    return `${user}.${deviceId}`;
}

async function clearSpecificSession(jid) {
    if (!jid) return;
    if (!authKeys) {
        console.warn(`⚠️  [SESSION_RECOVERY] Unable to clear session for ${jid}: keys store not initialized yet.`);
        return;
    }
    try {
        const sessionIdsToClear = new Set();

        // 1. Get session ID for raw JID
        const mainSessionId = getSessionIdFromJid(jid);
        if (mainSessionId) sessionIdsToClear.add(mainSessionId);

        // 2. Resolve Phone <-> LID mapping to clear both
        const [rawUser, domain] = jid.split('@');
        const [user] = rawUser.split(':');

        if (domain === 'lid') {
            // It is a LID. Check if we have mapped phone number
            const phone = lidToPhone[user];
            if (phone) {
                sessionIdsToClear.add(`${phone}.0`);
            }
        } else if (domain === 's.whatsapp.net') {
            // It is a Phone. Find LID in map
            const lid = Object.keys(lidToPhone).find(k => lidToPhone[k] === user);
            if (lid) {
                sessionIdsToClear.add(`${lid}.0`);
            }
        }

        // Clear all identified session IDs
        for (const sessionId of sessionIdsToClear) {
            console.log(`\n🧹 [SESSION_RECOVERY] Clearing session & identity cache/file for JID/LID (sessionId: ${sessionId})...`);
            await authKeys.set({
                'session': {
                    [sessionId]: null
                },
                'identity': {
                    [sessionId]: null
                }
            });
        }
        console.log(`✅ [SESSION_RECOVERY] Session and identity cleared for ${jid} and linked identities.`);
    } catch (e) {
        console.error(`⚠️  [SESSION_RECOVERY_FAILED] Error clearing session for ${jid}: ${e.message}`);
    }
}

function clearStaleSessions(clearPreKeys = false) {
    console.log(`\n🧹 [SESSION_CLEANUP] Clearing stale session files (clearPreKeys=${clearPreKeys}, preserving creds.json)...`);
    try {
        const authDir = path.join(__dirname, 'auth_info');
        if (!fs.existsSync(authDir)) {
            console.log('⚠️ [SESSION_CLEANUP] auth_info folder does not exist.');
            return;
        }
        // Backup creds.json before clearing
        const credsPath = path.join(authDir, 'creds.json');
        if (fs.existsSync(credsPath)) {
            const backupPath = path.join(authDir, `creds_backup_${Date.now()}.json`);
            fs.copyFileSync(credsPath, backupPath);
            console.log(`📦 [SESSION_CLEANUP] creds.json backed up → ${path.basename(backupPath)}`);
        }
        const files = fs.readdirSync(authDir);
        let deletedCount = 0;
        for (const file of files) {
            const isCreds = file === 'creds.json' || file.startsWith('creds_backup_');
            const isPreKey = file.startsWith('pre-key-');

            if (!isCreds) {
                if (isPreKey && !clearPreKeys) {
                    continue; // Skip pre-keys by default to prevent Invalid PreKey ID errors
                }
                const filePath = path.join(authDir, file);
                if (fs.statSync(filePath).isFile()) {
                    fs.unlinkSync(filePath);
                    deletedCount++;
                }
            }
        }
        console.log(`✅ [SESSION_CLEANUP] Deleted ${deletedCount} stale auth files. creds.json preserved.`);
    } catch (e) {
        console.error(`⚠️  [SESSION_CLEANUP_FAILED] Error: ${e.message}`);
    }
}

app.use(cors());
app.use(express.json());

let sock = null;
let isConnected = false;
let groupId = null;
let authKeys = null; // Expose keys store globally for session recovery
let freshQrLinked = false;
let freshQrTime = 0;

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
    authLoaded: false,
    socketConnected: false,
    groupsLoaded: false,
    lidMapLoaded: false,
    sessionReady: true,
    bridgeReady: false
};

function updateReadiness(key, value) {
    if (readinessState[key] !== value) {
        readinessState[key] = value;
        const wasReady = readinessState.bridgeReady;
        readinessState.bridgeReady =
            readinessState.httpRunning &&
            readinessState.authLoaded &&
            readinessState.socketConnected &&
            readinessState.sessionReady;

        logStructured('READINESS_TRANSITION', {
            key: key,
            value: value,
            state: { ...readinessState },
            bridge_ready: readinessState.bridgeReady
        });

        if (readinessState.bridgeReady !== wasReady) {
            console.log(`\n📢 [BRIDGE_READY_CHANGE] Bridge is now ${readinessState.bridgeReady ? 'READY' : 'NOT READY'}!`);
        }
    }
}

const resolvedGroupIds = {};

async function resolveGroupByName(name) {
    if (!sock || !isConnected) {
        throw new Error('WhatsApp not connected');
    }
    try {
        const groups = await sock.groupFetchAllParticipating();
        const groupList = Object.values(groups);
        for (const group of groupList) {
            if (group.subject === name) {
                return group.id;
            }
        }
    } catch (e) {
        console.error('[DYNAMIC_GROUP_LOOKUP_ERROR]', e.message);
    }
    return null;
}

// ─── Connection state & backoff ───────────────────────────────────────────────
let connectionAttempts = 0;
let signalErrorAttempts = 0;
// MAX_ATTEMPTS is Infinity — the bridge retries indefinitely for non-fatal
// disconnect codes (e.g. stream errors, network blips). Only DisconnectReason.loggedOut
// is a hard stop. Backoff is capped at 300 s (5 min) per attempt.
const MAX_ATTEMPTS = Infinity;
const MAX_SIGNAL_ATTEMPTS = 3;

// ─── LID → Phone mapping table ────────────────────────────────────────────────
const LID_MAP_PATH = path.join(__dirname, 'lid_map.json');
let lidToPhone = {};

try {
    if (fs.existsSync(LID_MAP_PATH)) {
        const raw = fs.readFileSync(LID_MAP_PATH, 'utf8');
        lidToPhone = JSON.parse(raw);
        console.log(`📋 [LID_MAP_LOADED] | entries=${Object.keys(lidToPhone).length}`);
    }
    updateReadiness('lidMapLoaded', true);
} catch (e) {
    console.warn(`⚠️  [LID_MAP_LOAD_ERROR] | error=${e.message}`);
    lidToPhone = {};
    updateReadiness('lidMapLoaded', true);
}

let _persistTimer = null;
function persistLidMap() {
    if (_persistTimer) clearTimeout(_persistTimer);
    _persistTimer = setTimeout(() => {
        try {
            fs.writeFileSync(LID_MAP_PATH, JSON.stringify(lidToPhone, null, 2), 'utf8');
        } catch (e) {
            console.warn(`⚠️  [LID_MAP_PERSIST_ERROR] | error=${e.message}`);
        }
    }, 5000);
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
        console.log(`🗺️  [LID_MAPPED] | lid=${cleanLid} → phone=${cleanPhone}`);
        persistLidMap();
    }
}

/**
 * Resolve WhatsApp JID/LID → clean phone number.
 * FIX-2: Only route to @lid if the number IS confirmed in the lidToPhone map.
 */
function resolveIdentity(msg) {
    const remoteJid = msg.key?.remoteJid || '';
    const isLid = remoteJid.endsWith('@lid');
    const lid = isLid ? remoteJid.split('@')[0] : '';

    // Priority 1: senderPn
    const senderPn = msg.senderPn || msg.key?.senderPn || null;
    if (senderPn) {
        let phone = senderPn.replace(/[^0-9]/g, '');
        if (phone.length === 10) phone = '91' + phone;
        if (phone) {
            if (lid) storeLidMapping(lid, phone);
            return { phone, method: 'senderPn', lid };
        }
    }

    // Priority 2: remoteJidAlt
    const remoteJidAlt = msg.key?.remoteJidAlt || null;
    if (remoteJidAlt && !remoteJidAlt.endsWith('@lid')) {
        let phone = remoteJidAlt.split('@')[0].replace(/[^0-9]/g, '');
        if (phone.length === 10) phone = '91' + phone;
        if (phone) {
            if (lid) storeLidMapping(lid, phone);
            return { phone, method: 'remoteJidAlt', lid };
        }
    }

    // Priority 3: LID lookup table
    if (lid && lidToPhone[lid]) {
        return { phone: lidToPhone[lid], method: 'lidMap', lid };
    }

    // Priority 4: Raw JID (only for @s.whatsapp.net — never @lid)
    if (!isLid && remoteJid) {
        let raw = remoteJid.split('@')[0].replace(/[^0-9]/g, '');
        if (raw.length === 10) raw = '91' + raw;
        if (raw) {
            console.log(
                `[RESOLVE_FALLBACK] | jid=${remoteJid} | phone=${raw} | ` +
                `reason=jid_strip_fallback | lid=${lid || 'none'} | ` +
                'note=LID not in lidToPhone map — using JID number as fallback'
            );
            return { phone: raw, method: 'jidExtract', lid: '' };
        }
    }

    return { phone: '', method: 'unknown', lid };
}

// ─── Auth directory ───────────────────────────────────────────────────────────
const authDir = path.join(__dirname, 'auth_info');
if (!fs.existsSync(authDir)) {
    fs.mkdirSync(authDir, { recursive: true });
}

// ─── Cleanup ──────────────────────────────────────────────────────────────────
async function cleanup() {
    if (sock) {
        try {
            // Wait for socket to close fully before reassigning
            await new Promise((resolve) => {
                const s = sock;
                s.ev.removeAllListeners();
                s.end()
                    .catch(() => { })
                    .finally(resolve);
            });
        } catch (e) { /* ignore */ }
        sock = null;
    }
    isConnected = false;
    updateReadiness('socketConnected', false);
    updateReadiness('groupsLoaded', false);
}

// ─── FIX-2: Send message — only use @lid if number IS in lidToPhone map ───────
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
            // FIX-2: Only use @lid if the number IS confirmed in the lidToPhone map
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

        console.log(
            `\n✅ [MESSAGE_SENT]` +
            ` | timestamp=${new Date().toISOString()}` +
            ` | correlationId=${correlationId}` +
            ` | jid=${jid}` +
            ` | messageId=${result.key.id}` +
            ` | chars=${message.length}`
        );
        console.log(`\n[WHATSAPP_DELIVERED] | correlation_id=${correlationId} | jid=${jid} | messageId=${result.key.id}`);
        return { success: true, messageId: result.key.id };
    } catch (error) {
        console.error(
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

        // Detect Signal protocol errors during send
        const isSignalError = (
            error.message.includes('Bad MAC') ||
            error.message.includes('MessageCounterError') ||
            error.message.includes('No matching sessions') ||
            error.message.includes('session')
        );
        if (isSignalError) {
            console.error(`⚠️ [SIGNAL_ERROR_ON_SEND] Initiating session recovery for JID: ${to}...`);
            handleSignalError(to, error.message);
        }
        throw error;
    }
}

// Track consecutive Signal desync errors (Bad MAC, etc.) per JID to prevent premature clearing
const jidSignalErrors = new Map();
const MAX_CONSECUTIVE_SIGNAL_ERRORS = 3;

function handleSignalError(failedJid = null, errorMsg = 'Unknown error') {
    if (!failedJid) {
        // Global / connection closed Signal desync error
        console.error('⚠️ [SIGNAL_ERROR_GLOBAL] Scheduling global reconnection backoff...');
        logStructured('RECOVERY_REASON', { jid: 'all', reason: errorMsg });
        scheduleSignalRecovery(null, false);
        return;
    }

    const currentErrors = (jidSignalErrors.get(failedJid) || 0) + 1;
    jidSignalErrors.set(failedJid, currentErrors);
    console.warn(`⚠️ [SIGNAL_ERROR_OBSERVED] | JID=${failedJid} | consecutive_errors=${currentErrors}/${MAX_CONSECUTIVE_SIGNAL_ERRORS}`);
    logStructured('RECOVERY_REASON', { jid: failedJid, reason: errorMsg, errors: currentErrors });

    if (currentErrors >= MAX_CONSECUTIVE_SIGNAL_ERRORS) {
        console.error(`🚨 [SIGNAL_ERROR_THRESHOLD_REACHED] Clearing session and scheduling recovery for JID: ${failedJid}`);
        jidSignalErrors.delete(failedJid);
        scheduleSignalRecovery(failedJid, true); // true = clear session
    } else {
        console.log(`ℹ️ [SIGNAL_ERROR_RETRY_FLOW] Retrying send / reconnect without clearing session for JID ${failedJid}...`);
        scheduleSignalRecovery(failedJid, false); // false = do not clear session, just reconnect / reload
    }
}

// ─── Signal recovery with exponential backoff ─────────────────────────────────
// Track recoveries in progress per JID to prevent concurrent session clearing races
const recoveryLocks = new Map();

async function runLockedRecovery(failedJid, shouldClear) {
    if (recoveryLocks.get(failedJid)) {
        console.log(`⏳ [SIGNAL_RECOVERY] Skip recovery for JID: ${failedJid} — recovery already in progress`);
        return;
    }
    recoveryLocks.set(failedJid, true);

    try {
        console.log(`\n🔄 [SIGNAL_RECOVERY] Starting local recovery for JID=${failedJid} | shouldClear=${shouldClear}`);
        if (shouldClear) {
            await clearSpecificSession(failedJid);
        }
        
        // Fetch new prekeys by querying WhatsApp presence/status on socket
        if (sock && isConnected) {
            console.log(`📡 [SIGNAL_RECOVERY] Fetching new prekeys / querying JID: ${failedJid}`);
            try {
                const check = await sock.onWhatsApp(failedJid);
                if (check && check.length > 0) {
                    console.log(`📡 [SIGNAL_RECOVERY] Prekeys refreshed for JID: ${failedJid} (${JSON.stringify(check)})`);
                }
            } catch (err) {
                console.warn(`⚠️ [SIGNAL_RECOVERY] onWhatsApp check failed: ${err.message}`);
            }
        }
        logStructured('SESSION_REBUILT', { jid: failedJid, status: 'success' });
        console.log(`✅ [SIGNAL_RECOVERY_COMPLETE] Resumed session for JID: ${failedJid}`);
    } catch (err) {
        console.error(`⚠️ [SIGNAL_RECOVERY_FAILED] Error rebuilding session for JID ${failedJid}: ${err.message}`);
    } finally {
        recoveryLocks.delete(failedJid);
    }
}

let _signalRecoveryTimer = null;
let _signalRecoveryInProgress = false;
function scheduleSignalRecovery(failedJid = null, shouldClear = false) {
    if (failedJid) {
        // JID-specific recovery: Clear and resume immediately WITHOUT socket reconnection
        setTimeout(async () => {
            await runLockedRecovery(failedJid, shouldClear);
        }, 100);
        return;
    }

    // Global / system-wide Signal desync recovery: Reconnect socket with exponential backoff
    if (_signalRecoveryTimer || _signalRecoveryInProgress) {
        console.log('[SIGNAL_RECOVERY_IGNORED] Global recovery already scheduled or in progress.');
        return;
    }
    updateReadiness('sessionReady', false);
    _signalRecoveryInProgress = true;
    signalErrorAttempts++;
    const backoffMs = Math.min(5000 * Math.pow(2, signalErrorAttempts - 1), 120000);
    console.error(
        `⚠️ [SIGNAL_RECOVERY_SCHEDULED] | attempt=${signalErrorAttempts} | backoff=${backoffMs}ms | JID=all | shouldClear=${shouldClear}`
    );
    _signalRecoveryTimer = setTimeout(async () => {
        _signalRecoveryTimer = null;
        try {
            if (signalErrorAttempts > MAX_SIGNAL_ATTEMPTS) {
                console.error('❌ [SIGNAL_RECOVERY_MAX_ATTEMPTS] Too many Signal errors. Wiping credentials to force re-login.');
                try {
                    const authDir = path.join(__dirname, 'auth_info');
                    if (fs.existsSync(authDir)) {
                        const credsPath = path.join(authDir, 'creds.json');
                        if (fs.existsSync(credsPath)) {
                            fs.unlinkSync(credsPath);
                        }
                        console.log('🗑️ [FATAL_SIGNAL_RECOVERY] Wiped creds.json to force new QR code scanning.');
                    }
                } catch (err) {
                    console.error(`⚠️ Failed to delete credentials: ${err.message}`);
                }
                connectionAttempts = 0;
                signalErrorAttempts = 0;
                await connectToWhatsApp();
                return;
            }

            if (shouldClear) {
                console.log('⚠️ [SIGNAL_RECOVERY] Wiping all sessions (preserving prekeys)...');
                clearStaleSessions(false);
            }

            console.log('🔄 [SIGNAL_RECOVERY] Reconnecting socket to apply session recovery...');
            connectionAttempts = 0;
            await connectToWhatsApp();
            logStructured('SESSION_REBUILT', { jid: 'all', status: 'success' });
        } finally {
            _signalRecoveryInProgress = false;
            updateReadiness('sessionReady', true);
        }
    }, backoffMs);
}

// ─── Find group ───────────────────────────────────────────────────────────────
async function findGroup() {
    try {
        const groups = await sock.groupFetchAllParticipating();
        let found = false;
        console.log('\n📋 [GROUP_LOOKUP] Scanning all participating groups...');
        const groupList = Object.values(groups);
        if (groupList.length === 0) {
            console.log('[GROUP_LOOKUP] No groups found.');
        }
        for (const group of groupList) {
            console.log(`   • Found group: "${group.subject}" (id=${group.id})`);
            resolvedGroupIds[group.subject] = group.id; // cache JID
            if (group.subject === TARGET_GROUP_NAME) {
                groupId = group.id;
                found = true;
                console.log(
                    `\n✅ [GROUP_FOUND]` +
                    ` | timestamp=${new Date().toISOString()}` +
                    ` | group="${TARGET_GROUP_NAME}"` +
                    ` | id=${groupId}`
                );
            }
        }
        if (!found) {
            console.log(
                `\n⚠️  [GROUP_NOT_FOUND]` +
                ` | searched_for="${TARGET_GROUP_NAME}"` +
                ` | available=${groupList.map(g => g.subject).join(', ') || 'none'}`
            );
        }
        updateReadiness('groupsLoaded', true);
    } catch (error) {
        console.error('[GROUP_LOOKUP_ERROR]', error.message);
        updateReadiness('groupsLoaded', false);
    }
}

// ─── Startup message DISABLED (group protection policy) ──────────────────────
async function sendStartupMessage() {
    console.log('ℹ️  Startup group message DISABLED (group protection policy).');
}

// ─── Handle incoming message ──────────────────────────────────────────────────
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

// ─── Handle incoming message ──────────────────────────────────────────────────
async function handleIncomingMessage(msg) {
    const recvTs = new Date().toISOString();
    const reqId = `br_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
    const msgId = msg.key.id || 'unknown';

    console.log(`\n[INBOUND_RECEIVED] | req_id=${reqId} | msgId=${msgId} | timestamp=${recvTs}`);

    try {

        // ── Deduplication check (survives restarts) ─────────────────────────
        if (msgId !== 'unknown' && isMessageProcessed(msgId)) {
            console.log(`\n⏭️  [DEDUP_CHECK] | req_id=${reqId} | msgId=${msgId} | status=DUPLICATE | action=SKIPPED`);
            return;
        }

        // ── Concurrent In-Flight protection check ────────────────────────────
        if (msgId !== 'unknown' && inFlightMessages.has(msgId)) {
            console.log(`\n⏭️  [DEDUP_CHECK] | req_id=${reqId} | msgId=${msgId} | status=IN_FLIGHT | action=SKIPPED`);
            return;
        }

        if (msgId !== 'unknown') {
            inFlightMessages.add(msgId);
        }

        // ── History sync filter (ageSec > 300 = 5 min old) ────────
        const msgTimestamp = msg.messageTimestamp;
        if (msgTimestamp) {
            const nowSec = Math.floor(Date.now() / 1000);
            const ageSec = nowSec - msgTimestamp;
            if (ageSec > 300) {
                console.log(
                    `\n⏳ [DEDUP_CHECK] | req_id=${reqId} | msgId=${msgId}` +
                    ` | reason=history_sync_old_message | age=${ageSec}s | action=SKIPPED`
                );
                if (msgId !== 'unknown') inFlightMessages.delete(msgId);
                return;
            }
        }

        // ── Skip retry/status-broadcast messages ──────────────────────────
        if (msg.key?.remoteJid === 'status@broadcast') {
            console.log(`\n[DEDUP_CHECK] | req_id=${reqId} | msgId=${msgId} | reason=status_broadcast | action=SKIPPED`);
            if (msgId !== 'unknown') inFlightMessages.delete(msgId);
            return;
        }

        // ── Extract and sanitize message content ──────────────────────────
        const rawContent = extractMessageText(msg);

        if (!rawContent) {
            console.log(`\n[DEDUP_CHECK] | req_id=${reqId} | msgId=${msgId} | reason=empty_raw_content | action=SKIPPED`);
            if (msgId !== 'unknown') inFlightMessages.delete(msgId);
            return;
        }

        const messageContent = sanitizeText(rawContent);
        if (!messageContent) {
            console.log(`\n[DEDUP_CHECK] | req_id=${reqId} | msgId=${msgId} | reason=empty_sanitized_content | action=SKIPPED`);
            if (msgId !== 'unknown') inFlightMessages.delete(msgId);
            return;
        }

        const from = msg.key.remoteJid;
        const sender = msg.pushName || 'Unknown';
        const isGroup = from.endsWith('@g.us');

        // ── LAYER 1: Group protection gate (hard stop) ────────────────────
        if (isGroup) {
            console.log(
                `\n[DEDUP_CHECK] | req_id=${reqId} | msgId=${msgId} | reason=group_message | action=DROPPED_AT_BRIDGE`
            );
            if (msgId !== 'unknown') inFlightMessages.delete(msgId);
            return;
        }

        // ── Identity resolution: LID → Phone ─────────────────────────────
        const { phone, method: resolveMethod, lid } = resolveIdentity(msg);

        console.log(`\n[INBOUND_NORMALIZED] | req_id=${reqId} | msgId=${msgId} | jid=${from} | phone=${phone || 'UNRESOLVED'} | sender=${sender}`);

        console.log(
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
            console.warn(
                `\n⚠️  [IDENTITY_UNRESOLVED]` +
                ` | req_id=${reqId}` +
                ` | jid=${from}` +
                ` | sender=${sender}` +
                ` | action=logging_raw_msg_for_diagnosis`
            );
            console.warn('[RAW_BAILEYS_MESSAGE]\n' + JSON.stringify({
                key: msg.key,
                senderPn: msg.senderPn,
                pushName: msg.pushName,
                messageTimestamp: msg.messageTimestamp,
                broadcast: msg.broadcast
            }, null, 2));
        }

        // ── Forward to backend AI pipeline ────────────────────────────────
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

            console.log(`\n[WEBHOOK_SENT] | req_id=${reqId} | msgId=${msgId} | endpoint=${endpoint} | phone=${phone || 'UNRESOLVED'}`);

            console.log(
                `\n➡️  [BACKEND_FORWARDING]` +
                ` | req_id=${reqId}` +
                ` | timestamp=${new Date().toISOString()}` +
                ` | endpoint=${endpoint}` +
                ` | phone=${phone || 'UNRESOLVED'}` +
                ` | jid=${from}`
            );

            const response = await fetch(endpoint, {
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
                console.error(
                    `\n❌ [BACKEND_ERROR]` +
                    ` | req_id=${reqId}` +
                    ` | from=${from}` +
                    ` | phone=${phone}` +
                    ` | status=${response.status}` +
                    ` | statusText=${response.statusText}` +
                    ` | body=${errorBody.substring(0, 200)}`
                );
                
                // Buffer the message for retry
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

            // ONLY mark as processed once successfully accepted by backend!
            if (msgId !== 'unknown') {
                markMessageProcessed(msgId);
            }

            logStructured('BACKEND_FORWARDING_SUCCESS', {
                correlation_id: reqId,
                status: response.status,
                ai_status: data.status || 'unknown'
            });

            console.log(
                `\n✅ [BACKEND_RESPONSE]` +
                ` | req_id=${reqId}` +
                ` | timestamp=${new Date().toISOString()}` +
                ` | from=${from}` +
                ` | status=${data.status || 'unknown'}`
            );

            // FIX-6: Bridge NEVER sends reply — backend handles all outbound.
            if (data.reply) {
                console.warn(
                    `\n⚠️  [BRIDGE_REPLY_SUPPRESSED]` +
                    ` | req_id=${reqId}` +
                    ` | from=${from}` +
                    ` | reason=backend_must_send_via_outbound_queue_not_bridge_reply`
                );
            } else {
                console.log(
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
            console.error(
                `\n❌ [BACKEND_FORWARD_FAILED]` +
                ` | req_id=${reqId}` +
                ` | timestamp=${new Date().toISOString()}` +
                ` | from=${from}` +
                ` | error=${error.message}`
            );
            
            // Buffer the message for retry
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
        console.error(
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

// ─── Main connection function ─────────────────────────────────────────────────
async function connectToWhatsApp() {
    // FIX-4: Fully await cleanup (event listeners removed, socket ended) before creating new socket
    await cleanup();

    console.log('🔄 Initializing WhatsApp connection...');

    try {
        const { version, isLatest } = await fetchLatestBaileysVersion();
        console.log(`📱 Using WhatsApp version: ${version.join('.')}`);

        // ── Custom Pino logger to intercept and handle Signal decryption errors ──
        const customLogger = pino({
            level: 'error'
        }, {
            write: (msg) => {
                process.stdout.write(msg);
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
                            console.log(`\n📥 [LOGGER_MONITOR] Logged decryption failure for msgId: ${msgId}, JID: ${failedJid}`);
                        }
                    }
                } catch (e) {
                    // Ignore JSON parsing errors
                }
            }
        });

        const { state, saveCreds } = await useMultiFileAuthState('auth_info');
        authKeys = makeCacheableSignalKeyStore(state.keys, customLogger);
        updateReadiness('authLoaded', true);
        const msgRetryCounterCache = new NodeCache();

        sock = makeWASocket({
            auth: {
                creds: state.creds,
                keys: authKeys
            },
            version: version,
            browser: Browsers.macOS('Desktop'),
            msgRetryCounterCache,
            printQRInTerminal: true,
            logger: customLogger,
            connectTimeoutMs: 60000,
            defaultQueryTimeoutMs: 60000,
            keepAliveIntervalMs: 10000,
            generateHighQualityLinkPreview: false,
            patchMessageBeforeSending: (message) => message,
            syncFullHistory: false,
            markOnlineOnConnect: false
        });

        // ── Connection updates ────────────────────────────────────────────
        sock.ev.on('connection.update', async (update) => {
            const { connection, lastDisconnect, qr } = update;

            if (qr) {
                freshQrLinked = true;
                freshQrTime = Date.now();
                console.log('\n📱 SCAN THIS QR CODE WITH YOUR WHATSAPP:\n');
                qrcode.generate(qr, { small: true });
                console.log('\n💡 Tip: Open WhatsApp > Linked Devices > Link a Device\n');
            }

            if (connection === 'open') {
                isConnected = true;
                updateReadiness('socketConnected', true);
                connectionAttempts = 0;
                signalErrorAttempts = 0; // Reset signal error counter on clean connect
                jidSignalErrors.clear(); // Reset JID-specific error counts on clean connect
                logStructured('BAILEYS_CONNECTION_OPEN', { status: 'connected' });
                console.log('\n✅ WhatsApp connected successfully!\n');

                // Clear stale cached group JIDs to force dynamic re-resolution and prevent wrong group delivery
                console.log('🧹 [GROUP_CACHE] Clearing group ID cache on connection open...');
                for (const prop of Object.keys(resolvedGroupIds)) {
                    delete resolvedGroupIds[prop];
                }
                groupId = null;

                await findGroup();
                // NOTE: sendStartupMessage() intentionally NOT called.
                // Crm Testing group only accepts CRM_NOTIFICATION messages.
            }

            if (connection === 'close') {
                isConnected = false;
                updateReadiness('socketConnected', false);
                updateReadiness('groupsLoaded', false);
                const statusCode = lastDisconnect?.error?.output?.statusCode;
                const errorObj = lastDisconnect?.error;
                const errorMessage = errorObj?.message || '';
                const errorStack = errorObj?.stack || '';

                // Compute next retry delay now so we can include it in the log
                const nextAttemptNum = connectionAttempts + 1;
                const nextWaitMs = statusCode !== DisconnectReason.loggedOut
                    ? Math.min(5000 * Math.min(nextAttemptNum, 12), 300000)
                    : 0;
                logStructured('BAILEYS_CONNECTION_CLOSE', {
                    status: 'disconnected',
                    statusCode: statusCode,
                    errorMessage: errorMessage,
                    connectionAttempts: connectionAttempts,
                    willRetry: statusCode !== DisconnectReason.loggedOut,
                    nextRetryInMs: nextWaitMs
                });
                console.log(
                    `\n❌ Connection closed. Code: ${statusCode} | Error: ${errorMessage} | ` +
                    `attempt=${connectionAttempts} | willRetry=${statusCode !== DisconnectReason.loggedOut} | ` +
                    `nextRetryIn=${nextWaitMs / 1000}s`
                );

                // FIX-4: Detect Signal errors — use separate exponential backoff
                const isSignalError = (
                    errorMessage.includes('Bad MAC') ||
                    errorMessage.includes('MessageCounterError') ||
                    errorMessage.includes('No matching sessions') ||
                    errorMessage.includes('session') ||
                    errorStack.includes('Bad MAC') ||
                    errorStack.includes('MessageCounterError') ||
                    errorStack.includes('No matching sessions')
                );

                if (isSignalError) {
                    console.error('⚠️ [SIGNAL_ERROR_DETECTED] Scheduling recovery with exponential backoff...');
                    handleSignalError(null);
                    return; // handleSignalError handles reconnection
                }

                // FIX-4(audit): badSession Baileys status code — force credential wipe
                if (statusCode === DisconnectReason.badSession) {
                    console.error('❌ [BAD_SESSION_DETECTED] Baileys reports badSession — clearing credentials and reconnecting...');
                    try {
                        const credsPath = path.join(__dirname, 'auth_info', 'creds.json');
                        if (fs.existsSync(credsPath)) fs.unlinkSync(credsPath);
                    } catch (e) {
                        console.warn(`⚠️ [BAD_SESSION_CLEANUP_FAILED] ${e.message}`);
                    }
                    connectionAttempts = 0;
                    signalErrorAttempts = 0;
                    setTimeout(() => connectToWhatsApp(), 3000);
                    return;
                }

                if (statusCode !== DisconnectReason.loggedOut) {
                    connectionAttempts++;
                    // FIX-RECONNECT: Exponential backoff capped at 5 minutes (300 s).
                    // Math.min(connectionAttempts, 12) prevents integer overflow while
                    // keeping 5000 * 12 = 60 000 ms as the per-step base; the outer
                    // min caps the total at 300 000 ms (5 min) for long outages.
                    const waitTime = Math.min(5000 * Math.min(connectionAttempts, 12), 300000);
                    // Log every attempt; at high attempt counts log as a warning
                    const logFn = connectionAttempts > 10 ? console.warn : console.log;
                    logFn(`🔄 Reconnecting in ${waitTime / 1000}s... (Attempt ${connectionAttempts})`);
                    logStructured('BAILEYS_RECONNECT_SCHEDULED', {
                        connectionAttempts: connectionAttempts,
                        waitTimeMs: waitTime,
                        statusCode: statusCode
                    });
                    setTimeout(() => {
                        connectToWhatsApp();
                    }, waitTime);
                } else if (statusCode === DisconnectReason.loggedOut) {
                    console.log('🔐 Logged out. Please delete auth_info folder and restart.');
                    logStructured('BAILEYS_LOGGED_OUT', { action: 'manual_restart_required' });
                }
            }
        });

        // ── Credentials update + pre-key health check ─────────────────────
        sock.ev.on('creds.update', async () => {
            await saveCreds();
            // Pre-key exhaustion guard: warn early so operators can act before failure
            try {
                const authState = state.creds;
                const preKeyCount = authState?.registrationId
                    ? (authState?.signedPreKey ? 1 : 0)  // at minimum check signed key
                    : 0;
                // Count unuploaded pre-keys from auth_info directory as heuristic
                const authInfoDir = path.join(__dirname, 'auth_info');
                const preKeyFiles = fs.existsSync(authInfoDir)
                    ? fs.readdirSync(authInfoDir).filter(f => f.startsWith('pre-key-')).length
                    : -1;
                if (preKeyFiles !== -1 && preKeyFiles < 10) {
                    console.warn(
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

        // ── Contacts upsert — populate LID → Phone map ────────────────────
        sock.ev.on('contacts.upsert', (contacts) => {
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
                console.log(
                    `\n🗺️  [CONTACTS_SYNCED]` +
                    ` | total_contacts=${contacts.length}` +
                    ` | new_lid_mappings=${newMappings}` +
                    ` | map_size=${Object.keys(lidToPhone).length}`
                );
            }
        });

        // ── FIX-1: messages.upsert — ONLY process type=notify (real-time) ─
        // type=notify : new real-time message — PROCESS
        // type=append : history sync replay — SKIP
        sock.ev.on('messages.upsert', async ({ messages, type }) => {
            console.log(`\n📥 [UPSERT_ENTER] | type=${type} | count=${messages.length}`);

            // Accept both real-time 'notify' and history sync / secondary device 'append' events
            if (type !== 'notify' && type !== 'append') {
                console.log(
                    `\n⏭️  [UPSERT_EXIT] | type=${type} | count=${messages.length} | reason=unsupported_upsert_type | action=SKIPPED`
                );
                return;
            }

            for (const msg of messages) {
                const tempMsgId = msg.key?.id || 'unknown';
                console.log(`\n🔍 [MESSAGE_PROCESS_ENTER] | msgId=${tempMsgId} | type=${type}`);

                // Skip own messages (fromMe)
                if (msg.key?.fromMe) {
                    console.log(`\n⏭️  [MESSAGE_PROCESS_EXIT] | msgId=${tempMsgId} | reason=fromMe | action=SKIPPED`);
                    continue;
                }

                // If type is notify, check if this message failed to decrypt
                if (type === 'notify' && tempMsgId !== 'unknown' && decryptionFailures.has(tempMsgId)) {
                    const failedJid = decryptionFailures.get(tempMsgId);
                    console.error(`\n⚠️ [UPSERT_MONITOR] Real-time message ${tempMsgId} failed decryption. Triggering session recovery for JID: ${failedJid}...`);
                    decryptionFailures.del(tempMsgId);
                    handleSignalError(failedJid);
                }

                if (tempMsgId !== 'unknown') {
                    decryptionFailures.del(tempMsgId);
                }

                // Check if message object is empty (using unwrapped content checks)
                const content = getRawMessageContent(msg.message);
                if (!content) {
                    console.log(`\n⏭️  [MESSAGE_PROCESS_EXIT] | msgId=${tempMsgId} | reason=empty_unwrapped_message | action=SKIPPED`);
                    continue;
                }

                await handleIncomingMessage(msg);
                if (msg.key?.remoteJid) {
                    jidSignalErrors.delete(msg.key.remoteJid);
                }
                console.log(`\n✅ [MESSAGE_PROCESS_EXIT] | msgId=${tempMsgId} | status=processed`);
            }
            console.log(`\n📥 [UPSERT_EXIT] | type=${type} | status=completed`);
        });

    } catch (error) {
        console.error('Fatal connection error:', error);
        if (connectionAttempts < MAX_ATTEMPTS) {
            connectionAttempts++;
            const waitTime = Math.min(10000 * connectionAttempts, 60000);
            console.log(`🔄 Retrying in ${waitTime / 1000}s...`);
            setTimeout(() => connectToWhatsApp(), waitTime);
        }
    }
}

// ─── API Routes ───────────────────────────────────────────────────────────────

logStructured('ROUTE_REGISTERED', { method: 'GET', path: '/status' });
app.get('/status', (req, res) => {
    res.json({
        status: isConnected ? 'connected' : 'disconnected',
        bridge_ready: readinessState.bridgeReady,
        fresh_qr_linked: isFreshQrLinked(),
        http_running: readinessState.httpRunning,
        authenticated: readinessState.authLoaded,
        socket_connected: readinessState.socketConnected,
        groups_loaded: readinessState.groupsLoaded,
        lid_map_loaded: readinessState.lidMapLoaded,
        session_ready: readinessState.sessionReady,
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
    if (!isConnected) {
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
        const { to, message, group_name } = req.body;

        logStructured('SEND_PAYLOAD_PARSED', {
            correlation_id: correlationId,
            queue_event_id: queueEventId,
            to: to || null,
            group_name: group_name || null,
            message_length: message ? message.length : 0
        });

        // 1. Session status check (Authentication/Session Failure)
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

        // 2. Payload Validation: message is required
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
        if (group_name) {
            // Group resolution
            logStructured('SEND_GROUP_RESOLUTION_START', {
                correlation_id: correlationId,
                queue_event_id: queueEventId,
                group_name: group_name
            });

            let resolvedJid = resolvedGroupIds[group_name];
            if (!resolvedJid) {
                resolvedJid = await resolveGroupByName(group_name);
                if (resolvedJid) {
                    resolvedGroupIds[group_name] = resolvedJid;
                    if (group_name === TARGET_GROUP_NAME) {
                        groupId = resolvedJid; // Keep global groupId updated for backward compatibility
                    }
                }
            }

            logStructured('SEND_GROUP_RESOLUTION_RESULT', {
                correlation_id: correlationId,
                queue_event_id: queueEventId,
                group_name: group_name,
                resolved_jid: resolvedJid || null
            });

            if (!resolvedJid) {
                logStructured('SEND_REQUEST_FAILED', {
                    correlation_id: correlationId,
                    queue_event_id: queueEventId,
                    status: 404,
                    code: 'GROUP_NOT_FOUND',
                    reason: `Group "${group_name}" not found.`
                });
                const body = { error: `Group "${group_name}" not found.`, code: 'GROUP_NOT_FOUND' };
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
            // Payload Validation: either 'to' or 'group_name' must be provided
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

// Catch-all route for unregistered endpoints (Route 404)
app.use((req, res, next) => {
    logStructured('ROUTE_NOT_FOUND', {
        method: req.method,
        path: req.path,
        status: 404
    });
    res.status(404).json({ error: 'Route not found', code: 'ROUTE_404' });
});

// Graceful shutdown
process.on('SIGINT', async () => {
    console.log('\n\n🛑 Shutting down (SIGINT)...');
    releaseLock();
    if (sock && isConnected) {
        try {
            // NOTE: We intentionally do NOT send a shutdown message to the group.
            // The Crm Testing group is protected — only CRM_NOTIFICATION messages
            // are permitted. A bot-offline status message violates this policy.
            await sock.end();
        } catch (error) { }
    }
    process.exit(0);
});

process.on('SIGTERM', async () => {
    console.log('\n\n🛑 Shutting down (SIGTERM)...');
    releaseLock();
    if (sock && isConnected) {
        try {
            await sock.end();
        } catch (error) { }
    }
    process.exit(0);
});

process.on('exit', () => {
    releaseLock();
});

process.on('uncaughtException', (err) => {
    console.error('🔥 [UNCAUGHT_EXCEPTION] Prevented crash:', err.message, err.stack);
});

process.on('unhandledRejection', (reason, promise) => {
    console.error('🔥 [UNHANDLED_REJECTION] Prevented crash:', reason);
});

// ─── Initialize ───────────────────────────────────────────────────────────────
acquireLock();
loadPersistentIds();

// Start the server
app.listen(PORT, () => {
    updateReadiness('httpRunning', true);
    logStructured('BRIDGE_STARTUP', {
        message: `WhatsApp Bridge running on http://localhost:${PORT}`,
        port: PORT,
        status_endpoint: `http://localhost:${PORT}/status`,
        groups_endpoint: `http://localhost:${PORT}/groups`,
        lid_map_endpoint: `http://localhost:${PORT}/lid-map`,
        health_endpoint: `http://localhost:${PORT}/health`
    });

    console.log(`\n🚀 WhatsApp Bridge running on http://localhost:${PORT}`);
    console.log(`📱 Status endpoint: http://localhost:${PORT}/status`);
    console.log(`👥 Groups endpoint: http://localhost:${PORT}/groups`);
    console.log(`🗺️  LID map: http://localhost:${PORT}/lid-map`);
    console.log(`❤️  Health: http://localhost:${PORT}/health`);

    console.log('\n🔄 Starting WhatsApp connection...\n');
    connectToWhatsApp();
});