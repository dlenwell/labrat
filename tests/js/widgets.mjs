/* Copyright 2026 LabRat contributors. SPDX-License-Identifier: Apache-2.0 */
/** Check the widget kit's pure helpers and the cluster model's derived facts. */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const source = (name) => fs.readFileSync(new URL(`../../src/labrat/static/js/${name}`, import.meta.url), 'utf8');
const window = { setTimeout: () => 0 };
const document = { readyState: 'complete', querySelectorAll: () => [], getElementById: () => null };
const context = vm.createContext({labratServerNow:()=>Date.now(), window, document, setTimeout: () => 0, Date, Math, Number, JSON, Map, Set, assert });
vm.runInContext(source('widgets.js'), context);
vm.runInContext(source('cluster-model.js'), context);
vm.runInContext(source('network-model.js'), context);
const W = window.LabratWidgets;
const M = window.LabratClusterModel;
const { niceCeil, fractionCeil, timeTicks, foldSlices, segment, squarify } = W.internals;

// Formatters.
assert.equal(W.bytes(1536 * 1024 ** 3), '1.5 TiB');
assert.equal(W.bytes(null), '—');
assert.equal(W.rate(1250000), '10.0 Mb/s');
assert.equal(W.percent(0.426), '43%');
assert.equal(W.severity(0.85), 'is-warning');
assert.equal(W.severity(0.95), 'is-alarm');
assert.deepEqual(JSON.parse(JSON.stringify(W.tally([{ k: 'a' }, { k: 'b' }, { k: 'a' }], (row) => row.k))), [{ label: 'a', value: 2 }, { label: 'b', value: 1 }]);

// Scales.
assert.equal(niceCeil(3.2), 5);
assert.equal(niceCeil(0.21), 0.25);
assert.equal(niceCeil(80), 100);
assert.equal(niceCeil(0), 1);
assert.equal(fractionCeil(0.04), 0.1);
assert.equal(fractionCeil(0.97), 1);
const ticks = timeTicks(0, 86400);
assert.equal(ticks[ticks.length - 1].label, 'now');
assert.equal(ticks[0].label, '−24 h');
assert.equal(ticks.length, 5);
assert.equal(timeTicks(0, 3600)[0].label, '−1 h');
assert.equal(timeTicks(0, 1800)[0].label, '−30 min');

// Slices keep fixed colours by position; past five, the tail folds into Other.
const folded = foldSlices([...'abcdefg'].map((label, index) => ({ label, value: 10 - index })).concat([{ label: 'off', value: 2, tone: 'muted' }, { label: 'none', value: 0 }]));
assert.equal(folded.map((slice) => slice.slot).join(), '1,2,3,4,other,muted');
assert.equal(folded[4].value, 6 + 5 + 4);
assert.equal(foldSlices([{ label: 'x', value: 1 }])[0].slot, '1');

// A whole ring is drawn as two arcs; a wedge starts at the centre.
assert.equal((segment(100, 90, 60, 0, 1).match(/A/g) || []).length, 4);
assert.ok(segment(100, 90, 0, 0, 0.25).startsWith('M100,100'));

// The treemap fills its box exactly.
const placed = squarify([{ value: 6 }, { value: 3 }, { value: 1 }, { value: 0 }], { x: 0, y: 0, w: 100, h: 50 });
assert.equal(placed.length, 3);
assert.ok(Math.abs(placed.reduce((total, rect) => total + rect.w * rect.h, 0) - 5000) < 1e-6);
assert.equal(squarify([], { x: 0, y: 0, w: 10, h: 10 }).length, 0);

// Feeds register by name.
W.register('test.feed', () => ({ widget: 'donut', data: [] }));

