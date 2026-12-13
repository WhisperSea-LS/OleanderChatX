"""Small, dependency-free translations for the OleanderChatX client."""

SUPPORTED_LANGUAGES = ("zh-CN", "zh-TW", "en")
DEFAULT_LANGUAGE = "zh-CN"

_TRANSLATIONS = {
    "zh-CN": {
        "language": "语言", "language_zh_cn": "简体中文", "language_zh_tw": "繁體中文", "language_en": "English",
        "appearance": "外观", "dark_mode": "深色模式", "notifications": "通知", "message_notifications": "消息通知", "notify_subtitle": "收到新消息时提醒",
        "connection": "连接", "server_address": "服务器地址", "security": "安全", "storage": "存储", "about": "关于",
        "settings": "设置", "chat": "聊天", "me": "我的", "choose_friend": "选择一个好友开始聊天", "logout": "退出登录",
        "authentication": "身份认证", "authentication_subtitle": "使用口令解锁服务器保存的加密私钥保险库；口令不会上传或保存在本机设置中。",
        "change_password": "修改加密口令", "web_account": "网页账号管理", "web_account_subtitle": "修改简介或在网页端管理账号",
        "delete_account": "注销账号", "delete_account_subtitle": "永久删除账号及服务器上的关联数据", "fingerprint": "我的公钥指纹",
        "not_ready": "未就绪", "export_key": "导出密钥", "export_key_subtitle": "分享 UID 与公开密钥，让对方通过名片添加你",
        "clear_cache": "清除缓存", "version": "版本", "clear_chat": "清空聊天记录",
        "register": "注册新账号", "login": "登录", "login_fields_required": "请填写服务器、账号和口令",
        "account": "账号", "passphrase": "口令", "repeat_passphrase": "再输入一次口令", "remember_login": "在本机安全保存口令并自动登录",
        "passphrase_help": "口令只用来在本机加密你的私钥，服务器不保存也无法重置，忘记后账号无法找回。",
        "have_account_login": "已有账号？去登录", "no_account_register": "没有账号？注册", "passphrase_mismatch": "两次输入的口令不一致",
    },
    "zh-TW": {
        "language": "語言", "language_zh_cn": "简体中文", "language_zh_tw": "繁體中文", "language_en": "English",
        "appearance": "外觀", "dark_mode": "深色模式", "notifications": "通知", "message_notifications": "訊息通知", "notify_subtitle": "收到新訊息時提醒",
        "connection": "連線", "server_address": "伺服器位址", "security": "安全性", "storage": "儲存空間", "about": "關於",
        "settings": "設定", "chat": "聊天", "me": "我的", "choose_friend": "選擇好友開始聊天", "logout": "登出",
        "authentication": "身分驗證", "authentication_subtitle": "使用密碼解鎖伺服器儲存的加密私鑰保險庫；密碼不會上傳或儲存在本機設定中。",
        "change_password": "修改加密密碼", "web_account": "網頁帳號管理", "web_account_subtitle": "修改簡介或在網頁端管理帳號",
        "delete_account": "註銷帳號", "delete_account_subtitle": "永久刪除帳號及伺服器上的關聯資料", "fingerprint": "我的公開金鑰指紋",
        "not_ready": "尚未就緒", "export_key": "匯出金鑰", "export_key_subtitle": "分享 UID 與公開金鑰，讓對方透過名片新增你",
        "clear_cache": "清除快取", "version": "版本", "clear_chat": "清除聊天記錄",
        "register": "註冊新帳號", "login": "登入", "login_fields_required": "請填寫伺服器、帳號和密碼",
        "account": "帳號", "passphrase": "密碼", "repeat_passphrase": "再次輸入密碼", "remember_login": "在本機安全儲存密碼並自動登入",
        "passphrase_help": "密碼僅用於在本機加密你的私鑰，伺服器不會儲存也無法重設，忘記後帳號將無法找回。",
        "have_account_login": "已有帳號？前往登入", "no_account_register": "沒有帳號？註冊", "passphrase_mismatch": "兩次輸入的密碼不一致",
    },
    "en": {
        "language": "Language", "language_zh_cn": "Simplified Chinese", "language_zh_tw": "Traditional Chinese", "language_en": "English",
        "appearance": "Appearance", "dark_mode": "Dark mode", "notifications": "Notifications", "message_notifications": "Message notifications", "notify_subtitle": "Notify when a new message arrives",
        "connection": "Connection", "server_address": "Server address", "security": "Security", "storage": "Storage", "about": "About",
        "settings": "Settings", "chat": "Chats", "me": "Profile", "choose_friend": "Select a friend to start chatting", "logout": "Log out",
        "authentication": "Authentication", "authentication_subtitle": "Unlock the encrypted private key vault on the server with your passphrase. It is never uploaded or saved in local settings.",
        "change_password": "Change encryption passphrase", "web_account": "Web account management", "web_account_subtitle": "Edit your bio or manage your account on the web",
        "delete_account": "Delete account", "delete_account_subtitle": "Permanently delete the account and associated server data", "fingerprint": "My public key fingerprint",
        "not_ready": "Not ready", "export_key": "Export key", "export_key_subtitle": "Share your UID and public key so others can add you with your contact card",
        "clear_cache": "Clear cache", "version": "Version", "clear_chat": "Clear chat history",
        "register": "Create account", "login": "Log in", "login_fields_required": "Enter the server, account, and passphrase",
        "account": "Account", "passphrase": "Passphrase", "repeat_passphrase": "Enter passphrase again", "remember_login": "Securely save passphrase on this device and log in automatically",
        "passphrase_help": "Your passphrase encrypts your private key on this device. The server cannot reset it; the account cannot be recovered if it is lost.",
        "have_account_login": "Already have an account? Log in", "no_account_register": "No account? Create one", "passphrase_mismatch": "The passphrases do not match",
    },
}


def normalize_language(language: str | None) -> str:
    value = str(language or "").strip().replace("_", "-").lower()
    aliases = {"zh": "zh-CN", "zh-cn": "zh-CN", "zh-hans": "zh-CN", "zh-tw": "zh-TW", "zh-hant": "zh-TW", "en": "en", "en-us": "en", "en-gb": "en"}
    return aliases.get(value, DEFAULT_LANGUAGE)


def translate(key: str, language: str | None = None) -> str:
    lang = normalize_language(language)
    return _TRANSLATIONS.get(lang, {}).get(key, _TRANSLATIONS[DEFAULT_LANGUAGE].get(key, key))
