// Copyright 2026 LabRat contributors. SPDX-License-Identifier: Apache-2.0
// Used by: Cluster.
/**
 * @file Machine health on the Cluster page (templates/private/cluster.html):
 * the Health tab (every machine at a glance, from every source), and the
 * Summary, Nodes, and Storage tabs of the plain Linux machines that
 * node_exporter, smartctl_exporter, and nvidia_gpu_exporter read
 * (labrat/linux_machines.py).
 *
 * Each node carries its verdict, `health` = {status, reasons}, worked out on
 * the server (labrat/machine_health.py), so every view says the same thing:
 * ok, warning, failing, or no data, and why. Linux node screens reuse the
 * Proxmox node screen's parts (nodes.js), so a plain Linux machine looks
 * like a Proxmox node. cluster.js calls window.LabratMachines.
 */
(() => {
    "use strict";

    const W = window.LabratWidgets;
    const { el, bytes, percent, uptime, ago, lamp, tip, meter, severity, panel, row, stats, sum, area, attention } = W;

    /** Lamp tone and word for each verdict. */
    const TONES = { ok: "on", warning: "warn", failing: "alarm", unknown: "off" };
    const WORDS = { ok: "OK", warning: "Warning", failing: "Failing", unknown: "No data" };
    /** Attention tone for each reason level. */
    const ATTENTION = { failing: "alarm", warning: "warn", unknown: "warn", note: "info" };

    /**
     * A node's verdict, or "unknown" when the server sent none.
     * @param {object} node Node view.
     * @returns {{status: string, reasons: Array<object>}} The verdict.
     */
    function healthOf(node) {
        return node.health || { status: "unknown", reasons: [] };
    }

    /**
     * A verdict as a lamp and a word.
     * @param {{status: string}} verdict The verdict.
     * @param {string} [className] Extra class.
     * @returns {HTMLElement} The badge.
     */
    function badge(verdict, className = "") {
        const status = verdict.status || "unknown";
        return el("span", { class: `machine-status is-${status} ${className}`.trim() }, [
            lamp(TONES[status] || "off", WORDS[status] || status), el("span", { text: WORDS[status] || status }),
        ]);
    }

    /**
     * A verdict's reasons as a list, worst first.
     * @param {{status: string, reasons: Array<object>}} verdict The verdict.
     * @param {number} [limit] Most reasons shown; the rest are counted.
     * @returns {HTMLElement} The list.
     */
    function reasonList(verdict, limit = Infinity) {
        const reasons = verdict.reasons || [];
        if (!reasons.length) {
            return el("p", { class: "machine-reasons-clear", text: verdict.status === "ok" ? "Every check passed." : "No details." });
        }
        const shown = reasons.slice(0, limit);
        return el("ul", { class: "machine-reasons" }, [
            ...shown.map((item) => el("li", { class: `is-${item.level}` }, [
                lamp(item.level === "note" ? "off" : TONES[item.level] || "warn", item.level),
                item.part ? el("span", { class: "machine-reason-part", text: item.part }) : null,
                el("span", { text: item.text }),
            ])),
            reasons.length > shown.length
                ? el("li", { class: "machine-reasons-more", text: `and ${reasons.length - shown.length} more` }) : null,
        ]);
    }

    /**
     * A card row: a key, a meter or text, and a figure.
     * @param {string} key Row label.
     * @param {Node|null} middle The meter or text.
     * @param {string} figure The figure on the right.
     * @param {string} [figureClass] Extra class for the figure.
     * @returns {HTMLElement} The row.
     */
    function cardRow(key, middle, figure, figureClass = "") {
        return el("div", { class: "cluster-node-row" }, [
            el("span", { class: "cluster-node-key", text: key }),
            middle || el("span"),
            el("strong", { class: `cluster-node-figure ${figureClass}`.trim(), text: figure }),
        ]);
    }

    /**
     * A temperature meter against a limit.
     * @param {number} value Degrees Celsius.
     * @param {number} limit The scale's end (its critical limit, or 100).
     * @param {Array<string>} lines Tooltip lines.
     * @param {boolean} [current] False greys it out.
     * @returns {HTMLElement} The meter.
     */
    function tempMeter(value, limit, lines, current = true) {
        const fraction = value / limit;
        return meter({
            total: limit, used: Math.min(value, limit), label: lines.join(", "), tip: lines,
            tone: !current ? "is-stale" : fraction >= 1 ? "is-alarm" : fraction >= 0.85 ? "is-warning" : "",
        });
    }

    /**
     * The storage a card lists: filesystems that are not ZFS datasets, then
     * ZFS pools (their datasets share the pool's space), else the root.
     * @param {object} node Node view.
     * @returns {Array<{label: string, total: number, used: number, text: string, status: string, tip: Array<string>}>} Rows.
     */
    function storageRows(node) {
        const rows = [];
        const filesystems = node.filesystems || (node.rootfs_total
            ? [{ mount: "/", fstype: "", size: node.rootfs_total, avail: node.rootfs_total - (node.rootfs_used || 0) }]
            : []);
        for (const fs of filesystems.filter((item) => item.fstype !== "zfs" && item.size)) {
            const used = fs.size - (fs.avail || 0);
            rows.push({
                label: fs.mount, total: fs.size, used, text: percent(used / fs.size),
                status: (fs.verdict || {}).status || "ok",
                tip: [`${fs.mount} (${fs.fstype || "filesystem"} on ${fs.device || "?"})`,
                    `${bytes(used)} used of ${bytes(fs.size)}, ${bytes(fs.avail)} free`],
            });
        }
        for (const pool of node.zfs || []) {
            const state = pool.state || pool.health || "UNKNOWN";
            rows.push({
                label: `zfs ${pool.name}`, total: pool.size || 0, used: pool.alloc || 0, text: state,
                status: (pool.verdict || {}).status || "ok",
                tip: [`ZFS pool ${pool.name}: ${state}`,
                    pool.size ? `${bytes(pool.alloc)} of ${bytes(pool.size)} allocated${pool.estimated ? " (from its mounted datasets)" : ""}` : "",
                    pool.datasets ? `${pool.datasets} mounted dataset${pool.datasets === 1 ? "" : "s"}` : ""].filter(Boolean),
            });
        }
        return rows;
    }

    /**
     * A drive's one-line summary for a card.
     * @param {object} disk Drive record with `verdict`.
     * @returns {HTMLElement} The list item.
     */
    function driveLine(disk) {
        const verdict = disk.verdict || { status: "unknown", reasons: [] };
        const smart = disk.smart || {};
        const hours = smart.power_on_hours;
        const name = (disk.path || disk.device || "").replace("/dev/", "");
        const item = el("li", { class: `machine-drive is-${verdict.status}`, tabindex: 0 }, [
            lamp(TONES[verdict.status] || "off", WORDS[verdict.status] || verdict.status),
            el("span", { class: "machine-drive-name", text: name }),
            el("span", { class: "machine-drive-model", text: `${disk.model || "Drive"} · ${bytes(disk.size)}` }),
            el("span", { class: "machine-drive-temp", text: typeof smart.temperature_c === "number" ? `${smart.temperature_c}°` : "" }),
        ]);
        tip(item, [
            `${name} · ${disk.model || "Drive"}${disk.boot ? " (boot)" : ""}`,
            `${bytes(disk.size)} ${(disk.type || "").toUpperCase()}${disk.rpm ? ` ${disk.rpm} rpm` : ""}${disk.link_gbps ? ` · ${disk.link_gbps} Gb/s` : ""}`,
            `SMART ${disk.health || "unknown"}${typeof disk.worn_percent === "number" ? ` · ${disk.worn_percent}% of life used` : ""}`,
            typeof hours === "number" ? `Powered on ${hours.toLocaleString()} h (${(hours / 24 / 365).toFixed(1)} y) · ${smart.power_cycles ?? "?"} power cycles` : "",
            ...(verdict.reasons || []).map((reason) => `${reason.level}: ${reason.text}`),
            disk.used && disk.used !== "not mounted" ? `Holds ${disk.used}` : "",
        ].filter(Boolean));
        return item;
    }

    /**
     * When the machine's exporters were last read, for a card's foot.
     * @param {object} node Node view.
     * @returns {string} Such as "read 20 s ago · drives 3 min ago".
     */
    function freshness(node) {
        const exporters = node.exporters;
        if (!exporters) {
            return node.status === "online" ? `Proxmox · read ${ago(node.live_at || node.sampled_at)}` : `Proxmox · ${node.status || "not reporting"}`;
        }
        const parts = [];
        if (exporters.node) {
            parts.push(exporters.node.read_at ? `read ${ago(exporters.node.read_at)}` : "never read");
        }
        if (exporters.smart) {
            parts.push(exporters.smart.read_at ? `drives ${ago(exporters.smart.read_at)}` : "drives never read");
        } else {
            parts.push("no drive exporter");
        }
        if (exporters.gpu) {
            parts.push(exporters.gpu.read_at ? `GPUs ${ago(exporters.gpu.read_at)}` : "GPUs never read");
        }
        return parts.join(" · ");
    }

    /**
     * One machine at a glance: verdict and reasons, temperatures, memory,
     * load, uptime, storage, and drives.
     * @param {object} node Node view (any source) with `health`.
     * @param {string} href Its node screen.
     * @returns {HTMLElement} The card.
     */
    function machineCard(node, href) {
        const verdict = healthOf(node);
        const live = node.status === "online";
        const rows = [];
        if (typeof node.cpu === "number" && live) {
            rows.push(cardRow("CPU", meter({
                total: 1, used: node.cpu, label: `CPU ${percent(node.cpu)} busy`, tone: severity(node.cpu),
            }), percent(node.cpu)));
        }
        const cpu = typeof sensorCpu === "function" ? sensorCpu(node) : null;
        if (cpu) {
            const reading = cpu.reading;
            const limit = reading.crit || reading.max || 100;
            rows.push(cardRow("CPU °C", tempMeter(reading.value, limit, [
                `CPU ${reading.display || reading.label} ${sensorValueText(reading)}`,
                reading.crit ? `Critical ${reading.crit} °C` : `Scale to ${limit} °C`,
                cpu.current ? "" : "Last known reading"].filter(Boolean), cpu.current),
            sensorValueText(reading), cpu.current ? "" : "is-stale"));
        }
        for (const gpu of node.gpus || []) {
            if (gpu.vendor === "nvidia") {
                if (typeof gpu.temperature === "number") {
                    const fresh = live && gpu.current !== false;
                    rows.push(cardRow(`${gpu.name} °C`, tempMeter(gpu.temperature, 100, nvidiaLines(gpu), fresh),
                        `${Math.round(gpu.temperature)} °C`, fresh ? "" : "is-stale"));
                }
                continue;
            }
            const value = typeof gpu.hotspot === "number" ? gpu.hotspot : gpu.edge;
            if (typeof value !== "number") {
                continue;
            }
            const lines = [gpu.name, `Edge ${gpu.edge ?? "—"} °C · hotspot ${gpu.hotspot ?? "—"} °C · memory ${gpu.memory ?? "—"} °C`,
                typeof gpu.power_w === "number" ? `${gpu.power_w} W of ${gpu.power_cap_w ?? "?"} W` : "",
                typeof gpu.fan_rpm === "number" ? `Fan ${Math.round(gpu.fan_rpm)} rpm${gpu.fan_rpm === 0 ? " (stopped while cool)" : ""}` : ""].filter(Boolean);
            rows.push(cardRow(`${gpu.name} °C`, tempMeter(value, 110, lines, live), `${Math.round(value)} °C`,
                live ? "" : "is-stale"));
        }
        if (node.maxmem && typeof node.mem === "number") {
            const fraction = node.mem / node.maxmem;
            rows.push(cardRow("Memory", meter({
                total: node.maxmem, used: node.mem, label: `${bytes(node.mem)} of ${bytes(node.maxmem)} in use`,
                tone: severity(fraction),
                tip: [`${node.name} memory`, `${bytes(node.mem)} in use of ${bytes(node.maxmem)}`,
                    node.swap_total ? `Swap ${bytes(node.swap_used)} of ${bytes(node.swap_total)}` : "No swap"],
            }), percent(fraction)));
        }
        const load = node.loadavg || [];
        if (live && typeof load[0] === "number") {
            const threads = node.maxcpu || 1;
            rows.push(cardRow("Load", meter({
                total: threads, used: Math.min(threads, load[0]), label: `Load ${load.join(", ")} on ${threads} threads`,
                tone: severity(load[0] / threads), tip: [`Load ${load.map((value) => Number(value).toFixed(2)).join(" · ")}`, "1, 5, and 15 minutes", `${threads} threads`],
            }), Number(load[0]).toFixed(2)));
        }
        const fans = [];
        for (const view of node.sensors || []) {
            const hwmon = (view.collectors || {}).hwmon || {};
            for (const reading of hwmon.readings || []) {
                if (reading.kind === "fan" && reading.role !== "gpu") {
                    fans.push(`${reading.display || reading.label} ${Math.round(reading.value)} rpm`);
                }
            }
        }
        const storage = storageRows(node);
        const drives = node.disks || [];
        const facts = [
            live && node.uptime ? `up ${uptime(node.uptime)}` : null,
            node.os || (node.pve_version ? "Proxmox VE" : null),
            node.maxcpu ? `${node.maxcpu} threads` : null,
        ].filter(Boolean);
        const card = el("article", { class: `cluster-card machine-card is-${verdict.status}` }, [
            el("header", { class: "cluster-node-heading machine-card-heading" }, [
                lamp(TONES[verdict.status] || "off", WORDS[verdict.status]),
                el("h3", {}, [el("a", { href, text: node.name })]),
                badge(verdict, "is-compact"),
            ]),
            el("p", { class: "cluster-node-model", title: node.board || node.cpu_model || "", text: facts.join(" · ") || node.board || "" }),
            reasonList(verdict, 4),
            ...rows,
            fans.length ? el("p", { class: "machine-fans", text: `Fans: ${fans.join(" · ")}` }) : null,
            storage.length ? el("div", { class: "machine-storage" }, storage.map((item) => {
                const line = cardRow(item.label, meter({
                    total: item.total, used: item.used, label: item.tip.join(", "), tip: item.tip,
                    tone: item.status === "failing" ? "is-alarm" : item.status === "warning" ? "is-warning" : severity(item.total ? item.used / item.total : 0),
                }), item.text);
                line.classList.add("machine-storage-row");
                return line;
            })) : null,
            drives.length ? el("ul", { class: "machine-drives" }, drives.map(driveLine))
                : el("p", { class: "machine-fans", text: node.disks === null ? "Drive health not read (no smartctl_exporter for this machine)." : "No drives reported." }),
            el("p", { class: "cluster-node-foot", text: freshness(node) }),
        ]);
        return card;
    }

    /**
     * Counts of verdicts across machines.
     * @param {Array<object>} nodes Node views.
     * @returns {{ok: number, warning: number, failing: number, unknown: number}} Counts.
     */
    function verdictCounts(nodes) {
        const counts = { ok: 0, warning: 0, failing: 0, unknown: 0 };
        for (const node of nodes) {
            const status = healthOf(node).status;
            counts[status] = (counts[status] || 0) + 1;
        }
        return counts;
    }

    /**
     * Tiles over a set of machines: verdicts, drives, memory, and storage.
     * @param {Array<object>} nodes Node views.
     * @returns {HTMLElement} The tile grid.
     */
    function healthTiles(nodes) {
        const counts = verdictCounts(nodes);
        const drives = nodes.flatMap((node) => node.disks || []);
        const badDrives = drives.filter((disk) => disk.verdict && ["warning", "failing"].includes(disk.verdict.status));
        const pools = nodes.flatMap((node) => node.zfs || []);
        const online = nodes.filter((node) => node.status === "online");
        const installed = sum(online, (node) => node.maxmem);
        const used = sum(online, (node) => node.mem);
        const tile = (options) => W.statTile({ hue: "compute", ...options });
        return stats([
            tile({
                label: "Machines OK", value: `${counts.ok} of ${nodes.length}`,
                caption: [counts.failing ? `${counts.failing} failing` : "", counts.warning ? `${counts.warning} warning` : "",
                    counts.unknown ? `${counts.unknown} no data` : ""].filter(Boolean).join(" · ") || "all healthy",
                lamp: { tone: counts.failing ? "alarm" : counts.warning || counts.unknown ? "warn" : "on", label: "Machine health" },
                meter: { total: nodes.length, used: counts.ok, label: `${counts.ok} of ${nodes.length} machines OK`, tone: counts.ok < nodes.length ? "is-warning" : "" },
            }),
            tile({
                label: "Drives", value: `${drives.length}`,
                caption: badDrives.length ? `${badDrives.length} need attention` : drives.length ? "all healthy" : "no drive exporter",
                lamp: { tone: badDrives.some((disk) => disk.verdict.status === "failing") ? "alarm" : badDrives.length ? "warn" : drives.length ? "on" : "off", label: "Drive health" },
            }),
            tile({
                label: "ZFS pools", value: `${pools.length}`,
                caption: pools.map((pool) => `${pool.name} ${(pool.state || pool.health || "?").toLowerCase()}`).join(" · ") || "none",
                lamp: { tone: pools.some((pool) => (pool.verdict || {}).status === "failing") ? "alarm" : pools.some((pool) => (pool.verdict || {}).status === "warning") ? "warn" : pools.length ? "on" : "off", label: "Pool health" },
            }),
            tile({
                label: "Memory in use", value: bytes(used), caption: `${percent(installed ? used / installed : null)} of ${bytes(installed)}`,
                meter: { total: installed, used, label: `${bytes(used)} of ${bytes(installed)} in use`, tone: severity(installed ? used / installed : 0) },
            }),
        ]);
    }

    /**
     * Where a node's screen is.
     * @param {string} base The Cluster page's address.
     * @param {object} node Node view.
     * @returns {string} The address.
     */
    function nodeHref(base, node) {
        return `${base}/nodes/${encodeURIComponent(node.remote_id)}`;
    }

    /**
     * Every machine's reasons as Attention items, worst first.
     * @param {Array<object>} nodes Node views.
     * @param {string} base The Cluster page's address.
     * @returns {Array<{tone: string, text: string, href: string}>} Items.
     */
    function attentionItems(nodes, base) {
        return nodes.flatMap((node) => healthOf(node).reasons.map((reason) => ({
            tone: ATTENTION[reason.level] || "info",
            text: `${node.name}${reason.part ? ` ${reason.part}` : ""}: ${reason.text}.`,
            href: nodeHref(base, node),
        })));
    }

    /**
     * The Health tab: every machine from every source at a glance.
     * @param {HTMLElement} root The tab panel.
     * @param {Array<object>} sources Every source view.
     * @param {string} base The Cluster page's address.
     */
    function drawHealth(root, sources, base) {
        const nodes = sources.flatMap((source) => source.nodes);
        if (!nodes.length) {
            root.replaceChildren(el("p", {
                class: "cluster-empty",
                text: "No machines yet. Add node_exporter and smartctl_exporter URLs (Settings, Integrations) or a Proxmox connection.",
            }));
            return;
        }
        const groups = sources.filter((source) => source.nodes.length).map((source) => panel(
            sources.length > 1 ? (source.cluster && source.cluster.name) || source.name : "Machines",
            [el("div", { class: "machine-grid" }, source.nodes.map((node) => machineCard(node, nodeHref(base, node))))],
            { hue: "compute", aside: `${source.nodes.length} machine${source.nodes.length === 1 ? "" : "s"} · ${source.kind === "linux" ? "node_exporter, smartctl_exporter, and nvidia_gpu_exporter" : "Proxmox"}` },
        ));
        root.replaceChildren(
            healthTiles(nodes),
            attention(attentionItems(nodes, base), { hue: "compute", title: "Needs attention", clear: "Every machine passes every check." }),
            ...groups,
        );
    }

    /**
     * The Summary tab for the Linux machines: tiles, attention, the
     * machines at a glance, and the day's CPU and memory.
     * @param {HTMLElement} root The tab panel.
     * @param {object} source The Linux source view.
     * @param {string} base The Cluster page's address.
     */
    function drawSummary(root, source, base) {
        const history = window.LabratClusterModel.clusterHistory(source);
        root.replaceChildren(
            attention(attentionItems(source.nodes, base), { hue: "compute", clear: "Every machine passes every check." }),
            healthTiles(source.nodes),
            panel("Machines", [el("div", { class: "machine-grid" }, source.nodes.map((node) => machineCard(node, nodeHref(base, node))))],
                { hue: "compute", aside: "verdict, temperatures, memory, load, storage, drives" }),
            row([
                panel("CPU · 24 h", [area(history, { field: "cpu", label: "CPU of every machine" })],
                    { hue: "compute", aside: "busy share, weighted by threads" }),
                panel("Memory · 24 h", [area(history, { field: "mem", label: "Memory of every machine", max: 1 })],
                    { hue: "compute", aside: "in use, of all installed" }),
            ]),
        );
    }

    /**
     * A note for the tabs that have nothing for plain Linux machines.
     * @param {HTMLElement} root The tab panel.
     * @param {string} what What the tab shows.
     */
    function drawNothing(root, what) {
        root.replaceChildren(el("p", {
            class: "cluster-empty",
            text: `Plain Linux machines have no ${what} to show here. Their health is on the Health and Nodes tabs.`,
        }));
    }

    /**
     * Every Linux machine's filesystems in one table, for the Storage tab.
     * @param {object} source The Linux source view.
     * @returns {HTMLElement} The panel.
     */
    function filesystemsPanel(source) {
        const rows = source.nodes.flatMap((node) => (node.filesystems || []).map((fs) => ({ node, fs })));
        const table = el("table", { class: "machine-table" }, [
            el("thead", {}, [el("tr", {}, ["Machine", "Mount", "Type", "Device", "Size", "Used", "Free", "Health"].map((text) => el("th", { scope: "col", text })))]),
            el("tbody", {}, rows.map(({ node, fs }) => {
                const used = fs.size - (fs.avail || 0);
                const verdict = fs.verdict || { status: "ok", reasons: [] };
                return el("tr", {}, [
                    el("td", { text: node.name }), el("td", {}, [el("code", { text: fs.mount })]), el("td", { text: fs.fstype }),
                    el("td", { text: fs.device }), el("td", { text: bytes(fs.size) }),
                    el("td", {}, [meter({ total: fs.size, used, label: `${percent(used / fs.size)} used`, tone: severity(used / fs.size) }),
                        el("span", { class: "machine-table-figure", text: percent(used / fs.size) })]),
                    el("td", { text: bytes(fs.avail) }),
                    el("td", {}, [badge(verdict, "is-compact"), verdict.reasons.length ? el("span", { class: "cluster-muted", text: ` ${verdict.reasons.map((reason) => reason.text).join("; ")}` }) : null]),
                ]);
            })),
        ]);
        return panel("Filesystems", [rows.length ? el("div", { class: "machine-table-wrap" }, [table]) : el("p", { class: "cluster-muted", text: "No filesystems reported." })],
            { hue: "compute", aside: "ZFS datasets share their pool's free space" });
    }

    /**
     * A Linux machine's verdict as a node screen module.
     * @param {object} node Node view.
     * @param {Function} module nodes.js's module builder.
     * @returns {HTMLElement} The module.
     */
    function healthModule(node, module) {
        const verdict = healthOf(node);
        return module("HLT-01", "Health", [badge(verdict), reasonList(verdict),
            el("p", { class: "diag-muted", text: freshness(node) })],
        { tone: TONES[verdict.status], className: "machine-health-module" });
    }

    /**
     * Load averages against threads, uptime, and the operating system.
     * @param {object} node Node view.
     * @param {object} parts nodes.js's parts.
     * @returns {HTMLElement} The module.
     */
    function loadModule(node, parts) {
        const threads = node.maxcpu || 1;
        const rows = ["1 min", "5 min", "15 min"].map((label, index) => {
            const value = (node.loadavg || [])[index];
            return el("div", { class: "diag-capacity-row" }, [el("span", { class: "diag-key-label", text: label }),
                meter({ total: threads, used: Math.min(threads, value || 0), label: `${label} load ${value ?? "—"}`, tone: severity((value || 0) / threads) }),
                el("span", { class: "diag-figure", text: typeof value === "number" ? value.toFixed(2) : "—" })]);
        });
        return parts.module("SYS-01", "Load", [el("div", { class: "diag-capacity" }, rows), parts.readout([
            ["Uptime", node.uptime ? uptime(node.uptime) : "—"], ["System", node.os || "—"],
            ["Kernel", node.kernel || "—"], ["Board", node.board || "—"],
        ])], { aside: `of ${threads} threads` });
    }

    /**
     * Memory and swap, as cells and figures.
     * @param {object} node Node view.
     * @param {object} parts nodes.js's parts.
     * @returns {HTMLElement} The module.
     */
    function memoryModule(node, parts) {
        const cells = 40;
        const fraction = node.maxmem && typeof node.mem === "number" ? node.mem / node.maxmem : null;
        const strip = el("div", { class: "diag-cells", role: "img", "aria-label": `${bytes(node.mem)} in use of ${bytes(node.maxmem)}` });
        for (let index = 0; index < cells; index += 1) {
            strip.append(el("span", { class: `diag-cell${fraction !== null && index < Math.round(fraction * cells) ? " is-used" : ""}` }));
        }
        return parts.module("SYS-02", "Memory", [strip, parts.readout([
            ["Installed", bytes(node.maxmem)], ["In use", fraction === null ? "—" : `${bytes(node.mem)} (${percent(fraction)})`],
            ["Available", node.maxmem && typeof node.mem === "number" ? bytes(node.maxmem - node.mem) : "—"],
            ["Swap", node.swap_total ? `${bytes(node.swap_used)} of ${bytes(node.swap_total)}` : "none"],
        ])], { tone: fraction === null ? "off" : fraction >= 0.9 ? "alarm" : fraction >= 0.8 ? "warn" : "on" });
    }

    /**
     * Filesystems with their fill.
     * @param {object} node Node view.
     * @param {object} parts nodes.js's parts.
     * @returns {HTMLElement} The module.
     */
    function filesystemsModule(node, parts) {
        const filesystems = node.filesystems || [];
        const statuses = filesystems.map((fs) => (fs.verdict || {}).status);
        // A ZFS dataset's size is what it holds plus the pool's free space,
        // so its bar is its share of the pool and its figure what it holds.
        return parts.module("STO-01", "Filesystems", filesystems.length ? [el("div", { class: "diag-capacity" }, filesystems.map((fs) => {
            const used = fs.size - (fs.avail || 0);
            const zfs = fs.fstype === "zfs";
            const line = el("div", { class: "diag-capacity-row", tabindex: 0 }, [
                el("span", { class: "diag-key-label machine-mount", text: fs.mount }),
                meter({ total: fs.size, used, label: `${fs.mount} ${percent(used / fs.size)} used`, tone: severity(used / fs.size) }),
                el("span", { class: "diag-figure", text: zfs ? bytes(used) : percent(used / fs.size) }),
            ]);
            tip(line, [`${fs.mount} · ${fs.fstype} on ${fs.device}`, `${bytes(used)} used, ${bytes(fs.avail)} free${zfs ? " (shared by the pool's datasets)" : ""}`,
                `${percent(used / fs.size)} full`, ...((fs.verdict || {}).reasons || []).map((reason) => reason.text)]);
            return line;
        }))] : [el("p", { class: "diag-muted", text: node.filesystems ? "No filesystems reported." : "Not read yet." })], {
            tone: !filesystems.length ? "off" : statuses.includes("failing") ? "alarm" : statuses.includes("warning") ? "warn" : "on",
            aside: `${filesystems.length} mounted`,
        });
    }

    /**
     * ZFS pools: state and space (from their mounted datasets).
     * @param {object} node Node view.
     * @param {object} parts nodes.js's parts.
     * @returns {HTMLElement} The module.
     */
    function poolsModule(node, parts) {
        const pools = node.zfs || [];
        const statuses = pools.map((pool) => (pool.verdict || {}).status);
        return parts.module("STO-02", "ZFS pools", pools.length ? pools.map((pool) => el("div", { class: "machine-pool" }, [
            el("p", { class: "machine-pool-name" }, [badge(pool.verdict || { status: "unknown" }, "is-compact"),
                el("strong", { text: pool.name }), el("span", { class: "cluster-muted", text: ` ${pool.state || pool.health || ""}` })]),
            pool.size ? meter({ total: pool.size, used: pool.alloc || 0, label: `${bytes(pool.alloc)} of ${bytes(pool.size)}`, tone: severity((pool.alloc || 0) / pool.size) }) : null,
            parts.readout([
                ["Allocated", pool.size ? `${bytes(pool.alloc)} of ${bytes(pool.size)}` : "—"], ["Free", bytes(pool.free)],
                ["Datasets", pool.datasets ? `${pool.datasets} mounted` : "—"],
            ]),
        ])) : [el("p", { class: "diag-muted", text: "No ZFS pools." })], {
            tone: !pools.length ? "off" : statuses.includes("failing") ? "alarm" : statuses.includes("warning") ? "warn" : "on",
            aside: pools.some((pool) => pool.estimated) ? "space from mounted datasets" : null,
        });
    }

    /**
     * An NVIDIA card's tooltip lines.
     * @param {object} gpu An NVIDIA card (`vendor` "nvidia").
     * @returns {string[]} Lines.
     */
    function nvidiaLines(gpu) {
        const verdict = gpu.verdict || { reasons: [] };
        return [
            `${gpu.name} · ${gpu.model || "NVIDIA"}`,
            `${gpu.temperature ?? "—"} °C${typeof gpu.memory === "number" ? ` · memory ${gpu.memory} °C` : ""}${typeof gpu.fan_percent === "number" ? ` · fan ${gpu.fan_percent}%` : ""}`,
            typeof gpu.power_w === "number" ? `${gpu.power_w} W of ${gpu.power_cap_w ?? "?"} W` : "",
            typeof gpu.utilization === "number" ? `${gpu.utilization}% busy` : "",
            typeof gpu.memory_total === "number" ? `${bytes(gpu.memory_used)} of ${bytes(gpu.memory_total)} video memory` : "",
            gpu.driver ? `Driver ${gpu.driver}` : "",
            ...(verdict.reasons || []).map((reason) => `${reason.level}: ${reason.text}`),
            gpu.current === false ? "Last known reading" : "",
        ].filter(Boolean);
    }

    /**
     * One NVIDIA card's readout on the node screen.
     * @param {object} gpu An NVIDIA card.
     * @param {object} parts nodes.js's parts.
     * @returns {HTMLElement} The card's block.
     */
    function nvidiaCard(gpu, parts) {
        const verdict = gpu.verdict || { status: "unknown", reasons: [] };
        const status = gpu.current === false ? "unknown" : verdict.status;
        const fan = typeof gpu.fan_percent === "number" ? `${gpu.fan_percent}%${gpu.fan_percent === 0 ? " (stopped)" : ""}` : "—";
        const block = el("div", { class: `machine-gpu is-nvidia is-${status}`, tabindex: 0 }, [
            el("p", { class: "machine-pool-name" }, [
                lamp(TONES[status] || "off", WORDS[status] || status),
                el("strong", { text: gpu.name }), el("span", { text: ` ${gpu.model || "NVIDIA"}` }),
            ]),
            parts.readout([
                ["Temp", typeof gpu.temperature === "number" ? `${Math.round(gpu.temperature)} °C` : "—"],
                typeof gpu.memory === "number" ? ["Memory", `${Math.round(gpu.memory)} °C`] : null,
                ["Fan", fan],
                ["Power", typeof gpu.power_w === "number" ? `${gpu.power_w} W of ${gpu.power_cap_w ?? "?"} W` : "—"],
                ["Busy", typeof gpu.utilization === "number" ? `${gpu.utilization}%` : "—"],
                ["VRAM", typeof gpu.memory_total === "number" ? `${bytes(gpu.memory_used)} of ${bytes(gpu.memory_total)}` : "—"],
                ["Driver", gpu.driver || "—"],
            ].filter(Boolean)),
            ...(verdict.reasons || []).filter(() => gpu.current !== false).map((reason) =>
                el("p", { class: `machine-gpu-reason is-${reason.level}`, text: reason.text })),
        ]);
        tip(block, nvidiaLines(gpu));
        return block;
    }

    /**
     * Graphics cards: temperatures, fan, and power.
     * @param {object} node Node view.
     * @param {object} parts nodes.js's parts.
     * @returns {HTMLElement} The module.
     */
    function gpuModule(node, parts) {
        const gpus = node.gpus || [];
        return parts.module("SYS-06", "Graphics", gpus.length ? gpus.map((gpu) => gpu.vendor === "nvidia" ? nvidiaCard(gpu, parts) : el("div", { class: "machine-gpu" }, [
            el("p", { class: "machine-pool-name" }, [el("strong", { text: gpu.name })]),
            parts.readout([
                ["Edge", typeof gpu.edge === "number" ? `${Math.round(gpu.edge)} °C` : "—"],
                ["Hotspot", typeof gpu.hotspot === "number" ? `${Math.round(gpu.hotspot)} °C` : "—"],
                ["Memory", typeof gpu.memory === "number" ? `${Math.round(gpu.memory)} °C` : "—"],
                ["Power", typeof gpu.power_w === "number" ? `${gpu.power_w} W of ${gpu.power_cap_w ?? "?"} W` : "—"],
                ["Fan", typeof gpu.fan_rpm === "number" ? `${Math.round(gpu.fan_rpm)} rpm${gpu.fan_rpm === 0 ? " (stopped)" : ""}` : "—"],
            ]),
        ])) : [el("p", { class: "diag-muted", text: "No GPU sensors (hwmon). NVIDIA cards do not report through hwmon: add an nvidia_gpu_exporter URL (Settings, Integrations)." })],
        { aside: `${gpus.length} GPU${gpus.length === 1 ? "" : "s"}` });
    }

    /**
     * A Linux machine's node screen: the Proxmox node screen's parts, with
     * Linux modules where Proxmox has guests, services, and packages.
     * @param {HTMLElement} root The Nodes tab panel.
     * @param {object} source The Linux source view.
     * @param {object} options As `LabratNodes.draw`'s options.
     * @param {string} options.node Remote ID or name of the machine to show.
     * @param {Element} options.tab The view switch's Nodes tab.
     * @param {Function} options.onSelect Called with a machine's remote ID.
     * @param {number} [options.refreshMs] The page's refresh period.
     * @param {number} [options.loadedAt] When the data last loaded.
     * @returns {string|null} The remote ID drawn, or null with no machines.
     */
    function drawNode(root, source, { node: wanted, tab, onSelect, refreshMs = 0, loadedAt = 0 }) {
        const parts = window.LabratNodes.parts;
        if (!source.nodes.length) {
            root.replaceChildren(el("p", { class: "cluster-empty", text: "No Linux machines yet." }));
            return null;
        }
        const node = source.nodes.find((item) => item.remote_id === wanted || item.name === wanted) || source.nodes[0];
        const strip = window.LabratViewFrame.placeSubtabs({
            label: "Machines", tab, current: node.remote_id, onSelect,
            items: source.nodes.map((item) => ({
                key: item.remote_id, label: item.name,
                tone: { failing: "alarm", warning: "warning", unknown: "alarm" }[healthOf(item).status] || null,
            })),
        });
        const verdict = healthOf(node);
        const live = node.status === "online";
        const status = el("div", { class: "diag-status" }, [
            el("span", { class: "diag-code", text: "NODE" }), el("strong", { text: node.name.toUpperCase() }),
            lamp(live ? "on" : "alarm", node.status || "unknown"),
            el("span", { text: live ? "ONLINE" : "NO DATA" }),
            el("span", { class: "diag-status-sep", text: "·" }),
            el("span", { text: live && node.uptime ? `UP ${uptime(node.uptime).toUpperCase()}` : freshness(node).toUpperCase() }),
            el("span", { class: "diag-status-sep", text: "·" }),
            el("span", { text: `HEALTH ${WORDS[verdict.status].toUpperCase()}` }),
            node.host ? el("span", { class: "diag-status-sep", text: "·" }) : null,
            node.host ? el("span", { text: node.host }) : null,
        ]);
        const at = (name, item) => {
            item.classList.add(`is-area-${name}`);
            return item;
        };
        const sensors = parts.sensorsModule(node);
        const deck = el("div", { class: "diag-deck machine-deck" }, [
            el("div", { class: "diag-column is-left" }, [
                at("load", loadModule(node, parts)), at("mem", memoryModule(node, parts)), at("net", filesystemsModule(node, parts)),
            ]),
            el("div", { class: "diag-column is-centre" }, [
                el("div", { class: "diag-centre-top" }, [
                    at("core", parts.core(node, { vcpus: 0, allocated: 0 }, { refreshMs, loadedAt, guests: false })),
                    at("clock", parts.clock(node)), at("svc", healthModule(node, parts.module)),
                ]),
                el("div", { class: "diag-centre-grid" }, [
                    el("div", { class: "diag-column" }, [at("boot", parts.bootModule(node))]),
                    el("div", { class: "diag-column" }, [at("mmap", poolsModule(node, parts)), at("pci", gpuModule(node, parts))]),
                ]),
            ]),
            el("div", { class: "diag-column is-right" }, [
                ...(sensors ? [at("sensors", sensors)] : []),
                at("drives", parts.drivesModule(node, source)), at("traces", parts.tracesModule(node)),
            ]),
        ]);
        root.replaceChildren(...(strip ? [strip] : []), el("div", { class: "diag-screen", "data-hue": "compute" }, [status, deck]));
        return node.remote_id;
    }

    window.LabratMachines = Object.freeze({
        drawHealth, drawSummary, drawNode, drawNothing, filesystemsPanel, machineCard, attentionItems, verdictCounts,
    });
})();