// Cluster model: history is weighted by CPUs and installed memory.
const node = (id, extra = {}) => ({ remote_id: id, name: id, status: 'online', maxcpu: 4, maxmem: 100, mem: 50, cpu: 0.1, ...extra });
const cluster = {
  nodes: [
    node('a', { history: [{ t: 1, cpu: 0.5, mem: 0.5 }] }),
    node('b', { maxcpu: 12, maxmem: 300, history: [{ t: 1, cpu: 0.1, mem: 0.1 }], disks: [{ path: '/dev/sda', worn_percent: 85 }] }),
  ],
  guests: [
    { vmid: 1, name: 'one', node: 'a', status: 'running', kind: 'vm', vcpus: 8, memory: 10 },
    { vmid: 2, name: 'two', node: 'b', status: 'stopped', kind: 'container', memory: 5 },
    { vmid: 3, name: 'tpl', node: 'b', status: 'stopped', kind: 'vm', template: true },
  ],
  networks: [],
  cluster: { quorate: true, not_backed_up: [1, 2] },
};
const history = M.clusterHistory(cluster);
assert.equal(history.length, 1);
assert.ok(Math.abs(history[0].cpu - (0.5 * 4 + 0.1 * 12) / 16) < 1e-9);
assert.ok(Math.abs(history[0].mem - (50 + 30) / 400) < 1e-9);
assert.equal(M.runningGuests(cluster).length, 1);
assert.equal(M.runningGuests(cluster, 'b').length, 0);
assert.equal(M.osFamily({ ostype: 'l26' }), 'Linux');
assert.equal(M.guestOs({ ostype: 'win11', agent: { os: { name: 'Example OS' } } }), 'Example OS');

// Attention: worst first, linked under the given base.
const items = M.attentionItems(cluster, '/cluster');
assert.equal(items[0].tone, 'alarm');
assert.match(items[0].text, /85% worn/);
assert.equal(items[0].href, '/cluster/nodes/b');
assert.ok(items.some((item) => item.tone === 'info' && /8 vCPUs/.test(item.text)));
assert.ok(items.some((item) => /2 of 2 guests are in no backup job/.test(item.text)));
// Device drawer: a device matches a node by observation ID, a guest by source and VM ID.
vm.runInContext(source('device-cluster.js'), context);
const D = window.LabratDeviceCluster;
const data = { sources: [{ id: 9, ...cluster, nodes: cluster.nodes.map((item, index) => ({ ...item, id: 100 + index })) }] };
assert.equal(D.match(data, { observations: [{ id: 101 }] }).node.remote_id, 'b');
assert.equal(D.match(data, { observations: [{ id: 7, client: { virtualization: { source_id: 9, vmid: 2 } } }] }).guest.name, 'two');
assert.equal(D.match(data, { client: { virtualization: { source_id: 9, vmid: 1 } }, observations: [] }).guest.name, 'one');
assert.equal(D.match(data, { observations: [{ id: 5 }] }), null);
assert.equal(D.match(data, { observations: [{ id: 7, client: { virtualization: { source_id: 8, vmid: 1 } } }] }), null);

