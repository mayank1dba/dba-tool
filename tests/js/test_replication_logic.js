/**
 * Dependency-free Node tests for the pure, DOM-independent functions in
 * app/static/js/replication.js (classifyRowHealth, categorizeReplicationError,
 * _severityRank). No test framework is introduced here deliberately --
 * this repo has none for JS yet, and adding one is a separate decision;
 * this file is self-contained (plain assert + process.exit) and can be
 * run directly with `node tests/js/test_replication_logic.js`.
 *
 * The functions under test are required directly from the real,
 * production replication.js (via its module.exports guard, inert in a
 * browser) -- never a second, copy-pasted implementation that could
 * silently drift from what actually ships.
 */
const assert = require('assert');
const path = require('path');
const { classifyRowHealth, categorizeReplicationError, _severityRank } =
    require(path.join(__dirname, '..', '..', 'app', 'static', 'js', 'replication.js'));

let failures = 0;
function test(name, fn) {
    try {
        fn();
        console.log(`PASS: ${name}`);
    } catch (e) {
        failures++;
        console.log(`FAIL: ${name}`);
        console.log(`  ${e.message}`);
    }
}

// ── classifyRowHealth: the core "never falsely Healthy" guarantee ────

test('classifyRowHealth: no result at all -> not_checked', () => {
    assert.strictEqual(classifyRowHealth(null), 'not_checked');
    assert.strictEqual(classifyRowHealth(undefined), 'not_checked');
});

test('classifyRowHealth: connected=false (any engine) -> failed, never healthy', () => {
    assert.strictEqual(classifyRowHealth({ connected: false, status: 'ok' }), 'failed');
    assert.strictEqual(classifyRowHealth({ connected: false }), 'failed');
});

test('classifyRowHealth: connected=true + status critical -> critical', () => {
    assert.strictEqual(classifyRowHealth({ connected: true, status: 'critical' }), 'critical');
});

test('classifyRowHealth: connected=true + status warning -> warning', () => {
    assert.strictEqual(classifyRowHealth({ connected: true, status: 'warning' }), 'warning');
});

test('classifyRowHealth: connected=true + status ok -> healthy', () => {
    assert.strictEqual(classifyRowHealth({ connected: true, status: 'ok' }), 'healthy');
});

test('classifyRowHealth: MySQL/MariaDB replica with IO thread stopped reports critical, never healthy', () => {
    // Mirrors checks.py's _mysql_status(): a stopped thread always forces
    // "critical" regardless of connected=true -- this proves the frontend
    // never overrides or softens that backend judgment.
    const result = { connected: true, status: 'critical', view: 'replica', io_running: 'No' };
    assert.strictEqual(classifyRowHealth(result), 'critical');
});

test('classifyRowHealth: MongoDB replica set with an unhealthy member reports critical, never healthy', () => {
    const result = {
        connected: true, status: 'critical', view: 'replicaset',
        rs_members: [{ state: 'SECONDARY', health: 'No' }],
    };
    assert.strictEqual(classifyRowHealth(result), 'critical');
});

test('classifyRowHealth: MongoDB high secondary lag reports critical, not healthy, even though connected', () => {
    const result = { connected: true, status: 'critical', view: 'replicaset' };
    assert.strictEqual(classifyRowHealth(result), 'critical');
});

test('classifyRowHealth: unknown/garbage status string never silently becomes healthy', () => {
    assert.strictEqual(classifyRowHealth({ connected: true, status: 'something-unexpected' }), 'warning');
});

// ── categorizeReplicationError ────────────────────────────────────────

test('categorizeReplicationError: timeout', () => {
    assert.strictEqual(categorizeReplicationError('Connection timed out').category, 'timeout');
});

test('categorizeReplicationError: authentication failure (MySQL)', () => {
    const r = categorizeReplicationError("Access denied for user 'repl'@'10.0.0.1' (using password: YES)");
    assert.strictEqual(r.category, 'authentication');
});

test('categorizeReplicationError: authentication failure (PostgreSQL)', () => {
    const r = categorizeReplicationError('FATAL: password authentication failed for user "repl"');
    assert.strictEqual(r.category, 'authentication');
});

test('categorizeReplicationError: permission denied, distinct from authentication', () => {
    const r = categorizeReplicationError("Access denied; you need (at least one of) the REPLICATION CLIENT privilege(s) for this operation");
    assert.strictEqual(r.category, 'permission');
});

test('categorizeReplicationError: unsupported command (the confirmed MariaDB 1064 case)', () => {
    const r = categorizeReplicationError('(1064, "You have an error in your SQL syntax; check the manual")');
    assert.strictEqual(r.category, 'unsupported_command');
});

test('categorizeReplicationError: connectivity failure', () => {
    assert.strictEqual(categorizeReplicationError("Can't connect to MySQL server on '10.0.0.5'").category, 'connectivity');
    assert.strictEqual(categorizeReplicationError('Connection refused').category, 'connectivity');
});

test('categorizeReplicationError: empty/missing message never throws', () => {
    assert.strictEqual(categorizeReplicationError('').category, 'unknown');
    assert.strictEqual(categorizeReplicationError(undefined).category, 'unknown');
});

// ── _severityRank (drives the "severity" sort) ────────────────────────

test('_severityRank: critical sorts before failed, before warning, before healthy, before not_checked', () => {
    assert.ok(_severityRank('critical') < _severityRank('failed'));
    assert.ok(_severityRank('failed') < _severityRank('warning'));
    assert.ok(_severityRank('warning') < _severityRank('healthy'));
    assert.ok(_severityRank('healthy') < _severityRank('not_checked'));
});

if (failures > 0) {
    console.log(`\n${failures} test(s) FAILED`);
    process.exitCode = 1;
} else {
    console.log('\nAll tests PASSED');
}
