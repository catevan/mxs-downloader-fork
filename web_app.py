# -*- coding: utf-8 -*-
import json
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime
from urllib.parse import urljoin

import streamlit as st

from core import (
    ChapterResult,
    download_manga,
    resolve_manga_url_by_title,
    scan_local_manga,
    scan_untracked_manga,
)

# --- 基础配置 ---
st.set_page_config(
    page_title="NAS 漫画批量下载助手",
    page_icon="📚",
    layout="wide",
    initial_sidebar_state="auto",
)

# --- 手机 / 平板浏览器响应式样式优化 ---
st.markdown(
    """
    <style>
    /* 防止 iOS Safari 点击输入框时自动放大页面 */
    input, textarea, select {
        font-size: 16px !important;
    }

    /* 触控友好的按钮与表单最小高度 */
    .stButton > button {
        min-height: 44px;
        border-radius: 8px;
    }

    /* 标签页在窄屏支持横向平滑滑动，避免折行挤压 */
    .stTabs [data-baseweb="tab-list"] {
        overflow-x: auto;
        flex-wrap: nowrap;
        -webkit-overflow-scrolling: touch;
        scrollbar-width: none;
    }
    .stTabs [data-baseweb="tab-list"]::-webkit-scrollbar {
        display: none;
    }
    .stTabs [data-baseweb="tab"] {
        white-space: nowrap;
        flex-shrink: 0;
        padding: 0.5rem 0.9rem;
    }

    /* 平板及手机端紧凑布局 */
    @media (max-width: 768px) {
        .block-container {
            padding: 1rem 0.75rem 2.5rem !important;
        }
        h1 {
            font-size: 1.45rem !important;
            line-height: 1.3 !important;
        }
        h2, h3 {
            font-size: 1.15rem !important;
        }
        .stButton > button {
            width: 100%;
        }
    }
    </style>
    """,
    unsafe_allow_html=True,
)