// Wi-Fi channels: one group per band in band order, your own channels marked.
const N = window.LabratNetworkModel;
// Section freshness: a failed refresh with a kept reading is not current.
assert.deepEqual({ ...N.sectionState({ status: 'complete', sampled_at: 't1' }) }, { current: true, label: null, since: null });
assert.equal(N.sectionState({ status: 'partial', sampled_at: 't1' }).current, true);
assert.deepEqual({ ...N.sectionState({ status: 'failed', sampled_at: 't0' }) }, { current: false, label: 'last refresh failed', since: 't0' });
assert.deepEqual({ ...N.sectionState({ status: 'failed', sampled_at: null }) }, { current: false, label: 'could not be read', since: null });
assert.equal(N.sectionState(undefined).label, 'not reported');
// Rules in reported order, as consecutive runs of one stage: automatic
// rules before and after the owner's stay where they are.
const policies = [
  { order: 0, scope: 'system', name: 'default deny', quick: false, enabled: true, source: {}, destination: {} },
  { order: 1, scope: 'floating', name: 'block bad host', quick: true, enabled: true, protocol: 'TCP', ip_version: 'inet', source: { values: [] }, destination: { values: ['203.0.113.250'], ports: ['22'], negate: true } },
  { order: 2, scope: 'interface', name: 'allow v4', quick: false, enabled: true, ip_version: 'inet', protocol: 'any', source: { values: ['lan'], ports: [] }, destination: { values: [], ports: [] } },
  { order: 3, scope: 'interface', name: 'allow v6', quick: false, enabled: true, ip_version: 'inet6', protocol: 'any', source: { values: ['lan'], ports: [] }, destination: { values: [], ports: [] } },
  { order: 4, scope: 'interface', name: 'old', quick: null, enabled: false, legacy: true, source: {}, destination: {} },
  { order: 5, scope: 'system', name: 'let out', enabled: true, source: {}, destination: {} },
];
const stages = N.ruleGroups({ policies: [...policies].reverse() });
assert.equal(stages.map((stage) => stage.scope).join(), 'system,floating,interface,system');
assert.equal(stages[2].rules.map((rule) => rule.name).join(), 'allow v4,allow v6,old');
assert.equal(stages[2].rules[0].marks.join(), 'not quick');
assert.equal(stages[2].rules[2].marks.join(), 'not yet migrated,disabled');
assert.equal(stages[1].rules[0].match, 'IPv4 TCP from any to not 203.0.113.250 port 22');
// Identical rules but for their address family read differently.
assert.equal(stages[2].rules[0].match, 'IPv4 any protocol from lan to any');
assert.equal(stages[2].rules[1].match, 'IPv6 any protocol from lan to any');
// Overview readouts: current, a failed section (last known), a failed poll, a first failure.
const ok = { status: 'complete', sampled_at: 't1' };
assert.equal(N.readoutState({ available: true, sections: { vpn: ok } }, 'vpn').current, true);
let readout = N.readoutState({ available: true, sections: { vpn: { status: 'failed', sampled_at: 't0' } } }, 'vpn');
assert.equal([readout.current, readout.note, readout.since, readout.unread].join(), 'false,last refresh failed,t0,false');
readout = N.readoutState({ available: false, sections: { vpn: ok } }, 'vpn');
assert.equal([readout.current, readout.note, readout.since].join(), 'false,latest poll failed,t1');
readout = N.readoutState({ available: true, sections: { vpn: { status: 'failed', sampled_at: null } } }, 'vpn');
assert.equal([readout.current, readout.unread].join(), 'false,true');
// WireGuard peers: keepalive peers go stale; others go idle; some never connected.
const at = 1_800_000_000_000;
assert.equal(N.peerState({ handshake: null }, at).key, 'never');
assert.equal(N.peerState({ handshake: at / 1000 - 60, keepalive: 25 }, at).key, 'recent');
assert.equal(N.peerState({ handshake: at / 1000 - 400, keepalive: 25 }, at).key, 'stale');
assert.equal(N.peerState({ handshake: at / 1000 - 400, keepalive: null }, at).key, 'idle');
// Gateways: unmonitored ones are never "up"; stale rows are last known.
const gw = (extra = {}) => ({ name: 'WAN_DHCP', status: 'none', label: 'Online', monitored: false, default: true, ...extra });
const fresh = { available: true, sections: { gateways: { status: 'complete', sampled_at: 't1' } } };
let view = N.gatewayView({ ...fresh, gateways: [gw(), gw({ name: 'WAN_DHCP6' })] });
assert.equal(view.aside, '2 not monitored');
assert.equal(view.rows[0].label, 'Online (not monitored)');
assert.equal(view.rows[0].tone, 'off');
assert.equal(view.rows[0].showDefault, true);
view = N.gatewayView({ ...fresh, gateways: [gw({ monitored: true }), gw({ name: 'B', monitored: true, status: 'down', label: 'Offline' }), gw({ name: 'C' })] });
assert.equal(view.aside, '1 of 2 monitored up · 1 not monitored');
assert.deepEqual(view.rows.map((row) => row.tone), ['on', 'alarm', 'off']);
// The gateway section failed: last known, greyed, no default badge.
view = N.gatewayView({ available: true, sections: { gateways: { status: 'failed', sampled_at: 't0' } }, gateways: [gw({ monitored: true })] });
assert.equal(view.current, false);
assert.equal(view.rows[0].label, 'last known: Online');
assert.equal(view.rows[0].showDefault, false);
assert.equal(view.aside, 'last refresh failed; last known from t0');
// The whole latest poll failed while the cached section says complete.
view = N.gatewayView({ ...fresh, available: false, gateways: [gw({ monitored: true })] });
assert.deepEqual([view.current, view.rows[0].tone, view.rows[0].showDefault], [false, 'off', false]);
assert.equal(view.aside, 'latest poll failed; last known from t1');
const groups = N.channelGroups({
  neighbours: [{ band: '5', channel: 36, count: 2 }, { band: '2.4', channel: 6, count: 4 }, { band: '2.4', channel: 1, count: 1 }],
  devices: [{ kind: 'access_point', roles: ['access_point'], radios: [{ band: 2.4, channel: 6 }, { band: 5.8, channel: 149 }] }, { kind: 'switch', roles: ['switch'], radios: [{ band: 2.4, channel: 1 }] }],
});
assert.equal(groups.map((group) => group.label).join(), '2.4 GHz,5 GHz');
assert.equal(groups[0].rows.map((row) => `${row.label}:${row.value}:${row.mark}`).join(), '6:4:true,1:1:false');
assert.equal(groups[1].rows[0].mark, false);
// A console that routes and broadcasts Wi-Fi still marks its channels.
const consoleGroups = N.channelGroups({
  neighbours: [{ band: '2.4', channel: 11, count: 3 }],
  devices: [{ kind: 'gateway', roles: ['gateway', 'access_point'], radios: [{ band: 2.4, channel: 11 }] }],
});
assert.equal(consoleGroups[0].rows[0].mark, true);
assert.equal(N.bandName(6.0), '6');
assert.equal(N.channelGroups({}).length, 0);

