/* Copyright 2026 LabRat contributors. SPDX-License-Identifier: Apache-2.0 */
/** Run with `node tests/js/signed-out.mjs`; no browser or network required.
 *
 * A 401 from any API read sends the page to sign-in with its own address,
 * query and anchor included, once; a paired wall display goes to the
 * pairing page the server names instead (planning/specs/
 * settings-and-navigation.md, "Sessions and sign-in").
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const main = fs.readFileSync(new URL('../../src/labrat/static/js/main.js', import.meta.url), 'utf8');
// The API helpers alone: main.js also binds page menus at load.
const start = main.indexOf('const LABRAT_API');
const end = main.indexOf('/** How often a signed-in page checks');

/**
 * Run the helpers against one page address and one server reply.
 *
 * @param {string} href - The page the browser is on.
 * @param {number} status - The reply's HTTP status.
 * @param {object} body - The reply's JSON body.
 * @returns {Promise<{visits: string[], context: object}>} Where the page went.
 */
async function load(href, status, body) {
    const visits = [];
    const url = new URL(href);
    const location = { pathname: url.pathname, search: url.search, hash: url.hash, origin: url.origin,
        assign: target => visits.push(target) };
    const fetch = async () => ({ status, ok: status < 400, headers: { get: () => null }, json: async () => body });
    const context = vm.createContext({ location, fetch, URL, Date, Number, Error });
    vm.runInContext(main.slice(start, end), context);
    return { visits, context };
}

// Signed out: one visit to sign-in carrying the whole address.
let { visits, context } = await load('http://lab.test/observations?room=3&wallboard=1#watch', 401,
    { error: 'authentication_required', signin: '/signin' });
await assert.rejects(context.labratJson('/api/v1/topology'), error => error.status === 401);
await assert.rejects(context.labratJson('/api/v1/wan'));
assert.deepEqual(visits, ['/signin?next=%2Fobservations%3Froom%3D3%26wallboard%3D1%23watch']);

// A display whose pairing ended goes to the pairing page, with no `next`.
({ visits, context } = await load('http://lab.test/observations?wallboard=1', 401,
    { error: 'authentication_required', signin: '/display' }));
await assert.rejects(context.labratJson('/api/v1/topology'));
assert.deepEqual(visits, ['/display']);

// A reply naming another site is never followed.
({ visits, context } = await load('http://lab.test/home', 401, { signin: '//evil.example/x' }));
await assert.rejects(context.labratJson('/api/v1/session'));
assert.deepEqual(visits, ['/signin?next=%2Fhome']);

// Other failures stay on the page.
({ visits, context } = await load('http://lab.test/home', 403, { error: 'forbidden' }));
await assert.rejects(context.labratJson('/api/v1/session'));
assert.deepEqual(visits, []);
console.log('Signed-out checks passed.');
