// 服务端自带的网页：注册页（/register）和管理页（/admin）。
// 注册页在浏览器里本地生成密钥并加密私钥保险库，PIN 和私钥都不会发给服务器，
// 保险库格式与客户端（e2ee.py）完全一致：Argon2id → ChaCha20-Poly1305，AAD = "oleander-vault:2"。

// 浏览器端的密码学库。固定版本；想去掉对第三方 CDN 的依赖，可以把这三个包 npm 安装后随 Worker 一起托管，
// 再把下面的 URL 改成同源路径。
export const LIBS = {
    hashWasm: "https://esm.sh/hash-wasm@4.11.0",
    chacha: "https://esm.sh/@noble/ciphers@1.2.1/chacha",
    ed25519: "https://esm.sh/@noble/curves@1.8.1/ed25519",
};

// 纯函数，依赖通过 lib 注入，所以同一份代码既在浏览器里跑，也能在 Node 里做格式自测。
export const CRYPTO_JS = `
const ARGON = { time_cost: 3, memory_cost: 65536, parallelism: 1, hash_len: 32 };
const b64e = (u8) => { let s = ""; for (const x of u8) s += String.fromCharCode(x); return btoa(s); };
const b64d = (s) => Uint8Array.from(atob(s), c => c.charCodeAt(0));
async function unlockVault(vault, pin, lib) {
  const kdf = vault.kdf;
  const key = await lib.argon2id({ password: pin, salt: b64d(vault.salt), parallelism: kdf.parallelism,
    iterations: kdf.time_cost, memorySize: kdf.memory_cost, hashLength: kdf.hash_len, outputType: "binary" });
  const aad = new TextEncoder().encode("oleander-vault:2");
  const plain = lib.chacha20poly1305(key, b64d(vault.nonce), aad).decrypt(b64d(vault.ciphertext));
  return JSON.parse(new TextDecoder().decode(plain));
}
async function lockVault(bundle, pin, lib) {
  const kdf = { ...ARGON }, salt = lib.randomBytes(16), nonce = lib.randomBytes(12);
  const key = await lib.argon2id({ password: pin, salt, parallelism: kdf.parallelism,
    iterations: kdf.time_cost, memorySize: kdf.memory_cost, hashLength: kdf.hash_len, outputType: "binary" });
  const aad = new TextEncoder().encode("oleander-vault:2");
  const ciphertext = lib.chacha20poly1305(key, nonce, aad).encrypt(new TextEncoder().encode(JSON.stringify(bundle)));
  return { version: 2, salt: b64e(salt), nonce: b64e(nonce), ciphertext: b64e(ciphertext), kdf };
}
async function buildRegistration(pin, lib) {
  const xsk = lib.randomBytes(32), esk = lib.randomBytes(32);
  const bundle = JSON.stringify({ x_sk: b64e(xsk), ed_sk: b64e(esk) });
  const salt = lib.randomBytes(16), nonce = lib.randomBytes(12);
  const key = await lib.argon2id({ password: pin, salt, parallelism: ARGON.parallelism,
    iterations: ARGON.time_cost, memorySize: ARGON.memory_cost, hashLength: ARGON.hash_len, outputType: "binary" });
  const aad = new TextEncoder().encode("oleander-vault:2");
  const ct = lib.chacha20poly1305(key, nonce, aad).encrypt(new TextEncoder().encode(bundle));
  return { edpk: b64e(lib.ed25519.getPublicKey(esk)),
    vault: { version: 2, salt: b64e(salt), nonce: b64e(nonce), ciphertext: b64e(ct), kdf: { ...ARGON } } };
}
`;