// Disk issues: SMART health first; sector counts warn only at replacement levels, else a note.
assert.equal(M.diskIssues({ health: 'FAILED', smart: { pending_sectors: 3 } }).map((item) => item.tone).join(), 'alarm,info');
const failing = M.diskIssues({ health: 'PASSED', smart: { reallocated_sectors: 10, pending_sectors: 728, uncorrectable_sectors: 64 } })[0];
assert.equal(failing.tone, 'warn');
assert.match(failing.text, /10 reallocated, 728 pending, 64 uncorrectable: plan a replacement/);
assert.equal(M.sectorIssue({ smart: { reallocated_sectors: 5 } }).tone, 'info');
assert.equal(M.sectorIssue({ smart: { reallocated_sectors: 1, pending_sectors: 8, uncorrectable_sectors: 3 } }).tone, 'info');
assert.equal(M.sectorIssue({ smart: { media_errors: 12 } }).tone, 'warn');
assert.equal(M.sectorIssue({ smart: { pending_sectors: 0 } }), null);
const noted = M.attentionItems({ ...cluster, nodes: [node('c', { disks: [{ path: '/dev/sdd', smart: { reallocated_sectors: 5 } }] })] }, '/cluster');
assert.ok(noted.some((item) => item.tone === 'info' && /sdd has 5 reallocated, below replacement levels/.test(item.text)));
assert.equal(M.diskIssues({ health: 'PASSED', type: 'hdd', smart: { temperature_c: 30 } }).length, 0);
assert.equal(M.tempTone({ type: 'hdd', smart: { temperature_c: 52 } }), 'warn');

// ZFS shelf: devices match SMART records by serial, grouped by vdev; scan lines read short.
vm.runInContext(source('widget-shelf.js'), context);
vm.runInContext(source('shelf-model.js'), context);
const Z = window.LabratShelfModel;
const bays = Z.members({ name: 'tank', vdevs: [
  { name: 'raidz1-0', depth: 0, leaf: false },
  { name: 'ata-EXAMPLE_SER1-part1', depth: 1, leaf: true, state: 'ONLINE' },
  { name: 'ata-EXAMPLE_SER2-part1', depth: 1, leaf: true, state: 'FAULTED' },
  { name: 'logs', depth: 0, leaf: false },
  { name: 'nvme0n1', depth: 1, leaf: true, state: 'ONLINE' },
] }, { disks: [{ path: '/dev/sdb', serial: 'SER2' }, { path: '/dev/sda', serial: 'SER1' }, { path: '/dev/nvme0n1', serial: null }] });
assert.equal(bays.map((bay) => `${bay.group}:${bay.disk && bay.disk.path}`).join(), 'raidz1-0:/dev/sda,raidz1-0:/dev/sdb,logs:/dev/nvme0n1');
assert.match(Z.scrub('scrub repaired 0B in 13:44:07 with 2 errors on Sun Nov  8 14:08:09 2026').text, /^Scrub .*: 0B repaired, 2 errors, took 13:44:07$/);
assert.equal(Z.scrub('scrub repaired 0B in 13:44:07 with 2 errors on Sun Nov  8 14:08:09 2026').tone, 'warn');
assert.equal(Z.scrub(null).tone, 'off');
assert.match(Z.scrub('scrub repaired 128K with 0 errors on Mon Nov 09 13:56:30 2026 UTC', '2026-11-09T13:56:30+00:00').text, /^Scrub .*: 128K repaired, 0 errors$/);

// A running scan: share done, time left counted from the sample, and work done.
const resilverLine = 'resilver in progress since Tue Nov 17 12:40:56 2026 10.6T / 49.5T scanned at 1.31G/s, '
  + '6.18T / 49.5T issued at 786M/s 751G resilvered, 12.50% done, 16:03:13 to go';
