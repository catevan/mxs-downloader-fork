# -*- coding: utf-8 -*-
"""Shared core logic for fetching, downloading, and packaging manga."""

from __future__ import annotations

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

_CONTENT_TYPE_EXT = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/avif": ".avif",
}

_thread_local = threading.local()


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
    save_dir: str
    total_images: int
    succeeded_images: int
    failed_images: int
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
    timeout: int = 15,
    pool_size: int = 20,
) -> bool:
    """Download a single image atomically via a .part temp file with retries."""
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
                with open(tmp_path, "wb") as f:
                    for chunk in r.iter_content(chunk_size=8192):
                        if chunk:
                            f.write(chunk)
                            written += len(chunk)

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
                time.sleep(min(2 ** attempt, 8))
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
    timeout: int = 15,
    on_image_done: Callable[[bool], None] | None = None,
) -> ChapterResult:
    """Fetch chapter HTML and concurrently download all images."""
    os.makedirs(save_dir, exist_ok=True)
    req_headers = headers or build_headers(referer=chapter_url)
    session = get_thread_session(pool_size=max(img_threads, 10), headers=req_headers)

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
                time.sleep(min(2 ** attempt, 8))

    if last_error is not None:
        return ChapterResult(chapter_idx, save_dir, 0, 0, 0, error=last_error)

    if not img_urls:
        return ChapterResult(chapter_idx, save_dir, 0, 0, 0, error="未解析到图片")

    succeeded = 0
    failed = 0
    pad_width = max(3, len(str(len(img_urls))))

    with ThreadPoolExecutor(max_workers=img_threads) as executor:
        futures = [
            executor.submit(
                download_image,
                url,
                os.path.join(save_dir, f"{idx:0{pad_width}d}"),
                req_headers,
                retries,
                timeout,
                max(img_threads, 10),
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

    return ChapterResult(
        chapter_idx=chapter_idx,
        save_dir=save_dir,
        total_images=len(img_urls),
        succeeded_images=succeeded,
        failed_images=failed,
    )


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

    with zipfile.ZipFile(tmp_archive, "w", zipfile.ZIP_DEFLATED) as zipf:
        for root, _, files in os.walk(folder_path):
            for file in sorted(files):
                if file.endswith(".part"):
                    continue
                abs_path = os.path.join(root, file)
                rel_path = os.path.relpath(abs_path, os.path.dirname(folder_path))
                zipf.write(abs_path, rel_path)

    os.replace(tmp_archive, archive_path)
    return archive_path
