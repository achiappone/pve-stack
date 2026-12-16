import { createServer } from "node:http";
import { randomBytes, timingSafeEqual } from "node:crypto";
import { readFileSync } from "node:fs";
import { config, loginRequired } from "./config.js";
import { pve, hostMetrics, hostAction, probe, printerSummary, hazeSummary } from "./pve.js";
import { PAGE, LOGIN_HTML, CLASSIC } from "./page.js";
import { VERSION } from "./version.js";
import { clearDowns, getDowns, readHistory, sampleLoop } from "./history.js";
/** Which container serves what. Not derivable from the PVE API - it knows the
 *  containers exist but nothing about the hostnames they answer on. */
const SERVICES = [
    { ct: 101, name: "K2 Plus printer", url: "https://k2.anthonychiappone.com",
        desc: "print status, camera, alerts", printer: true },
    { ct: 102, name: "Dev-Ops", url: "https://ops.anthonychiappone.com",
        desc: "this page", self: true },
    // Drives the DMX rig across the office LAN; nginx binds vmbr1 only, so the
    // tunnel is the way in and its Access policy is the auth for every user.
    { ct: 106, name: "PD Lighting", url: "https://lighting.pdlights.dev",
        desc: "lighting control app - GitHub Actions deploys on push to main" },
    // ILS Command 2 console emulator + ILS fixture simulator (repo ils-sim, deploy/deploy.sh from a Mac).
    // App login (basic auth, /etc/ils-sim.conf in the CT), no Access.
    { ct: 107, name: "ILS Command 2 emulator", url: "https://ils.pdlights.dev",
        desc: "console in the browser + ILS fixture simulator" },
    // Headless Orca server for the phone. The phone gets in via Orca Relay (outbound only), so there
    // is no hostname to click: the row probes orcad's port over vmbr1 (any HTTP reply = up).
    { ct: 109, name: "Orca server", url: "http://10.10.10.9:6768",
        desc: "headless Orca for the phone, via Orca Relay - ssh orca-box", ssh: true, orca: true },
    { ct: 100, name: "Nginx Proxy Manager", url: "http://10.20.1.46:81",
        desc: "unused", lan: true, optional: true },
    { ct: null, name: "Proxmox VE", url: "https://pve.anthonychiappone.com",
        desc: "stock PVE interface", host: true },
    // The lifeline. Worth a row not because you click it, but because this is
    // where you find out it still works - on the day the wired path dies, this
    // is the only way in, and by then it is too late to discover it is broken.
    { ct: null, name: "Host SSH (lifeline)", url: "https://pve-direct.anthonychiappone.com",
        desc: "ssh pve-direct - host tunnel, survives a NIC failure via wifi",
        host: true, ssh: true },
    // Same dashboard, second route. This one is published by the tunnel on the
    // HOST and reaches pve-ops across vmbr1, which has no physical port and so
    // keeps working when nic0 dies. ops.* goes through CT 102's own tunnel and
    // does not - on 2026-09-09 it was unreachable for four hours while the host
    // was fine.
    { ct: 102, name: "Dev-Ops (wifi route)", url: "https://ops-direct.anthonychiappone.com",
        desc: "this page again, via the host tunnel - up when ops.* is not" },
    // Not a container - an ESP32 on the DMX rig, reached across the office LAN
    // rather than vmbr1. The probe row is the whole point of listing it: a bad
    // self-test bricked this board on 2026-09-11 and it sat in a panic-reboot
    // loop for four days, because a panic in setup() never reaches WiFi and so
    // cannot be recovered over the air. Nothing was watching.
    { ct: null, name: "Haze regulator", url: "https://haze.anthonychiappone.com",
        desc: "PM2.5-regulated hazer - DMX output, live chart", haze: true, optional: true },
    { ct: null, name: "Home Dev-Ops", url: "https://home.anthonychiappone.com",
        desc: "promox - the home box; health under Other box", external: true },
    { ct: null, name: "Atlas", url: "https://atlaspd.com/login", desc: "", external: true },
];
/** Mirrored from the exporter's allowlist. The exporter is the security
 *  boundary; rejecting here too means a typo cannot even reach it.
 *
 *  clear_downs is deliberately absent: it is this server's own state, so it is
 *  answered before this check rather than forwarded to an exporter that has
 *  never heard of it. */
const ALLOWED_ACTIONS = new Set([
    "fstrim", "ct_reboot", "ct_start", "ct_stop",
    "nic_rejoin", "governor", "host_reboot", "deploy", "platform_profile", "speedtest",
]);
const sessions = new Set();
const probes = {};
/** Constant-time compare that does not leak length via an early return. */
function safeEqual(a, b) {
    const ab = Buffer.from(a, "utf8");
    const bb = Buffer.from(b, "utf8");
    if (ab.length !== bb.length) {
        timingSafeEqual(ab, ab);
        return false;
    }
    return timingSafeEqual(ab, bb);
}
function sessionOk(req) {
    if (!loginRequired)
        return true;
    for (const part of (req.headers.cookie ?? "").split(";")) {
        const [k, ...rest] = part.trim().split("=");
        if (k === "ops" && sessions.has(rest.join("=")))
            return true;
    }
    return false;
}
/** Each container's network cards: which bridge, and the address it really
 *  has (from the running container, so DHCP leases show too). Cached for a
 *  minute: it changes rarely and costs two API calls per container. */
