# -*- coding: utf-8 -*-
"""Background task manager with JSON persistence, auto-resume, and live config."""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime
from urllib.parse import urljoin

from core import (
    ChapterResult,
    download_manga,
    resolve_manga_url_by_title,
    scan_local_manga,
    scan_untracked_manga,
)

DEFAULT_LIVE_CONFIG = {
    "c_threads": 2,
    "i_threads": 5,
    "save_cover": True,
    "incremental": True,
    "archive_fmt": "不打包",
    "base_site": "https://mxs12.cc",
}


@dataclass
class TaskRecord:
    task_id: str
    kind: str  # "single" | "batch" | "update" | "untracked"
    label: str
    status: str = "queued"  # queued | running | completed | partial | failed | cancelled | interrupted
    progress: float = 0.0
    detail: str = "等待执行..."
    logs: list[str] = field(default_factory=list)
    params: dict = field(default_factory=dict)
    created_at: str = field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    updated_at: str = field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))


class BackgroundTaskManager:
    """Thread-safe background task queue with persistence, auto-resume, and live config."""

    def __init__(self, download_root: str = "downloads") -> None:
        self._download_root = download_root
        self._history_path = os.path.join(download_root, ".task_history.json")
        self._config_path = os.path.join(download_root, ".live_config.json")
        self._lock = threading.Lock()
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="manga-bg")
        self._stop_events: dict[str, threading.Event] = {}
        self._live_config: dict = self._load_live_config()
        self._tasks: dict[str, TaskRecord] = self._load_history()
        self._auto_resume_tasks()

    def _load_live_config(self) -> dict:
        cfg = dict(DEFAULT_LIVE_CONFIG)
        if os.path.exists(self._config_path):
            try:
                with open(self._config_path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    cfg.update(loaded)
            except Exception:
                pass
        return cfg

    def get_live_config(self) -> dict:
        with self._lock:
            return dict(self._live_config)

    def update_live_config(self, updates: dict) -> dict:
        with self._lock:
            changed = False
            for k, v in updates.items():
                if k not in DEFAULT_LIVE_CONFIG:
                    continue
                if k == "c_threads":
                    v = max(1, min(5, int(v)))
                elif k == "i_threads":
                    v = max(1, min(10, int(v)))
                elif k in ("save_cover", "incremental"):
                    v = bool(v)
                elif k == "base_site":
                    v = str(v).strip().rstrip("/") or DEFAULT_LIVE_CONFIG["base_site"]
                elif k == "archive_fmt":
                    v = str(v) if str(v) in ("不打包", "CBZ", "ZIP") else "不打包"
                if self._live_config.get(k) != v:
                    self._live_config[k] = v
                    changed = True

            if changed:
                os.makedirs(os.path.dirname(self._config_path), exist_ok=True)
                tmp_path = f"{self._config_path}.part"
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(self._live_config, f, ensure_ascii=False, indent=2)
                os.replace(tmp_path, self._config_path)
            return dict(self._live_config)

    def _load_history(self) -> dict[str, TaskRecord]:
        if not os.path.exists(self._history_path):
            return {}
        try:
            with open(self._history_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            tasks: dict[str, TaskRecord] = {}
            for item in raw:
                item.setdefault("params", {})
                rec = TaskRecord(**item)
                if rec.status in ("queued", "running") and not rec.params:
                    rec.status = "interrupted"
                    rec.detail = "服务重启导致任务中断（旧版任务无参数，可点重启恢复）"
                tasks[rec.task_id] = rec
            return tasks
        except Exception:
            return {}

    def _save_history_locked(self) -> None:
        os.makedirs(os.path.dirname(self._history_path), exist_ok=True)
        tmp_path = f"{self._history_path}.part"
        ordered = list(self._tasks.values())[-50:]
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump([asdict(t) for t in ordered], f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, self._history_path)

    def _auto_resume_tasks(self) -> None:
        to_resume: list[tuple[str, str, dict, threading.Event]] = []
        with self._lock:
            for tid, rec in self._tasks.items():
                if rec.status in ("queued", "running") and rec.params:
                    rec.status = "queued"
                    rec.detail = "服务重启后自动恢复排队..."
                    rec.logs.append(f"🔄 [{datetime.now().strftime('%H:%M:%S')}] 检测到服务重启，自动恢复执行...")
                    rec.updated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    ev = threading.Event()
                    self._stop_events[tid] = ev
                    to_resume.append((tid, rec.kind, dict(rec.params), ev))
            if to_resume:
                self._save_history_locked()

        for tid, kind, params, ev in to_resume:
            self._dispatch_task(tid, kind, params, ev)

    def _dispatch_task(self, task_id: str, kind: str, params: dict, stop_event: threading.Event) -> None:
        if kind == "single":
            self._executor.submit(self._run_single, task_id, params["target_url"], stop_event)
        elif kind == "batch":
            self._executor.submit(
                self._run_batch,
                task_id,
                params["base_site"],
                params["start_id"],
                params["end_id"],
                params.get("next_id", params["start_id"]),
                stop_event,
            )
        elif kind == "update":
            self._executor.submit(
                self._run_update_check,
                task_id,
                params["manga_items"],
                params.get("next_idx", 0),
                stop_event,
            )
        elif kind == "untracked":
            self._executor.submit(
                self._run_untracked_update,
                task_id,
                params["untracked_items"],
                params.get("next_idx", 0),
                params["base_site"],
                stop_event,
            )

    def _update_task(
        self,
        task_id: str,
        *,
        status: str | None = None,
        progress: float | None = None,
        detail: str | None = None,
        log: str | None = None,
        param_updates: dict | None = None,
    ) -> None:
        with self._lock:
            rec = self._tasks.get(task_id)
            if not rec:
                return
            if status is not None:
                rec.status = status
            if progress is not None:
                rec.progress = max(0.0, min(1.0, progress))
            if detail is not None:
                rec.detail = detail
            if log is not None:
                rec.logs.append(log)
                if len(rec.logs) > 200:
                    rec.logs = rec.logs[-200:]
            if param_updates:
                rec.params.update(param_updates)
            rec.updated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self._save_history_locked()

    def submit_smart(self, raw_input: str) -> list[str]:
        """Parse URLs, numeric IDs, or ID ranges (e.g. 900-905) and enqueue tasks."""
        cfg = self.get_live_config()
        base_site = cfg["base_site"]
        tokens = [t.strip() for t in re.split(r"[\n,;]+", raw_input) if t.strip()]
        created_ids: list[str] = []

        for token in tokens:
            range_match = re.fullmatch(r"(\d+)\s*[-~]\s*(\d+)", token)
            if range_match:
                s_id = int(range_match.group(1))
                e_id = int(range_match.group(2))
                if s_id > e_id:
                    s_id, e_id = e_id, s_id
                created_ids.append(self.submit_batch(base_site, s_id, e_id))
            elif token.isdigit():
                url = urljoin(f"{base_site}/", f"book/{token}")
                created_ids.append(self.submit_single(url))
            else:
                if not token.startswith(("http://", "https://")):
                    token = f"https://{token}"
                created_ids.append(self.submit_single(token))
        return created_ids

    def submit_single(self, target_url: str) -> str:
        task_id = uuid.uuid4().hex[:8]
        stop_event = threading.Event()
        params = {"target_url": target_url}
        rec = TaskRecord(task_id=task_id, kind="single", label=f"单本: {target_url}", params=params)

        with self._lock:
            self._tasks[task_id] = rec
            self._stop_events[task_id] = stop_event
            self._save_history_locked()

        self._dispatch_task(task_id, "single", params, stop_event)
        return task_id

    def _run_single(self, task_id: str, target_url: str, stop_event: threading.Event) -> None:
        self._update_task(task_id, status="running", progress=0.0, detail="正在解析漫画目录...")
        try:
            def on_ch_done(done: int, total: int, res: ChapterResult) -> None:
                tag = "⏭️ 跳过" if res.skipped else ("✅" if res.is_success else "⚠️")
                self._update_task(
                    task_id,
                    progress=done / total if total else 1.0,
                    detail=f"章节进度: {done}/{total} ({tag} 第 {res.chapter_idx} 章)",
                )

            cfg = self.get_live_config()
            title, results, archive_path = download_manga(
                target_url=target_url,
                download_root=self._download_root,
                chapter_threads=cfg["c_threads"],
                img_threads=cfg["i_threads"],
                save_cover=cfg["save_cover"],
                incremental=cfg["incremental"],
                archive_fmt=cfg["archive_fmt"],
                stop_event=stop_event,
                on_chapter_done=on_ch_done,
                config_getter=self.get_live_config,
            )

            if stop_event.is_set():
                self._update_task(task_id, status="cancelled", detail=f"《{title}》已手动停止")
                return

            failed = [r for r in results if not r.is_success]
            skipped = sum(1 for r in results if r.skipped)
            extra = f" | 已打包: {os.path.basename(archive_path)}" if archive_path else ""

            if not failed:
                self._update_task(
                    task_id,
                    status="completed",
                    progress=1.0,
                    detail=f"《{title}》完成（共 {len(results)} 章，增量跳过 {skipped} 章）{extra}",
                )
            else:
                fail_logs = [
                    f"第 {r.chapter_idx} 章: {r.error or f'成功 {r.succeeded_images}/{r.total_images}'}"
                    for r in failed
                ]
                self._update_task(
                    task_id,
                    status="partial",
                    progress=1.0,
                    detail=f"《{title}》部分完成：{len(failed)}/{len(results)} 章异常{extra}",
                    log="; ".join(fail_logs[:10]),
                )
        except Exception as exc:
            self._update_task(task_id, status="failed", detail=f"失败: {exc}")

    def submit_batch(self, base_site: str, start_id: int, end_id: int) -> str:
        task_id = uuid.uuid4().hex[:8]
        stop_event = threading.Event()
        params = {"base_site": base_site, "start_id": start_id, "end_id": end_id, "next_id": start_id}
        rec = TaskRecord(task_id=task_id, kind="batch", label=f"批量: ID {start_id} ~ {end_id}", params=params)

        with self._lock:
            self._tasks[task_id] = rec
            self._stop_events[task_id] = stop_event
            self._save_history_locked()

        self._dispatch_task(task_id, "batch", params, stop_event)
        return task_id

    def _run_batch(
        self,
        task_id: str,
        base_site: str,
        start_id: int,
        end_id: int,
        resume_id: int,
        stop_event: threading.Event,
    ) -> None:
        self._update_task(task_id, status="running", detail="准备启动批量采集...")
        total_books = end_id - start_id + 1

        for b_id in range(max(start_id, resume_id), end_id + 1):
            idx = b_id - start_id
            if stop_event.is_set():
                self._update_task(task_id, status="cancelled", detail="批量任务已手动停止", log="⏹️ 任务中止")
                return

            book_url = urljoin(f"{base_site}/", f"book/{b_id}")
            self._update_task(
                task_id,
                progress=idx / total_books,
                detail=f"总体进度 {idx}/{total_books} | 正在处理 ID {b_id}",
                param_updates={"next_id": b_id},
            )

            try:
                cfg = self.get_live_config()
                title, results, archive_path = download_manga(
                    target_url=book_url,
                    download_root=self._download_root,
                    chapter_threads=cfg["c_threads"],
                    img_threads=cfg["i_threads"],
                    save_cover=cfg["save_cover"],
                    incremental=cfg["incremental"],
                    archive_fmt=cfg["archive_fmt"],
                    stop_event=stop_event,
                    config_getter=self.get_live_config,
                )
                failed = [r for r in results if not r.is_success]
                skipped = sum(1 for r in results if r.skipped)
                extra = f" | 打包: {os.path.basename(archive_path)}" if archive_path else ""
                if not failed:
                    msg = f"✅ ID {b_id} 《{title}》成功（{len(results)} 章，跳过 {skipped} 章）{extra}"
                else:
                    msg = f"⚠️ ID {b_id} 《{title}》部分完成（{len(failed)}/{len(results)} 章异常）{extra}"
                self._update_task(
                    task_id,
                    progress=(idx + 1) / total_books,
                    log=msg,
                    param_updates={"next_id": b_id + 1},
                )
            except ValueError as exc:
                self._update_task(
                    task_id,
                    progress=(idx + 1) / total_books,
                    log=f"⚠️ ID {b_id} 跳过: {exc}",
                    param_updates={"next_id": b_id + 1},
                )
            except Exception as exc:
                self._update_task(
                    task_id,
                    progress=(idx + 1) / total_books,
                    log=f"❌ ID {b_id} 出错: {exc}",
                    param_updates={"next_id": b_id + 1},
                )

            if idx < total_books - 1 and not stop_event.is_set():
                time.sleep(2)

        self._update_task(task_id, status="completed", progress=1.0, detail=f"批量任务完成（共 {total_books} 本）")

    def submit_update_all(self, include_untracked: bool = True) -> list[str]:
        created: list[str] = []
        tracked = scan_local_manga(self._download_root)
        if tracked:
            created.append(self.submit_update_check(tracked))

        if include_untracked:
            untracked = scan_untracked_manga(self._download_root)
            if untracked:
                base_site = self.get_live_config()["base_site"]
                created.append(self.submit_untracked_update(untracked, base_site))
        return created

    def submit_update_check(self, manga_items: list[dict]) -> str:
        task_id = uuid.uuid4().hex[:8]
        stop_event = threading.Event()
        params = {"manga_items": manga_items, "next_idx": 0}
        rec = TaskRecord(task_id=task_id, kind="update", label=f"追更检查: 共 {len(manga_items)} 本", params=params)

        with self._lock:
            self._tasks[task_id] = rec
            self._stop_events[task_id] = stop_event
            self._save_history_locked()

        self._dispatch_task(task_id, "update", params, stop_event)
        return task_id

    def _run_update_check(
        self,
        task_id: str,
        manga_items: list[dict],
        start_idx: int,
        stop_event: threading.Event,
    ) -> None:
        self._update_task(task_id, status="running", detail="开始扫描已下载漫画更新...")
        total_books = len(manga_items)
        updated_books = 0

        for idx in range(max(0, start_idx), total_books):
            item = manga_items[idx]
            if stop_event.is_set():
                self._update_task(task_id, status="cancelled", detail="追更任务已手动停止", log="⏹️ 任务中止")
                return

            title_hint = item.get("title", "未知漫画")
            book_url = item["url"]
            self._update_task(
                task_id,
                progress=idx / total_books if total_books else 1.0,
                detail=f"检查进度 {idx}/{total_books} | 正在检查《{title_hint}》",
                param_updates={"next_idx": idx},
            )

            try:
                cfg = self.get_live_config()
                title, results, archive_path = download_manga(
                    target_url=book_url,
                    download_root=self._download_root,
                    chapter_threads=cfg["c_threads"],
                    img_threads=cfg["i_threads"],
                    save_cover=cfg["save_cover"],
                    incremental=True,
                    archive_fmt=cfg["archive_fmt"],
                    stop_event=stop_event,
                    config_getter=self.get_live_config,
                )
                downloaded_now = sum(1 for r in results if not r.skipped and r.is_success)
                failed = [r for r in results if not r.is_success]
                skipped = sum(1 for r in results if r.skipped)

                if downloaded_now > 0:
                    updated_books += 1
                    extra = f" | 已重打包: {os.path.basename(archive_path)}" if archive_path else ""
                    msg = f"🆕 《{title}》新增/补下 {downloaded_now} 章（跳过 {skipped} 章）{extra}"
                elif failed:
                    msg = f"⚠️ 《{title}》有 {len(failed)} 章下载异常"
                else:
                    msg = f"✔️ 《{title}》已是最新（共 {skipped} 章）"

                self._update_task(
                    task_id,
                    progress=(idx + 1) / total_books,
                    log=msg,
                    param_updates={"next_idx": idx + 1},
                )
            except Exception as exc:
                self._update_task(
                    task_id,
                    progress=(idx + 1) / total_books,
                    log=f"❌ 《{title_hint}》检查失败: {exc}",
                    param_updates={"next_idx": idx + 1},
                )

            if idx < total_books - 1 and not stop_event.is_set():
                time.sleep(1.5)

        self._update_task(
            task_id,
            status="completed",
            progress=1.0,
            detail=f"追更检查完成（共检查 {total_books} 本，发现更新 {updated_books} 本）",
        )

    def submit_untracked_update(self, untracked_items: list[dict], base_site: str) -> str:
        task_id = uuid.uuid4().hex[:8]
        stop_event = threading.Event()
        params = {"untracked_items": untracked_items, "next_idx": 0, "base_site": base_site}
        rec = TaskRecord(
            task_id=task_id,
            kind="untracked",
            label=f"按书名搜索追更: 共 {len(untracked_items)} 本",
            params=params,
        )

        with self._lock:
            self._tasks[task_id] = rec
            self._stop_events[task_id] = stop_event
            self._save_history_locked()

        self._dispatch_task(task_id, "untracked", params, stop_event)
        return task_id

    def _run_untracked_update(
        self,
        task_id: str,
        untracked_items: list[dict],
        start_idx: int,
        base_site: str,
        stop_event: threading.Event,
    ) -> None:
        self._update_task(task_id, status="running", detail="开始按本地文件夹名搜索匹配...")
        total_books = len(untracked_items)
        matched_books = 0

        for idx in range(max(0, start_idx), total_books):
            item = untracked_items[idx]
            if stop_event.is_set():
                self._update_task(task_id, status="cancelled", detail="搜索追更任务已手动停止", log="⏹️ 任务中止")
                return

            folder_title = item["title"]
            self._update_task(
                task_id,
                progress=idx / total_books if total_books else 1.0,
                detail=f"搜索进度 {idx}/{total_books} | 正在搜索《{folder_title}》",
                param_updates={"next_idx": idx},
            )

            try:
                matched_url = resolve_manga_url_by_title(folder_title, base_site=base_site)
                if not matched_url:
                    self._update_task(
                        task_id,
                        progress=(idx + 1) / total_books,
                        log=f"⚠️ 《{folder_title}》未找到唯一匹配结果，请手动输入链接绑定一次",
                        param_updates={"next_idx": idx + 1},
                    )
                    continue

                matched_books += 1
                cfg = self.get_live_config()
                title, results, archive_path = download_manga(
                    target_url=matched_url,
                    download_root=self._download_root,
                    chapter_threads=cfg["c_threads"],
                    img_threads=cfg["i_threads"],
                    save_cover=cfg["save_cover"],
                    incremental=True,
                    archive_fmt=cfg["archive_fmt"],
                    stop_event=stop_event,
                    config_getter=self.get_live_config,
                )
                downloaded_now = sum(1 for r in results if not r.skipped and r.is_success)
                extra = f" | 已打包: {os.path.basename(archive_path)}" if archive_path else ""
                msg = f"✅ 《{title}》匹配成功 ({matched_url})，同步 {downloaded_now} 章{extra}"
                self._update_task(
                    task_id,
                    progress=(idx + 1) / total_books,
                    log=msg,
                    param_updates={"next_idx": idx + 1},
                )
            except Exception as exc:
                self._update_task(
                    task_id,
                    progress=(idx + 1) / total_books,
                    log=f"❌ 《{folder_title}》搜索/更新失败: {exc}",
                    param_updates={"next_idx": idx + 1},
                )

            if idx < total_books - 1 and not stop_event.is_set():
                time.sleep(2)

        self._update_task(
            task_id,
            status="completed",
            progress=1.0,
            detail=f"按书名搜索追更完成（共 {total_books} 本，成功匹配 {matched_books} 本）",
        )

    def _ensure_retry_params(self, rec: TaskRecord) -> dict | None:
        if rec.params:
            return dict(rec.params)
        if rec.kind == "single" and rec.label.startswith("单本: "):
            url = rec.label[len("单本: "):].strip()
            if url.startswith(("http://", "https://")):
                params = {"target_url": url}
                rec.params = params
                return dict(params)
        return None

    def retry_task(self, task_id: str) -> bool:
        with self._lock:
            rec = self._tasks.get(task_id)
            if not rec or rec.status in ("queued", "running"):
                return False
            params = self._ensure_retry_params(rec)
            if not params:
                return False
            rec.status = "queued"
            rec.detail = "已重新加入后台队列..."
            rec.logs.append(f"🔁 [{datetime.now().strftime('%H:%M:%S')}] 手动重启任务...")
            rec.updated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            ev = threading.Event()
            self._stop_events[task_id] = ev
            kind = rec.kind
            self._save_history_locked()

        self._dispatch_task(task_id, kind, params, ev)
        return True

    def retry_all_interrupted(self) -> int:
        to_retry: list[tuple[str, str, dict, threading.Event]] = []
        with self._lock:
            for tid, rec in self._tasks.items():
                if rec.status not in ("failed", "cancelled", "interrupted", "partial"):
                    continue
                params = self._ensure_retry_params(rec)
                if not params:
                    continue
                rec.status = "queued"
                rec.detail = "已重新加入后台队列..."
                rec.logs.append(f"🔁 [{datetime.now().strftime('%H:%M:%S')}] 批量重启中断/失败任务...")
                rec.updated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                ev = threading.Event()
                self._stop_events[tid] = ev
                to_retry.append((tid, rec.kind, params, ev))
            if to_retry:
                self._save_history_locked()

        for tid, kind, params, ev in to_retry:
            self._dispatch_task(tid, kind, params, ev)
        return len(to_retry)

    def cancel_task(self, task_id: str) -> None:
        with self._lock:
            ev = self._stop_events.get(task_id)
            if ev:
                ev.set()
            rec = self._tasks.get(task_id)
            if rec and rec.status == "queued":
                rec.status = "cancelled"
                rec.detail = "已取消排队"
                self._save_history_locked()

    def list_tasks(self) -> list[dict]:
        with self._lock:
            result = []
            for t in reversed(list(self._tasks.values())):
                d = asdict(t)
                d["can_retry"] = bool(t.params) or (t.kind == "single" and t.label.startswith("单本: http"))
                d.pop("params", None)
                result.append(d)
            return result

    def clear_finished(self) -> int:
        with self._lock:
            before = len(self._tasks)
            self._tasks = {
                tid: rec
                for tid, rec in self._tasks.items()
                if rec.status in ("queued", "running")
            }
            removed = before - len(self._tasks)
            self._save_history_locked()
            return removed
