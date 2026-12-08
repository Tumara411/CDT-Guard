"""在线自升级引擎：检查 GitHub Release、下载校验更新包、依赖兼容性检查、原子切换与自动回滚。

工作原理（无需挂载 docker.sock，兼容所有 Docker / Compose / NAS / 裸机部署）：
  1. 每次 GitHub Release 会附带轻量的 `cdt-management-bundle.tar.gz`（含 app/ + 编译后的
     app/static/ + requirements.txt + manifest.json）及 `.sha256` 校验文件（约 300 KB）。
  2. 管理员在 WebUI「设置 → 关于」点击「立即在线升级」后，后端在后台线程完成：
     下载 → 强制 SHA-256 校验 → 安全防穿越解压 → Python 依赖兼容性校验 → 写入
     `/data/updates/releases/vX.Y.Z` → 原子更新 `/data/updates/active.json` → 触发优雅重启。
  3. 优雅重启时通过 `os.execv` 原地替换进程（保持 PID 1 不变，容器不会退出），由
     `docker-entrypoint.py` 读取 `active.json` 并从新版本目录启动应用。
  4. 启动成功后 `lifespan` 将 `active.json` 标记为 `healthy`；若新版本连续 2 次启动崩溃，
     入口脚本自动回滚到上一健康版本或镜像内置版本，绝不会把面板升挂。
  5. 若用户后续通过 `docker pull` 升级了镜像本身且镜像版本 >= 热更版本，入口脚本自动清理
     过期热更目录并切回镜像内置代码，无版本倒挂风险。
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import logging
import os
import re
import shutil
import tarfile
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

import requests

from . import settings

log = logging.getLogger("cdt-management.updater")

BUNDLE_NAME = "cdt-management-bundle.tar.gz"
CHECKSUM_NAME = "cdt-management-bundle.tar.gz.sha256"
MAX_BUNDLE_BYTES = 25 * 1024 * 1024  # 25 MB 硬上限，防异常大文件打满磁盘
CHECK_CACHE_SECONDS = 30
KEEP_RELEASES = 2

_lock = threading.Lock()
_check_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_state: dict[str, Any] = {
    "state": "idle",
    "target_version": "",
    "progress_pct": 0,
    "downloaded_bytes": 0,
    "total_bytes": 0,
    "message": "",
    "error": "",
    "started_at": 0,
    "finished_at": 0,
}


def parse_version(raw: str) -> tuple[int, ...]:
    """把 'v2.3.0' / '2.3.0-rc1' 规范为可比较整数元组。"""
    text = (raw or "").strip()
    if text.startswith(("v", "V")):
        text = text[1:]
    core = re.split(r"[-+]", text, maxsplit=1)[0]
    parts: list[int] = []
    for seg in core.split("."):
        if not seg.isdigit():
            return (0,)
        parts.append(int(seg))
    return tuple(parts) if parts else (0,)


def normalize_proxy(proxy: str) -> str:
    """规范 GitHub 加速前缀（如 https://gh-proxy.com/），留空表示直连。"""
    text = (proxy or "").strip()
    if not text:
        return ""
    if not text.startswith(("http://", "https://")):
        raise ValueError("GitHub 加速代理地址必须以 http:// 或 https:// 开头")
    return text.rstrip("/") + "/"


def proxied_url(url: str, proxy: str) -> str:
    norm = normalize_proxy(proxy)
    if not norm:
        return url
    return f"{norm}{url}"


def updates_dir() -> Path:
    return settings.DATA_DIR / "updates"


def releases_dir() -> Path:
    return updates_dir() / "releases"


def active_file() -> Path:
    return updates_dir() / "active.json"


def builtin_app_dir() -> Path:
    raw = (os.environ.get("CDT_BUILTIN_APP_DIR") or "").strip()
    if raw:
        return Path(raw).resolve()
    return Path(__file__).resolve().parent.parent