const CSS = `
:root{--bg:#f6f7f9;--card:#fff;--fg:#1c1f24;--mute:#68707c;--line:#dde1e7;--pri:#00897b;--on:#fff;--bad:#c62828;--ok:#2e7d32}
@media (prefers-color-scheme:dark){:root{--bg:#14171a;--card:#1d2126;--fg:#e8eaed;--mute:#9aa3ae;--line:#323840;--pri:#4db6ac;--on:#00201d;--bad:#ef9a9a;--ok:#a5d6a7}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.55 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:440px;margin:0 auto;padding:32px 16px}
h1{font-size:26px;margin:0 0 4px}h2{font-size:16px;margin:24px 0 8px}
p.sub{color:var(--mute);margin:0 0 20px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:20px}
label{display:block;font-size:14px;color:var(--mute);margin:14px 0 4px}
input[type=text],input[type=password],input[type=number]{width:100%;padding:11px 12px;border:1px solid var(--line);border-radius:10px;background:var(--bg);color:var(--fg);font:inherit}
input:focus{outline:2px solid var(--pri);outline-offset:0}
.row{display:flex;gap:10px;align-items:center}.row>*{flex:1}
.chk{display:flex;gap:10px;align-items:flex-start;margin:16px 0 4px;font-size:14px;color:var(--mute)}.chk input{margin-top:4px}
button{margin-top:18px;width:100%;padding:12px;border:0;border-radius:10px;background:var(--pri);color:var(--on);font:inherit;font-weight:600;cursor:pointer}
button.ghost{background:transparent;color:var(--mute);border:1px solid var(--line);font-weight:500}
button:disabled{opacity:.55;cursor:default}
.msg{margin-top:14px;font-size:14px;min-height:1.4em}.bad{color:var(--bad)}.ok{color:var(--ok)}
.sw{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:12px 0;border-bottom:1px solid var(--line)}
.sw small{display:block;color:var(--mute);font-size:13px}
.sw input{width:20px;height:20px;accent-color:var(--pri)}
code{background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:1px 6px;word-break:break-all}
footer{margin-top:20px;text-align:center;font-size:13px;color:var(--mute)}footer a{color:var(--mute)}
`;

const shell = (title, body) => `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<title>${title}</title><style>${CSS}</style></head><body><main>${body}</main></body></html>`;

export function registerPage() {
    return shell("注册 · OleanderChatX", `
<h1>OleanderChatX</h1><p class="sub">在网页上注册账号，注册完成后到客户端用同一个账号和口令登录。</p>
<div class="card" id="card">
  <div id="closed" class="msg bad" hidden>本服务器已关闭注册。</div>
  <form id="f" autocomplete="off">
    <label for="acc">账号（3–64 位：字母、数字、点、下划线、短横线）</label>
    <input id="acc" type="text" autocapitalize="none" spellcheck="false" required>
    <label for="pin">加密口令</label>
    <input id="pin" type="password" autocomplete="new-password" required>
    <label for="pin2">再输入一次口令</label>
    <input id="pin2" type="password" autocomplete="new-password" required>
    <label class="chk"><input id="ack" type="checkbox"><span>我明白：口令只在这个浏览器里用来加密私钥，服务器不保存也无法重置，忘记后账号无法找回。</span></label>
    <button id="go" type="submit">注册</button>
    <div id="msg" class="msg" role="status"></div>
  </form>
  <div id="done" hidden>
    <p class="ok"><b>注册成功。</b></p>
    <p>账号：<code id="r-acc"></code><br>UID：<code id="r-uid"></code></p>
    <p class="sub">现在打开 OleanderChatX 客户端，选择「登录」，填入服务器地址、这个账号和刚才的口令。</p>
  </div>
</div>
<footer>私钥在你的浏览器里生成并加密，明文口令和私钥不会发送到服务器。</footer>
<script type="module">
import { argon2id } from "${LIBS.hashWasm}";
import { chacha20poly1305 } from "${LIBS.chacha}";
import { ed25519 } from "${LIBS.ed25519}";
${CRYPTO_JS}
const $ = (id) => document.getElementById(id);
const say = (t, cls = "") => { $("msg").textContent = t; $("msg").className = "msg " + cls; };
fetch("/api/config").then(r => r.json()).then(c => {
  if (!c.allow_web_register) { $("f").hidden = true; $("closed").hidden = false; }
}).catch(() => {});
$("f").addEventListener("submit", async (e) => {
  e.preventDefault();
  const acc = $("acc").value.trim().toLowerCase(), pin = $("pin").value;
  if (!/^[a-z0-9_.-]{3,64}$/.test(acc)) return say("账号须为 3–64 位字母、数字、点、下划线或短横线", "bad");
  if (!pin) return say("口令不能为空", "bad");
  if (pin !== $("pin2").value) return say("两次输入的口令不一致", "bad");
  if (!$("ack").checked) return say("请先勾选确认项", "bad");
  $("go").disabled = true; say("正在本地生成密钥并加密（Argon2id，可能要几秒）…");
  try {
    const lib = { argon2id, chacha20poly1305, ed25519, randomBytes: (n) => crypto.getRandomValues(new Uint8Array(n)) };
    const reg = await buildRegistration(pin, lib);
    const r = await fetch("/api/register", { method: "POST",
      headers: { "content-type": "application/json" }, body: JSON.stringify({ acc, ...reg }) });
    const j = await r.json().catch(() => ({}));
    if (!r.ok || !j.ok) throw new Error(j.msg || ("注册失败（" + r.status + "）"));
    $("r-acc").textContent = j.acc; $("r-uid").textContent = j.uid;
    $("f").hidden = true; $("done").hidden = false;
  } catch (err) { say(err.message || String(err), "bad"); $("go").disabled = false; }
});
</script>`);
}

