import { registerPage, adminPage, accountPage } from "./web.js";

const DAY = 864e5, TTL = 7 * DAY, HOUR = 36e5;
const enc = new TextEncoder();
const norm = (x) => String(x ?? "").trim().toLowerCase();
const b64 = (b) => btoa(String.fromCharCode(...new Uint8Array(b)));
const un64 = (s) => Uint8Array.from(atob(String(s)), c => c.charCodeAt(0));
const ACC_RE = /^[a-z0-9_.-]{3,64}$/;

// 管理页可改的设置。存在 Durable Object 存储里，改完立即生效。
const DEFAULT_CFG = {
    allow_client_register: true,   // 允许客户端内注册
    allow_web_register: true,      // 允许网页注册
    allow_client_login: true,       // 允许客户端登录
    login_max: 10, login_window: 300,         // 每个 IP 在 login_window 秒内最多发起 login_max 次登录
    register_max: 5, register_window: 3600,   // 每个 IP 在 register_window 秒内最多注册 register_max 次
};

export default {
    // WebSocket（聊天）和 HTTP（网页注册 / 管理页）都交给同一个 Durable Object
    fetch(req, env) {
        return env.DO.get(env.DO.idFromName("hub")).fetch(req);
    },
};

// ---------- 小工具 ----------
const SEC_HEADERS = { "x-content-type-options": "nosniff", "referrer-policy": "no-referrer", "cache-control": "no-store" };
const json = (o, status = 200, extra = {}) =>
    new Response(JSON.stringify(o), { status, headers: { "content-type": "application/json; charset=utf-8", ...SEC_HEADERS, ...extra } });
const page = (html, csp) =>
    new Response(html, { headers: { "content-type": "text/html; charset=utf-8", "content-security-policy": csp, "x-frame-options": "DENY", ...SEC_HEADERS } });
const CSP_REGISTER = "default-src 'none'; script-src 'unsafe-inline' 'wasm-unsafe-eval' https://esm.sh; style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'";
const CSP_ADMIN = "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'";
const CSP_ACCOUNT = "default-src 'none'; script-src 'unsafe-inline' 'wasm-unsafe-eval' https://esm.sh; style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'";

function decodedLen(s) { try { return atob(String(s)).length; } catch { return -1; } }

// 注册材料校验：账号、Ed25519 公钥、私钥保险库。KDF 参数必须在客户端接受的范围内，否则客户端会拒绝解锁。
function checkRegistration(m) {
    const acc = norm(m.acc);
    if (!ACC_RE.test(acc)) return { err: "账号须为 3-64 位字母、数字、点、下划线或短横线" };
    const edpk = String(m.edpk ?? ""), v = m.vault;
    if (!/^[A-Za-z0-9+/]{43}=$/.test(edpk) || decodedLen(edpk) !== 32) return { err: "身份公钥格式错误" };
    if (!v || typeof v !== "object" || JSON.stringify(v).length > 4096 || Number(v.version) !== 2 ||
        decodedLen(v.salt) !== 16 || decodedLen(v.nonce) !== 12) return { err: "私钥保险库格式错误" };
    const ct = decodedLen(v.ciphertext), k = v.kdf || {};
    if (ct < 48 || ct > 1024) return { err: "私钥保险库格式错误" };
    if (!(k.time_cost >= 3 && k.time_cost <= 10 && k.memory_cost >= 65536 && k.memory_cost <= 262144 &&
          k.parallelism >= 1 && k.parallelism <= 4 && k.hash_len === 32)) return { err: "KDF 参数不在允许范围内" };
    const vault = { version: 2, salt: v.salt, nonce: v.nonce, ciphertext: v.ciphertext,
        kdf: { time_cost: k.time_cost, memory_cost: k.memory_cost, parallelism: k.parallelism, hash_len: 32 } };
    return { acc, edpk, vault };
}

function cleanCfg(i) {
    const out = {}, errs = [];
    for (const k of ["allow_client_register", "allow_web_register", "allow_client_login"]) {
        if (typeof i[k] !== "boolean") errs.push(k); else out[k] = i[k];
    }
    for (const [k, lo, hi] of [["login_max", 1, 1000], ["login_window", 10, 86400], ["register_max", 1, 1000], ["register_window", 10, 86400]]) {
        const n = Number(i[k]);
        if (!Number.isInteger(n) || n < lo || n > hi) errs.push(k); else out[k] = n;
    }
    return errs.length ? { err: "设置无效：" + errs.join("、") } : { cfg: out };
}

export class Hub {
    constructor(state, env) { this.state = state; this.st = state.storage; this.env = env; this.registering = new Set(); }

    // ---------- 入口：WebSocket 或 HTTP ----------
    async fetch(req) {
        if (req.headers.get("Upgrade") === "websocket") {
            const [c, s] = Object.values(new WebSocketPair());
            this.state.acceptWebSocket(s);
            s.serializeAttachment({ ip: req.headers.get("CF-Connecting-IP") || "?" });
            return new Response(null, { status: 101, webSocket: c });
        }
        try { return await this.http(req); } catch (e) { return json({ ok: false, msg: "server error" }, 500); }
    }