DOWNLOAD_ROOT = "downloads"
TASK_HISTORY_FILE = os.path.join(DOWNLOAD_ROOT, ".task_history.json")
LIVE_CONFIG_FILE = os.path.join(DOWNLOAD_ROOT, ".live_config.json")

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
    """进程级后台任务调度器，支持断点持久化、重启自动恢复与浏览器刷新重连。"""

    def __init__(self, history_path: str, config_path: str) -> None:
        self._history_path = history_path
        self._config_path = config_path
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

    def update_live_config(self, **kwargs) -> None:
        with self._lock:
            changed = False
            for k, v in kwargs.items():
                if k in DEFAULT_LIVE_CONFIG and self._live_config.get(k) != v:
                    self._live_config[k] = v
                    changed = True
            if changed:
                os.makedirs(os.path.dirname(self._config_path), exist_ok=True)
                tmp_path = f"{self._config_path}.part"
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(self._live_config, f, ensure_ascii=False, indent=2)
                os.replace(tmp_path, self._config_path)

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
                    rec.detail = "服务重启导致任务中断（缺少参数，无法自动恢复）"
                tasks[rec.task_id] = rec
            return tasks
        except Exception:
            return {}

    def _auto_resume_tasks(self) -> None:
        to_resume: list[tuple[str, TaskRecord, threading.Event]] = []
        with self._lock:
            for tid, rec in self._tasks.items():
                if rec.status in ("queued", "running") and rec.params:
                    rec.status = "queued"
                    rec.detail = "服务重启后自动恢复排队..."
                    rec.logs.append(f"🔄 [{datetime.now().strftime('%H:%M:%S')}] 检测到服务重启，自动恢复执行...")
                    rec.updated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    ev = threading.Event()
                    self._stop_events[tid] = ev
                    to_resume.append((tid, rec, ev))
            if to_resume:
                self._save_history_locked()

        for tid, rec, ev in to_resume:
            self._dispatch_task(tid, rec.kind, dict(rec.params), ev)

    def _dispatch_task(self, task_id: str, kind: str, params: dict, stop_event: threading.Event) -> None:
        if kind == "single":
            self._executor.submit(
                self._run_single,
                task_id,
                params["target_url"],
                params["c_threads"],
                params["i_threads"],
                params["save_cover"],
                params["archive_fmt"],
                params.get("incremental", True),
                stop_event,
            )
        elif kind == "batch":
            self._executor.submit(
                self._run_batch,
                task_id,
                params["base_site"],
                params["start_id"],
                params["end_id"],
                params.get("next_id", params["start_id"]),
                params["c_threads"],
                params["i_threads"],
                params["save_cover"],
                params["archive_fmt"],
                params.get("incremental", True),
                stop_event,
            )
        elif kind == "update":
            self._executor.submit(
                self._run_update_check,
                task_id,
                params["manga_items"],
                params.get("next_idx", 0),
                params["c_threads"],
                params["i_threads"],
                params["save_cover"],
                params["archive_fmt"],
                stop_event,
            )
        elif kind == "untracked":
            self._executor.submit(
                self._run_untracked_update,
                task_id,
                params["untracked_items"],
                params.get("next_idx", 0),
                params["base_site"],
                params["c_threads"],
                params["i_threads"],
                params["save_cover"],
                params["archive_fmt"],
                stop_event,
            )

    def _save_history_locked(self) -> None:
        os.makedirs(os.path.dirname(self._history_path), exist_ok=True)
        tmp_path = f"{self._history_path}.part"
        # 仅保留最近 50 条任务记录
        ordered = list(self._tasks.values())[-50:]
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump([asdict(t) for t in ordered], f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, self._history_path)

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

    def submit_single(
        self,
        target_url: str,
        c_threads: int,
        i_threads: int,
        save_cover: bool,
        archive_fmt: str,
        incremental: bool,
    ) -> str:
        task_id = uuid.uuid4().hex[:8]
        stop_event = threading.Event()
        params = {
            "target_url": target_url,
            "c_threads": c_threads,
            "i_threads": i_threads,
            "save_cover": save_cover,
            "archive_fmt": archive_fmt,
            "incremental": incremental,
        }
        rec = TaskRecord(task_id=task_id, kind="single", label=f"单本: {target_url}", params=params)

        with self._lock:
            self._tasks[task_id] = rec
            self._stop_events[task_id] = stop_event
            self._save_history_locked()

        self._dispatch_task(task_id, "single", params, stop_event)
        return task_id

    def _run_single(
        self,
        task_id: str,
        target_url: str,
        c_threads: int,
        i_threads: int,
        save_cover: bool,
        archive_fmt: str,
        incremental: bool,
        stop_event: threading.Event,
    ) -> None:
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
                download_root=DOWNLOAD_ROOT,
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

    def submit_batch(
        self,
        base_site: str,
        start_id: int,
        end_id: int,
        c_threads: int,
        i_threads: int,
        save_cover: bool,
        archive_fmt: str,
        incremental: bool,
    ) -> str:
        task_id = uuid.uuid4().hex[:8]
        stop_event = threading.Event()
        params = {
            "base_site": base_site,
            "start_id": start_id,
            "end_id": end_id,
            "next_id": start_id,
            "c_threads": c_threads,
            "i_threads": i_threads,
            "save_cover": save_cover,
            "archive_fmt": archive_fmt,
            "incremental": incremental,
        }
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
        c_threads: int,
        i_threads: int,
        save_cover: bool,
        archive_fmt: str,
        incremental: bool,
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
                    download_root=DOWNLOAD_ROOT,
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

    def submit_update_check(
        self,
        manga_items: list[dict],
        c_threads: int,
        i_threads: int,
        save_cover: bool,
        archive_fmt: str,
    ) -> str:
        task_id = uuid.uuid4().hex[:8]
        stop_event = threading.Event()
        params = {
            "manga_items": manga_items,
            "next_idx": 0,
            "c_threads": c_threads,
            "i_threads": i_threads,
            "save_cover": save_cover,
            "archive_fmt": archive_fmt,
        }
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
        c_threads: int,
        i_threads: int,
        save_cover: bool,
        archive_fmt: str,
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
                    download_root=DOWNLOAD_ROOT,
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

    def submit_untracked_update(
        self,
        untracked_items: list[dict],
        base_site: str,
        c_threads: int,
        i_threads: int,
        save_cover: bool,
        archive_fmt: str,
    ) -> str:
        task_id = uuid.uuid4().hex[:8]
        stop_event = threading.Event()
        params = {
            "untracked_items": untracked_items,
            "next_idx": 0,
            "base_site": base_site,
            "c_threads": c_threads,
            "i_threads": i_threads,
            "save_cover": save_cover,
            "archive_fmt": archive_fmt,
        }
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
        c_threads: int,
        i_threads: int,
        save_cover: bool,
        archive_fmt: str,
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
                        log=f"⚠️ 《{folder_title}》未找到唯一匹配结果，请用单本下载手动绑定一次",
                        param_updates={"next_idx": idx + 1},
                    )
                    continue

                matched_books += 1
                cfg = self.get_live_config()
                title, results, archive_path = download_manga(
                    target_url=matched_url,
                    download_root=DOWNLOAD_ROOT,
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
                params = dict(self._live_config)
                params["target_url"] = url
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

    def list_tasks(self) -> list[TaskRecord]:
        with self._lock:
            return [
                TaskRecord(**{**asdict(t), "logs": list(t.logs)})
                for t in reversed(list(self._tasks.values()))
            ]

    def clear_finished(self) -> None:
        with self._lock:
            self._tasks = {
                tid: rec
                for tid, rec in self._tasks.items()
                if rec.status in ("queued", "running")
            }
            self._save_history_locked()


@st.cache_resource
def get_task_manager() -> BackgroundTaskManager:
    return BackgroundTaskManager(TASK_HISTORY_FILE, LIVE_CONFIG_FILE)


manager = get_task_manager()
live_cfg = manager.get_live_config()

# --- UI 界面 ---
st.title("📚 NAS 漫画全自动采集系统")

st.sidebar.header("并发与输出设置")
st.sidebar.caption("💡 调整后实时生效，运行中及排队任务会自动应用新设置")
c_threads = st.sidebar.slider("同时下载章节数", 1, 5, int(live_cfg["c_threads"]))
i_threads = st.sidebar.slider("每章并发图片数", 1, 10, int(live_cfg["i_threads"]))
save_cover = st.sidebar.checkbox("同时下载封面", value=bool(live_cfg["save_cover"]))
incremental = st.sidebar.checkbox("启用增量更新（跳过已完成章节）", value=bool(live_cfg["incremental"]))
fmt_options = ["不打包", "CBZ", "ZIP"]
fmt_idx = fmt_options.index(live_cfg["archive_fmt"]) if live_cfg["archive_fmt"] in fmt_options else 0
archive_fmt = st.sidebar.selectbox("完成后打包格式", fmt_options, index=fmt_idx)
base_site = st.sidebar.text_input("批量模式站点前缀", value=str(live_cfg["base_site"])).rstrip("/")
auto_refresh = st.sidebar.checkbox("运行中自动刷新进度（每 2 秒）", value=True)

manager.update_live_config(
    c_threads=c_threads,
    i_threads=i_threads,
    save_cover=save_cover,
    incremental=incremental,
    archive_fmt=archive_fmt,
    base_site=base_site,
)

tab1, tab2, tab3 = st.tabs(["🎯 单本下载", "📦 批量全自动采集", "🔄 追更检查"])

# --- 模式1：单本下载 ---
with tab1:
    url_input = st.text_input("输入漫画目录页链接或 ID", placeholder="https://mxs12.cc/book/900 或直接输入 900")
    if st.button("加入后台队列", type="primary"):
        raw_input = url_input.strip()
        if not raw_input:
            st.warning("请输入有效的漫画目录页链接或 ID")
        else:
            target_url = urljoin(f"{base_site}/", f"book/{raw_input}") if raw_input.isdigit() else raw_input
            tid = manager.submit_single(
                target_url, c_threads, i_threads, save_cover, archive_fmt, incremental
            )
            st.success(f"已提交后台任务 `{tid}`（`{target_url}`），即使刷新或关闭页面也会继续在服务端运行。")

# --- 模式2：批量采集 ---
with tab2:
    st.warning("提醒：批量下载会产生大量请求，请确保 NAS 空间充足，建议章节并发不要超过 2。")
    col1, col2 = st.columns(2)
    with col1:
        start_id = st.number_input("起始 ID (book/xxx)", value=900, min_value=1)
    with col2:
        end_id = st.number_input("结束 ID", value=905, min_value=1)

    if st.button("提交批量采集任务", type="primary"):
        if start_id > end_id:
            st.error("起始 ID 必须小于或等于结束 ID")
        else:
            tid = manager.submit_batch(
                base_site,
                int(start_id),
                int(end_id),
                c_threads,
                i_threads,
                save_cover,
                archive_fmt,
                incremental,
            )
            st.success(f"已提交批量后台任务 `{tid}`。")

# --- 模式3：追更检查 ---
with tab3:
    local_manga = scan_local_manga(DOWNLOAD_ROOT)
    untracked_manga = scan_untracked_manga(DOWNLOAD_ROOT)

    st.subheader("1️⃣ 已追踪漫画（含元数据）")
    if not local_manga:
        st.info("暂未扫描到带 `.mxs_meta.json` 的已下载漫画。")
    else:
        st.write(f"共扫描到 **{len(local_manga)}** 本已绑定原链接的本地漫画：")
        selected_titles = st.multiselect(
            "选择要检查更新的漫画（默认全选）",
            options=[m["title"] for m in local_manga],
            default=[m["title"] for m in local_manga],
        )
        selected_items = [m for m in local_manga if m["title"] in selected_titles]

        if st.button("🚀 一键检查更新并增量下载", type="primary", disabled=not selected_items):
            tid = manager.submit_update_check(
                selected_items, c_threads, i_threads, save_cover, archive_fmt
            )
            st.success(f"已提交追更后台任务 `{tid}`（共 {len(selected_items)} 本）。")

        with st.expander("查看本地已追踪漫画列表", expanded=False):
            for m in local_manga:
                st.write(f"- **《{m['title']}》** — 已缓存 {m['completed_count']} 章 (`{m['url']}`)")

    st.divider()
    st.subheader("2️⃣ 旧版无元数据文件夹（按文件夹名搜索匹配）")
    if not untracked_manga:
        st.success("当前没有未绑定链接的本地漫画文件夹。")
    else:
        st.write(f"发现 **{len(untracked_manga)}** 个未绑定原链接的本地文件夹，将通过 `{base_site}/search?keyword=...` 自动匹配：")
        selected_untracked_titles = st.multiselect(
            "选择要搜索匹配的文件夹",
            options=[m["title"] for m in untracked_manga],
            default=[m["title"] for m in untracked_manga],
        )
        selected_untracked = [m for m in untracked_manga if m["title"] in selected_untracked_titles]

        if st.button("🔍 按文件夹名搜索并自动追更", disabled=not selected_untracked):
            tid = manager.submit_untracked_update(
                selected_untracked, base_site, c_threads, i_threads, save_cover, archive_fmt
            )
            st.success(f"已提交搜索追更任务 `{tid}`（共 {len(selected_untracked)} 本），匹配成功后会自动生成 `.mxs_meta.json`。")

# --- 后台任务监控面板 ---
st.divider()
head_col1, head_col2, head_col3, head_col4 = st.columns([3, 1, 1, 1])
head_col1.subheader("📋 后台任务队列与持久化记录")
head_col2.button("🔄 手动刷新", key="manual_refresh_btn")
head_col3.button("🔁 重启中断", key="retry_all_btn", on_click=manager.retry_all_interrupted)
head_col4.button("🧹 清理已结束", key="clear_finished_btn", on_click=manager.clear_finished)


@st.fragment(run_every=2 if auto_refresh else None)
def render_task_monitor() -> None:
    tasks = manager.list_tasks()
    if not tasks:
        st.info("暂无后台任务记录。")
        return

    STATUS_BADGE = {
        "queued": "🕒 排队中",
        "running": "🚀 运行中",
        "completed": "✅ 已完成",
        "partial": "⚠️ 部分完成",
        "failed": "❌ 失败",
        "cancelled": "⏹️ 已停止",
        "interrupted": "🔌 服务重启中断",
    }
    for t in tasks:
        badge = STATUS_BADGE.get(t.status, t.status)
        with st.container(border=True):
            c1, c2 = st.columns([5, 1])
            c1.markdown(f"**{badge}** | `{t.task_id}` | {t.label}")
            c1.caption(f"{t.detail}（更新于 {t.updated_at}）")
            can_retry = bool(t.params) or (t.kind == "single" and t.label.startswith("单本: http"))
            if t.status in ("queued", "running"):
                c2.button(
                    "⏹️ 停止",
                    key=f"stop_{t.task_id}",
                    on_click=manager.cancel_task,
                    args=(t.task_id,),
                )
            elif can_retry:
                c2.button(
                    "🔁 重启",
                    key=f"retry_{t.task_id}",
                    on_click=manager.retry_task,
                    args=(t.task_id,),
                )
            st.progress(t.progress)
            if t.logs:
                with st.expander(f"查看执行日志（最近 {len(t.logs)} 条）", expanded=(t.status == "running")):
                    st.text("\n".join(t.logs[-30:]))


render_task_monitor()