const sampled = '2026-11-17T15:00:00Z';
const resilver = Z.scanProgress(resilverLine, sampled, Date.parse(sampled) + 3 * 60 * 1000);
assert.equal(resilver.kind, 'Resilvering');
assert.equal(resilver.tone, 'warn');
assert.equal(resilver.fraction, 0.125);
assert.equal(resilver.label, '12.5% done');
assert.match(resilver.left, /^About 16 h left · done around /);
assert.equal(resilver.detail, '6.18T of 49.5T issued at 786M/s · 751G resilvered');
const scrubbing = Z.scanProgress('scrub in progress since Sun Nov  8 00:24:01 2026 3.2T / 20T scanned, 1.1T / 20T issued, 0B repaired, 5.50% done, 2 days 04:00:00 to go', sampled, Date.parse(sampled));
assert.equal(scrubbing.kind, 'Scrubbing');
assert.equal(scrubbing.tone, 'on');
assert.match(scrubbing.left, /^About 2 d 4 h left/);
assert.equal(scrubbing.detail, '1.1T of 20T issued · 0B repaired');
assert.equal(Z.scanProgress('scrub in progress since Sun Nov  8 2026 0B / 20T scanned, 0B / 20T issued, 0.00% done, no estimated completion time').left, 'No estimate yet');
assert.equal(Z.scanProgress(resilverLine, sampled, Date.parse(sampled) + 17 * 3600 * 1000).left, 'Past its estimate; finishing');
assert.equal(Z.scanProgress('scrub repaired 0B in 13:44:07 with 0 errors on Sun Nov  8 14:08:09 2026'), null);
assert.equal(Z.scanProgress(null), null);

// Ceph pool colours: fixed by raw use; an OSD carries the pools whose rule keeps to its class.
const cephData = {
  osd_list: [{ id: 1, device_class: 'hdd' }, { id: 2, device_class: 'nvme' }],
  pool_list: [{ name: 'small', raw_used: 1, rule: 'replicated_hdd' }, { name: 'big', raw_used: 9, rule: 'replicated_nvme' }, { name: 'any', raw_used: 5, rule: 'replicated_rule' }],
};
const slots = M.cephPoolSlots(cephData);
assert.equal(slots.map((entry) => `${entry.pool.name}:${entry.slot}:${entry.deviceClass}`).join(), 'big:1:nvme,any:2:null,small:3:hdd');
assert.equal(M.osdPools({ device_class: 'hdd' }, slots).map((entry) => entry.pool.name).join(), 'any,small');
assert.equal(M.osdPools({ device_class: 'nvme' }, slots).map((entry) => entry.pool.name).join(), 'big,any');
assert.equal(M.ruleClass('replicated_ssd', cephData.osd_list), null);

// Latency gauge: 10–150 ms scale, clamped by the gauge; yellow over 80, red over 100.
assert.equal(Z.latencySpec(10, '').value, 0);
assert.equal(Z.latencySpec(150, '').value, 1);
assert.equal(Z.latencySpec(80, '').tone, 'on');
assert.equal(Z.latencySpec(81, '').tone, 'warn');
assert.equal(Z.latencySpec(101, '').tone, 'alarm');
assert.equal(Z.latencySpec(null, '').tone, 'off');
assert.equal(Z.latencySpec(45, '').kind, 'dial');
assert.equal(Z.osdLatency({ commit_latency_ms: 12, apply_latency_ms: 40 }), 40);
assert.equal(Z.osdLatency({}), null);

// Every drive: one chassis per node, grouped boot, ZFS, Ceph by class, then the rest.
const drivesSource = {
  cluster: { ceph: { health: 'HEALTH_OK', osds: { up: 1, total: 1 }, osd_list: [{ id: 3, name: 'osd.3', host: 'node-a', device_class: 'hdd', status: 'up', in: true, percent_used: 10, commit_latency_ms: 20 }],
    pool_list: [{ name: 'rbd', raw_used: 5, rule: 'replicated_hdd' }] } },
  nodes: [{ name: 'node-a', rootfs_used: 1, rootfs_total: 4, history: [], disks: [
    { path: '/dev/nvme0n1', type: 'nvme', boot: true, size: 1, smart: {} },
    { path: '/dev/sda', type: 'hdd', serial: 'S1', size: 2, smart: {} },
    { path: '/dev/sdb', type: 'hdd', osds: ['3'], size: 3, smart: { pending_sectors: 70 } },
    { path: '/dev/sdc', type: 'ssd', size: 4, smart: {} },
  ], zfs: [{ name: 'tank', size: 10, alloc: 5, vdevs: [{ name: 'mirror-0', depth: 0, leaf: false }, { name: 'ata-X_S1-part1', depth: 1, leaf: true, state: 'ONLINE' }] }] }],
};
const everyDrive = Z.clusterDrives(drivesSource);
assert.equal(everyDrive.chassis.length, 1);
assert.equal(everyDrive.chassis[0].groups.map((group) => `${group.name}:${group.bays.map((bay) => bay.label).join('+')}`).join(), 'Boot:nvme0n1,ZFS tank:sda,Ceph hdd OSDs:OSD 3,Other drives:sdc');
assert.equal(everyDrive.chassis[0].groups[0].bays[0].gauges[0].value, 0.25);
assert.equal(everyDrive.health.tone, 'warn');
assert.equal(everyDrive.health.key.map((entry) => `${entry.label}:${entry.slot}`).join(), 'rbd:1,tank (node-a):2');
assert.ok(everyDrive.health.found.some((item) => /node-a sdb: 70 pending: plan a replacement/.test(item.text)));