def builtin_version() -> str:
    raw = (os.environ.get("CDT_BUILTIN_VERSION") or "").strip()
    if raw:
        return raw
    settings_py = builtin_app_dir() / "app" / "settings.py"
    try:
        content = settings_py.read_text(encoding="utf-8")
        matched = re.search(r'^VERSION\s*=\s*"([^"]+)"', content, re.MULTILINE)
        if matched:
            return matched.group(1).strip()
    except OSError:
        pass
    return settings.VERSION


def read_active() -> dict[str, Any] | None:
    try:
        data = json.loads(active_file().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def is_running_overlay() -> bool:
    if (os.environ.get("CDT_ACTIVE_OVERLAY") or "").strip():
        return True
    active = read_active()
    if not active:
        return False
    active_path = Path(str(active.get("path") or ""))
    try:
        return Path(__file__).resolve().is_relative_to(active_path.resolve())
    except (OSError, ValueError):
        return False


def mark_boot_healthy() -> None:
    """应用完成初始化并启动调度器后调用，确认当前热更版本健康。"""
    active = read_active()
    if not active:
        return
    if str(active.get("version") or "").lstrip("vV") != settings.VERSION.lstrip("vV"):
        return
    if active.get("status") == "healthy" and int(active.get("boot_attempts") or 0) == 0:
        return
    active["status"] = "healthy"
    active["boot_attempts"] = 0
    active["healthy_at"] = int(time.time())
    try:
        _write_json_atomic(active_file(), active)
        log.info("在线升级版本 v%s 已确认启动健康", settings.VERSION)
    except OSError as exc:
        log.warning("写入热更健康状态失败：%s", exc)


def _disabled() -> bool:
    return os.environ.get("CDT_DISABLE_SELF_UPDATE", "0").strip() == "1"


def _data_writable() -> bool:
    try:
        updates_dir().mkdir(parents=True, exist_ok=True)
        probe = updates_dir() / ".write-probe"
        probe.write_bytes(b"ok")
        probe.unlink()
        return True
    except OSError:
        return False


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _normalize_pkg_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def check_requirements_compatible(new_req_text: str) -> tuple[bool, list[str]]:
    """校验新版本 requirements.txt 中的 Python 依赖是否已在当前容器/环境中安装。

    若与内置 requirements.txt 完全一致，直接放行；
    若有差异，逐项检查 importlib.metadata 是否已安装对应包。
    """
    builtin_req = builtin_app_dir() / "requirements.txt"
    try:
        if builtin_req.is_file():
            old_bytes = builtin_req.read_bytes().replace(b"\r\n", b"\n").strip()
            new_bytes = new_req_text.encode("utf-8").replace(b"\r\n", b"\n").strip()
            if _sha256_bytes(old_bytes) == _sha256_bytes(new_bytes):
                return True, []
    except OSError:
        pass

    missing: list[str] = []
    for raw_line in new_req_text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        # 去掉环境标记（; python_version ...）与 extras（[standard]）
        spec = line.split(";", 1)[0].strip()
        pkg_match = re.match(r"^([A-Za-z0-9_.-]+)", spec)
        if not pkg_match:
            continue
        pkg = pkg_match.group(1)
        try:
            importlib.metadata.version(pkg)
        except importlib.metadata.PackageNotFoundError:
            try:
                importlib.metadata.version(_normalize_pkg_name(pkg))
            except importlib.metadata.PackageNotFoundError:
                missing.append(spec)
    return len(missing) == 0, missing


def _set_state(**kwargs: Any) -> dict[str, Any]:
    with _lock:
        _state.update(kwargs)
        return dict(_state)


def get_status() -> dict[str, Any]:
    with _lock:
        snap = dict(_state)
    snap["current_version"] = settings.VERSION
    snap["builtin_version"] = builtin_version()
    snap["running_overlay"] = is_running_overlay()
    return snap


def _fetch_latest_release_json(repo_slug: str, proxy: str = "") -> dict[str, Any]:
    api_url = f"https://api.github.com/repos/{repo_slug}/releases/latest"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"cdt-management/{settings.VERSION}",
    }
    urls = [api_url]
    if proxy:
        # 代理配置时先直连 API（通常直连最快且兼容所有代理），失败后再试代理前缀
        urls.append(proxied_url(api_url, proxy))

    last_err: Exception | None = None
    for url in urls:
        try:
            resp = requests.get(url, headers=headers, timeout=12)
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict) and isinstance(data.get("tag_name"), str):
                    return data
            last_err = RuntimeError(f"GitHub API 返回 HTTP {resp.status_code}")
        except Exception as exc:  # noqa: BLE001
            last_err = exc
    raise RuntimeError(f"无法获取最新版本信息：{last_err}")


