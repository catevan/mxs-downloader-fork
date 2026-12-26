# -*- coding: utf-8 -*-
"""Shared core logic for fetching, downloading, incremental tracking, and packaging manga."""

from __future__ import annotations

import json
import os
import re
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

KNOWN_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif")
META_FILENAME = ".mxs_meta.json"

_CONTENT_TYPE_EXT = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/avif": ".avif",
}

_thread_local = threading.local()


class DynamicConcurrencyGate:
    """Thread-safe dynamic concurrency limiter that reacts to live limit changes."""

    def __init__(self, limit_getter: Callable[[], int]) -> None:
        self._limit_getter = limit_getter
        self._cond = threading.Condition()
        self._active = 0

    def acquire(self, stop_event: threading.Event | None = None) -> bool:
        with self._cond:
            while self._active >= max(1, int(self._limit_getter())):
                if stop_event and stop_event.is_set():
                    return False
                self._cond.wait(timeout=0.3)
            if stop_event and stop_event.is_set():
                return False
            self._active += 1
            return True

    def release(self) -> None:
        with self._cond:
            self._active = max(0, self._active - 1)
            self._cond.notify_all()


@dataclass
class MangaInfo:
    """Parsed metadata and chapter list for a manga."""

    title: str
    url: str
    chapter_urls: list[str]
    cover_url: str | None = None


@dataclass
class ChapterResult:
    """Download outcome for a single chapter."""

    chapter_idx: int
    chapter_url: str
    save_dir: str
    total_images: int
    succeeded_images: int
    failed_images: int
    skipped: bool = False
    error: str | None = None

    @property
    def is_success(self) -> bool:
        return self.error is None and self.total_images > 0 and self.failed_images == 0


def clean_filename(filename: str) -> str:
    """Sanitize a filename or directory name for Windows and Linux."""
    cleaned = re.sub(r'[\\/:*?"<>|]', "_", filename).strip().rstrip(".")
    return cleaned or "untitled"


def build_headers(referer: str | None = None, user_agent: str = DEFAULT_USER_AGENT) -> dict[str, str]:
    """Build standard HTTP request headers."""
    headers = {"User-Agent": user_agent}
    if referer:
        headers["Referer"] = referer
    return headers


def create_session(pool_size: int = 20, headers: dict[str, str] | None = None) -> requests.Session:
    """Create a requests.Session with an appropriately sized connection pool."""
    session = requests.Session()
    adapter = HTTPAdapter(pool_connections=pool_size, pool_maxsize=pool_size)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    if headers:
        session.headers.update(headers)
    return session


def get_thread_session(pool_size: int = 20, headers: dict[str, str] | None = None) -> requests.Session:
    """Return a thread-local requests.Session to ensure thread safety and connection reuse."""
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = create_session(pool_size=pool_size, headers=headers)
        _thread_local.session = session
    elif headers:
        session.headers.update(headers)
    return session


def _make_soup(html: str) -> BeautifulSoup:
    """Parse HTML using lxml when available, falling back to html.parser."""
    try:
        return BeautifulSoup(html, "lxml")
    except Exception:
        return BeautifulSoup(html, "html.parser")


def is_valid_image_header(data: bytes) -> bool:
    """Verify magic bytes of common image formats to reject HTML error/anti-hotlink pages."""
    if len(data) < 4:
        return False
    if data.startswith(b"\xff\xd8\xff"):  # JPEG
        return True
    if data.startswith(b"\x89PNG\r\n\x1a\n"):  # PNG
        return True
    if data.startswith((b"GIF87a", b"GIF89a")):  # GIF
        return True
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":  # WebP
        return True
    if len(data) >= 12 and data[4:8] == b"ftyp":  # AVIF / HEIF
        return True
    return False


def infer_image_ext(img_url: str, content_type: str | None = None) -> str:
    """Infer file extension from Content-Type header or URL path."""
    if content_type:
        mime = content_type.split(";")[0].strip().lower()
        if mime in _CONTENT_TYPE_EXT:
            return _CONTENT_TYPE_EXT[mime]

    path = urlparse(img_url).path.lower()
    for ext in KNOWN_IMAGE_EXTS:
        if path.endswith(ext):
            return ext
    return ".jpg"


def _find_existing_image(save_path_no_ext: str) -> str | None:
    """Return path if an image with any known extension already exists and is non-empty."""
    for ext in KNOWN_IMAGE_EXTS:
        candidate = f"{save_path_no_ext}{ext}"
        if os.path.exists(candidate) and os.path.getsize(candidate) > 0:
            return candidate
    return None


