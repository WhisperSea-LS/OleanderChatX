# OleanderChatX

一个跨平台、端到端加密的轻量级即时通讯客户端。

客户端使用 Python + [Flet](https://flet.dev/) 构建，后端部署在 Cloudflare Workers 上。

## 功能

- 端到端加密（X25519 密钥交换 + HKDF-SHA256 + ChaCha20-Poly1305）
- TOFU 公钥固定 + 安全号码（safety number）用于身份核对
- 双向好友系统（申请 / 通过 / 拒绝 / 撤回 / 删除）
- 离线消息排队与重连自动拉取
- 本地 SQLite 聊天记录 + 关键词搜索
- 多设备密钥导入 / 重置
- 桌面端托盘驻留（Windows 托盘 / Linux StatusNotifierItem）
- Android 前台服务保活 + 系统通知
- 断线指数退避自动重连
- 暗色 / 亮色主题

## 技术栈

| 层 | 技术 |
|---|---|
| UI | Flet 0.82+ |
| 加密 | cryptography (X25519, HKDF, ChaCha20-Poly1305) |
| 传输 | WebSocket |
| 本地存储 | SQLite |
| 后端 | Cloudflare Worker + Durable Object + KV + SQLite |
| 通知 | pystray (Windows) / dbus-fast (Linux) / flet-android-notifications (Android) |

## 项目结构

```
├── main.py              # 主界面、好友/聊天/设置 UI、E2EE 流程控制
├── data_main.py         # WebSocket 连接、登录、好友/资料/消息协议封装
├── e2ee.py              # X25519 + HKDF + ChaCha20-Poly1305 加解密
├── notify_ext.py        # 系统通知、桌面托盘、Android 前台服务
├── pyproject.toml       # 依赖声明与构建配置
└── worker/              # Cloudflare Worker 后端
    ├── wrangler.toml
    └── src/index.js     # Durable Object 实现的消息中转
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

### 构建 Android APK

```bash
pip install flet-android-notifications
flet build apk
```

### 部署后端 Worker

```bash
cd worker
npm install
wrangler deploy
```

首次部署会在 Cloudflare 上创建 Durable Object 和 KV 绑定；之后修改 `wrangler.toml` 中 `[kv_namespaces]` 的 `id` 填入真实值即可。

部署完成后，客户端「设置 → 服务器」填入 Worker 的 WebSocket 地址（如 `wss://oleander-chat-x.example.workers.dev`）。

## 安全说明

- 每条消息用随机 salt + HKDF 派生一次性消息密钥，服务器无法读取内容
- 首次看到对方公钥时自动固定（TOFU），之后公钥变更会弹出安全号码提醒
- 私钥仅存本机 SQLite，导出/重置操作均有二次确认
- 当前为静态长期密钥方案，**没有前向保密**：私钥泄露 = 历史密文可被解密

## 许可证

[MIT](LICENSE)