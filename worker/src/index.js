const DAY = 864e5, TTL = 7 * DAY;
const enc = new TextEncoder();
const norm = (x) => String(x ?? "").trim().toLowerCase(); // 账号统一小写
const b64 = (b) => btoa(String.fromCharCode(...new Uint8Array(b)));

async function hash(pw, salt) {
    const k = await crypto.subtle.importKey("raw", enc.encode(pw), "PBKDF2", false, ["deriveBits"]);
    return b64(await crypto.subtle.deriveBits(
        { name: "PBKDF2", hash: "SHA-256", salt, iterations: 100000 }, k, 256));
}
async function mkPw(pw) {
    const salt = crypto.getRandomValues(new Uint8Array(16));
    return { salt: b64(salt), hash: await hash(pw, salt) };
}

export default {
    fetch(req, env) {
        if (req.headers.get("Upgrade") !== "websocket")
            return new Response("ws only", { status: 426 });
        return env.DO.get(env.DO.idFromName("hub")).fetch(req);
    },
};

export class Hub {
    constructor(state, env) { this.state = state; this.st = state.storage; this.env = env; }

    fetch() {
        const [c, s] = Object.values(new WebSocketPair());
        this.state.acceptWebSocket(s);
        return new Response(null, { status: 101, webSocket: c });
    }

    peers(uid) {
        return this.state.getWebSockets().filter((w) => w.deserializeAttachment()?.uid === uid);
    }

    async webSocketMessage(ws, raw) {
        const send = (o) => ws.send(JSON.stringify(o));
        if (typeof raw !== "string" || raw.length > 16384) return send({ t: "err", msg: "too big" });
        let m;
        try { m = JSON.parse(raw); } catch { return send({ t: "err", msg: "bad json" }); }
        if (!m || typeof m !== "object") return send({ t: "err", msg: "bad json" });
        try { await this.handle(ws, m, send); }
        catch (e) { send({ t: "err", msg: "server error" }); } // 存储等异常不再让连接静默出错
    }

    webSocketClose(ws) { try { ws.close(1000, "bye"); } catch {} }
    webSocketError(ws) { try { ws.close(1011, "error"); } catch {} }