def load_manga_meta(manga_dir: str) -> dict:
    """Load incremental download metadata from .mxs_meta.json."""
    meta_path = os.path.join(manga_dir, META_FILENAME)
    if not os.path.exists(meta_path):
        return {"completed_chapters": {}}
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("completed_chapters"), dict):
            return data
    except Exception:
        pass
    return {"completed_chapters": {}}


def save_manga_meta(manga_dir: str, meta: dict) -> None:
    """Atomically save incremental download metadata to .mxs_meta.json."""
    os.makedirs(manga_dir, exist_ok=True)
    meta_path = os.path.join(manga_dir, META_FILENAME)
    tmp_path = f"{meta_path}.part"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, meta_path)


def scan_local_manga(download_root: str = "downloads") -> list[dict]:
    """Scan download_root for manga directories that have .mxs_meta.json with a source URL."""
    if not os.path.isdir(download_root):
        return []
    found: list[dict] = []
    for entry in sorted(os.listdir(download_root)):
        if entry.startswith((".", "#", "@")) or entry == "lost+found":
            continue
        manga_dir = os.path.join(download_root, entry)
        if not os.path.isdir(manga_dir):
            continue
        meta = load_manga_meta(manga_dir)
        url = meta.get("url")
        if isinstance(url, str) and url.strip():
            found.append(
                {
                    "title": meta.get("title") or entry,
                    "url": url.strip(),
                    "manga_dir": manga_dir,
                    "completed_count": len(meta.get("completed_chapters", {})),
                }
            )
    return found


def scan_untracked_manga(download_root: str = "downloads") -> list[dict]:
    """Scan download_root for manga directories without .mxs_meta.json source URL."""
    if not os.path.isdir(download_root):
        return []
    untracked: list[dict] = []
    for entry in sorted(os.listdir(download_root)):
        if entry.startswith((".", "#", "@")) or entry == "lost+found":
            continue
        manga_dir = os.path.join(download_root, entry)
        if not os.path.isdir(manga_dir):
            continue
        meta = load_manga_meta(manga_dir)
        url = meta.get("url")
        if not (isinstance(url, str) and url.strip()):
            untracked.append({"title": entry, "manga_dir": manga_dir})
    return untracked


def search_manga_by_title(
    title: str,
    base_site: str = "https://mxs12.cc",
    timeout: int = 15,
) -> list[dict]:
    """Search manga on site via /search?keyword=<title> and return candidate matches."""
    search_url = urljoin(f"{base_site.rstrip('/')}/", "search")
    headers = build_headers(referer=base_site)
    with create_session(pool_size=4, headers=headers) as session:
        res = session.get(search_url, params={"keyword": title}, timeout=timeout)
        res.raise_for_status()

    soup = _make_soup(res.text)
    candidates: list[dict] = []
    seen_urls: set[str] = set()

    for a in soup.find_all("a", href=re.compile(r"/book/\d+")):
        href = a.get("href", "").strip()
        if not href:
            continue
        full_url = urljoin(f"{base_site.rstrip('/')}/", href)
        if full_url in seen_urls:
            continue

        cand_title = (
            a.get("title")
            or a.get_text(" ", strip=True)
            or ""
        ).strip()
        if not cand_title and a.parent:
            title_el = a.parent.find(["h2", "h3", "h4", "p", "span"])
            if title_el:
                cand_title = title_el.get_text(" ", strip=True)

        seen_urls.add(full_url)
        candidates.append(
            {
                "raw_title": cand_title,
                "clean_title": clean_filename(cand_title) if cand_title else "",
                "url": full_url,
            }
        )
    return candidates


def resolve_manga_url_by_title(
    folder_name: str,
    base_site: str = "https://mxs12.cc",
    timeout: int = 15,
) -> str | None:
    """Resolve a local manga folder name to its book URL if uniquely matched."""
    candidates = search_manga_by_title(folder_name, base_site=base_site, timeout=timeout)
    if not candidates:
        return None

    target_norm = clean_filename(folder_name).lower()
    for cand in candidates:
        if cand["clean_title"].lower() == target_norm:
            return cand["url"]

    if len(candidates) == 1:
        return candidates[0]["url"]

    return None