def check_update(repo_slug: str, proxy: str = "", force: bool = False) -> dict[str, Any]:
    """从后端检查最新 Release（避免浏览器直连 GitHub 被墙或受限），返回完整升级能力信息。"""
    repo_clean = (repo_slug or settings.REPO).strip()
    if not repo_clean or "/" not in repo_clean:
        raise ValueError("未配置有效的 GitHub 仓库地址")
    norm_proxy = normalize_proxy(proxy) if proxy else ""
    cache_key = f"{repo_clean}|{norm_proxy}"

    now = time.time()
    if not force:
        cached = _check_cache.get(cache_key)
        if cached and now - cached[0] < CHECK_CACHE_SECONDS:
            result = dict(cached[1])
            result["upgrade_status"] = get_status()
            return result

    release = _fetch_latest_release_json(repo_clean, norm_proxy)
    tag = str(release.get("tag_name") or "").strip()
    latest_ver = tag.lstrip("vV")
    assets = release.get("assets") if isinstance(release.get("assets"), list) else []

    bundle_asset: dict[str, Any] | None = None
    checksum_asset: dict[str, Any] | None = None
    for item in assets:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        if name == BUNDLE_NAME:
            bundle_asset = item
        elif name == CHECKSUM_NAME:
            checksum_asset = item

    active = read_active() or {}
    running_ov = is_running_overlay()
    prev_ver = str(active.get("previous_version") or builtin_version())
    can_hot = bool(
        bundle_asset
        and checksum_asset
        and not _disabled()
        and _data_writable()
    )

    notes_raw = str(release.get("body") or "").strip()
    if len(notes_raw) > 4000:
        notes_raw = notes_raw[:4000] + "\n…"

    info: dict[str, Any] = {
        "repo": repo_clean,
        "current_version": settings.VERSION,
        "builtin_version": builtin_version(),
        "running_overlay": running_ov,
        "overlay_status": str(active.get("status") or "") if running_ov else "",
        "latest_tag": tag,
        "latest_version": latest_ver,
        "has_update": parse_version(latest_ver) > parse_version(settings.VERSION),
        "release_url": str(release.get("html_url") or f"https://github.com/{repo_clean}/releases/tag/{tag}"),
        "published_at": str(release.get("published_at") or ""),
        "notes": notes_raw,
        "bundle_available": bool(bundle_asset and checksum_asset),
        "bundle_url": str((bundle_asset or {}).get("browser_download_url") or ""),
        "checksum_url": str((checksum_asset or {}).get("browser_download_url") or ""),
        "bundle_size": int((bundle_asset or {}).get("size") or 0),
        "can_hot_update": can_hot,
        "disabled": _disabled(),
        "can_rollback": running_ov,
        "previous_version": prev_ver if running_ov else "",
        "github_proxy": norm_proxy,
        "docker_upgrade_cmd": f"curl -fsSL https://raw.githubusercontent.com/{repo_clean}/main/install.sh | sudo bash",
        "compose_upgrade_cmd": "docker compose pull && docker compose up -d",
        "checked_at": int(now),
        "upgrade_status": get_status(),
    }
    _check_cache[cache_key] = (now, dict(info))
    return info


