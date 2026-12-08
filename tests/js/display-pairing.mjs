/* Copyright 2026 LabRat contributors. SPDX-License-Identifier: Apache-2.0 */
/** Run with `node tests/js/display-pairing.mjs`; no browser or network required.
 *
 * The wall display pairing page needs no keyboard: it opens Observations
 * once paired, reloads for a new code when its code expires, and keeps
 * asking through server errors (planning/specs/observations.md, "Wall
 * displays").
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const source = fs.readFileSync(new URL('../../src/labrat/static/js/display.js', import.meta.url), 'utf8');

/**
 * Load the page script with one scripted series of status replies.
 *
 * @param {Array<object|Error>} replies - What each status check gets.
 * @returns {{check: Function, place: object, timers: Function[]}} The pieces.
 */
function load(replies) {
    const place = { visits: [], reloads: 0, assign(url) { this.visits.push(url); }, reload() { this.reloads += 1; } };
    const timers = [];
    const card = { dataset: { status: '/display/status', refresh: '3' } };
    const context = vm.createContext({
        document: { querySelector: () => card }, location: place, Number,
        setTimeout: fn => timers.push(fn),
        labratJson: async () => { const next = replies.shift(); if (next instanceof Error) throw next; return next; },
    });
    vm.runInContext(source, context);
    return { place, timers };
}

/** Run the next scheduled check. @param {Function[]} timers - Pending checks. */
const tick = async timers => { await timers.shift()(); };

let { place, timers } = load([new Error('restarting'), { state: 'pending' }, { state: 'paired', next: '/observations?wallboard=1' }]);
await tick(timers);
await tick(timers);
assert.deepEqual(place.visits, [], 'errors and pending keep waiting');
await tick(timers);
assert.deepEqual(place.visits, ['/observations?wallboard=1']);
assert.equal(timers.length, 0, 'stops asking once paired');

({ place, timers } = load([{ state: 'expired' }]));
await tick(timers);
assert.equal(place.reloads, 1, 'an expired code reloads for a new one');

({ place, timers } = load([{ state: 'paired', next: '//evil.example/' }]));
await tick(timers);
assert.deepEqual(place.visits, [], 'never follows an address off this site');
console.log('Display pairing checks passed.');
