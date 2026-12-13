"""
API 客户端
==========
底层请求封装：签名注入、请求发送、响应解析
"""
import base64
import json
import os
import time

import requests

from .sign import build_sign, DEVICE_FINGERPRINT

BASE_URL = "https://sport.ustc.edu.cn/api"

# 请求超时（连接 10s / 读取 30s）。
# requests 默认无超时会无限等待，场馆 API 偶发卡顿时后台线程永久阻塞，
# 导致进程退出时挂死。设一个宽松上限即可避免。
_REQUEST_TIMEOUT = (10, 30)

HEADERS_BASE = {
    "Platform": "MiniProgram",
    "DeviceFingerprint": DEVICE_FINGERPRINT,
    "Wx-Env": "",
}


class USTCSportClient:
    """核心 API 客户端"""

    def __init__(self, token: str = "", open_id: str = ""):
        self.token = token
        self.open_id = open_id
        self._session = requests.Session()
        # 只给 sport API 的 session 设代理。
        # 不设全局 HTTPS_PROXY，避免飞书/CAS/AI 流量被一起绕走。
        proxy = os.getenv("SPORT_PROXY_URL", "").strip()
        if proxy:
            self._session.proxies = {"http": proxy, "https": proxy}

    # ── 请求构建 ──────────────────────────────────────

    def _headers(self) -> dict:
        return {
            **HEADERS_BASE,
            "Authorization": f"Bearer {self.token}",
            "content-type": "application/json",
        }

    def _sign_params(self, data: dict) -> dict:
        ts = int(time.time() * 1000)
        params = {**data, "open_id": self.open_id,
                  "version": "1.0.0", "timestamp": ts}
        params["sign"] = build_sign(params)
        return params

    def _parse_response(self, resp: requests.Response) -> dict:
        text = resp.text
        if not text or "honeypot" in text.lower():
            return {"code": 403, "message": "蜜罐 Blocked",
                    "_raw": text[:100] if text else "(empty)"}
        try:
            return resp.json()
        except json.JSONDecodeError:
            return {"code": resp.status_code, "message": text[:200]}

    # ── HTTP 方法 ────────────────────────────────────

    def get(self, path: str, data: dict = None) -> dict:
        """GET: 签名参数通过 URL query 传递"""
        params = self._sign_params(data or {})
        resp = self._session.get(f"{BASE_URL}{path}", headers=self._headers(), params=params, timeout=_REQUEST_TIMEOUT)
        return self._parse_response(resp)

    def post(self, path: str, data: dict = None) -> dict:
        """POST: 参数签名后 base64 编码放 body"""
        params = self._sign_params(data or {})
        body = base64.b64encode(
            json.dumps({"all_params": params}, ensure_ascii=False,
                       separators=(",", ":")).encode()
        ).decode()
        resp = self._session.post(f"{BASE_URL}{path}", data=body, headers=self._headers(), timeout=_REQUEST_TIMEOUT)
        return self._parse_response(resp)

    def request(self, method: str, path: str, data: dict = None) -> dict:
        """通用请求（PUT/DELETE 等非 POST/GET 方法）"""
        params = self._sign_params(data or {})
        url = f"{BASE_URL}{path}"
        resp = self._session.request(method, url, headers=self._headers(), params=params, timeout=_REQUEST_TIMEOUT)
        return self._parse_response(resp)