def _download_bytes(url: str, proxy: str, max_bytes: int, on_progress: Callable[[int, int], None] | None = None) -> bytes:
    """流式下载 Release Asset，带体积上限与进度回调；若配置了加速代理则优先走代理。"""
    candidates = [proxied_url(url, proxy)] if proxy else [url]
    if proxy:
        candidates.append(url)

    headers = {"User-Agent": f"cdt-management/{settings.VERSION}"}
    last_err: Exception | None = None
    for target in candidates:
        try:
            with requests.get(target, headers=headers, stream=True, timeout=(12, 60)) as resp:
                if resp.status_code != 200:
                    last_err = RuntimeError(f"HTTP {resp.status_code}")
                    continue
                total = int(resp.headers.get("content-length") or 0)
                if total > max_bytes:
                    raise RuntimeError(f"更新包体积超限（{total} 字节 > {max_bytes} 字节）")
                buf = bytearray()
                for chunk in resp.iter_content(chunk_size=32768):
                    if not chunk:
                        continue
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        raise RuntimeError("更新包体积超出安全上限，已中止下载")
                    if on_progress:
                        on_progress(len(buf), total)
                return bytes(buf)
        except Exception as exc:  # noqa: BLE001
            last_err = exc
    raise RuntimeError(f"下载失败：{last_err}")


def _parse_sha256_text(text: str) -> str:
    for line in text.splitlines():
        token = line.strip().split()[0] if line.strip() else ""
        if re.fullmatch(r"[0-9a-fA-F]{64}", token):
            return token.lower()
    raise RuntimeError("校验文件格式无效，缺少合法 SHA-256 摘要")


