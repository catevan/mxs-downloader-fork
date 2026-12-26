# -*- coding: utf-8 -*-
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urljoin

import streamlit as st

from core import (
    ChapterResult,
    build_headers,
    download_chapter,
    download_cover,
    fetch_manga_info,
    package_manga,
)

# --- 基础配置 ---
st.set_page_config(page_title="NAS 漫画批量下载助手", page_icon="📚", layout="wide")

DOWNLOAD_ROOT = "downloads"

if "stop_batch" not in st.session_state:
    st.session_state.stop_batch = False


def run_manga_download(
    target_url: str,
    chapter_threads: int,
    img_threads: int,
    save_cover: bool,
    archive_fmt: str,
    progress_callback=None,
) -> tuple[str, list[ChapterResult], str | None]:
    """解析并并发下载单本漫画，返回 (标题, 章节结果列表, 打包路径)。"""
    info = fetch_manga_info(target_url)
    manga_dir = os.path.join(DOWNLOAD_ROOT, info.title)
    os.makedirs(manga_dir, exist_ok=True)

    if save_cover:
        download_cover(info.cover_url, manga_dir, referer=info.url)

    headers = build_headers(referer=info.url)
    total_chapters = len(info.chapter_urls)
    pad_width = max(3, len(str(total_chapters)))
    results: list[ChapterResult] = []

    with ThreadPoolExecutor(max_workers=chapter_threads) as executor:
        futures = {
            executor.submit(
                download_chapter,
                c_url,
                idx,
                os.path.join(manga_dir, f"{idx:0{pad_width}d}"),
                headers,
                img_threads,
            ): idx
            for idx, c_url in enumerate(info.chapter_urls, start=1)
        }

        done = 0
        for future in as_completed(futures):
            res = future.result()
            results.append(res)
            done += 1
            if progress_callback:
                progress_callback(done, total_chapters, res)

    results.sort(key=lambda r: r.chapter_idx)

    archive_path = None
    if archive_fmt != "不打包":
        archive_path = package_manga(manga_dir, output_dir=DOWNLOAD_ROOT, fmt=archive_fmt.lower())

    return info.title, results, archive_path


# --- UI 界面 ---
st.title("📚 NAS 漫画全自动采集系统")

st.sidebar.header("并发与输出设置")
c_threads = st.sidebar.slider("同时下载章节数", 1, 5, 2)
i_threads = st.sidebar.slider("每章并发图片数", 1, 10, 5)
save_cover = st.sidebar.checkbox("同时下载封面", value=True)
archive_fmt = st.sidebar.selectbox("完成后打包格式", ["不打包", "CBZ", "ZIP"], index=0)
base_site = st.sidebar.text_input("批量模式站点前缀", value="https://mxs12.cc").rstrip("/")

tab1, tab2 = st.tabs(["🎯 单本下载", "📦 批量全自动采集"])

# --- 模式1：单本下载 ---
with tab1:
    url_input = st.text_input("输入漫画目录页链接", placeholder="https://mxs12.cc/book/900")
    if st.button("立即开始", type="primary"):
        if not url_input.strip():
            st.warning("请输入有效的漫画目录页链接")
        else:
            status_box = st.empty()
            pb = st.progress(0)
            st_text = st.empty()

            def on_chapter_done(done: int, total: int, _res: ChapterResult) -> None:
                pb.progress(done / total)
                st_text.text(f"章节进度: {done}/{total}")

            try:
                status_box.info("正在解析目录页...")
                title, results, archive_path = run_manga_download(
                    url_input.strip(),
                    c_threads,
                    i_threads,
                    save_cover,
                    archive_fmt,
                    progress_callback=on_chapter_done,
                )
                status_box.markdown(f"漫画：**《{title}》**")

                failed = [r for r in results if not r.is_success]
                if not failed:
                    st.success(f"《{title}》全部 {len(results)} 章下载完成！")
                else:
                    st.warning(f"《{title}》下载完成，但有 {len(failed)}/{len(results)} 章存在缺失：")
                    for r in failed:
                        detail = r.error or f"成功 {r.succeeded_images}/{r.total_images} 张"
                        st.write(f"- 第 {r.chapter_idx} 章: {detail}")

                if archive_path:
                    st.info(f"已生成压缩包: `{archive_path}`")
            except Exception as exc:
                st.error(f"发生错误: {exc}")

# --- 模式2：批量采集 ---
with tab2:
    st.warning("提醒：批量下载会产生大量请求，请确保 NAS 空间充足，建议章节并发不要超过 2。")
    col1, col2 = st.columns(2)
    with col1:
        start_id = st.number_input("起始 ID (book/xxx)", value=900, min_value=1)
    with col2:
        end_id = st.number_input("结束 ID", value=905, min_value=1)

    btn_col1, btn_col2 = st.columns([1, 1])
    start_batch = btn_col1.button("启动批量采集任务", type="primary")
    if btn_col2.button("停止批量任务"):
        st.session_state.stop_batch = True

    if start_batch:
        st.session_state.stop_batch = False
        if start_id > end_id:
            st.error("起始 ID 必须小于或等于结束 ID")
        else:
            main_pb = st.progress(0)
            main_status = st.empty()
            log_area = st.container()

            total_books = int(end_id - start_id + 1)
            for idx, b_id in enumerate(range(int(start_id), int(end_id) + 1)):
                if st.session_state.stop_batch:
                    with log_area:
                        st.warning("⏹️ 批量任务已被手动停止。")
                    break

                book_url = urljoin(f"{base_site}/", f"book/{b_id}")
                main_status.markdown(f"**总体进度:** {idx}/{total_books} | **当前分析:** ID {b_id}")

                try:
                    title, results, archive_path = run_manga_download(
                        book_url,
                        c_threads,
                        i_threads,
                        save_cover,
                        archive_fmt,
                    )
                    failed = [r for r in results if not r.is_success]
                    with log_area:
                        if not failed:
                            msg = f"✅ ID {b_id} 《{title}》下载成功（{len(results)} 章）。"
                        else:
                            msg = f"⚠️ ID {b_id} 《{title}》部分完成（{len(failed)}/{len(results)} 章异常）。"
                        if archive_path:
                            msg += f" 已打包: `{os.path.basename(archive_path)}`"
                        st.write(msg)
                except ValueError as exc:
                    with log_area:
                        st.write(f"⚠️ ID {b_id} 跳过: {exc}")
                except Exception as exc:
                    with log_area:
                        st.write(f"❌ ID {b_id} 出错: {exc}")

                main_pb.progress((idx + 1) / total_books)
                time.sleep(2)

            if not st.session_state.stop_batch:
                st.success("所有批量任务已完成！")