let ctnetCache = { t: 0, data: {} };
async function containerNets(n) {
    if (Date.now() - ctnetCache.t < 60_000)
        return ctnetCache.data;
    const out = {};
    for (const c of await pve(`/nodes/${n}/lxc`)) {
        const cfg = await pve(`/nodes/${n}/lxc/${c.vmid}/config`);
        const live = c.status === "running"
            ? await pve(`/nodes/${n}/lxc/${c.vmid}/interfaces`).catch(() => [])
            : [];
        out[String(c.vmid)] = Object.entries(cfg)
            .filter(([k, v]) => /^net\d+$/.test(k) && typeof v === "string")
            .map(([, v]) => {
            const f = Object.fromEntries(String(v).split(",").map((x) => x.split("=")));
            const l = live.find((i) => i.name === f["name"]);
            return { name: f["name"] ?? "", bridge: f["bridge"] ?? "", ip: l?.inet ?? f["ip"] ?? "" };
        });
    }
    ctnetCache = { t: Date.now(), data: out };
    return out;
}
async function snapshot() {
    // downs is a plain in-memory read, so it belongs here and not in the
    // parallel jobs below - there is nothing to await and nothing to fail.
    const out = { ok: true, errors: [], services: SERVICES, probes,
        downs: getDowns(), version: VERSION };
    const n = config.pveNode;
    const jobs = [
        ["node status", async () => { out.node = await pve(`/nodes/${n}/status`); }],
        ["storage", async () => { out.storage = await pve(`/nodes/${n}/storage`); }],
        ["disks", async () => { out.disks = await pve(`/nodes/${n}/disks/list`); }],
        ["lxc", async () => {
                const l = await pve(`/nodes/${n}/lxc`);
                out.lxc = l.sort((a, b) => a.vmid - b.vmid);
            }],
        ["exporter", async () => { out.host = await hostMetrics(); }],
        ["container networks", async () => { out.ctnet = await containerNets(n); }],
        // A printer that is switched off is normal, not an error worth surfacing -
        // so this one swallows its failure and simply leaves the row without a
        // summary, rather than pushing a line into the error banner every 5s.
        ["printer", async () => {
                try {
                    out.printer = await printerSummary();
                }
                catch { /* off or unreachable */ }
            }],
        // The newest vzdump task, so the page can say whether last night's backup
        // ran - the PVE task log is the record, not the storage's file list.
        ["last backup", async () => {
                const t = await pve(`/nodes/${n}/tasks?typefilter=vzdump&limit=1`);
                out.lastBackup = t[0] ?? null;
            }],
        // Same treatment as the printer: a hazer that is switched off is a normal
        // state, not a line in the error banner twelve times a minute.
        ["haze", async () => {
                if (!config.hazeUser || !config.hazePass)
                    return;
                try {
                    out.haze = await hazeSummary();
                }
                catch { /* off or unreachable */ }
            }],
    ];
    // In parallel: one slow call should not delay the rest, and a failing one
    // must not blank the whole page - each records its own error.
    await Promise.all(jobs.map(async ([label, fn]) => {
        try {
            await fn();
        }
        catch (e) {
            out.errors.push(`${label}: ${e.message}`);
        }
    }));
    return out;
}
async function probeLoop() {
    for (;;) {
        await Promise.all(SERVICES.map(async (s) => {
            if (s.url)
                probes[s.url] = await probe(s.url);
        }));
        await new Promise((r) => setTimeout(r, config.probeSeconds * 1000));
    }
}
function sendJson(res, code, obj) {
    const body = Buffer.from(JSON.stringify(obj), "utf8");
    res.writeHead(code, { "Content-Type": "application/json", "Content-Length": body.length });
    res.end(body);
}
function sendHtml(res, html) {
    const body = Buffer.from(html, "utf8");
    res.writeHead(200, {
        "Content-Type": "text/html; charset=utf-8",
        "Content-Length": body.length,
        "Cache-Control": "no-store",
    });
    res.end(body);
}
async function readText(req, limit = 8192) {
    const chunks = [];
    let size = 0;
    for await (const c of req) {
        size += c.length;
        if (size > limit)
            throw new Error("body too large");
        chunks.push(c);
    }
    return Buffer.concat(chunks).toString("utf8");
}
async function readBody(req, limit = 8192) {
    const text = await readText(req, limit);
    if (!text)
        return {};
    try {
        return JSON.parse(text);
    }
    catch {
        return {};
    }
}
const server = createServer((req, res) => {
    void handle(req, res).catch((e) => {
        try {
            sendJson(res, 500, { error: e.message });
        }
        catch { /* already sent */ }
    });
});
async function handle(req, res) {
    const url = req.url ?? "/";
    // Self-hosted fonts, before the login gate so the sign-in page has them too.
    // The name is matched against a strict pattern, so no path ever reaches disk
    // that is not a flat file in fonts/.
    if (req.method === "GET" && url.startsWith("/fonts/")) {
        const name = url.slice("/fonts/".length);
        if (/^[a-z0-9-]+\.woff2$/.test(name)) {
            try {
                const body = readFileSync(new URL(`../fonts/${name}`, import.meta.url));
                res.writeHead(200, { "Content-Type": "font/woff2", "Content-Length": body.length,
                    "Cache-Control": "public, max-age=31536000, immutable" });
                return void res.end(body);
            }
            catch { /* fall through to 404 */ }
        }
        res.writeHead(404, { "Content-Type": "text/plain" });
        return void res.end("not found");
    }
    // A plain form POST answered with a 303, not fetch + reload: password
    // managers (Google's included) recognise a real form submission followed by
    // a navigation as a login, and never offered to save under the old flow.
    if (req.method === "POST" && url === "/api/login") {
        const b = Object.fromEntries(new URLSearchParams(await readText(req)));
        const ok = loginRequired
            && safeEqual(String(b["username"] ?? ""), config.user)
            && safeEqual(String(b["password"] ?? ""), config.pass);
        if (!ok) {
            res.writeHead(303, { Location: "/?bad" });
            return void res.end();
        }
        const sid = randomBytes(32).toString("base64url");
        sessions.add(sid);
        // SameSite=Strict is the CSRF defence: the browser will not attach this
        // cookie to a request another site initiated.
        const secure = req.headers["x-forwarded-proto"] === "https" ? "; Secure" : "";
        res.writeHead(303, {
            Location: "/",
            "Set-Cookie": `ops=${sid}; HttpOnly; SameSite=Strict; Path=/${secure}`,
        });
        return void res.end();
    }
    // Before the gate, so it is idempotent: logging out twice is not an error.
    // The session is dropped server-side, not just the cookie, so a copied
    // cookie stops working too.
    if (req.method === "POST" && url === "/api/logout") {
        for (const part of (req.headers.cookie ?? "").split(";")) {
            const [k, ...rest] = part.trim().split("=");
            if (k === "ops")
                sessions.delete(rest.join("="));
        }
        const body = Buffer.from(JSON.stringify({ ok: true }), "utf8");
        res.writeHead(200, {
            "Content-Type": "application/json",
            "Content-Length": body.length,
            "Set-Cookie": "ops=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0",
        });
        return void res.end(body);
    }
    // Gate before any route. Putting it after the "/" handler once meant an
    // unauthenticated page loaded, its JS got 401, reloaded, and looped.
    if (!sessionOk(req)) {
        if (url.startsWith("/api/"))
            return sendJson(res, 401, { error: "not signed in" });
        return sendHtml(res, LOGIN_HTML);
    }
    if (req.method === "POST" && url === "/api/action") {
        const body = (await readBody(req));
        if (body.do === "clear_downs") {
            const ok = clearDowns(String(body.target ?? ""));
            return sendJson(res, ok ? 200 : 400, ok ? { ok: true, out: "cleared" } : { ok: false, err: "unknown target" });
        }
        if (!ALLOWED_ACTIONS.has(body.do)) {
            return sendJson(res, 400, { ok: false, err: `action ${String(body.do)} not allowed` });
        }
        const { status, result } = await hostAction(body);
        return sendJson(res, status, result);
    }
    if (req.method === "GET" && url === "/classic") {
        return sendHtml(res, CLASSIC.replace("{{VERSION}}", VERSION));
    }
    if (req.method === "GET" && (url === "/" || url === "/index.html")) {
        return sendHtml(res, PAGE.replace("{{VERSION}}", VERSION));
    }
    if (req.method === "GET" && url === "/api/snapshot")
        return sendJson(res, 200, await snapshot());
    if (req.method === "GET" && url.startsWith("/api/history")) {
        // Clamped, not trusted: this number sizes a read loop, and NaN would make
        // the cutoff NaN and quietly return nothing.
        const raw = Number(new URL(url, "http://x").searchParams.get("hours"));
        // Floor is 0.25h, not 1h: the Range dropdown offers 30 minutes, and a
        // minimum of 1 silently widened it back to an hour.
        const hours = Number.isFinite(raw)
            ? Math.min(Math.max(raw, 0.25), config.historyDays * 24)
            : 6;
        return sendJson(res, 200, readHistory(hours));
    }
    res.writeHead(404, { "Content-Type": "text/plain" });
    res.end("not found");
}
void probeLoop();
void sampleLoop();
server.listen(config.port, config.bind, () => {
    console.log(`pve-ops (typescript) on ${config.bind}:${config.port}  node=${config.pveNode}  ` +
        `login=${loginRequired ? "on" : "OFF"}`);
});
//# sourceMappingURL=server.js.map