export function accountPage() {
    return shell("账号管理 · OleanderChatX", `
<h1>账号管理</h1><p class="sub">登录后可修改资料、口令，或删除账号。</p>
<div class="card">
  <form id="login" autocomplete="off">
    <label for="acc">账号</label><input id="acc" type="text" autocapitalize="none" spellcheck="false" required>
    <label for="pw">加密口令</label><input id="pw" type="password" autocomplete="current-password" required>
    <button id="loginBtn" type="submit">登录</button>
  </form>
  <section id="account" hidden>
    <p>账号：<code id="who"></code>　UID：<code id="uid"></code></p>
    <form id="profile"><label for="nick">昵称</label><input id="nick" type="text" maxlength="64" required>
      <label for="bio">简介</label><input id="bio" type="text" maxlength="280"><button type="submit">保存资料</button></form>
    <form id="password"><h2>更改加密口令</h2>
      <label for="oldpw">当前口令</label><input id="oldpw" type="password" autocomplete="current-password" required>
      <label for="newpw">新口令</label><input id="newpw" type="password" autocomplete="new-password" required>
      <label for="newpw2">再次输入新口令</label><input id="newpw2" type="password" autocomplete="new-password" required>
      <button type="submit">更改口令</button></form>
    <form id="delete"><h2>删除账号</h2><label for="confirm">输入账号确认删除</label>
      <input id="confirm" type="text" autocomplete="off" required><button type="submit">永久删除账号</button></form>
    <button id="logout" class="ghost" type="button">退出登录</button>
  </section><div id="msg" class="msg" role="status"></div>
</div><footer><a href="/register">注册新账号</a></footer>
<script type="module">
import { argon2id } from "${LIBS.hashWasm}";
import { chacha20poly1305 } from "${LIBS.chacha}";
import { ed25519 } from "${LIBS.ed25519}";
${CRYPTO_JS}
const $ = (id) => document.getElementById(id);
const lib = { argon2id, chacha20poly1305, ed25519, randomBytes: (n) => crypto.getRandomValues(new Uint8Array(n)) };
const say = (t, cls = "") => { $("msg").textContent = t; $("msg").className = "msg " + cls; };
const api = (path, body) => fetch(path, body === undefined ? { credentials: "same-origin" } : {
  method: "POST", credentials: "same-origin", headers: { "content-type": "application/json", "x-requested-with": "ocx-account" }, body: JSON.stringify(body) });
let identity = null;
async function json(r) { const j = await r.json().catch(() => ({})); if (!r.ok || j.ok === false) throw new Error(j.msg || "请求失败"); return j; }
async function showAccount() {
  const r = await api("/account/api/profile"); if (r.status === 401) return false;
  const p = await json(r); identity = { acc: p.acc }; $("login").hidden = true; $("account").hidden = false;
  $("who").textContent = p.acc; $("uid").textContent = p.uid; $("nick").value = p.nick || ""; $("bio").value = p.bio || "";
  return true;
}
$("login").addEventListener("submit", async (e) => {
  e.preventDefault(); const acc = $("acc").value.trim().toLowerCase(), pin = $("pw").value;
  if (!pin) return say("口令不能为空", "bad"); $("loginBtn").disabled = true; say("正在验证身份并解锁保险库…");
  try {
    const c = await json(await fetch("/account/api/challenge?acc=" + encodeURIComponent(acc), { credentials: "same-origin" }));
    const bundle = await unlockVault(c.vault, pin, lib);
    const signature = b64e(ed25519.sign(new TextEncoder().encode("ocx-auth-v1|" + c.acc + "|" + c.nonce), b64d(bundle.ed_sk)));
    await json(await api("/account/api/auth", { acc: c.acc, nonce: c.nonce, signature }));
    identity = { acc: c.acc }; $("pw").value = "";
    if (await showAccount()) say("登录成功。", "ok");
  } catch (err) { say(err.message || "登录失败", "bad"); } finally { $("loginBtn").disabled = false; }
});
$("profile").addEventListener("submit", async (e) => {
  e.preventDefault(); try { const j = await json(await api("/account/api/profile", { nick: $("nick").value, bio: $("bio").value }));
    $("nick").value = j.nick || $("nick").value; $("bio").value = j.bio || $("bio").value; say("资料已保存。", "ok");
  } catch (err) { say(err.message, "bad"); }
});
$("password").addEventListener("submit", async (e) => {
  e.preventDefault(); const oldpw = $("oldpw").value, next = $("newpw").value;
  if (!oldpw || !next) return say("口令不能为空", "bad"); if (next !== $("newpw2").value) return say("两次输入的新口令不一致", "bad");
  try {
    say("正在本地解锁并重新加密…");
    const c = await json(await fetch("/account/api/challenge?acc=" + encodeURIComponent(identity.acc), { credentials: "same-origin" }));
    const bundle = await unlockVault(c.vault, oldpw, lib), vault = await lockVault(bundle, next, lib);
    const edsk = b64d(bundle.ed_sk);
    const signature = b64e(ed25519.sign(new TextEncoder().encode("ocx-vault-update-v1|" + c.acc + "|" + JSON.stringify(vault)), edsk));
    await json(await api("/account/api/vault", { vault, signature }));
    $("oldpw").value = $("newpw").value = $("newpw2").value = ""; say("口令已更改，身份密钥保持不变。", "ok");
  } catch (err) { say(err.message || "更改口令失败", "bad"); }
});
$("delete").addEventListener("submit", async (e) => {
  e.preventDefault(); if ($("confirm").value.trim().toLowerCase() !== identity?.acc) return say("输入的账号不匹配", "bad");
  if (!window.confirm("删除后账号及关联数据无法恢复，确定继续？")) return;
  try { await json(await api("/account/api/delete", { confirm: identity.acc })); identity = null; $("account").hidden = true; $("login").hidden = false; $("login").reset(); say("账号已删除。", "ok"); }
  catch (err) { say(err.message || "删除失败", "bad"); }
});
$("logout").addEventListener("click", async () => { try { await api("/account/api/logout", {}); } finally { identity = null; location.reload(); } });
showAccount().catch(err => say(err.message, "bad"));
</script>`);
}