    // ---------- 账号存储 ----------
    // 账号数据放在 Durable Object 自己的存储里（SQLite 后端，强一致、没有 KV 的最终一致延迟）。
    // 旧账号还在 KV 里：读到时懒迁移（复制一份到 DO 存储），也可以在管理页一键迁移全部。
    // 迁移完成后就可以从 wrangler.toml 里删掉 KV 绑定。
    async getAcc(acc) {
        let r = await this.st.get("acc:" + acc);
        if (r) return r;
        const KV = this.env.KV;
        if (!KV) return null;
        r = await KV.get("acc:" + acc, "json");
        if (!r) return null;
        await this.st.put("acc:" + acc, r);
        await this.st.put("id:" + r.uid, acc);
        return r;
    }
    async getAccById(uid) {
        uid = String(uid ?? "");
        let acc = await this.st.get("id:" + uid);
        if (acc) return acc;
        const KV = this.env.KV;
        if (!KV || !/^[0-9a-f]{16}$/.test(uid)) return null;
        acc = await KV.get("id:" + uid);
        if (acc) await this.getAcc(acc);  // 一并把 acc: 记录拷过来
        return acc || null;
    }
    async putAcc(acc, rec) { await this.st.put("acc:" + acc, rec); }
    async revokeSessions(uid) {
        const rows = await this.st.list({ prefix: "session:" });
        const keys = [...rows].filter(([, v]) => v.uid === uid).map(([k]) => k);
        for (let i = 0; i < keys.length; i += 128) await this.st.delete(keys.slice(i, i + 128));
    }
    async migrateAll() {
        const KV = this.env.KV;
        if (!KV) return null;
        let cursor, moved = 0, had = 0;
        do {
            const page = await KV.list({ prefix: "acc:", cursor });
            for (const k of page.keys) {
                const acc = k.name.slice(4);
                if (await this.st.get("acc:" + acc)) { had++; continue; }
                const r = await KV.get(k.name, "json");
                if (!r) continue;
                await this.st.put("acc:" + acc, r);
                await this.st.put("id:" + r.uid, acc);
                moved++;
            }
            cursor = page.list_complete ? undefined : page.cursor;
        } while (cursor);
        return { moved, had };
    }

