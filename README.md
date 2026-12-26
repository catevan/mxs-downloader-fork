# 📚 漫小肆漫画下载器（NAS 增强版）

![Head diagram](https://github.com/user-attachments/assets/d0356bb2-fccf-4fe3-9085-71181b82331e)

基于 Python3 开发的漫画下载工具，支持 **CLI 命令行** 与 **FastAPI 极简单页 Web 后台** 两种运行方式，支持多线程并发、原子断点续传、章节级增量更新，以及自动打包为 `.zip` / `.cbz` 导入漫画阅读器（Komga / Kavita 等）。

---

## ✨ 主要特性

- **进程级后台任务队列（Web UI）**：支持单本与按 ID 范围批量采集，刷新或关闭浏览器标签页不中断下载，任务历史持久化保存在 `downloads/.task_history.json`。
- **章节级增量更新**：自动维护 `.mxs_meta.json`，连载漫画重新采集时直接跳过已完成章节，零请求只拉取新章节或补下失败章节。
- **高可靠下载**：每线程独立 `requests.Session` 连接复用；`.part` 临时文件原子落盘 + `Content-Length` + 图片 Magic Bytes 校验，防止残缺图或防盗链 HTML 污染目录。
- **多格式打包**：支持导出标准 `.zip` 或漫画阅读器通用的 `.cbz` 格式。
- **多架构 Docker 镜像**：通过 GitHub Actions 自动构建 `linux/amd64` 与 `linux/arm64` 镜像并发布至 GHCR。

---

## 🐳 使用方法 1：Docker / NAS 部署（推荐）

### 方式 A：直接拉取预构建镜像

修改 `docker-compose.yml` 中的 `image` 为：

```yaml
image: ghcr.io/catevan/mxs-downloader-fork:latest
```

然后启动服务：

```bash
docker compose up -d
```

### 方式 B：本地构建镜像

```bash
git clone https://github.com/catevan/mxs-downloader-fork.git
cd mxs-downloader-fork
docker compose up -d --build
```

启动后访问 `http://<NAS-IP>:8501` 即可使用 Web 界面。

> **NAS 文件权限提示**：若挂载目录写入的文件属主为 `root` 导致 SMB 无法删除，可在 `docker-compose.yml` 中取消 `user: "1000:1000"` 的注释并替换为你的宿主机 `UID:GID`。

---

## 💻 使用方法 2：本地命令行（CLI）

### 1. 克隆仓库并安装依赖

```bash
git clone https://github.com/catevan/mxs-downloader-fork.git
cd mxs-downloader-fork
pip3 install -r requirements.txt -i https://mirrors.aliyun.com/pypi/simple/
```

### 2. 运行 CLI 或 Web

```bash
# 交互式运行 CLI
python3 mxs_downloader.py

# 传参运行并打包为 .cbz
python3 mxs_downloader.py https://mxs12.cc/book/900 -o ./downloads -t 6 -f cbz

# 或本地启动 Web 界面
uvicorn web_app:app --host 0.0.0.0 --port 8501
```

### CLI 参数说明

| 参数 | 说明 | 默认值 |
| --- | --- | --- |
| `url` | 漫画目录页地址（省略则进入交互输入） | 无 |
| `-o`, `--output` | 下载保存根目录 | `.` |
| `-t`, `--threads` | 每章并发下载图片数 | `4` |
| `-f`, `--format` | 打包格式：`zip` / `cbz` / `none` | `zip` |
| `--no-incremental` | 禁用增量更新，强制重新检查所有章节 | `False` |

---

## ⚠️ 免责声明

- 本工具仅作学习、研究、交流使用，使用本工具的用户应自行承担风险。
- 作者不对使用本工具导致的任何损失、法律纠纷或其他后果负责。
- 作者不对用户使用本工具的行为负责，包括但不限于用户违反法律或任何第三方权益的行为。