export function adminPage() {
    return shell("管理 · OleanderChatX", `
<h1>服务器管理</h1><p class="sub">登录与注册开关、限速设置。</p>
<div class="card">
  <form id="login" hidden>
    <label for="pw">管理员密码</label>
    <input id="pw" type="password" autocomplete="current-password" required>
    <button type="submit">登录</button>
  </form>
  <div id="off" class="msg bad" hidden>管理页未启用：请先用 <code>wrangler secret put ADMIN_PASSWORD</code> 设置管理员密码（至少 12 个字符）。</div>
  <form id="cfg" hidden>
    <div class="sw"><span>允许客户端登录<small>关闭后，客户端聊天连接和注册均不可用；已有客户端连接立即断开。网页账号页仍可登录管理账号，但当前不提供网页聊天</small></span><input id="allow_client_login" type="checkbox"></div>
    <div class="sw"><span>允许在客户端注册<small>关闭后，客户端点「注册」会直接打开网页注册页</small></span><input id="allow_client_register" type="checkbox"></div>
    <div class="sw"><span>允许在网页注册<small>两个注册开关都关闭 = 完全停止注册</small></span><input id="allow_web_register" type="checkbox"></div>
    <h2>登录尝试限速（按来源 IP）</h2>
    <div class="row"><div><label for="login_max">最多尝试次数</label><input id="login_max" type="number" min="1" max="1000"></div>
    <div><label for="login_window">时间窗口（秒）</label><input id="login_window" type="number" min="10" max="86400"></div></div>
    <h2>注册限速（按来源 IP）</h2>
    <div class="row"><div><label for="register_max">最多注册次数</label><input id="register_max" type="number" min="1" max="1000"></div>
    <div><label for="register_window">时间窗口（秒）</label><input id="register_window" type="number" min="10" max="86400"></div></div>
    <button type="submit">保存</button>
    <h2>账号数据迁移</h2>
    <p class="sub" style="margin:0 0 4px">账号数据已改存在服务器自己的存储里。旧账号会在被访问时自动迁移，也可以在这里一次迁完；全部迁完后，可以从 wrangler.toml 删除 KV 绑定。</p>
    <button type="button" class="ghost" id="mig">把 KV 里的账号全部迁移过来</button>
    <button type="button" class="ghost" id="out">退出管理</button>
  </form>
  <div id="msg" class="msg" role="status"></div>
</div>
<footer><a href="/register">返回注册页</a></footer>
<script>
const $ = (id) => document.getElementById(id);
const NUM = ["login_max", "login_window", "register_max", "register_window"], BOOL = ["allow_client_login", "allow_client_register", "allow_web_register"];
const say = (t, cls = "") => { $("msg").textContent = t; $("msg").className = "msg " + cls; };
const api = (path, body) => fetch(path, body === undefined ? {} : { method: "POST",
  headers: { "content-type": "application/json", "x-requested-with": "ocx" }, body: JSON.stringify(body) });
function show(c) {
  $("login").hidden = true; $("off").hidden = true; $("cfg").hidden = false;
  for (const k of BOOL) $(k).checked = !!c[k];
  for (const k of NUM) $(k).value = c[k];
}
async function load() {
  const r = await api("/admin/api/config");
  if (r.status === 503) { $("off").hidden = false; return; }
  if (r.status === 401) { $("login").hidden = false; return; }
  show(await r.json());
}
$("login").addEventListener("submit", async (e) => {
  e.preventDefault(); say("");
  const r = await api("/admin/api/login", { password: $("pw").value }), j = await r.json().catch(() => ({}));
  if (!r.ok) return say(j.msg || "登录失败", "bad");
  $("pw").value = ""; load();
});
$("cfg").addEventListener("submit", async (e) => {
  e.preventDefault();
  const body = {}; for (const k of BOOL) body[k] = $(k).checked; for (const k of NUM) body[k] = Number($(k).value);
  const r = await api("/admin/api/config", body), j = await r.json().catch(() => ({}));
  if (!r.ok) return say(j.msg || "保存失败", "bad");
  show(j); say("已保存，立即生效。", "ok");
});
$("mig").addEventListener("click", async () => {
  say("迁移中…"); const r = await api("/admin/api/migrate", {}), j = await r.json().catch(() => ({}));
  if (!r.ok) return say(j.msg || "迁移失败", "bad");
  say("完成：新迁移 " + j.moved + " 个账号，之前已迁移 " + j.had + " 个。", "ok");
});
$("out").addEventListener("click", async () => { await api("/admin/api/logout", {}); location.reload(); });
load();
</script>`);
}
