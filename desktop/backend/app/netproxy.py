"""115/123 网盘流量代理与网络错误文案。

部署在境外 VPS 时，115/123 的 WAF 可能把出口 IP 黑洞（TCP 连接超时，
2026-12-21 实测 webapi.115.com / proapi.115.com / open-api.123pan.com
同时不可达）。设置环境变量 CLOUD123_PAN_PROXY（如 http://127.0.0.1:7890
或 socks5://127.0.0.1:7890）后，所有网盘相关 httpx 客户端改走该代理；
TMDB/Telegram 等其它流量不受影响。未设置时保持直连，行为与旧版一致。
"""

from __future__ import annotations

import os
from typing import Any, Dict, Optional

PAN_PROXY_ENV = "CLOUD123_PAN_PROXY"


def pan_proxy_url() -> Optional[str]:
    value = str(os.environ.get(PAN_PROXY_ENV) or "").strip()
    return value or None


def pan_proxy_kwargs() -> Dict[str, Any]:
    """给 httpx.AsyncClient 的代理参数；未配置代理时为空 dict。"""
    url = pan_proxy_url()
    return {"proxy": url} if url else {}


# httpx 网络异常的 str() 经常为空（ConnectTimeout 等），直接拼进日志就是
# 「任务失败：账号：」后面一片空白，排查时看不出原因。统一在这里补文案。
_ERROR_LABELS = {
    "ConnectTimeout": "连接超时",
    "ReadTimeout": "读取超时",
    "WriteTimeout": "发送超时",
    "PoolTimeout": "连接池等待超时",
    "TimeoutException": "请求超时",
    "ConnectError": "连接失败",
    "ReadError": "读取失败",
    "WriteError": "发送失败",
    "CloseError": "连接关闭失败",
    "NetworkError": "网络错误",
    "RemoteProtocolError": "对方断开连接",
    "LocalProtocolError": "本地协议错误",
    "ProxyError": "代理连接失败",
    "UnsupportedProtocol": "不支持的协议",
    "TimeoutError": "请求超时",
    "ConnectionError": "连接失败",
    "ConnectionResetError": "连接被重置",
    "ConnectionRefusedError": "连接被拒绝",
    "CancelledError": "任务已取消",
}


def format_error(error: BaseException) -> str:
    """把异常格式化成大白话：有文案用文案，空文案补类型说明。"""
    message = str(error).strip()
    if message:
        return message
    name = type(error).__name__
    label = _ERROR_LABELS.get(name)
    return f"{label}（{name}）" if label else name