    // 账号不存在时返回的"假挑战"：同一个账号名每次得到同样的假保险库，外观和真的一样，
    // 只有输入口令解密时才会失败。这样 auth_start 无法用来探测账号是否存在。
    async fakeChallenge(acc) {
        let k = await this.st.get("enumkey");
        if (!k) { k = b64(crypto.getRandomValues(new Uint8Array(32))); await this.st.put("enumkey", k); }
        const key = await crypto.subtle.importKey("raw", un64(k), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
        const h = async (label) => new Uint8Array(await crypto.subtle.sign("HMAC", key, enc.encode(`fake|${label}|${acc}`)));
        const ct = new Uint8Array(128);
        for (let i = 0; i < 4; i++) ct.set(await h("ct" + i), i * 32);
        const uid = [...(await h("uid")).slice(0, 8)].map(x => x.toString(16).padStart(2, "0")).join("");
        return { uid, edpk: b64(await h("edpk")), vault: { version: 2, salt: b64((await h("salt")).slice(0, 16)),
            nonce: b64((await h("nonce")).slice(0, 12)), ciphertext: b64(ct.slice(0, 126)),
            kdf: { time_cost: 3, memory_cost: 65536, parallelism: 1, hash_len: 32 } } };
    }

    async cfg() { return { ...DEFAULT_CFG, ...((await this.st.get("cfg")) || {}) }; }
    publicCfg(c) { return { allow_client_register: c.allow_client_register, allow_web_register: c.allow_web_register }; }

    // 持久化的固定窗口限速。返回 0 表示放行，否则是还需等待的秒数。
    async hit(key, max, windowSec) {
        const now = Date.now(), k = "rl:" + key;
        let r = await this.st.get(k);
        if (!r || now >= r.exp) r = { n: 0, exp: now + windowSec * 1000 };
        r.n++;
        await this.st.put(k, r);
        if (!(await this.st.getAlarm())) await this.st.setAlarm(now + HOUR);
        return r.n > max ? Math.max(1, Math.ceil((r.exp - now) / 1000)) : 0;
    }

    // 创建账号（WebSocket 与 HTTP 共用）。同一账号并发注册用内存集合串行化，账号读写在 DO 存储里，但并发注册仍用内存集合先占位。
    async createAccount(m) {
        const c = checkRegistration(m);
        if (c.err) return c;
        if (this.registering.has(c.acc)) return { err: "账号已存在" };
        this.registering.add(c.acc);
        try {
            if (await this.getAcc(c.acc)) return { err: "账号已存在" };
            const uid = crypto.randomUUID().replaceAll("-", "").slice(0, 16);
            await this.putAcc(c.acc, { uid, nick: c.acc, bio: "", edpk: c.edpk, vault: c.vault });
            await this.st.put("id:" + uid, c.acc);
            return { uid, acc: c.acc };
        } finally { this.registering.delete(c.acc); }
    }

    async checkCard(card, rec, acc) {
        if (!card || card.type !== "oleander-contact" || card.version !== 3 || card.account !== acc || !ACC_RE.test(card.account) ||
            card.uid !== rec?.uid || card.ed25519 !== rec?.edpk || decodedLen(card.ed25519) !== 32 ||
            typeof card.nickname !== "string" || card.nickname.length > 32 || typeof card.bio !== "string" || card.bio.length > 200 ||
            typeof card.sig !== "string" || decodedLen(card.x25519) !== 32) return false;
        const body = Object.fromEntries(["account", "bio", "ed25519", "nickname", "type", "uid", "version", "x25519"].map(k => [k, card[k]]));
        const canonical = "{" + Object.keys(body).sort().map(k => JSON.stringify(k) + ":" + JSON.stringify(body[k])).join(",") + "}";
        try {
            const key = await crypto.subtle.importKey("raw", un64(rec.edpk), { name: "Ed25519" }, false, ["verify"]);
            return crypto.subtle.verify("Ed25519", key, un64(card.sig), enc.encode("ocx-card-v3|" + canonical));
        } catch { return false; }
    }

    // ---------- HTTP：网页注册与管理 ----------
    async http(req) {
        const url = new URL(req.url), p = url.pathname.replace(/\/+$/, "") || "/", ip = req.headers.get("CF-Connecting-IP") || "?";
        const readJson = async () => {
            const t = await req.text();
            if (t.length > 8192) throw new Error("too big");
            return JSON.parse(t);
        };
        if (req.method === "GET" && p === "/account") return page(accountPage(), CSP_ACCOUNT);
        if (req.method === "GET" && p === "/") return page(accountPage(), CSP_ACCOUNT);
        if (req.method === "GET" && p === "/register") return page(registerPage(), CSP_REGISTER);
        if (p.startsWith("/account/api/")) return this.accountHttp(req, p, readJson);
        if (req.method === "GET" && p === "/api/config") return json(this.publicCfg(await this.cfg()));

        if (req.method === "POST" && p === "/api/register") {
            if (!(req.headers.get("content-type") || "").includes("application/json")) return json({ ok: false, msg: "bad request" }, 415);
            const cfg = await this.cfg();
            if (!cfg.allow_web_register) return json({ ok: false, msg: "本服务器已关闭网页注册" }, 403);
            const wait = await this.hit("reg:" + ip, cfg.register_max, cfg.register_window);
            if (wait) return json({ ok: false, msg: `注册过于频繁，请 ${wait} 秒后再试` }, 429, { "retry-after": String(wait) });
            let m; try { m = await readJson(); } catch { return json({ ok: false, msg: "bad request" }, 400); }
            const r = await this.createAccount(m || {});
            if (r.err) return json({ ok: false, msg: r.err }, r.err === "账号已存在" ? 409 : 400);
            return json({ ok: true, uid: r.uid, acc: r.acc });
        }

        if (p === "/admin" && req.method === "GET") return page(adminPage(), CSP_ADMIN);
        if (p.startsWith("/admin/api/")) return this.admin(req, p, ip, readJson);
        return new Response("not found", { status: 404, headers: SEC_HEADERS });
    }

    // 管理员认证：密码来自 Worker secret ADMIN_PASSWORD；登录后发一个 8 小时有效、HMAC 签名的 HttpOnly Cookie。
    async hmac(data) {
        const key = await crypto.subtle.importKey("raw", enc.encode("ocx-admin-v1|" + this.env.ADMIN_PASSWORD),
            { name: "HMAC", hash: "SHA-256" }, false, ["sign", "verify"]);
        return { key, sign: async (s) => new Uint8Array(await crypto.subtle.sign("HMAC", key, enc.encode(s))) };
    }
    async adminOk(req) {
        const m = /(?:^|;\s*)ocx_admin=(\d+)\.([0-9a-f]{64})/.exec(req.headers.get("cookie") || "");
        if (!m || Number(m[1]) < Date.now()) return false;
        const h = await this.hmac(), sig = Uint8Array.from(m[2].match(/../g), x => parseInt(x, 16));
        return crypto.subtle.verify("HMAC", h.key, sig, enc.encode(m[1]));
    }
    async admin(req, p, ip, readJson) {
        const pw = this.env.ADMIN_PASSWORD;
        if (!pw || String(pw).length < 12) return json({ ok: false, msg: "管理页未启用：未设置 ADMIN_PASSWORD（至少 12 个字符）" }, 503);
        if (req.method === "POST") {
            // 只接受自家页面发出的请求：自定义头 + JSON，浏览器跨站表单提交做不到
            if (req.headers.get("x-requested-with") !== "ocx" || !(req.headers.get("content-type") || "").includes("application/json"))
                return json({ ok: false, msg: "bad request" }, 400);
        }
        if (p === "/admin/api/login" && req.method === "POST") {
            const wait = await this.hit("adm:" + ip, 5, 900);
            if (wait) return json({ ok: false, msg: `尝试次数过多，请 ${wait} 秒后再试` }, 429);
            let m; try { m = await readJson(); } catch { return json({ ok: false, msg: "bad request" }, 400); }
            const h = await this.hmac(), a = await h.sign("pw|" + String(m?.password ?? "")), b = await h.sign("pw|" + pw);
            let diff = 0; for (let i = 0; i < a.length; i++) diff |= a[i] ^ b[i];
            if (diff) return json({ ok: false, msg: "密码错误" }, 401);
            const exp = Date.now() + 8 * HOUR, sig = [...await h.sign(String(exp))].map(x => x.toString(16).padStart(2, "0")).join("");
            return json({ ok: true }, 200, { "set-cookie": `ocx_admin=${exp}.${sig}; Path=/admin; HttpOnly; Secure; SameSite=Strict; Max-Age=28800` });
        }
        if (p === "/admin/api/logout" && req.method === "POST")
            return json({ ok: true }, 200, { "set-cookie": "ocx_admin=; Path=/admin; HttpOnly; Secure; SameSite=Strict; Max-Age=0" });
        if (!(await this.adminOk(req))) return json({ ok: false, msg: "未登录" }, 401);
        if (p === "/admin/api/config" && req.method === "GET") return json(await this.cfg());
        if (p === "/admin/api/migrate" && req.method === "POST") {
            const r = await this.migrateAll();
            if (!r) return json({ ok: false, msg: "没有 KV 绑定：无需迁移（或已移除）" }, 400);
            return json({ ok: true, ...r });
        }
        if (p === "/admin/api/config" && req.method === "POST") {
            let m; try { m = await readJson(); } catch { return json({ ok: false, msg: "bad request" }, 400); }
            const r = cleanCfg(m || {});
            if (r.err) return json({ ok: false, msg: r.err }, 400);
            await this.st.put("cfg", r.cfg);
            if (!r.cfg.allow_client_login) {
                // 客户端仅通过 WebSocket 使用服务；关闭开关后立即断开已登录客户端。
                for (const ws of this.state.getWebSockets()) {
                    try { ws.close(1008, "客户端登录已关闭"); } catch {}
                }
            }
            return json(await this.cfg());
        }
        return json({ ok: false, msg: "not found" }, 404);
    }

    async sessionKey() {
        let raw = await this.st.get("account_session_key");
        if (!raw) { raw = b64(crypto.getRandomValues(new Uint8Array(32))); await this.st.put("account_session_key", raw); }
        return crypto.subtle.importKey("raw", un64(raw), { name: "HMAC", hash: "SHA-256" }, false, ["sign", "verify"]);
    }
    async sessionCookie(uid, exp) {
        const key = await this.sessionKey(), token = `${uid}.${exp}`;
        const sig = [...new Uint8Array(await crypto.subtle.sign("HMAC", key, enc.encode(token)))].map(x => x.toString(16).padStart(2, "0")).join("");
        return `ocx_session=${token}.${sig}; Path=/account/api; HttpOnly; Secure; SameSite=Strict; Max-Age=28800`;
    }
    async sessionUid(req) {
        const m = /(?:^|;\s*)ocx_session=([0-9a-f]{16})\.(\d+)\.([0-9a-f]{64})(?:;|$)/.exec(req.headers.get("cookie") || "");
        if (!m || Number(m[2]) < Date.now()) return null;
        const key = await this.sessionKey(), sig = Uint8Array.from(m[3].match(/../g), x => parseInt(x, 16));
        if (!await crypto.subtle.verify("HMAC", key, sig, enc.encode(`${m[1]}.${m[2]}`))) return null;
        return m[1];
    }
    async accountHttp(req, p, readJson) {
        const post = req.method === "POST";
        if (post && (req.headers.get("x-requested-with") !== "ocx-account" || !(req.headers.get("content-type") || "").includes("application/json") || req.headers.get("origin") !== new URL(req.url).origin)) return json({ ok: false, msg: "bad request" }, 400);
        if (p === "/account/api/challenge" && req.method === "GET") {
            const cfg = await this.cfg(), wait = await this.hit("web-login:" + (req.headers.get("CF-Connecting-IP") || "?"), cfg.login_max, cfg.login_window);
            if (wait) return json({ ok: false, msg: `尝试登录过于频繁，请 ${wait} 秒后再试` }, 429, { "retry-after": String(wait) });
            const acc = norm(new URL(req.url).searchParams.get("acc"));
            if (!ACC_RE.test(acc)) return json({ ok: false, msg: "bad request" }, 400);
            let rec = await this.getAcc(acc), fake = !rec;
            if (!rec || !rec.edpk || !rec.vault) rec = await this.fakeChallenge(acc);
            const nonce = b64(crypto.getRandomValues(new Uint8Array(32))), exp = Date.now() + 60000;
            await this.st.put(`http_challenge:${nonce}`, { acc, uid: rec.uid, nonce, fake, exp });
            if (!(await this.st.getAlarm())) await this.st.setAlarm(Date.now() + HOUR);
            return json({ acc, uid: rec.uid, edpk: rec.edpk, vault: rec.vault, nonce });
        }
        if (p === "/account/api/auth" && post) {
            let m; try { m = await readJson(); } catch { return json({ ok: false, msg: "bad request" }, 400); }
            const keyName = `http_challenge:${m?.nonce}`, ch = await this.st.get(keyName); if (ch) await this.st.delete(keyName);
            if (!ch || ch.fake || ch.exp < Date.now() || ch.acc !== norm(m.acc)) return json({ ok: false, msg: "身份验证失败" }, 401);
            const rec = await this.getAcc(ch.acc);
            try {
                const key = await crypto.subtle.importKey("raw", un64(rec.edpk), { name: "Ed25519" }, false, ["verify"]);
                if (!await crypto.subtle.verify("Ed25519", key, un64(m.signature), enc.encode(`ocx-auth-v1|${ch.acc}|${ch.nonce}`))) throw 0;
            } catch { return json({ ok: false, msg: "身份验证失败" }, 401); }
            return json({ ok: true, acc: ch.acc, uid: rec.uid }, 200, { "set-cookie": await this.sessionCookie(rec.uid, Date.now() + 8 * HOUR) });
        }
        const uid = await this.sessionUid(req);
        if (!uid) return json({ ok: false, msg: "未登录" }, 401);
        const acc = await this.getAccById(uid), rec = acc && await this.getAcc(acc);
        if (!rec) return json({ ok: false, msg: "账号不存在" }, 401);
        if (p === "/account/api/logout" && post) return json({ ok: true }, 200, { "set-cookie": "ocx_session=; Path=/account/api; HttpOnly; Secure; SameSite=Strict; Max-Age=0" });
        if (p === "/account/api/profile" && req.method === "GET") return json({ acc, uid, nick: rec.nick || acc, bio: rec.bio || "" });
        if (p === "/account/api/profile" && post) {
            let m; try { m = await readJson(); } catch { return json({ ok: false, msg: "bad request" }, 400); }
            rec.nick = String(m.nick ?? "").trim().slice(0, 32); rec.bio = String(m.bio ?? "").trim().slice(0, 200); await this.putAcc(acc, rec);
            return json({ acc, uid, nick: rec.nick, bio: rec.bio });
        }
        if (p === "/account/api/vault" && post) {
            let m; try { m = await readJson(); } catch { return json({ ok: false, msg: "bad request" }, 400); }
            const c = checkRegistration({ acc, edpk: rec.edpk, vault: m.vault });
            if (c.err || typeof m.signature !== "string") return json({ ok: false, msg: "保险库格式错误" }, 400);
            try {
                const key = await crypto.subtle.importKey("raw", un64(rec.edpk), { name: "Ed25519" }, false, ["verify"]);
                if (!await crypto.subtle.verify("Ed25519", key, un64(m.signature), enc.encode(`ocx-vault-update-v1|${acc}|${JSON.stringify(m.vault)}`))) return json({ ok: false, msg: "签名无效" }, 403);
            } catch { return json({ ok: false, msg: "签名无效" }, 403); }
            rec.vault = c.vault; await this.putAcc(acc, rec); await this.revokeSessions(uid); return json({ ok: true });
        }
        if (p === "/account/api/delete" && post) {
            let m; try { m = await readJson(); } catch { return json({ ok: false, msg: "bad request" }, 400); }
            if (m.confirm !== acc) return json({ ok: false, msg: "确认账号不匹配" }, 400);
            await this.revokeSessions(uid);
            await this.st.delete([`acc:${acc}`, `id:${uid}`, `contacts:${uid}`, `contacts_rev:${uid}`]);
            if (this.env.KV) { await this.env.KV.delete(`acc:${acc}`); await this.env.KV.delete(`id:${uid}`); }
            for (const peer of this.peers(uid)) { try { peer.close(1000, "account deleted"); } catch {} }
            const rows = await this.st.list({ prefix: "friend:" });
            const keys = [...rows].filter(([, v]) => v.from === uid || v.to === uid).map(([k]) => k);
            for (let i = 0; i < keys.length; i += 128) await this.st.delete(keys.slice(i, i + 128));
            const q = await this.st.list({ prefix: "q:" });
            const qkeys = [...q].filter(([k, v]) => k.startsWith(`q:${uid}:`) || v.from === uid).map(([k]) => k);
            for (let i = 0; i < qkeys.length; i += 128) await this.st.delete(qkeys.slice(i, i + 128));
            return json({ ok: true }, 200, { "set-cookie": "ocx_session=; Path=/account/api; HttpOnly; Secure; SameSite=Strict; Max-Age=0" });
        }
        return json({ ok: false, msg: "not found" }, 404);
    }

    // ---------- WebSocket ----------
    peers(uid) { return this.state.getWebSockets().filter(w => w.deserializeAttachment()?.uid === uid); }
    async webSocketMessage(ws, raw) {
        const send = o => ws.send(JSON.stringify(o));
        if (typeof raw !== "string" || raw.length > 24000) return send({ t: "err", msg: "too big" });
        let m;
        try { m = JSON.parse(raw); } catch { return send({ t: "err", msg: "bad json" }); }
        try { await this.handle(ws, m, send); } catch (e) { send({ t: "err", msg: "server error" }); }
    }
    webSocketClose(ws) { try { ws.close(1000, "bye"); } catch {} }
    webSocketError(ws) { try { ws.close(1011, "error"); } catch {} }

    async handle(ws, m, send) {
        const a = ws.deserializeAttachment();
        // 客户端在显示注册表单之前先问服务器能不能注册
        if (m.t === "config") return send({ t: "config", ...this.publicCfg(await this.cfg()) });

        // First registration: only public keys and the already-encrypted private vault reach the server.
        if (m.t === "register") {
            if (a?.uid) return send({ t: "err", msg: "already authenticated" });
            const cfg = await this.cfg();
            if (!cfg.allow_client_login)
                return send({ t: "err", code: "client_login_disabled", web: cfg.allow_web_register, msg: "本服务器已关闭客户端登录与注册" });
            if (!cfg.allow_client_register)
                return send({ t: "err", code: "register_disabled", web: cfg.allow_web_register, msg: "本服务器已关闭客户端注册" });
            const wait = await this.hit("reg:" + (a?.ip || "?"), cfg.register_max, cfg.register_window);
            if (wait) return send({ t: "err", code: "rate_limited", msg: `注册过于频繁，请 ${wait} 秒后再试` });
            const r = await this.createAccount(m);
            if (r.err) return send({ t: "err", msg: r.err });
            return send({ t: "registered", uid: r.uid, acc: r.acc, nick: r.acc, bio: "" });
        }

        if (m.t === "session_resume") {
            if (!(await this.cfg()).allow_client_login)
                return send({ t: "err", code: "client_login_disabled", msg: "本服务器已关闭客户端登录" });
            const token = String(m.session ?? "");
            const session = /^[0-9a-f]{64}$/.test(token) ? await this.st.get("session:" + token) : null;
            if (!session || session.exp < Date.now()) return send({ t: "err", code: "session_expired", msg: "登录会话已过期" });
            const rec = await this.getAcc(session.acc);
            if (!rec || rec.uid !== session.uid) return send({ t: "err", code: "session_expired", msg: "登录会话已失效" });
            const ackMode = Array.isArray(m.caps) && m.caps.includes("ack");
            ws.serializeAttachment({ ip: a?.ip, acc: session.acc, uid: rec.uid, ack: ackMode, session: token });
            send({ t: "ok", id: rec.uid, acc: session.acc, nick: rec.nick || session.acc, bio: rec.bio || "", ack: ackMode, session: token, edpk: rec.edpk, vault: rec.vault });
            const q = await this.st.list({ prefix: `q:${rec.uid}:` });
            for (const [key, v] of q) if (v.exp > Date.now()) send({ t: "msg", from: v.from, data: v.data, ts: v.ts, mid: v.mid || key.split(":").pop() });
            if (!ackMode) for (let i = 0, keys = [...q.keys()]; i < keys.length; i += 128) await this.st.delete(keys.slice(i, i + 128));
            const requests = await this.st.list({ prefix: "friend:" });
            for (const [key, row] of requests) if (row.to === rec.uid && row.exp > Date.now()) {
                if (row.reply) send({ t: "friend_reply", request_id: key.slice(7), from: row.from, ...row.reply });
                else send({ t: "friend_request", request_id: key.slice(7), from: row.from, card: row.card, data: row.data });
            }
            return;
        }

        // Challenge-response login. The PIN is never sent to the server.
        if (m.t === "auth_start") {
            if (a?.uid) return send({ t: "err", msg: "already authenticated" });
            const cfg = await this.cfg();
            if (!cfg.allow_client_login)
                return send({ t: "err", code: "client_login_disabled", msg: "本服务器已关闭客户端登录" });
            const wait = await this.hit("login:" + (a?.ip || "?"), cfg.login_max, cfg.login_window);
            if (wait) return send({ t: "err", code: "rate_limited", msg: `尝试登录过于频繁，请 ${wait} 秒后再试` });
            const acc = norm(m.acc);
            let rec = ACC_RE.test(acc) ? await this.getAcc(acc) : null;
            if (rec && (!rec.edpk || !rec.vault)) rec = null;   // 旧版残缺记录按"不存在"处理
            const fake = !rec;
            if (fake) rec = await this.fakeChallenge(acc);       // 不存在的账号也给出同样形状的回应
            const nonce = crypto.getRandomValues(new Uint8Array(32));
            ws.serializeAttachment({ ip: a?.ip, pending: true, fake, acc, nonce: b64(nonce), expires: Date.now() + 60000 });
            send({ t: "challenge", acc, uid: rec.uid, nonce: b64(nonce), edpk: rec.edpk, vault: rec.vault });
            return;
        }
        if (m.t === "auth_finish") {
            if (!(await this.cfg()).allow_client_login)
                return send({ t: "err", code: "client_login_disabled", msg: "本服务器已关闭客户端登录" });
            if (!a?.pending || a.expires < Date.now()) return send({ t: "err", msg: "challenge expired" });
            ws.serializeAttachment({ ip: a.ip });  // 挑战只能用一次：无论成败都作废
            if (a.fake) return send({ t: "err", msg: "身份验证失败" });
            const rec = await this.getAcc(a.acc);
            if (!rec) return send({ t: "err", msg: "身份验证失败" });
            try {
                const key = await crypto.subtle.importKey("raw", un64(rec.edpk), { name: "Ed25519" }, false, ["verify"]);
                const sig = un64(m.signature);
                // 新客户端签 "ocx-auth-v1|账号|nonce"（域分隔，签名不能挪作他用）；旧客户端签裸 nonce，暂时兼容
                const ctx = enc.encode(`ocx-auth-v1|${a.acc}|${a.nonce}`);
                const ok = await crypto.subtle.verify("Ed25519", key, sig, ctx) ||
                           await crypto.subtle.verify("Ed25519", key, sig, un64(a.nonce));
                if (!ok) return send({ t: "err", msg: "身份验证失败" });
            } catch { return send({ t: "err", msg: "身份验证失败" }); }
            // 客户端声明支持投递回执（caps 含 "ack"）：消息要等客户端确认收到才从队列删除；
            // 旧客户端不会回执，保持原来"发完即删"的行为。
            const ackMode = Array.isArray(m.caps) && m.caps.includes("ack");
            const session = [...crypto.getRandomValues(new Uint8Array(32))].map(x => x.toString(16).padStart(2, "0")).join("");
            await this.st.put("session:" + session, { uid: rec.uid, acc: a.acc, exp: Date.now() + 30 * DAY });
            if (!(await this.st.getAlarm())) await this.st.setAlarm(Date.now() + HOUR);
            ws.serializeAttachment({ ip: a.ip, acc: a.acc, uid: rec.uid, ack: ackMode, session });
            send({ t: "ok", id: rec.uid, acc: a.acc, nick: rec.nick || a.acc, bio: rec.bio || "", ack: ackMode, session });
            const q = await this.st.list({ prefix: `q:${rec.uid}:` });
            for (const [key, v] of q) {
                if (v.exp <= Date.now()) continue;
                send({ t: "msg", from: v.from, data: v.data, ts: v.ts, mid: v.mid || key.split(":").pop() });
            }
            if (!ackMode) {
                const keys = [...q.keys()];
                for (let i = 0; i < keys.length; i += 128) await this.st.delete(keys.slice(i, i + 128));
            }
            const requests = await this.st.list({ prefix: "friend:" });
            for (const [key, row] of requests) if (row.to === rec.uid && row.exp > Date.now()) {
                if (row.reply) send({ t: "friend_reply", request_id: key.slice(7), from: row.from, ...row.reply });
                else send({ t: "friend_request", request_id: key.slice(7), from: row.from, card: row.card, data: row.data });
            }
            return;
        }

        if (m.t === "session_revoke" && a?.session) {
            await this.st.delete("session:" + a.session);
            ws.serializeAttachment({ ip: a.ip });
            return send({ t: "session_revoked" });
        }
        if (!a?.uid) return send({ t: "err", msg: "authenticate first" });

        if (m.t === "vault_update") {
            const rec = await this.getAcc(a.acc), c = checkRegistration({ acc: a.acc, edpk: rec?.edpk, vault: m.vault });
            if (!rec || c.err) return send({ t: "err", msg: "保险库格式错误" });
            rec.vault = c.vault; await this.putAcc(a.acc, rec); await this.revokeSessions(a.uid); return send({ t: "vault_updated" });
        }
        if (m.t === "account_delete") {
            await this.revokeSessions(a.uid);
            await this.st.delete([`acc:${a.acc}`, `id:${a.uid}`, `contacts:${a.uid}`, `contacts_rev:${a.uid}`]);
            if (this.env.KV) { await this.env.KV.delete(`acc:${a.acc}`); await this.env.KV.delete(`id:${a.uid}`); }
            const rows = await this.st.list({ prefix: "friend:" });
            const keys = [...rows].filter(([, v]) => v.from === a.uid || v.to === a.uid).map(([k]) => k);
            for (let i = 0; i < keys.length; i += 128) await this.st.delete(keys.slice(i, i + 128));
            const q = await this.st.list({ prefix: "q:" });
            const qkeys = [...q].filter(([k, v]) => k.startsWith(`q:${a.uid}:`) || v.from === a.uid).map(([k]) => k);
            for (let i = 0; i < qkeys.length; i += 128) await this.st.delete(qkeys.slice(i, i + 128));
            ws.serializeAttachment({ ip: a.ip });
            send({ t: "deleted" });
            for (const peer of this.peers(a.uid)) { try { peer.close(1000, "account deleted"); } catch {} }
            return;
        }
        if (m.t === "contacts_get") {
            return send({ t: "contacts", data: (await this.st.get(`contacts:${a.uid}`)) ?? null, revision: (await this.st.get(`contacts_rev:${a.uid}`)) || 0 });
        }
        if (m.t === "contacts_put") {
            if (m.data == null || JSON.stringify(m.data).length > 64000 || !Number.isSafeInteger(m.revision) || m.revision < 0) return send({ t: "err", msg: "bad contacts payload" });
            const rk = `contacts_rev:${a.uid}`, current = (await this.st.get(rk)) || 0;
            if (m.revision !== current) return send({ t: "contacts", data: (await this.st.get(`contacts:${a.uid}`)) ?? null, revision: current });
            const revision = current + 1; await this.st.put({ [`contacts:${a.uid}`]: m.data, [rk]: revision });
            return send({ t: "contacts", data: m.data, revision });
        }
        if (m.t === "friend_request") {
            const target = String(m.to ?? ""), sender = await this.getAcc(a.acc), recipientAcc = await this.getAccById(target);
            if (!recipientAcc || target === a.uid || !await this.checkCard(m.card, sender, a.acc) || m.data == null || JSON.stringify(m.data).length > 12000)
                return send({ t: "err", msg: "bad friend request" });
            const wait = await this.hit("friend:" + a.uid, 20, 3600);
            if (wait) return send({ t: "err", msg: `好友申请过于频繁，请 ${wait} 秒后再试` });
            const request_id = crypto.randomUUID(), row = { from: a.uid, to: target, card: m.card, data: m.data, exp: Date.now() + 30 * DAY };
            await this.st.put(`friend:${request_id}`, row);
            if (!(await this.st.getAlarm())) await this.st.setAlarm(Date.now() + HOUR);
            const out = { t: "friend_request", request_id, from: a.uid, card: m.card, data: m.data };
            this.peers(target).forEach(p => p.send(JSON.stringify(out)));
            return send({ t: "friend_requested", request_id });
        }
        if (m.t === "friend_reply") {
            const request_id = String(m.request_id ?? ""), row = await this.st.get(`friend:${request_id}`);
            const sender = await this.getAcc(a.acc), accept = m.accept === true;
            if (!row || row.to !== a.uid || typeof m.accept !== "boolean" || !await this.checkCard(m.card, sender, a.acc) ||
                (accept && (m.data == null || JSON.stringify(m.data).length > 12000))) return send({ t: "err", msg: "bad friend reply" });
            row.to = row.from;
            row.from = a.uid;
            row.reply = { accept, card: m.card, data: accept ? m.data : null };
            await this.st.put(`friend:${request_id}`, row);
            const out = { t: "friend_reply", request_id, from: a.uid, ...row.reply };
            this.peers(row.to).forEach(p => p.send(JSON.stringify(out)));
            return send({ t: "friend_replied", request_id });
        }
        if (m.t === "friend_ack") {
            const request_id = String(m.request_id ?? ""), row = await this.st.get(`friend:${request_id}`);
            if (row?.reply && row.to === a.uid) await this.st.delete(`friend:${request_id}`);
            return;
        }

        // Public profile only. No friend list and no contact public-key directory.
        if (m.t === "prof") {
            // 只能读写自己的资料：服务器不提供按账号 / UID 查询别人的目录（也就不能被用来枚举账号）
            if (m.acc !== undefined || m.id !== undefined) return send({ t: "err", msg: "服务器不提供账号查询" });
            const rec = await this.getAcc(a.acc);
            if (!rec) return send({ t: "err", msg: "账号不存在" });
            if (m.nick !== undefined) rec.nick = String(m.nick).trim().slice(0, 32);
            if (m.bio !== undefined) rec.bio = String(m.bio).trim().slice(0, 200);
            await this.putAcc(a.acc, rec);
            return send({ t: "prof", acc: a.acc, id: a.uid, nick: rec.nick || a.acc, bio: rec.bio || "" });
        }

        if (m.t === "msg") {
            const to = String(m.to ?? "");
            if (!(await this.getAccById(to))) return send({ t: "err", msg: "unknown id" });
            if (m.data == null || JSON.stringify(m.data).length > 8000) return send({ t: "err", msg: "bad data" });
            const ts = Date.now(), mid = crypto.randomUUID().replaceAll("-", "").slice(0, 16);
            const out = JSON.stringify({ t: "msg", from: a.uid, data: m.data, ts, mid });
            const ps = this.peers(to), ackPs = ps.filter(p => p.deserializeAttachment()?.ack);
            // 收件人只有不支持回执的旧客户端在线：和以前一样直接转发，不落盘
            if (ps.length && !ackPs.length) { ps.forEach(p => p.send(out)); return send({ t: "delivered" }); }
            // 其余情况（离线，或在线的客户端支持回执）：先入队，客户端确认收到后才删除，连接恰好断开也不会丢
            const pre = `q:${to}:`;
            const queued = await this.st.list({ prefix: pre, limit: 500 });
            let mine = 0;
            for (const [, v] of queued) if (v.from === a.uid) mine++;
            if (queued.size >= 500 || mine >= 100) {
                if (ps.length) { ps.forEach(p => p.send(out)); return send({ t: "delivered" }); }  // 队列满：在线时尽力直发
                return send({ t: "err", msg: queued.size >= 500 ? "对方离线消息已满" : "你给对方的离线消息已达上限，请等对方上线" });
            }
            await this.st.put(`${pre}${String(ts).padStart(13, "0")}:${mid}`, { from: a.uid, data: m.data, ts, exp: ts + TTL, mid });
            if (!(await this.st.getAlarm())) await this.st.setAlarm(ts + HOUR);
            if (ps.length) { ps.forEach(p => p.send(out)); return send({ t: "delivered" }); }
            return send({ t: "queued" });
        }

        // 客户端确认收到：把这些消息从自己的队列里删掉
        if (m.t === "ack") {
            const ids = new Set((Array.isArray(m.ids) ? m.ids : []).slice(0, 200).map(String));
            if (!ids.size) return;
            const q = await this.st.list({ prefix: `q:${a.uid}:` });
            const dead = [...q.keys()].filter(k => ids.has(k.split(":").pop()));
            for (let i = 0; i < dead.length; i += 128) await this.st.delete(dead.slice(i, i + 128));
            return;
        }

        // Encrypted file relay: online only, no file persistence.
        if (m.t === "file") {
            const to = String(m.to ?? ""), fid = String(m.id ?? ""), k = String(m.k ?? ""), rid = m.rid;
            const kinds = ["hello", "chunk", "end", "cancel", "ack", "nack"];
            if (!to || !/^[0-9a-f]{16}$/.test(fid) || !kinds.includes(k)) return send({ t: "ferr", rid, msg: "bad file frame" });
            if (typeof m.data === "string" && m.data.length > 20000 || JSON.stringify(m).length > 22000)
                return send({ t: "ferr", rid, msg: "file frame too big" });
            if (!(await this.getAccById(to))) return send({ t: "ferr", rid, msg: "unknown id" });
            const ps = this.peers(to);
            if (!ps.length) {
                if (k === "hello" || k === "end") return send({ t: "ferr", rid, msg: "对方不在线，文件直传需要双方在线" });
                return;
            }
            const out = JSON.stringify({ t: "file", from: a.uid, id: fid, k,
                name: String(m.name ?? "").slice(0, 200), size: Number(m.size) || 0,
                n: Number(m.n) || 0, digest: String(m.digest ?? "").slice(0, 64),
                kind: ["image", "video", "doc", "file"].includes(m.kind) ? m.kind : "file",
                seq: Number(m.seq) || 0, sum: String(m.sum ?? "").slice(0, 32),
                why: String(m.why ?? "").slice(0, 80), data: typeof m.data === "string" ? m.data : "", ts: Date.now() });
            ps.forEach(p => p.send(out));
            if (k === "hello" || k === "end") send({ t: "fok", rid, id: fid });
            return;
        }
    }

    // 定时清理：过期的离线消息和过期的限速计数
    async alarm() {
        const now = Date.now();
        const [q, rl, friends, challenges, sessions] = await Promise.all([
            this.st.list({ prefix: "q:" }), this.st.list({ prefix: "rl:" }),
            this.st.list({ prefix: "friend:" }), this.st.list({ prefix: "http_challenge:" }),
            this.st.list({ prefix: "session:" }),
        ]);
        const dead = [...q].filter(([, v]) => v.exp <= now).map(([k]) => k);
        const deadRl = [...rl].filter(([, v]) => v.exp <= now).map(([k]) => k);
        const deadFriends = [...friends].filter(([, v]) => v.exp <= now).map(([k]) => k);
        const deadChallenges = [...challenges].filter(([, v]) => v.exp <= now).map(([k]) => k);
        const deadSessions = [...sessions].filter(([, v]) => v.exp <= now).map(([k]) => k);
        for (const ks of [dead, deadRl, deadFriends, deadChallenges, deadSessions])
            for (let i = 0; i < ks.length; i += 128) await this.st.delete(ks.slice(i, i + 128));
        if (q.size > dead.length || rl.size > deadRl.length || friends.size > deadFriends.length ||
            challenges.size > deadChallenges.length || sessions.size > deadSessions.length) await this.st.setAlarm(now + HOUR);
    }
}
