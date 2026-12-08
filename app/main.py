"""FastAPI 应用装配 + 静态资源托管。"""

from __future__ import annotations

from contextlib import asynccontextmanager
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import api, db, dns, repo, scheduler, security, settings, updater

log = logging.getLogger("cdt-management")
_uvicorn_server: Any = None
_restart_requested = False


def request_restart(delay: float = 0.6) -> None:
    """标记重启并在极短延迟后触发 Uvicorn 优雅退出，随后由 run() 原地 execv 拉起新版本。"""
    global _restart_requested
    _restart_requested = True

    def _trigger() -> None:
        time.sleep(max(0.1, delay))
        srv = _uvicorn_server
        if srv is not None:
            srv.should_exit = True
        else:
            # 兜底：若以非 run() 方式启动，发 SIGTERM 给自身让外部守护进程/容器拉起
            try:
                import signal

                os.kill(os.getpid(), signal.SIGTERM)
            except OSError:
                pass

    threading.Thread(target=_trigger, name="cdt-restart-trigger", daemon=True).start()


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
        updater.mark_boot_healthy()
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

    app.state.request_restart = request_restart
    api.register(app)

    static = _static_dir()
    if static is not None:
        assets_dir = static / "assets"
        if assets_dir.exists():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        def _boot_script() -> str:
            """把后端真实设置注入 index.html，首屏直接用它，避免刷新时主题/皮肤闪一下。"""
            try:
                config = repo.get_settings()
                theme = config.get("theme") or "system"
                skin = config.get("skin") or "classic"
                if theme not in ("light", "dark", "system"):
                    theme = "system"
                if skin not in ("classic", "glass"):
                    skin = "classic"
            except Exception:
                theme, skin = "system", "classic"
            return (
                "<script>window.__BOOT_THEME__=" + json.dumps(theme)
                + ";window.__BOOT_SKIN__=" + json.dumps(skin) + ";</script>"
            )

        @app.get("/{full_path:path}")
        def spa(full_path: str):  # noqa: ANN202
            if full_path.startswith("api/"):
                return JSONResponse(status_code=404, content={"error": {"code": "not_found", "message": "接口不存在"}})
            candidate = (static / full_path).resolve()
            # is_relative_to 才是真正的目录包含判断；字符串 startswith 会放过 static2/ 这类同前缀目录
            if full_path and candidate.is_file() and candidate.is_relative_to(static.resolve()):
                return FileResponse(candidate)
            # 统一单套前端构建：由 window.__BOOT_SKIN__ 在首屏直接切换 classic / glass 皮肤
            entry = static / "index.html"
            html = entry.read_text(encoding="utf-8")
            return HTMLResponse(html.replace("<head>", "<head>" + _boot_script(), 1))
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


app = create_app()


def _exec_restart() -> None:
    """原地替换进程（保持容器 PID 1 不退出），重新走入口脚本加载激活的新版本。"""
    entrypoint = (os.environ.get("CDT_ENTRYPOINT") or "").strip()
    if entrypoint and Path(entrypoint).is_file():
        log.info("正在通过入口脚本原地重启：%s", entrypoint)
        os.execv(sys.executable, [sys.executable, entrypoint])

    # 裸机直接 python -m app.main 启动时的原地重启路径
    active = updater.read_active()
    if active and active.get("path"):
        target = Path(str(active["path"])).resolve()
        if (target / "app" / "main.py").is_file():
            os.chdir(str(target))
            old_pp = os.environ.get("PYTHONPATH") or ""
            os.environ["PYTHONPATH"] = f"{target}{os.pathsep}{old_pp}" if old_pp else str(target)
            os.environ["CDT_ACTIVE_OVERLAY"] = str(target)
            log.info("正在切换至在线升级目录原地重启：%s", target)
            os.execv(sys.executable, [sys.executable, "-m", "app.main"])

    builtin_dir = updater.builtin_app_dir()
    os.chdir(str(builtin_dir))
    os.environ.pop("CDT_ACTIVE_OVERLAY", None)
    log.info("正在切回内置目录原地重启：%s", builtin_dir)
    os.execv(sys.executable, [sys.executable, "-m", "app.main"])


def run() -> None:
    global _uvicorn_server
    import uvicorn

    # 直接传 app 对象，避免 uvicorn 再 import 一次 app.main（那样会重复建 app、重复初始化）
    config = uvicorn.Config(
        app,
        host=settings.LISTEN_HOST,
        port=settings.LISTEN_PORT,
        log_level=os.environ.get("CDT_LOG_LEVEL", "info").lower(),
        access_log=False,
    )
    server = uvicorn.Server(config)
    _uvicorn_server = server
    server.run()
    _uvicorn_server = None
    if _restart_requested:
        _exec_restart()


if __name__ == "__main__":
    run()