// A Linux machine's real disk I/O: each bay follows its own drive, the header shows the total.
const ioSource = { nodes: [{ name: 'box', history: [], disk_io: { busy: 0.3, read_bps: 2097152, write_bps: 1048576, disks: 2 }, disks: [
  { path: '/dev/sda', type: 'hdd', size: 1, smart: {}, io: { busy: 0.3, read_bps: 2097152, write_bps: 1048576 } },
  { path: '/dev/sdb', type: 'hdd', size: 1, smart: {}, io: { busy: 0, read_bps: 0, write_bps: 0 } },
  { path: '/dev/sdc', type: 'ssd', size: 1, smart: {} },
] }] };
const ioDrives = Z.clusterDrives(ioSource).chassis[0];
assert.equal(ioDrives.aside, 'I/O busy · 3 MiB/s');
assert.deepEqual(ioDrives.groups[0].bays.map((bay) => bay.activity.level), ['busy', 'idle', 'busy']);
assert.equal(ioDrives.groups[0].bays[2].activity.source.startsWith("the machine's disks"), true);
assert.equal(Z.nodeBusyness({ history: [] }).total, undefined);
assert.equal(W.shelfInternals.blinkSeconds(0), 9);
assert.equal(W.shelfInternals.blinkSeconds(0.5) < 0.4, true);
assert.equal(W.shelfInternals.blinkSeconds(0.01), 2.5);

// A node's drives as one flat list for its faceplate, same order as the overview.
assert.equal(Z.drivesByNode(drivesSource).get('node-a').map((bay) => bay.label).join(), 'nvme0n1,sda,OSD 3,sdc');

// Bay layout: rows and columns balanced (8 drives make two rows of 4), no empty slots.
assert.equal(W.shelfInternals.bayLayout(8, 4), 4);
assert.equal(W.shelfInternals.bayLayout(8, 9), 4);
assert.equal(W.shelfInternals.bayLayout(8, 3), 3);
assert.equal(W.shelfInternals.bayLayout(12, 4), 4);
assert.equal(W.shelfInternals.bayLayout(6, 5), 3);
assert.equal(W.shelfInternals.bayLayout(2, 4), 2);
assert.equal(W.shelfInternals.bayLayout(2, 1), 0);

// Ceph: OSDs find their drives through the nodes' disk lists; down is red, out and near full amber.
const drives = Z.osdDisks([{ name: 'node-a', disks: [{ path: '/dev/sdb', osds: ['3'] }] }]);
assert.equal(drives.get('3').node, 'node-a');
const osd = { name: 'osd.3', status: 'up', in: true, percent_used: 40, commit_latency_ms: 5 };
assert.equal(Z.osdIssues(osd, null).length, 0);
assert.equal(Z.osdIssues({ ...osd, status: 'down' }, null)[0].tone, 'alarm');
assert.equal(Z.osdIssues({ ...osd, in: false }, null)[0].tone, 'warn');
assert.equal(Z.osdIssues({ ...osd, percent_used: 87 }, null)[0].tone, 'warn');
assert.equal(Z.osdIssues({ ...osd, percent_used: 96 }, null)[0].tone, 'alarm');
assert.equal(Z.osdIssues({ ...osd, commit_latency_ms: 250 }, null)[0].tone, 'info');
assert.equal(Z.osdIssues(osd, { health: 'PASSED', smart: { pending_sectors: 80 } })[0].tone, 'warn');
console.log('widgets: ok');
