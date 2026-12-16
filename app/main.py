"""FastAPI 应用装配 + 静态资源托管。"""

from __future__ import annotations

from contextlib import asynccontextmanager
import json
import logging
import os
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import api, db, dns, repo, scheduler, security, settings

log = logging.getLogger("cdt-guard")


def _static_dir() -> Path | None:
    candidates = [
        Path(__file__).resolve().parent / "static",
        Path(__file__).resolve().parent.parent / "web" / "dist",
    ]
    for path in candidates:
        if (path / "index.html").exists():
            return path
    return None


def create_app() -> FastAPI:
    settings.ensure_dirs()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-5s [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    db.init_db()
    _bootstrap_admin()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        # 老版本把域名直接写在换班组上，启动时接进绑定表（只接还没绑过的）
        try:
            config = repo.get_settings()
            dns.sync_registry(config)
            dns.adopt_legacy(config)
        except Exception:  # noqa: BLE001
            log.exception("DNS 绑定初始化失败，等待下次对账重试")
        scheduler.start()
        log.info("%s v%s 已启动，数据目录 %s", settings.BRAND, settings.VERSION, settings.DATA_DIR)
        try:
            yield
        finally:
            scheduler.stop()

    app = FastAPI(
        title=settings.BRAND,
        version=settings.VERSION,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    # 启用 GZip 压缩：静态 JS/CSS 与 /api/v1/overview 响应体积直降约 70%
    app.add_middleware(GZipMiddleware, minimum_size=500)

    @app.middleware("http")
    async def _security_headers(request: Request, call_next):  # noqa: ANN001, ANN202
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        path = request.url.path
        if path.startswith("/assets/"):
            # Vite 内容哈希产物不可变，开启强缓存实现二次打开 0ms 网络延迟
            response.headers.setdefault("Cache-Control", "public, max-age=31536000, immutable")
        elif "text/html" in (response.headers.get("content-type") or ""):
            response.headers.setdefault("Cache-Control", "no-cache")
        return response

    api.register(app)

    static = _static_dir()
    if static is not None:
        assets_dir = static / "assets"
        if assets_dir.exists():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        def _boot_script() -> str:
            """把后端真实主题设置注入 index.html，首屏直接用它，避免刷新时主题闪一下。"""
            try:
                config = repo.get_settings()
                theme = config.get("theme") or "system"
                if theme not in ("light", "dark", "system"):
                    theme = "system"
            except Exception:
                theme = "system"
            return "<script>window.__BOOT_THEME__=" + json.dumps(theme) + ";</script>"

        _index_cache: tuple[int, str] | None = None

        @app.get("/{full_path:path}")
        def spa(full_path: str):  # noqa: ANN202
            nonlocal _index_cache
            if full_path.startswith("api/"):
                return JSONResponse(status_code=404, content={"error": {"code": "not_found", "message": "接口不存在"}})
            candidate = (static / full_path).resolve()
            # is_relative_to 才是真正的目录包含判断；字符串 startswith 会放过 static2/ 这类同前缀目录
            if full_path and candidate.is_file() and candidate.is_relative_to(static.resolve()):
                return FileResponse(candidate)
            # 统一单套「墨池 · Claude (Inkpond)」前端构建
            entry = static / "index.html"
            mtime_ns = entry.stat().st_mtime_ns
            if _index_cache is None or _index_cache[0] != mtime_ns:
                _index_cache = (mtime_ns, entry.read_text(encoding="utf-8"))
            return HTMLResponse(_index_cache[1].replace("<head>", "<head>" + _boot_script(), 1))
    else:

        @app.get("/")
        def placeholder():  # noqa: ANN202
            return JSONResponse(
                {
                    "message": "前端资源未构建。开发时请先 npm run build，或直接用 Vite dev server。",
                    "hint": "cd web && npm install && npm run build",
                },
                status_code=503,
            )

    return app


def _bootstrap_admin() -> None:
    """支持用环境变量跳过初始化向导（适合无人值守部署）。"""
    if repo.get_setting("initialized") == "1":
        return
    username = settings.BOOTSTRAP_USERNAME
    password = settings.BOOTSTRAP_PASSWORD
    if not username or not password:
        return
    if len(password) < 10:
        log.warning("CDT_ADMIN_PASSWORD 少于 10 个字符，忽略自动初始化")
        return
    repo.set_settings(
        {
            "admin_username": username,
            "admin_password": security.hash_password(password),
            "initialized": "1",
        }
    )
    log.info("已根据环境变量创建管理员 %s", username)


def _drop_privileges_if_root() -> None:
    """容器以 root 启动时先修正 /data 属主，再降权到非 root 用户运行。"""
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        return
    if os.environ.get("CDT_ALLOW_ROOT") == "1":
        return
    try:
        uid = int(os.environ.get("PUID") or "10001")
        gid = int(os.environ.get("PGID") or "10001")
    except ValueError:
        uid, gid = 10001, 10001
    if uid <= 0:
        return
    data_dir = settings.DATA_DIR
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chown(data_dir, uid, gid)
        except OSError:
            pass
        for root_dir, dirs, files in os.walk(data_dir):
            for name in (*dirs, *files):
                target = os.path.join(root_dir, name)
                if not os.path.islink(target):
                    try:
                        os.chown(target, uid, gid)
                    except OSError:
                        pass
    except OSError:
        pass
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)
    os.environ["HOME"] = "/home/cdt" if uid == 10001 else "/tmp"


def run() -> None:
    import uvicorn

    _drop_privileges_if_root()
    application = create_app()
    uvicorn.run(
        application,
        host=settings.LISTEN_HOST,
        port=settings.LISTEN_PORT,
        log_level=os.environ.get("CDT_LOG_LEVEL", "info").lower(),
        access_log=False,
    )


if __name__ == "__main__":
    run()
else:
    app = create_app()
