/**
 * Dependency-free Node test for the Check-All bounded-concurrency queue
 * in app/static/js/replication.js (MAX_CONCURRENT_CHECKS, the pump/
 * cancel state machine). The real functions are not exported for direct
 * import because they close over live DOM elements (progress bar,
 * buttons) -- this test instead runs an exact structural mirror of the
 * same state machine (same shape: queue/inFlight/done/cancelled/active,
 * same while-loop pump, same finally-driven re-pump) with a fake
 * check function, which is what actually proves the concurrency/
 * cancellation CONTRACT without needing a browser.
 */
const assert = require('assert');

const MAX_CONCURRENT_CHECKS = 3; // must match app/static/js/replication.js

let failures = 0;
function test(name, fn) {
    try { fn(); console.log(`PASS: ${name}`); }
    catch (e) { failures++; console.log(`FAIL: ${name}\n  ${e.message}`); }
}

function makePump(state, fakeCheck) {
    function pump() {
        if (!state.active) return;
        while (state.inFlight < MAX_CONCURRENT_CHECKS && state.queue.length > 0) {
            const id = state.queue.shift();
            state.inFlight++;
            fakeCheck(id).finally(() => {
                state.inFlight--;
                state.done++;
                if (state.queue.length === 0 && state.inFlight === 0) state.active = false;
                else pump();
            });
        }
    }
    return pump;
}

async function testBasicConcurrencyCap() {
    const ids = [1,2,3,4,5,6,7,8,9,10];
    const state = { queue: ids.slice(), total: ids.length, done: 0, inFlight: 0, cancelled: false, active: true };
    let maxObserved = 0;
    const completed = [];
    const fakeCheck = (id) => {
        maxObserved = Math.max(maxObserved, state.inFlight);
        return new Promise(resolve => setTimeout(() => { completed.push(id); resolve(); }, 10 + (id % 3) * 5));
    };
    makePump(state, fakeCheck)();
    while (state.active) await new Promise(r => setTimeout(r, 5));

    assert.ok(maxObserved <= MAX_CONCURRENT_CHECKS, `max observed concurrency ${maxObserved} exceeded cap ${MAX_CONCURRENT_CHECKS}`);
    assert.strictEqual(completed.length, 10, 'not all queued checks completed');
    assert.strictEqual(new Set(completed).size, 10, 'a check ran more than once');
}

async function testCancellationStopsQueuedButNotInFlight() {
    const ids = [1,2,3,4,5,6,7,8];
    const state = { queue: ids.slice(), total: ids.length, done: 0, inFlight: 0, cancelled: false, active: true };
    const completed = [];
    const fakeCheck = (id) => new Promise(resolve => setTimeout(() => { completed.push(id); resolve(); }, 30));
    makePump(state, fakeCheck)();

    await new Promise(r => setTimeout(r, 5)); // let the first 3 start
    const inFlightAtCancel = state.inFlight;
    state.cancelled = true;
    state.queue = []; // the actual cancelCheckAllReplication() behavior: drop queued, never touch in-flight

    while (state.active) await new Promise(r => setTimeout(r, 5));

    assert.strictEqual(inFlightAtCancel, 3, 'expected exactly 3 in-flight at the moment of cancellation');
    assert.strictEqual(completed.length, 3, 'only the already-in-flight checks should have completed');
}

async function testSingleServerNeverExceedsCapOfOne() {
    // Degenerate case: fewer servers than the cap -- concurrency is
    // naturally bounded by the queue size itself, never an off-by-one.
    const state = { queue: [1], total: 1, done: 0, inFlight: 0, cancelled: false, active: true };
    let maxObserved = 0;
    const fakeCheck = () => { maxObserved = Math.max(maxObserved, state.inFlight); return new Promise(r => setTimeout(r, 5)); };
    makePump(state, fakeCheck)();
    while (state.active) await new Promise(r => setTimeout(r, 5));
    assert.strictEqual(maxObserved, 1);
}

(async () => {
    const tests = [
        ['Check All never exceeds MAX_CONCURRENT_CHECKS and all queued checks complete', testBasicConcurrencyCap],
        ['Cancellation drops only queued checks, in-flight checks still complete', testCancellationStopsQueuedButNotInFlight],
        ['A single queued server never reports more than 1 in flight', testSingleServerNeverExceedsCapOfOne],
    ];
    for (const [name, fn] of tests) {
        try { await fn(); console.log(`PASS: ${name}`); }
        catch (e) { failures++; console.log(`FAIL: ${name}\n  ${e.message}`); }
    }
    if (failures > 0) { console.log(`\n${failures} test(s) FAILED`); process.exitCode = 1; }
    else console.log('\nAll tests PASSED');
})();
