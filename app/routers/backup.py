# -*- coding: utf-8 -*-
"""全量备份 / 一键恢复 / 异地备份接口（逻辑在 app/backup_job.py）。"""
from __future__ import annotations

import io
import json
import zipfile
from datetime import datetime
from typing import Any, Dict

from fastapi import APIRouter, Body, File, HTTPException, UploadFile
from fastapi.responses import FileResponse

from .. import backup_job
from ..cron import CronError, upcoming

router = APIRouter()


@router.get("/backup")
def backup_overview() -> Dict[str, Any]:
    out = backup_job.list_backups()
    out["job"] = backup_job.state()
    return out


@router.get("/backup/state")
def backup_state() -> Dict[str, Any]:
    return backup_job.state()


@router.post("/backup/start")
def backup_start(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    ids = payload.get("destination_ids")
    if ids is not None and not isinstance(ids, list):
        raise HTTPException(400, "destination_ids 必须是列表")
    inc = payload.get("include_secrets")
    if inc is not None and not isinstance(inc, bool):
        raise HTTPException(400, "include_secrets 必须是布尔值")
    return backup_job.start(trigger="manual", destination_ids=ids, include_secrets=inc)


@router.post("/backup/cancel")
def backup_cancel() -> Dict[str, Any]:
    return backup_job.cancel()


@router.get("/backup/schedule/preview")
def backup_schedule_preview(expr: str = "", count: int = 3) -> Dict[str, Any]:
    try:
        times = upcoming(expr or "0 3 * * *", count)
    except CronError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "upcoming": [t.strftime("%Y-%m-%d %H:%M") for t in times]}


@router.post("/backup/destinations/test")
def backup_destination_test(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    if not isinstance(payload, dict) or not payload:
        raise HTTPException(400, "缺少目标配置")
    return backup_job.test_destination(payload)


@router.get("/backup/download/{name}")
def backup_download(name: str) -> FileResponse:
    try:
        path = backup_job._resolve_backup(name)
    except ValueError as e:
        raise HTTPException(404, str(e))
    return FileResponse(str(path), filename=name, media_type="application/zip")


@router.delete("/backup/{name}")
def backup_delete(name: str) -> Dict[str, Any]:
    try:
        path = backup_job._resolve_backup(name)
    except ValueError as e:
        raise HTTPException(404, str(e))
    try:
        path.unlink()
    except OSError as e:
        raise HTTPException(400, "删除失败：%s" % e)
    return {"ok": True, "deleted": name}


@router.post("/backup/inspect")
def backup_inspect(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    name = str(payload.get("name") or "")
    try:
        return backup_job.inspect(name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        raise HTTPException(400, str(e))


@router.post("/backup/import")
async def backup_import(file: UploadFile = File(...)) -> Dict[str, Any]:
    """上传外部备份包：验明格式后落到本地备份仓，返回预检摘要待用户确认恢复。"""
    backup_job.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    name = "avm-backup-%s-import.zip" % stamp
    path = backup_job.BACKUP_DIR / name
    try:
        data = await file.read()
        if len(data) > 2 * 1024 * 1024 * 1024:
            raise HTTPException(400, "备份包超过 2GB，请放到本地目录后直接恢复")
        with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
            if "manifest.json" not in zf.namelist():
                raise HTTPException(400, "不是片匣备份包（缺少 manifest.json）")
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            if manifest.get("format") != backup_job.FORMAT:
                raise HTTPException(400, "备份包格式不匹配")
        path.write_bytes(data)
    except zipfile.BadZipFile:
        raise HTTPException(400, "上传的文件不是有效的 zip")
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(400, "备份包 manifest 损坏")
    try:
        info = backup_job.inspect(name)
    except ValueError as e:
        try:
            path.unlink()
        except OSError:
            pass
        raise HTTPException(400, str(e))
    return info


@router.post("/backup/restore")
def backup_restore(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    name = str(payload.get("name") or "")
    token = str(payload.get("confirm_token") or "")
    scope = str(payload.get("scope") or "all")
    try:
        return backup_job.restore(name, token, scope=scope)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        raise HTTPException(409, str(e))
