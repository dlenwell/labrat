/* Copyright 2026 LabRat contributors. SPDX-License-Identifier: Apache-2.0 */
/** Run with `node tests/js/machines.mjs`; no browser or network required.
 *
 * Machine health on the Cluster page (machines.js): every reason becomes an
 * Attention item with the server's own words, and verdicts are counted.
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const read = file => fs.readFileSync(new URL(`../../src/labrat/static/js/${file}`, import.meta.url), 'utf8');
const widgets = {};
for (const name of ['el', 'bytes', 'percent', 'uptime', 'ago', 'lamp', 'tip', 'meter', 'severity', 'panel', 'row',
    'stats', 'sum', 'area', 'attention']) {
    widgets[name] = () => null;
}
const context = vm.createContext({ window: { LabratWidgets: widgets } });
vm.runInContext(read('machines.js'), context);
const machines = context.window.LabratMachines;

const nodes = [
    { name: 'store', remote_id: 'store', health: { status: 'failing', reasons: [
        { level: 'failing', text: 'SMART health FAILED', part: 'sdb' },
        { level: 'note', text: '12 interface CRC errors (check the cable)', part: 'sda' },
    ] } },
    { name: 'gpu box', remote_id: 'gpu box', health: { status: 'unknown', reasons: [
        { level: 'unknown', text: 'no data since 2026-12-03 10:30 UTC (timeout)', part: 'node_exporter' },
    ] } },
    { name: 'quiet', remote_id: 'quiet', health: { status: 'ok', reasons: [] } },
    { name: 'old', remote_id: 'old' },
];

const items = machines.attentionItems(nodes, '/cluster');
assert.deepEqual(JSON.parse(JSON.stringify(items)), [
    { tone: 'alarm', text: 'store sdb: SMART health FAILED.', href: '/cluster/nodes/store' },
    { tone: 'info', text: 'store sda: 12 interface CRC errors (check the cable).', href: '/cluster/nodes/store' },
    { tone: 'warn', text: 'gpu box node_exporter: no data since 2026-12-03 10:30 UTC (timeout).', href: '/cluster/nodes/gpu%20box' },
]);
assert.deepEqual(JSON.parse(JSON.stringify(machines.verdictCounts(nodes))), { ok: 1, warning: 0, failing: 1, unknown: 2 });
console.log('machines.mjs: ok');