    async handle(ws, m, send) {
        const a = ws.deserializeAttachment();
        const KV = this.env.KV;

        // ---- 登录 / 自动注册 ----
        if (m.t === "login") {
            if (a) return send({ t: "err", msg: "already logged in" });
            const acc = norm(m.acc), pw = String(m.pw ?? "");
            if (!acc || acc.length > 64 || !pw) return send({ t: "err", msg: "bad acc/pw" });
            let rec = await KV.get("acc:" + acc, "json"), created = false;
            if (rec) {
                const h = await hash(pw, Uint8Array.from(atob(rec.salt), (c) => c.charCodeAt(0)));
                if (h !== rec.hash) return send({ t: "err", msg: "wrong password" });
            } else {
                rec = { ...(await mkPw(pw)), uid: crypto.randomUUID().replaceAll("-", "").slice(0, 12), list: [] };
                created = true;
                await KV.put("acc:" + acc, JSON.stringify(rec));
                await KV.put("id:" + rec.uid, acc);
            }
            ws.serializeAttachment({ acc, uid: rec.uid });
            send({ t: "ok", id: rec.uid, list: rec.list, created, nick: rec.nick || acc, bio: rec.bio ?? "", pk: rec.pk ?? "" });
            // 补发离线消息
            const q = await this.st.list({ prefix: `q:${rec.uid}:` });
            for (const [, v] of q) { if (v.exp > Date.now()) send({ t: "msg", from: v.from, data: v.data, ts: v.ts }); }
            const keys = [...q.keys()];
            for (let i = 0; i < keys.length; i += 128) await this.st.delete(keys.slice(i, i + 128));
            return;
        }

        if (!a) return send({ t: "err", msg: "login first" });

        // ---- 查询 acc↔uid 映射 ----
        if (m.t === "who") {
            const map = {};
            for (const id of (Array.isArray(m.ids) ? m.ids : []).slice(0, 100)) {
                const acc = await KV.get("id:" + id);
                if (acc) map[id] = acc;
            }
            for (const raw of (Array.isArray(m.accs) ? m.accs : []).slice(0, 100)) {
                const acc = norm(raw);
                const rec = await KV.get("acc:" + acc, "json");
                if (rec) map[acc] = rec.uid;
            }
            return send({ t: "who", map });
        }

        // ---- 个人资料：{t:"prof"} 改自己 {nick?,bio?}；{t:"prof",acc|id} 查别人 ----
        if (m.t === "prof") {
            if (m.acc !== undefined || m.id !== undefined) {
                const acc = m.acc !== undefined ? norm(m.acc) : await KV.get("id:" + String(m.id));
                const rec = acc && (await KV.get("acc:" + acc, "json"));
                if (!rec) return send({ t: "err", msg: "账号不存在" });
                return send({ t: "prof", acc, id: rec.uid, nick: rec.nick || acc, bio: rec.bio ?? "", pk: rec.pk ?? "" });
            }
            const rec = await KV.get("acc:" + a.acc, "json");
            if (m.nick !== undefined) rec.nick = String(m.nick).trim().slice(0, 32);
            if (m.bio !== undefined) rec.bio = String(m.bio).trim().slice(0, 200);
            await KV.put("acc:" + a.acc, JSON.stringify(rec));
            return send({ t: "prof", acc: a.acc, id: a.uid, nick: rec.nick || a.acc, bio: rec.bio ?? "", pk: rec.pk ?? "" });
        }

        // ---- E2EE 公钥：{t:"key", pk, replace?}  pk = X25519 公钥(base64, 32 字节) ----
        // 已有公钥时，必须带 replace:true 才允许覆盖（防止误传/重复登录悄悄换钥）
        if (m.t === "key") {
            const pk = String(m.pk ?? "");
            if (!/^[A-Za-z0-9+/]{43}=$/.test(pk)) return send({ t: "err", msg: "bad key" });
            const rec = await KV.get("acc:" + a.acc, "json");
            if (rec.pk && rec.pk !== pk && !m.replace) return send({ t: "err", msg: "key exists" });
            rec.pk = pk;
            await KV.put("acc:" + a.acc, JSON.stringify(rec));
            return send({ t: "key", ok: true, pk });
        }

        // ---- 改密码 ----
        if (m.t === "pw") {
            const pw = String(m.pw ?? "");
            if (!pw) return send({ t: "err", msg: "empty pw" });
            const rec = await KV.get("acc:" + a.acc, "json");
            await KV.put("acc:" + a.acc, JSON.stringify({ ...rec, ...(await mkPw(pw)) }));
            return send({ t: "pw", ok: true });
        }

        // ---- 改 list：{t:"list", add:[...], del:[...]} ----
        if (m.t === "list") {
            const rec = await KV.get("acc:" + a.acc, "json");
            const del = new Set((Array.isArray(m.del) ? m.del : []).map(norm));
            const add = [...new Set((Array.isArray(m.add) ? m.add : []).slice(0, 50).map(norm))].filter(Boolean);
            if (add.includes(a.acc)) return send({ t: "err", msg: "不能添加自己" });
            const missing = [];
            for (const x of add) if (!(await KV.get("acc:" + x))) missing.push(x);
            if (missing.length) return send({ t: "err", msg: "账号不存在：" + missing.join(", ") });
            rec.list = [...new Set([...rec.list.filter((x) => !del.has(x)), ...add])].slice(0, 500);
            await KV.put("acc:" + a.acc, JSON.stringify(rec));
            const out = JSON.stringify({ t: "list", list: rec.list });
            this.peers(a.uid).forEach((p) => p.send(out)); // 同账号所有端同步
            return;
        }

        // ---- 转发：{t:"msg", to:id, data:any} → 在线回 {t:"delivered"}，离线回 {t:"queued"} ----
        if (m.t === "msg") {
            const to = String(m.to ?? "");
            if (!(await KV.get("id:" + to))) return send({ t: "err", msg: "unknown id" });
            if (m.data == null || JSON.stringify(m.data).length > 8000) return send({ t: "err", msg: "bad data" });
            const ts = Date.now();
            const out = JSON.stringify({ t: "msg", from: a.uid, data: m.data, ts });
            const ps = this.peers(to);
            if (ps.length) { ps.forEach((p) => p.send(out)); return send({ t: "delivered" }); }
            const pre = `q:${to}:`;
            if ((await this.st.list({ prefix: pre, limit: 500 })).size >= 500)
                return send({ t: "err", msg: "对方离线消息已满" });
            const key = `${pre}${String(ts).padStart(13, "0")}:${crypto.randomUUID().slice(0, 8)}`;
            await this.st.put(key, { from: a.uid, data: m.data, ts, exp: ts + TTL });
            if (!(await this.st.getAlarm())) await this.st.setAlarm(ts + DAY);
            return send({ t: "queued" });
        }
    }

    // 清理过期离线消息
    async alarm() {
        const q = await this.st.list({ prefix: "q:" });
        const dead = [...q].filter(([, v]) => v.exp <= Date.now()).map(([k]) => k);
        if (dead.length) await this.st.delete(dead);
        if (q.size > dead.length) await this.st.setAlarm(Date.now() + DAY);
    }
}