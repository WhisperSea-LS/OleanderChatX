# OleanderChatX

一个跨平台、端到端加密的轻量级即时通讯客户端。

客户端使用 Python + [Flet](https://flet.dev/) 构建，后端是 Cloudflare Workers 上的单个 Durable Object，只做消息和文件的中转。

## 功能

- 端到端加密：X25519 密钥交换 + HKDF-SHA256 + ChaCha20-Poly1305，每条消息用随机 salt 派生一次性密钥
- 登录和注册分开：登录只能登录已有账号，不会顺手注册；注册是单独的操作
- 两种注册方式：客户端内注册，或在服务器自带的网页（`/register`）注册，网页注册同样在浏览器本地生成密钥并加密私钥
- 服务器管理页（`/admin`）：开关客户端登录、客户端注册 / 网页注册，调整登录和注册的限速；关闭客户端登录后，客户端连接与注册都会被拒绝，已有客户端连接立即断开；网页账号页仍可登录管理账号（当前网页不提供聊天功能）
- PIN 登录：任意非空口令经 Argon2id 派生密钥，加密保存私钥保险库；服务器只存密文保险库，口令不落盘、不上传，可在客户端或网页端更改
- Ed25519 挑战-响应登录（签名带 `ocx-auth-v1|账号|nonce` 域前缀）
- ECC 好友申请：X25519 加密申请与名片交换，双方确认后才互为好友；名片由 Ed25519 密钥自签（v3），改动字段会校验失败。可以**扫描二维码**（摄像头，flet-camera + OpenCV）、**从图片导入**二维码，或粘贴名片 JSON
- 换钥确认：重新导入的名片如果密钥或 UID 和本地保存的不同，不会被悄悄替换，而是弹出「新旧安全码」对比，用户确认后才信任；资料页显示你和这位好友共用的安全码，双方看到的应完全一致
- 文件直传：仅双方在线时由服务器实时转发，不落盘；分段加密、滑动窗口 + ACK 重传、整文件 SHA-256 校验，上限 100MB，断线后不续传
- 文本消息 v3 信封（`E3:`）：设备 ID、发送计数器、发送时间戳都进 AAD，服务器改动或重放会被发现；接收端按（好友、设备）记录计数器并丢弃重放。对方是旧版客户端（名片 v2）时自动退回旧信封，仍可互通
- 离线文本消息排队（7 天，每个收件人最多 500 条，每个发送者最多 100 条），带**投递回执**：客户端存入本地库后才回执，服务器收到回执才删除，连接恰好断开也不会丢；重发的消息靠消息 ID 去重
- 本地 SQLite 聊天记录（按账号隔离），使用登录 PIN 经 Argon2id 派生密钥后以 ChaCha20-Poly1305 加密；频道记录按需求保持明文
- 可在聊天输入 `/card 账号` 发送好友卡片；支持群聊（逐成员端到端加密，成员必须已互为好友）与好友中转频道（不加密，服务器可读）
- 好友名片列表以身份密钥加密后随账号存储在 Durable Object，支持多设备同步
- 桌面端托盘驻留（Windows 托盘 / Linux StatusNotifierItem）
- Android 前台服务保活 + 系统通知
- 断线指数退避自动重连
- 暗色 / 亮色主题

## 技术栈

| 层 | 技术 |
|---|---|
| UI | Flet 0.82+ |
| 加密 | cryptography（X25519、HKDF、ChaCha20-Poly1305、Ed25519）、argon2-cffi |
| 扫码 | flet-camera（取景和拍照）+ opencv-python-headless（二维码解码） |
| 传输 | WebSocket |
| 本地存储 | SQLite |
| 后端 | Cloudflare Worker + Durable Object（SQLite 存储，账号与消息队列都在里面；KV 仅作旧数据迁移来源） |
| 通知 | pystray (Windows) / dbus-fast (Linux) / flet-android-notifications (Android) |

## 项目结构

```
├── main.py              # 主界面、聊天/设置 UI、E2EE 与文件传输流程
├── data_main.py         # WebSocket 连接、登录、消息与文件帧协议封装
├── e2ee.py              # 保险库、名片（自签）、消息 v2/v3 信封与文件块的加解密
├── qrscan.py            # 二维码解码（OpenCV，pyzbar 作备选）
├── notify_ext.py        # 系统通知、桌面托盘、Android 前台服务
├── pyproject.toml       # 依赖声明与构建配置
├── build_android.sh     # 一键构建 APK（含通知插件与 Gradle 镜像补丁）
├── build_linux.sh       # 构建 Linux 桌面版（临时加入 dbus-fast）
├── extras/              # 构建辅助脚本（patch_gradle_mirrors.py）
└── worker/              # Cloudflare Worker 后端
    ├── wrangler.toml
    └── src/
        ├── index.js     # Durable Object：账号、鉴权、消息与文件中转、HTTP 接口、管理接口
        └── web.js       # 网页注册页和管理页
└── tests/               # Worker 与客户端流程的自测（见下）
```

## 快速开始

### 运行桌面端

需要 Python 3.11+：

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e .
flet run --web main.py     # 浏览器预览
flet run main.py           # 原生窗口
```

### 构建

```bash
./build_android.sh         # Android release APK（交互式读取 keystore/key 密码）
./build_android.sh -i      # 构建后用 adb 安装
./build_linux.sh           # Linux 桌面版
```

Android release APK 使用独立 keystore 签名，默认包名为 `ci.us.lsocean.oleander_chat_x`（可用 `ANDROID_APPLICATION_ID` 覆盖）。包名变更会让 Android 把应用识别为不同应用，旧包名安装的版本不能直接覆盖更新。默认在项目根目录查找 `my-release.jks`，默认 alias 为 `my-key-alias`；可通过环境变量覆盖签名文件路径和 alias。脚本会在终端隐藏提示输入 keystore 密码与 key 密码（两者相同可在第二次提示直接回车），密码不会写入命令行参数或被提交到版本库。请妥善备份 keystore，丢失后无法用同一签名身份发布更新，并限制文件权限（例如 `chmod 600 my-release.jks`）。

```bash
ANDROID_KEYSTORE_PATH="$HOME/keys/my-release.jks" \
ANDROID_KEY_ALIAS="my-key-alias" \
ANDROID_APPLICATION_ID="ci.us.lsocean.oleander_chat_x" \
./build_android.sh
```

若 keystore 放在默认位置，可直接运行 `./build_android.sh`；支持 `ARCH` 和 `FLET_ARCH` 的架构覆盖方式不变。

### 部署后端 Worker

```bash
cd worker
npm install
wrangler deploy
```

先设置管理员密码（不设置则管理页停用，其余功能不受影响，至少 12 个字符）：

```bash
wrangler secret put ADMIN_PASSWORD
```

账号数据现在存放在 Durable Object 自己的存储里，KV 仅用于旧数据迁移。因此 KV 命名空间为空，不代表 Durable Object 中没有账号；注册提示「账号已存在」时，查重会同时检查 Durable Object 和旧 KV。**从旧版升级**：保留 `wrangler.toml` 里的 `[[kv_namespaces]]` 绑定（`id` 换成你自己的），旧账号会在被访问时自动迁移；也可以到管理页点「把 KV 里的账号全部迁移过来」一次迁完，之后就可以删掉 KV 绑定。**全新部署**：可以直接删掉 `[[kv_namespaces]]`。部署完成后，在客户端「设置 → 服务器」填入 Worker 的 WebSocket 地址（如 `wss://oleander-chat-x.example.workers.dev`）。

部署后：

- `https://你的域名/`：网页登录（也是账号自助管理页）
- `https://你的域名/register`：网页注册
- `https://你的域名/account`：账号自助管理，可登录后修改昵称 / 简介、加密口令或注销账号
- `https://你的域名/admin`：管理页，用 `ADMIN_PASSWORD` 登录。可设置「允许在客户端注册」「允许在网页注册」，以及登录 / 注册尝试的限速（每个来源 IP 在时间窗口内的最大次数，改完立即生效）。两个注册开关都关闭就是完全停止注册

网页注册页的密码学库（hash-wasm、@noble/ciphers、@noble/curves，已固定版本）从 esm.sh 加载；如果不想信任第三方 CDN，可以把它们随 Worker 一起托管并修改 `web.js` 里的 `LIBS`。

升级说明：应先部署 Worker，再更新客户端。Worker 同时兼容旧客户端——旧的裸 nonce 签名、不带回执的投递、v2 信封都照常工作；新客户端遇到旧版对端（名片 v2）也会自动退回旧信封。

## 安全说明

- 服务器看不到聊天内容、好友名片列表内容、文件内容和私钥；好友列表仅保存身份密钥加密后的密文。服务器仍能看到账号、UID、昵称/简介、申请/回复路由、消息大小和时间
- 登录接口不泄露账号是否存在：不存在的账号也会收到同形状、同名稳定的"假保险库"，只有输入口令解密时才失败（提示统一为「账号不存在或口令错误」）。服务器也不再提供按账号 / UID 查询别人资料的接口。注册时的「账号已存在」无法避免，已受注册限速约束
- 私钥保险库保存在服务器上，由 PIN 保护。拿到保险库的人可以离线爆破 PIN，所以请使用足够长且随机的口令；服务器按 IP 对登录请求限速，只能减缓在线尝试
- 登录限速只能限制"从服务器取保险库"的次数。拿到保险库后的离线爆破不受限，所以口令强度才是根本
- 客户端拒绝低于默认值或超过上限的 Argon2 参数，防止被降级或被恶意参数拖垮
- 聊天记录和已接收的文件以**明文**保存在本机，没有用保险库密钥加密；请依赖系统的磁盘加密和账户保护
- 当前为静态长期密钥方案，**没有前向保密**：私钥泄露意味着历史密文可被解密
- v3 信封能发现服务器**重放**和**篡改计数器/时间戳**；但服务器仍可以悄悄**丢弃**消息，接收端无法知道缺了哪条（发送计数器有间隙但不做提示）。与旧版对端通信时没有这些保护，界面会标出
- 名片自签只能证明内容没被中途改动，不能证明"这张名片真的属于那个人"：冒充者可以做一张自己的、签名有效的名片。所以首次添加后仍请当面或电话核对安全码；旧版（v2）名片没有签名，会有提示
- 收到的可执行或可在浏览器中运行的文件（`.exe`、`.sh`、`.html` 等），点击「打开」前会二次确认

## 测试

```bash
node tests/worker_test.mjs     # Worker 的 HTTP / WebSocket 逻辑（内存模拟存储）
node tests/vault_test.mjs      # 网页注册生成的保险库格式（需配合 Python 解锁，见文件注释）
python tests/client_flow_test.py   # 客户端登录 / 注册流程（假服务器）
python tests/main_logic_test.py    # 本地聊天库、v3 计数器与重放检测、消息 ID 去重、端到端往返
```

## 许可证

[MIT](LICENSE)
