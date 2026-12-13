"""123 网盘目录浏览（客户端目录选择器用）。

只做只读列目录：给 115 助手/影库的「选择 123 网盘目录」提供逐级浏览，
不生成直链、不代理取流、不推 115 离线。
"""
from __future__ import annotations

from typing import Any, Dict, List

from .pan115 import Pan115Error


async def browse_pan123_dir(pan_client: Any, parent_id: int) -> Dict[str, Any]:
    """列出 123 网盘某目录的直接子项（目录在前），供客户端目录选择器逐级浏览。"""
    try:
        items = await pan_client.list_files(str(int(parent_id or 0)))
    except Exception as error:
        raise Pan115Error(f"123 列目录失败：{error}") from error
    directories: List[Dict[str, Any]] = []
    files: List[Dict[str, Any]] = []
    for item in items:
        file_id = int(item.get("fileId") or 0)
        if not file_id:
            continue
        name = str(item.get("name") or "").strip()
        record = {"fileId": file_id, "name": name, "size": int(item.get("size") or 0)}
        if int(item.get("type") or 0) == 1:
            directories.append(record)
        else:
            files.append(record)
    directories.sort(key=lambda item: str(item["name"]).lower())
    files.sort(key=lambda item: str(item["name"]).lower())
    return {"ok": True, "parentId": int(parent_id or 0), "directories": directories, "files": files}