def _safe_extract_tar(tar_path: Path, dest_dir: Path) -> None:
    """严格安全解压：拦截绝对路径、.. 目录穿越、符号链接/硬链接与特殊设备文件。"""
    dest_resolved = dest_dir.resolve()
    with tarfile.open(tar_path, "r:gz") as tf:
        members = tf.getmembers()
        if not members:
            raise RuntimeError("更新包内容为空")
        for member in members:
            if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                raise RuntimeError(f"更新包包含不安全条目类型：{member.name}")
            raw_name = member.name.replace("\\", "/")
            if raw_name.startswith("/"):
                raise RuntimeError(f"更新包包含非法绝对路径：{member.name}")
            name = raw_name
            while name.startswith("./"):
                name = name[2:]
            if not name or name == ".":
                continue
            if ".." in Path(name).parts:
                raise RuntimeError(f"更新包包含非法路径：{member.name}")
            target = (dest_resolved / name).resolve()
            if not target.is_relative_to(dest_resolved):
                raise RuntimeError(f"更新包路径越界：{member.name}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                if src is None:
                    continue
                with src, target.open("wb") as out:
                    shutil.copyfileobj(src, out)


def _prune_old_releases(keep_paths: set[Path]) -> None:
    root = releases_dir()
    if not root.is_dir():
        return
    entries = sorted(
        (p for p in root.iterdir() if p.is_dir()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    kept = 0
    for entry in entries:
        resolved = entry.resolve()
        if resolved in keep_paths:
            continue
        kept += 1
        if kept > KEEP_RELEASES:
            shutil.rmtree(entry, ignore_errors=True)


def _allowed_release_url(url: str, repo_slug: str) -> bool:
    prefix = f"https://github.com/{repo_slug}/releases/download/"
    return url.startswith(prefix)


def _run_upgrade_worker(
    repo_slug: str,
    proxy: str,
    force: bool,
    on_restart: Callable[[], None] | None,
    on_event: Callable[[str, str], None] | None,
) -> None:
    tmp_dir: Path | None = None
    try:
        _set_state(
            state="checking",
            progress_pct=5,
            message="正在查询最新发行版信息…",
            error="",
        )
        info = check_update(repo_slug, proxy=proxy, force=True)
        target_ver = str(info["latest_version"])
        _set_state(target_version=target_ver)

        if not force and not info["has_update"]:
            _set_state(
                state="idle",
                progress_pct=100,
                message=f"当前 v{settings.VERSION} 已是最新版本",
                finished_at=int(time.time()),
            )
            return

        if not info["bundle_available"]:
            raise RuntimeError(
                f"v{target_ver} 未附带在线升级包（{BUNDLE_NAME}），请在宿主机使用 Docker 命令升级"
            )
        if _disabled():
            raise RuntimeError("当前环境已通过 CDT_DISABLE_SELF_UPDATE=1 禁用在线升级")
        if not _data_writable():
            raise RuntimeError(f"数据目录 {settings.DATA_DIR} 不可写，无法落盘更新包")

        bundle_url = str(info["bundle_url"])
        checksum_url = str(info["checksum_url"])
        if not _allowed_release_url(bundle_url, repo_slug) or not _allowed_release_url(checksum_url, repo_slug):
            raise RuntimeError("更新包下载地址不在当前仓库 Release 域名下，已拒绝")

        _set_state(state="downloading", progress_pct=10, message=f"正在下载 v{target_ver} 校验清单…")
        checksum_bytes = _download_bytes(checksum_url, proxy, max_bytes=64 * 1024)
        expected_sha = _parse_sha256_text(checksum_bytes.decode("utf-8", errors="replace"))

        total_hint = int(info.get("bundle_size") or 0)
        _set_state(
            state="downloading",
            progress_pct=15,
            downloaded_bytes=0,
            total_bytes=total_hint,
            message=f"正在下载 v{target_ver} 更新包…",
        )

        def on_prog(done: int, total: int) -> None:
            denom = total or total_hint
            pct = 15 + int(min(1.0, done / denom) * 55) if denom > 0 else 45
            _set_state(downloaded_bytes=done, total_bytes=denom, progress_pct=pct)

        bundle_bytes = _download_bytes(bundle_url, proxy, max_bytes=MAX_BUNDLE_BYTES, on_progress=on_prog)

        _set_state(state="verifying", progress_pct=75, message="正在校验 SHA-256 完整性…")
        actual_sha = _sha256_bytes(bundle_bytes)
        if actual_sha != expected_sha:
            raise RuntimeError(
                f"更新包 SHA-256 校验失败（期望 {expected_sha[:12]}…，实际 {actual_sha[:12]}…）"
            )

        _set_state(state="extracting", progress_pct=82, message="正在安全解压并检查依赖兼容性…")
        updates_dir().mkdir(parents=True, exist_ok=True)
        tmp_dir = Path(tempfile.mkdtemp(prefix="cdt-upd-", dir=str(updates_dir())))
        tar_path = tmp_dir / BUNDLE_NAME
        tar_path.write_bytes(bundle_bytes)
        stage_dir = tmp_dir / "stage"
        stage_dir.mkdir(parents=True, exist_ok=True)
        _safe_extract_tar(tar_path, stage_dir)

        # 校验必须产物齐全
        if not (stage_dir / "app" / "main.py").is_file():
            raise RuntimeError("更新包缺少 app/main.py，结构不完整")
        if not (stage_dir / "app" / "static" / "index.html").is_file():
            raise RuntimeError("更新包缺少前端静态产物 app/static/index.html")

        manifest_path = stage_dir / "manifest.json"
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest_ver = str(manifest.get("version") or "").lstrip("vV")
            if manifest_ver and parse_version(manifest_ver) != parse_version(target_ver):
                raise RuntimeError(f"更新包声明版本 v{manifest_ver} 与 Release v{target_ver} 不一致")

        req_path = stage_dir / "requirements.txt"
        if req_path.is_file():
            ok_req, missing = check_requirements_compatible(req_path.read_text(encoding="utf-8"))
            if not ok_req:
                raise RuntimeError(
                    f"v{target_ver} 新增了 Python 依赖（{', '.join(missing[:5])}），无法热升级，请在宿主机执行 Docker 镜像升级"
                )

        _set_state(state="activating", progress_pct=92, message=f"正在激活 v{target_ver}…")
        releases_dir().mkdir(parents=True, exist_ok=True)
        dest_dir = releases_dir() / f"v{target_ver}"
        if dest_dir.exists():
            shutil.rmtree(dest_dir)
        shutil.move(str(stage_dir), str(dest_dir))

        prev_active = read_active() or {}
        prev_path = str(prev_active.get("path") or "") if is_running_overlay() else ""
        active_payload = {
            "version": target_ver,
            "path": str(dest_dir.resolve()),
            "sha256": actual_sha,
            "status": "pending",
            "boot_attempts": 0,
            "previous_version": settings.VERSION,
            "previous_path": prev_path,
            "updated_at": int(time.time()),
        }
        _write_json_atomic(active_file(), active_payload)

        keep = {dest_dir.resolve()}
        if prev_path:
            keep.add(Path(prev_path).resolve())
        _prune_old_releases(keep)

        if on_event:
            try:
                on_event(
                    f"在线升级至 v{target_ver}",
                    f"已完成 SHA-256 校验并切换版本（v{settings.VERSION} → v{target_ver}），正在重启服务",
                )
            except Exception:  # noqa: BLE001
                pass

        _set_state(
            state="restarting",
            progress_pct=100,
            message=f"v{target_ver} 已就绪，正在优雅重启服务…",
            finished_at=int(time.time()),
        )
        log.info("在线升级包 v%s 激活成功，准备优雅重启", target_ver)
        if on_restart:
            on_restart()
    except Exception as exc:  # noqa: BLE001
        log.error("在线升级失败：%s", exc)
        _set_state(
            state="error",
            error=str(exc),
            message="在线升级失败",
            finished_at=int(time.time()),
        )
    finally:
        if tmp_dir and tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)


def start_upgrade(
    repo_slug: str,
    proxy: str = "",
    force: bool = False,
    on_restart: Callable[[], None] | None = None,
    on_event: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """在后台线程启动在线升级，立即可返回任务状态供前端轮询进度。"""
    norm_proxy = normalize_proxy(proxy) if proxy else ""
    with _lock:
        if _state["state"] in ("checking", "downloading", "verifying", "extracting", "activating", "restarting"):
            raise ValueError("已有在线升级任务正在进行，请稍候")
        _state.update(
            {
                "state": "checking",
                "target_version": "",
                "progress_pct": 2,
                "downloaded_bytes": 0,
                "total_bytes": 0,
                "message": "已启动在线升级任务…",
                "error": "",
                "started_at": int(time.time()),
                "finished_at": 0,
            }
        )
        snap = dict(_state)

    worker = threading.Thread(
        target=_run_upgrade_worker,
        args=(repo_slug, norm_proxy, force, on_restart, on_event),
        name="cdt-self-updater",
        daemon=True,
    )
    worker.start()
    return snap


def rollback(
    on_restart: Callable[[], None] | None = None,
    on_event: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """回滚到上一健康版本或 Docker 镜像内置版本，并触发优雅重启。"""
    with _lock:
        if _state["state"] in ("checking", "downloading", "verifying", "extracting", "activating", "restarting"):
            raise ValueError("升级任务进行中，暂不可回滚")

    active = read_active()
    if not active and not is_running_overlay():
        raise ValueError("当前正在运行镜像内置版本，无需回滚")

    prev_path_str = str((active or {}).get("previous_path") or "").strip()
    prev_ver = str((active or {}).get("previous_version") or builtin_version()).strip()
    b_ver = builtin_version()

    target_ver = b_ver
    restored_overlay = False
    if prev_path_str:
        prev_path = Path(prev_path_str)
        if (
            prev_path.is_dir()
            and (prev_path / "app" / "main.py").is_file()
            and parse_version(prev_ver) > parse_version(b_ver)
        ):
            _write_json_atomic(
                active_file(),
                {
                    "version": prev_ver,
                    "path": str(prev_path.resolve()),
                    "status": "healthy",
                    "boot_attempts": 0,
                    "previous_version": b_ver,
                    "previous_path": "",
                    "updated_at": int(time.time()),
                },
            )
            target_ver = prev_ver
            restored_overlay = True

    if not restored_overlay:
        try:
            active_file().unlink(missing_ok=True)
        except OSError:
            pass
        target_ver = b_ver

    if on_event:
        try:
            on_event(
                f"回滚版本至 v{target_ver}",
                f"已从 v{settings.VERSION} 回滚至 v{target_ver}，正在重启服务",
            )
        except Exception:  # noqa: BLE001
            pass

    snap = _set_state(
        state="restarting",
        target_version=target_ver,
        progress_pct=100,
        message=f"已切换到 v{target_ver}，正在优雅重启服务…",
        error="",
        started_at=int(time.time()),
        finished_at=int(time.time()),
    )
    if on_restart:
        on_restart()
    return snap