def _is_chapter_cached(chapter_url: str, save_dir: str, meta: dict) -> tuple[bool, int]:
    """Check whether a chapter is recorded as completed and its files exist locally."""
    entry = meta.get("completed_chapters", {}).get(chapter_url)
    if not entry or not os.path.isdir(save_dir):
        return False, 0
    expected_count = int(entry.get("total_images", 0))
    if expected_count <= 0:
        return False, 0
    existing_images = [
        name
        for name in os.listdir(save_dir)
        if name.lower().endswith(KNOWN_IMAGE_EXTS)
        and os.path.getsize(os.path.join(save_dir, name)) > 0
    ]
    if len(existing_images) >= expected_count:
        return True, expected_count
    return False, 0


def fetch_manga_info(target_url: str, timeout: int = 15) -> MangaInfo:
    """Fetch and parse manga title, cover URL, and chapter URLs."""
    headers = build_headers(referer=target_url)
    with create_session(pool_size=4, headers=headers) as session:
        res = session.get(target_url, timeout=timeout)
        res.raise_for_status()

    soup = _make_soup(res.text)
    title_tag = soup.find("h1")
    if not title_tag or not title_tag.get_text(strip=True):
        raise ValueError("无法解析漫画标题")

    title = clean_filename(title_tag.get_text(strip=True))
    links = soup.select("ul#detail-list-select li a")
    chapter_urls = [
        urljoin(target_url, a["href"])
        for a in links
        if a.has_attr("href") and a["href"].strip()
    ]
    if not chapter_urls:
        raise ValueError("未找到任何章节")

    cover_url = None
    og_image = soup.find("meta", property="og:image")
    if og_image and og_image.get("content"):
        cover_url = urljoin(target_url, og_image["content"].strip())
    else:
        cover_img = soup.select_one(".detail-main-cover img, .book-cover img, img.cover")
        if cover_img:
            src = cover_img.get("data-original") or cover_img.get("src")
            if src:
                cover_url = urljoin(target_url, src.strip())

    return MangaInfo(title=title, url=target_url, chapter_urls=chapter_urls, cover_url=cover_url)


def download_image(
    img_url: str,
    save_path_no_ext: str,
    headers: dict[str, str] | None = None,
    retries: int = 3,
    timeout: int | tuple[int, int] = (6, 15),
    pool_size: int = 20,
) -> bool:
    """Download a single image atomically via a .part temp file with magic-byte & size checks."""
    if _find_existing_image(save_path_no_ext):
        return True

    session = get_thread_session(pool_size=pool_size, headers=headers)
    for attempt in range(retries):
        tmp_path = None
        try:
            with session.get(img_url, stream=True, timeout=timeout, headers=headers) as r:
                if r.status_code != 200:
                    raise requests.HTTPError(f"HTTP {r.status_code}")

                ext = infer_image_ext(img_url, r.headers.get("Content-Type"))
                final_path = f"{save_path_no_ext}{ext}"
                tmp_path = f"{final_path}.part"

                expected_len = r.headers.get("Content-Length")
                expected_bytes = int(expected_len) if expected_len and expected_len.isdigit() else None

                written = 0
                header_buf = bytearray()
                header_checked = False

                with open(tmp_path, "wb") as f:
                    for chunk in r.iter_content(chunk_size=65536):
                        if not chunk:
                            continue
                        if not header_checked:
                            header_buf.extend(chunk)
                            if len(header_buf) >= 12:
                                if not is_valid_image_header(bytes(header_buf[:12])):
                                    raise ValueError("Invalid image magic bytes")
                                header_checked = True
                        f.write(chunk)
                        written += len(chunk)

                if not header_checked and not is_valid_image_header(bytes(header_buf)):
                    raise ValueError("Invalid or empty image payload")

                if written == 0 or (expected_bytes is not None and written < expected_bytes):
                    raise IOError(f"Incomplete download: {written}/{expected_bytes} bytes")

                os.replace(tmp_path, final_path)
                return True
        except Exception:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            if attempt < retries - 1:
                time.sleep(min(0.5 * (2 ** attempt), 4))
    return False


def download_cover(cover_url: str | None, save_dir: str, referer: str | None = None) -> bool:
    """Download manga cover image into save_dir."""
    if not cover_url:
        return False
    os.makedirs(save_dir, exist_ok=True)
    headers = build_headers(referer=referer)
    return download_image(cover_url, os.path.join(save_dir, "cover"), headers=headers, retries=2)


