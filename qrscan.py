"""二维码解码：给「扫码加好友」用。

后端按顺序尝试：OpenCV（QRCodeDetector）→ pyzbar。两个都是可选依赖，缺哪个就跳过；
都没有时 available() 为 False，界面会退回「粘贴名片」。输入是图片文件的字节（JPEG/PNG 等）。
"""
from __future__ import annotations

try:  # OpenCV：Flet 的移动端包源和桌面 PyPI 都有 opencv-python-headless
    import cv2
    import numpy as np
except Exception:  # pragma: no cover
    cv2 = np = None

try:  # 可选：pyzbar 需要系统 zbar 库
    from pyzbar import pyzbar as _pyzbar
except Exception:  # pragma: no cover
    _pyzbar = None


def available() -> bool:
    return cv2 is not None or _pyzbar is not None


def _variants(gray):
    """摄像头拍屏幕常见问题：偏小、反光、对比度低。依次试原图、放大、自适应阈值。"""
    yield gray
    h, w = gray.shape[:2]
    if max(h, w) < 1000:
        yield cv2.resize(gray, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    yield cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 7)
    yield cv2.bitwise_not(gray)  # 深色模式下白码黑底


def decode_qr(image_bytes: bytes) -> str | None:
    """解出第一个二维码的文本；没找到返回 None。永远不抛异常（摄像头帧里没码是常态）。"""
    if not image_bytes:
        return None
    try:
        if cv2 is not None:
            img = cv2.imdecode(np.frombuffer(image_bytes, np.uint8), cv2.IMREAD_GRAYSCALE)
            if img is not None:
                det = cv2.QRCodeDetector()
                for v in _variants(img):
                    text, _pts, _ = det.detectAndDecode(v)
                    if text:
                        return text
        if _pyzbar is not None:
            from PIL import Image
            import io
            im = Image.open(io.BytesIO(image_bytes)).convert("L")
            for r in _pyzbar.decode(im):
                if r.type == "QRCODE" and r.data:
                    return r.data.decode("utf-8", "replace")
    except Exception:
        return None
    return None
