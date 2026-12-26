# -*- coding: utf-8 -*-
# author: dddinmx

import argparse
import os
import sys
from tqdm import tqdm

from core import (
    build_headers,
    download_chapter,
    download_cover,
    fetch_manga_info,
    load_manga_meta,
    package_manga,
    save_manga_meta,
    _is_chapter_cached,
)

# 控制台颜色
GREEN = "\033[1;32m"
RED = "\033[1;31m"
DARK_GRAY = "\033[1;30m"
LIGHT_RED = "\033[91m"
RESET = "\033[0;0m"


def print_banner() -> None:
    os.system("cls" if os.name == "nt" else "clear")
    banner = RED + r"""
      █████╗ ██████╗ 
     ██╔══██╗██╔══██╗ 
     ███████║██████╔╝  
     ██╔══██║██╔═══╝ 
     ██║  ██║██║  
     ╚═╝  ╚═╝╚═╝ 
    """ + RESET
    print(banner)
    print(
        "      author by "
        + LIGHT_RED
        + "dddinmx"
        + RESET
        + "\n"
        + DARK_GRAY
        + "      Github: https://github.com/dddinmx"
        + RESET
    )
    print("     「漫画获取」「漫小肆韓漫」" + RED + "「18+」" + RESET + " https://mxs12.cc" + RESET)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="漫小肆漫画下载器 CLI")
    parser.add_argument("url", nargs="?", help="漫画目录页地址，例如 https://mxs12.cc/book/900")
    parser.add_argument("-o", "--output", default=".", help="下载保存根目录（默认当前目录）")
    parser.add_argument("-t", "--threads", type=int, default=4, help="每章并发图片数（默认 4）")
    parser.add_argument(
        "-f",
        "--format",
        choices=["zip", "cbz", "none"],
        default="zip",
        help="下载完成后打包格式（默认 zip）",
    )
    parser.add_argument(
        "--no-incremental",
        action="store_true",
        help="禁用增量更新，强制重新检查所有章节",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    target_url = args.url
    if not target_url:
        print_banner()
        target_url = input("\n输入漫画地址: ").strip()

    if not target_url:
        print(f"{RED}[!] 未输入漫画地址{RESET}")
        sys.exit(1)

    try:
        info = fetch_manga_info(target_url)
    except Exception as exc:
        print(f"{RED}[!] 解析漫画目录失败: {exc}{RESET}")
        sys.exit(1)

    manga_dir = os.path.join(args.output, info.title)
    os.makedirs(manga_dir, exist_ok=True)
    print(f"\n{GREEN}[+]{RESET} 《{info.title}》共 {len(info.chapter_urls)} 章")

    if download_cover(info.cover_url, manga_dir, referer=info.url):
        print(f"{GREEN}[+]{RESET} 封面已保存至 {os.path.join(manga_dir, 'cover.*')}")

    incremental = not args.no_incremental
    meta = load_manga_meta(manga_dir) if incremental else {"completed_chapters": {}}
    meta["title"] = info.title
    meta["url"] = info.url

    headers = build_headers(referer=info.url)
    pad_width = max(3, len(str(len(info.chapter_urls))))
    failed_chapters: list[tuple[int, str]] = []
    skipped_count = 0

    for idx, chapter_url in enumerate(info.chapter_urls, start=1):
        folder_name = f"{idx:0{pad_width}d}"
        save_dir = os.path.join(manga_dir, folder_name)

        if incremental:
            cached, total_imgs = _is_chapter_cached(chapter_url, save_dir, meta)
            if cached:
                skipped_count += 1
                print(f"  ⏭️ {folder_name} 已完成，增量跳过 ({total_imgs} 张)")
                continue

        pbar = tqdm(
            total=0,
            desc=f"[{idx}/{len(info.chapter_urls)}] {folder_name}",
            ncols=75,
            leave=True,
        )

        def on_img(_ok: bool) -> None:
            pbar.update(1)

        result = download_chapter(
            chapter_url=chapter_url,
            chapter_idx=idx,
            save_dir=save_dir,
            headers=headers,
            img_threads=args.threads,
            on_image_done=on_img,
        )
        pbar.total = result.total_images
        pbar.refresh()
        pbar.close()

        if result.is_success:
            if incremental:
                meta.setdefault("completed_chapters", {})[chapter_url] = {
                    "index": idx,
                    "dir": folder_name,
                    "total_images": result.total_images,
                }
                save_manga_meta(manga_dir, meta)
            tqdm.write(f"  ✅ {folder_name} 下载完成 ({result.succeeded_images}/{result.total_images})")
        else:
            reason = result.error or f"失败 {result.failed_images}/{result.total_images} 张"
            failed_chapters.append((idx, reason))
            tqdm.write(f"  {RED}❌ {folder_name} 存在异常: {reason}{RESET}")

    print(f"\n{GREEN}[+]{RESET} 「下载任务结束」（跳过已缓存 {skipped_count} 章）")
    if failed_chapters:
        print(f"{RED}[!] 以下章节未完全成功:{RESET}")
        for ch_idx, reason in failed_chapters:
            print(f"    - 第 {ch_idx} 章: {reason}")

    if args.format != "none":
        archive_path = package_manga(manga_dir, output_dir=args.output, fmt=args.format)
        print(f"✅ 已打包为: {archive_path}")


if __name__ == "__main__":
    main()