def download_chapter(
    chapter_url: str,
    chapter_idx: int,
    save_dir: str,
    headers: dict[str, str] | None = None,
    img_threads: int = 5,
    retries: int = 3,
    timeout: int | tuple[int, int] = (6, 15),
    on_image_done: Callable[[bool], None] | None = None,
    img_executor: ThreadPoolExecutor | None = None,
    img_gate: DynamicConcurrencyGate | None = None,
    stop_event: threading.Event | None = None,
) -> ChapterResult:
    """Fetch chapter HTML and concurrently download all images."""
    os.makedirs(save_dir, exist_ok=True)
    req_headers = headers or build_headers(referer=chapter_url)
    session = get_thread_session(pool_size=max(img_threads, 20), headers=req_headers)

    img_urls: list[str] = []
    last_error: str | None = None

    for attempt in range(retries):
        try:
            res = session.get(chapter_url, timeout=timeout, headers=req_headers)
            res.raise_for_status()
            soup = _make_soup(res.text)
            img_tags = soup.find_all("img", class_="lazy") or soup.select(".comicpage img, .chapter-content img")
            raw_urls = [
                img.get("data-original") or img.get("data-src") or img.get("src")
                for img in img_tags
            ]
            img_urls = [urljoin(chapter_url, u.strip()) for u in raw_urls if u and u.strip()]
            last_error = None
            break
        except Exception as exc:
            last_error = str(exc)
            if attempt < retries - 1:
                time.sleep(min(0.5 * (2 ** attempt), 4))

    if last_error is not None:
        return ChapterResult(chapter_idx, chapter_url, save_dir, 0, 0, 0, error=last_error)

    if not img_urls:
        return ChapterResult(chapter_idx, chapter_url, save_dir, 0, 0, 0, error="未解析到图片")

    succeeded = 0
    failed = 0
    pad_width = max(3, len(str(len(img_urls))))

    def _download_one(url: str, path_no_ext: str) -> bool:
        if img_gate is not None:
            if not img_gate.acquire(stop_event):
                return False
            try:
                return download_image(url, path_no_ext, req_headers, retries, timeout, 50)
            finally:
                img_gate.release()
        return download_image(url, path_no_ext, req_headers, retries, timeout, max(img_threads, 10))

    def _run_with_pool(executor: ThreadPoolExecutor) -> None:
        nonlocal succeeded, failed
        futures = [
            executor.submit(
                _download_one,
                url,
                os.path.join(save_dir, f"{idx:0{pad_width}d}"),
            )
            for idx, url in enumerate(img_urls, start=1)
        ]
        for future in as_completed(futures):
            ok = False
            try:
                ok = bool(future.result())
            except Exception:
                ok = False
            if ok:
                succeeded += 1
            else:
                failed += 1
            if on_image_done:
                on_image_done(ok)

    if img_executor is not None:
        _run_with_pool(img_executor)
    else:
        with ThreadPoolExecutor(max_workers=img_threads) as local_executor:
            _run_with_pool(local_executor)

    return ChapterResult(
        chapter_idx=chapter_idx,
        chapter_url=chapter_url,
        save_dir=save_dir,
        total_images=len(img_urls),
        succeeded_images=succeeded,
        failed_images=failed,
    )


