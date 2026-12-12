"""上传校验：大小、扩展名白名单与魔数（防扩展名伪装）。

从 main.py 下沉：这是被 companies/analyze 两个路由共用的 IO 边界逻辑，
与应用装配无关。
"""
from __future__ import annotations

import os

from fastapi import HTTPException, Request, UploadFile

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
ALLOWED_UPLOAD_EXT = {".csv", ".json", ".xlsx"}


async def validate_upload(file: UploadFile, request: Request) -> bytes:
    # 1) 先按 Content-Length 拦（nginx 已放行 100m，此处收口 10MB）
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="file too large (max 10MB)")
    name = (file.filename or "").lower()
    ext = os.path.splitext(name)[1]
    if ext not in ALLOWED_UPLOAD_EXT:
        raise HTTPException(
            status_code=400,
            detail=f"unsupported file type: {ext or 'none'} (allowed: .csv/.json/.xlsx)",
        )
    content = await file.read()
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="file too large (max 10MB)")
    # 2) 魔数/首字节校验，防扩展名伪装
    if ext == ".xlsx" and content[:4] != b"PK\x03\x04":
        raise HTTPException(status_code=400, detail="invalid xlsx file (bad magic)")
    if ext == ".json" and content.lstrip()[:1] not in (b"{", b"["):
        raise HTTPException(status_code=400, detail="invalid json file")
    if ext == ".csv":
        head = content[:4]
        if head in (b"MZ\x90\x00", b"PK\x03\x04", b"\x7fELF"):
            raise HTTPException(status_code=400, detail="invalid csv file (binary detected)")
    return content
