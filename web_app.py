# -*- coding: utf-8 -*-
"""FastAPI single-page web backend for the NAS manga downloader."""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from core import scan_local_manga, scan_untracked_manga
from task_manager import BackgroundTaskManager

DOWNLOAD_ROOT = os.environ.get("DOWNLOAD_ROOT", "downloads")
STATIC_INDEX = Path(__file__).resolve().parent / "static" / "index.html"

app = FastAPI(title="NAS 漫画下载器")
manager = BackgroundTaskManager(download_root=DOWNLOAD_ROOT)


class DownloadRequest(BaseModel):
    input: str


class UpdateAllRequest(BaseModel):
    include_untracked: bool = True


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_INDEX)


@app.get("/health")
@app.get("/_stcore/health")
def health() -> dict:
    return {"status": "ok"}


@app.get("/api/state")
def get_state() -> dict:
    tracked = scan_local_manga(DOWNLOAD_ROOT)
    untracked = scan_untracked_manga(DOWNLOAD_ROOT)
    return {
        "tasks": manager.list_tasks(),
        "config": manager.get_live_config(),
        "local_stats": {
            "tracked": len(tracked),
            "untracked": len(untracked),
        },
    }


@app.post("/api/config")
def update_config(payload: dict) -> dict:
    return {"config": manager.update_live_config(payload)}


@app.post("/api/download")
def submit_download(req: DownloadRequest) -> dict:
    task_ids = manager.submit_smart(req.input)
    if not task_ids:
        raise HTTPException(status_code=400, detail="请输入有效的链接或 ID")
    return {"task_ids": task_ids}


@app.post("/api/update-all")
def submit_update_all(req: UpdateAllRequest) -> dict:
    task_ids = manager.submit_update_all(include_untracked=req.include_untracked)
    return {"task_ids": task_ids}


@app.post("/api/tasks/{task_id}/stop")
def stop_task(task_id: str) -> dict:
    manager.cancel_task(task_id)
    return {"ok": True}


@app.post("/api/tasks/{task_id}/retry")
def retry_task(task_id: str) -> dict:
    ok = manager.retry_task(task_id)
    if not ok:
        raise HTTPException(status_code=400, detail="无法重启该任务")
    return {"ok": True}


@app.post("/api/tasks/retry-interrupted")
def retry_interrupted() -> dict:
    count = manager.retry_all_interrupted()
    return {"count": count}


@app.post("/api/tasks/clear")
def clear_finished() -> dict:
    removed = manager.clear_finished()
    return {"removed": removed}