def download_manga(
    target_url: str,
    download_root: str = "downloads",
    chapter_threads: int = 2,
    img_threads: int = 5,
    save_cover: bool = True,
    incremental: bool = True,
    archive_fmt: str = "none",
    stop_event: threading.Event | None = None,
    on_chapter_done: Callable[[int, int, ChapterResult], None] | None = None,
    config_getter: Callable[[], dict] | None = None,
) -> tuple[str, list[ChapterResult], str | None]:
    """Download an entire manga with optional incremental chapter skipping and dynamic config."""
    info = fetch_manga_info(target_url)
    manga_dir = os.path.join(download_root, info.title)
    os.makedirs(manga_dir, exist_ok=True)

    cur_cfg = config_getter() if config_getter else {}
    effective_cover = cur_cfg.get("save_cover", save_cover)
    effective_incremental = cur_cfg.get("incremental", incremental)

    if effective_cover:
        download_cover(info.cover_url, manga_dir, referer=info.url)

    meta = load_manga_meta(manga_dir) if effective_incremental else {"completed_chapters": {}}
    meta["title"] = info.title
    meta["url"] = info.url

    headers = build_headers(referer=info.url)
    total_chapters = len(info.chapter_urls)
    pad_width = max(3, len(str(total_chapters)))
    results: list[ChapterResult] = []
    pending: list[tuple[int, str, str]] = []

    for idx, c_url in enumerate(info.chapter_urls, start=1):
        folder_name = f"{idx:0{pad_width}d}"
        save_dir = os.path.join(manga_dir, folder_name)
        if effective_incremental:
            cached, total_imgs = _is_chapter_cached(c_url, save_dir, meta)
            if cached:
                res = ChapterResult(
                    chapter_idx=idx,
                    chapter_url=c_url,
                    save_dir=save_dir,
                    total_images=total_imgs,
                    succeeded_images=total_imgs,
                    failed_images=0,
                    skipped=True,
                )
                results.append(res)
                if on_chapter_done:
                    on_chapter_done(len(results), total_chapters, res)
                continue
        pending.append((idx, c_url, save_dir))

    if pending and not (stop_event and stop_event.is_set()):
        chapter_gate = (
            DynamicConcurrencyGate(lambda: int(config_getter().get("c_threads", chapter_threads)))
            if config_getter
            else None
        )
        img_gate = (
            DynamicConcurrencyGate(
                lambda: max(
                    1,
                    int(config_getter().get("c_threads", chapter_threads))
                    * int(config_getter().get("i_threads", img_threads)),
                )
            )
            if config_getter
            else None
        )
        max_ch_workers = 5 if config_getter else chapter_threads
        max_img_workers = 50 if config_getter else max(1, chapter_threads * img_threads)

        def _run_chapter_gated(c_url: str, idx: int, save_dir: str, shared_img_ex: ThreadPoolExecutor) -> ChapterResult:
            if chapter_gate is not None:
                if not chapter_gate.acquire(stop_event):
                    return ChapterResult(idx, c_url, save_dir, 0, 0, 0, error="任务已取消")
                try:
                    cur_i_threads = int(config_getter().get("i_threads", img_threads)) if config_getter else img_threads
                    return download_chapter(
                        c_url,
                        idx,
                        save_dir,
                        headers,
                        cur_i_threads,
                        3,
                        (6, 15),
                        None,
                        shared_img_ex,
                        img_gate,
                        stop_event,
                    )
                finally:
                    chapter_gate.release()
            return download_chapter(
                c_url,
                idx,
                save_dir,
                headers,
                img_threads,
                3,
                (6, 15),
                None,
                shared_img_ex,
                None,
                stop_event,
            )

        with ThreadPoolExecutor(max_workers=max_img_workers) as shared_img_executor:
            with ThreadPoolExecutor(max_workers=max_ch_workers) as executor:
                futures = {
                    executor.submit(_run_chapter_gated, c_url, idx, save_dir, shared_img_executor): (idx, c_url, save_dir)
                    for idx, c_url, save_dir in pending
                }
                for future in as_completed(futures):
                    if stop_event and stop_event.is_set():
                        for f in futures:
                            f.cancel()
                        break
                    res = future.result()
                    results.append(res)
                    if effective_incremental and res.is_success:
                        meta.setdefault("completed_chapters", {})[res.chapter_url] = {
                            "index": res.chapter_idx,
                            "dir": os.path.basename(res.save_dir),
                            "total_images": res.total_images,
                        }
                        save_manga_meta(manga_dir, meta)
                    if on_chapter_done:
                        on_chapter_done(len(results), total_chapters, res)

    results.sort(key=lambda r: r.chapter_idx)

    final_archive_fmt = config_getter().get("archive_fmt", archive_fmt) if config_getter else archive_fmt
    archive_path = None
    if final_archive_fmt and final_archive_fmt.lower() not in ("none", "不打包"):
        if not (stop_event and stop_event.is_set()):
            archive_path = package_manga(manga_dir, output_dir=download_root, fmt=final_archive_fmt.lower())

    return info.title, results, archive_path


def package_manga(folder_path: str, output_dir: str | None = None, fmt: str = "zip") -> str:
    """Package a downloaded manga folder into a .zip or .cbz archive."""
    fmt = fmt.lower().lstrip(".")
    if fmt not in ("zip", "cbz"):
        raise ValueError(f"Unsupported archive format: {fmt}")

    folder_path = os.path.abspath(folder_path)
    parent_dir = os.path.abspath(output_dir) if output_dir else os.path.dirname(folder_path)
    os.makedirs(parent_dir, exist_ok=True)

    archive_name = f"{os.path.basename(folder_path)}.{fmt}"
    archive_path = os.path.join(parent_dir, archive_name)
    tmp_archive = f"{archive_path}.part"

    with zipfile.ZipFile(tmp_archive, "w", zipfile.ZIP_STORED) as zipf:
        for root, _, files in os.walk(folder_path):
            for file in sorted(files):
                if file.endswith(".part") or file == META_FILENAME:
                    continue
                abs_path = os.path.join(root, file)
                rel_path = os.path.relpath(abs_path, os.path.dirname(folder_path))
                zipf.write(abs_path, rel_path)

    os.replace(tmp_archive, archive_path)
    return archive_path
