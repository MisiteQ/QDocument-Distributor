"""
QDD - Document Distributor
FastAPI main entry. Run:
    python main.py
Then open http://localhost:8000
"""
import os
import io
import sys
import json
import string
import hashlib
import secrets
import time
import threading
import zipfile
from pathlib import Path
from typing import List
from urllib.parse import quote

from fastapi import (FastAPI, UploadFile, File, HTTPException, Query,
                     Depends, Header, Request)
from starlette.background import BackgroundTask
from fastapi.responses import FileResponse, StreamingResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# Ensure this backend directory is importable regardless of how we are launched
# (portable embedded Python does not add the working directory to sys.path).
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from config import load_config, save_config, get_scan_roots, DATA_DIR
from scanner import scan_files, filter_files
from exporter import export_to_excel
from users import (load_users, save_users, verify_user, find_user, set_password,
                   verify_password)

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
CACHE_PATH = DATA_DIR / "scan_cache.json"   # 持久化扫描结果，避免每次启动重新扫描


def get_version() -> str:
    """版本号来源：QDD_VERSION 环境变量 → VERSION 文件 → dev。

    fpk 的版本由 manifest 决定，cmd/main 启动时把同一个值通过环境变量传进来，
    保证「页面显示的版本」与「应用中心显示的版本」永远一致。
    """
    v = os.environ.get("QDD_VERSION", "").strip()
    if v:
        return v
    for p in (BASE_DIR.parent / "VERSION", BASE_DIR / "VERSION"):
        try:
            if p.is_file():
                return (p.read_text(encoding="utf-8").strip() or "dev")
        except OSError:
            pass
    return "dev"


VERSION = get_version()

# 统一网关前缀：桌面 / 域名 / 中继访问经 /app/<应用名>/ 转发。
# 各版本网关有的剥前缀、有的原样透传，这里统一剥一次，两种形态都能正确路由。
GATEWAY_PREFIX = "/app/" + (os.environ.get("QDD_APPNAME", "qdd").strip().lower() or "qdd")

app = FastAPI(title="QDD - Document Distributor", version=VERSION)

# TCP 监听管理器，由 server.py 启动时注入（TcpManager 实例 + 桌面入口端口）。
# 仅 import main 直接跑（如调试）时为 None —— 此时端口固定，改配置不热切换。
tcp_manager = None
tcp_desktop_port = 9585


def _strip_gateway_prefix(path: str) -> str:
    """剥掉统一网关可能保留的 /app/<appname> 前缀。

    飞牛桌面 / 域名访问经统一网关转发时，部分版本会把 /app/qdd/... 原样
    透传给后端，部分版本会剥掉前缀只留 /...。这里统一剥一次，两种形态都能
    正确路由；局域网直连端口时路径本来就没有前缀，不受影响。
    """
    if path == GATEWAY_PREFIX:
        return "/"
    if path.startswith(GATEWAY_PREFIX + "/"):
        return path[len(GATEWAY_PREFIX):] or "/"
    # 浏览器预扫描可能在 <base> 注入生效前，按 /app/ 基准抢先发出资源请求
    # （如 /app/vendor/vue.global.prod.js）。这类请求本质是本应用的资源，
    # 剥掉 /app/ 后一并兜底，避免控制台留下一片误导性的 404。
    if path.startswith("/app/"):
        stripped = path[len("/app/"):]
        seg = stripped.split("/", 1)[0]
        if seg == "vendor" or seg.endswith(
                (".css", ".js", ".png", ".ico", ".svg", ".json", ".woff2")):
            return "/" + stripped
    return path


@app.middleware("http")
async def gateway_and_cache(request: Request, call_next):
    path = request.scope.get("path", "")
    stripped = _strip_gateway_prefix(path)
    if stripped != path:
        request.scope["path"] = stripped
    response = await call_next(request)
    response.headers["X-QDD-Version"] = VERSION
    if not stripped.startswith("/api/"):
        # 入口页与静态资源一律不缓存：升级后浏览器必须立刻拿到新代码，
        # 否则会出现「新包装上了、页面还是旧的」。
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


# in-memory cache of last scan (avoids re-walking disk on every filter request)
_scan_cache: list[dict] = []
_dir_cache: list[str] = []
_scan_at: float = 0.0

# 扫描状态机：扫描可能耗时数分钟（NAS 大容量卷），接口不能同步阻塞等待，
# 由后台线程跑、前端轮询进度。
_scan_lock = threading.Lock()
_scan_state = {"running": False, "count": 0, "error": "", "started_at": 0.0}
_boot_started = False


def _rules_sig() -> str:
    """关键词分类规则指纹：规则变化后旧缓存的 keyword_category 全部失效，需重扫。"""
    try:
        rules = load_config().get("keyword_rules", [])
        return hashlib.md5(json.dumps(rules, ensure_ascii=False,
                                      sort_keys=True).encode("utf-8")).hexdigest()
    except Exception:
        return ""


def _save_cache() -> None:
    try:
        CACHE_PATH.write_text(
            json.dumps({"scanned_at": int(_scan_at), "files": _scan_cache,
                        "dirs": _dir_cache, "rules_sig": _rules_sig()},
                       ensure_ascii=False),
            encoding="utf-8")
    except Exception:
        pass


def _load_cache() -> bool:
    """Load persisted scan result on startup so we don't re-scan every launch."""
    global _scan_cache, _dir_cache, _scan_at
    if CACHE_PATH.exists():
        try:
            data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
            _scan_cache = data.get("files", [])
            _dir_cache = data.get("dirs", [])
            _scan_at = data.get("scanned_at", 0)
            # 缓存生成时的规则与当前规则不一致 -> 判为过期，由调用方触发重扫
            if data.get("rules_sig") != _rules_sig():
                return False
            return True
        except Exception:
            pass
    return False


def do_scan_internal() -> int:
    """Scan all roots, refresh in-memory cache, persist to disk. Returns file count."""
    global _scan_cache, _dir_cache, _scan_at
    cfg = load_config()
    _scan_cache = scan_files(cfg)
    roots = [os.path.realpath(r) for r in get_scan_roots(cfg) if os.path.isdir(r)]
    _dir_cache = []
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(root):
            rel = os.path.relpath(dirpath, root)
            if rel != ".":
                _dir_cache.append(rel.replace("\\", "/"))
    _scan_at = time.time()
    _save_cache()
    return len(_scan_cache)


def _scheduler_loop() -> None:
    """Background daemon: re-scan every scan_interval_hours (0 disables)."""
    while True:
        try:
            cfg = load_config()
            hours = float(cfg.get("scan_interval_hours", 3) or 0)
            time.sleep(max(hours, 0.1) * 3600)
            if hours > 0:
                do_scan_internal()
        except Exception:
            time.sleep(3600)


def _scan_worker() -> None:
    try:
        count = do_scan_internal()
        _scan_state.update(running=False, count=count, error="")
    except Exception as exc:  # 后台线程的异常必须自己消化，否则状态永远停在 running
        _scan_state.update(running=False, error=str(exc)[:300] or "扫描失败")


def start_scan_async() -> bool:
    """开始一次后台扫描；已在扫描中则返回 False（不重复排队）。"""
    with _scan_lock:
        if _scan_state["running"]:
            return False
        _scan_state.update(running=True, count=0, error="", started_at=time.time())
    threading.Thread(target=_scan_worker, daemon=True, name="qdd-scan").start()
    return True


def _initial_scan() -> None:
    """启动时加载已保存的扫描结果；缓存缺失或由旧版本生成时才重新全量扫描。

    注意：这里必须是后台线程。旧版在 uvicorn 启动前同步扫全盘，
    NAS 上扫描大容量卷要几分钟，期间桌面入口只会看到 502 / 超时。
    """
    try:
        cache_ok = _load_cache()
        stale = (not cache_ok) or (not _scan_cache) \
            or any("root" not in f for f in _scan_cache[:200])
    except Exception:
        stale = True
    if stale:
        start_scan_async()


def startup_once() -> None:
    """两个监听入口（TCP + 套接字）共用同一个 app，启动事件会各触发一次，
    用标记保证首扫与定时线程只起一份。"""
    global _boot_started
    with _scan_lock:
        if _boot_started:
            return
        _boot_started = True
    threading.Thread(target=_initial_scan, daemon=True, name="qdd-init-scan").start()
    threading.Thread(target=_scheduler_loop, daemon=True, name="qdd-scheduler").start()


@app.on_event("startup")
def _on_startup() -> None:
    startup_once()


# ---------- auth (multi-user login & sessions) ----------
_sessions: dict = {}   # token -> username


def get_current_user(x_qdd_token: str = Header(default="")):
    """Validate the login session token and return the username."""
    username = _sessions.get(x_qdd_token)
    if not username:
        raise HTTPException(status_code=401, detail="未登录或会话已过期，请重新登录")
    return username


def get_user_allowed_roots(username: str) -> list:
    """Directories the user may access. Admin sees all scan roots (incl. upload).
    Values are normalized (Path.resolve) so they match the scan cache's root field
    regardless of slash style in the stored config."""
    users = load_users()
    for u in users.get("users", []):
        if u["username"] == username:
            if u["role"] == "admin":
                cfg = load_config()
                return [str(Path(r).resolve()) for r in get_scan_roots(cfg) if r]
            return [str(Path(r.strip()).resolve())
                    for r in u.get("allowed_roots", []) if r and r.strip()]
    return []


def _ensure_admin(username: str) -> None:
    users = load_users()
    for u in users.get("users", []):
        if u["username"] == username and u["role"] == "admin":
            return
    raise HTTPException(status_code=403, detail="仅管理员可执行此操作")


class LoginBody(BaseModel):
    username: str = ""
    password: str = ""


@app.post("/api/login")
def login(body: LoginBody):
    u = verify_user(body.username.strip(), body.password)
    if not u:
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    token = secrets.token_hex(16)
    _sessions[token] = u["username"]
    return {"token": token, "username": u["username"], "role": u["role"]}


@app.get("/api/status")
def status():
    """Public: lets the frontend know it must show a login page."""
    return {"auth_required": True}


# ---------- my directories (for normal users) ----------
@app.get("/api/my_dirs")
def my_dirs(user: str = Depends(get_current_user)):
    return {"dirs": get_user_allowed_roots(user)}


# ---------- config (admin only) ----------
class ConfigBody(BaseModel):
    scan_roots: list = []
    upload_dir: str = ""
    api_token: str = ""
    keyword_rules: list = []
    scan_depth: int = 0
    exclude_hidden: bool = True
    scan_upload: bool = True
    scan_interval_hours: float = 3.0
    web_port: int = -1          # -1 = 未提交（保持不变）；0 = 关闭直连；1-65535 = 端口


@app.get("/api/config")
def get_config(user: str = Depends(get_current_user)):
    _ensure_admin(user)
    cfg = load_config()
    return cfg


@app.post("/api/config")
def update_config(body: ConfigBody, user: str = Depends(get_current_user)):
    _ensure_admin(user)
    cfg = load_config()
    cfg["scan_roots"] = [s.strip() for s in body.scan_roots if s and s.strip()]
    cfg["scan_root"] = cfg["scan_roots"][0] if cfg["scan_roots"] else ""
    cfg["upload_dir"] = body.upload_dir.strip()
    cfg["api_token"] = body.api_token.strip()
    cfg["keyword_rules"] = body.keyword_rules
    cfg["scan_depth"] = body.scan_depth
    cfg["exclude_hidden"] = body.exclude_hidden
    cfg["scan_upload"] = bool(body.scan_upload)
    cfg["scan_interval_hours"] = max(float(body.scan_interval_hours or 0), 0)
    # 网页直连端口：先落盘再热切换；新端口绑定失败则回滚配置并向报名错误
    old_port = int(cfg.get("web_port") or 0)
    new_port = int(body.web_port)
    if new_port >= 0:
        if new_port != 0 and not (1 <= new_port <= 65535):
            raise HTTPException(status_code=400,
                                detail="端口范围 1-65535（0 表示关闭直连）")
        cfg["web_port"] = new_port
        save_config(cfg)
        if tcp_manager is not None and new_port != old_port:
            try:
                tcp_manager.change_web(new_port)
            except OSError as exc:
                cfg["web_port"] = old_port
                save_config(cfg)
                raise HTTPException(
                    status_code=400,
                    detail=f"端口 {new_port} 绑定失败（{exc}），已保留原端口 {old_port}")
    else:
        save_config(cfg)
    return {"ok": True, "web_port": int(cfg.get("web_port") or 0)}


# ---------- scan (any logged-in user may trigger a scan; cache is shared and permission-filtered on query) ----------
@app.post("/api/scan")
def do_scan(user: str = Depends(get_current_user)):
    """启动后台扫描并立即返回。扫描可能持续数分钟，同步等待会被网关判超时。"""
    started = start_scan_async()
    return {"started": started, "running": True}


@app.get("/api/scan_status")
def scan_status(user: str = Depends(get_current_user)):
    with _scan_lock:
        return {
            "running": bool(_scan_state["running"]),
            "count": int(_scan_state["count"]),
            "error": _scan_state["error"],
            "scanned_at": int(_scan_at),
            "files": len(_scan_cache),
        }


def _files_payload(user: str, q: str = "", category: str = "",
                   kw_category: str = "", date_from: str = "",
                   date_to: str = "", size_min: int = 0, size_max: int = 0,
                   root: str = "", page: int = 1, page_size: int = 50) -> dict:
    """筛选 + 分页，返回 /api/files 的完整响应体（bootstrap 复用同一份逻辑）。"""
    allowed = get_user_allowed_roots(user)
    if not allowed:
        return {"total": 0, "items": [], "dirs": [], "subdirs": [], "scanned_at": 0,
                "page": page, "page_size": page_size, "categories": [],
                "kw_categories": []}
    if root and root not in allowed:
        raise HTTPException(status_code=403, detail="无权访问该目录")
    scope = [root] if root else allowed
    scoped = [f for f in _scan_cache if f.get("root") in scope]
    items = filter_files(scoped, q, category, kw_category,
                         date_from, date_to, size_min, size_max)
    # when searching by name, also return matching folders (name contains q)
    matched_dirs = []
    ql = q.strip().lower()
    if ql:
        for d in _dir_cache:
            base = os.path.basename(d).lower()
            if ql in base or ql in d.lower():
                matched_dirs.append(d)
        matched_dirs.sort()
    total = len(items)
    start = (page - 1) * page_size
    end = start + page_size
    # subdirs: direct child folders under the currently browsed directory q,
    # or root-level child folders of the selected root when q is empty
    subs = set()
    cur = q.strip().rstrip("/")
    if cur:
        prefix = cur + "/"
        for f in scoped:
            rel = f.get("rel_path", "")
            if rel.startswith(prefix):
                rest = rel[len(prefix):]
                if "/" in rest:
                    subs.add(cur + "/" + rest.split("/")[0])
    elif not cur:
        # root-level child folders: selected root, or all allowed roots (全部目录)
        for f in scoped:
            rel = f.get("rel_path", "")
            if "/" in rel:
                subs.add(rel.split("/")[0])
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": items[start:end],
        "dirs": matched_dirs,
        "subdirs": sorted(subs),
        "scanned_at": int(_scan_at),
        "categories": sorted({f["category"] for f in scoped}),
        "kw_categories": sorted({f["keyword_category"] for f in scoped if f["keyword_category"]}),
    }


@app.get("/api/files")
def list_files(
    q: str = "",
    category: str = "",
    kw_category: str = "",
    date_from: str = "",
    date_to: str = "",
    size_min: int = 0,
    size_max: int = 0,
    root: str = "",
    page: int = 1,
    page_size: int = 50,
    user: str = Depends(get_current_user),
):
    return _files_payload(user, q, category, kw_category, date_from, date_to,
                          size_min, size_max, root, page, page_size)


def _stats_payload(user: str, root: str = "") -> dict:
    """按类型 / 关键词分类统计（bootstrap 复用同一份逻辑）。"""
    allowed = get_user_allowed_roots(user)
    if root and root not in allowed:
        raise HTTPException(status_code=403, detail="无权访问该目录")
    scope = [root] if root else allowed
    scoped = [f for f in _scan_cache if f.get("root") in scope] if scope else []
    by_cat: dict = {}
    by_kw: dict = {}
    for f in scoped:
        by_cat[f["category"]] = by_cat.get(f["category"], 0) + 1
        kw = f.get("keyword_category")
        if kw:
            by_kw[kw] = by_kw.get(kw, 0) + 1
    return {"total": len(scoped), "by_category": by_cat, "by_kw": by_kw}


@app.get("/api/stats")
def stats(root: str = "", user: str = Depends(get_current_user)):
    """Return counts grouped by file-type category and by keyword category.
    Scope is the user's current directory (if root given) or all allowed dirs."""
    return _stats_payload(user, root)


@app.get("/api/bootstrap")
def bootstrap(user: str = Depends(get_current_user)):
    """首屏聚合接口：一次请求拿到目录列表、首页文件与统计。

    飞牛统一网关对并发转发不可靠 —— 首屏并发发出的多个接口会一起悬住，
    表现为从桌面点开应用后一直转圈。前端首屏因此只发这一个请求。
    """
    rec = None
    for u in load_users().get("users", []):
        if u["username"] == user:
            rec = u
            break
    role = (rec or {}).get("role", "user")
    dirs = get_user_allowed_roots(user)
    root = "" if role == "admin" else (dirs[0] if dirs else "")
    web_port = int(load_config().get("web_port") or 0)
    return {
        "username": user,
        "role": role,
        "version": VERSION,
        "dirs": dirs,
        "root": root,
        "web_port": web_port,
        "web_listening": bool(tcp_manager is None or tcp_manager.listening_ports()),
        "desktop_port": int(tcp_desktop_port or 9585),
        "files": _files_payload(user, root=root),
        "stats": _stats_payload(user, root),
    }


@app.get("/api/health")
def health():
    """探活（网关 / 应用中心 / 运维脚本用，不鉴权）。"""
    return {"ok": True, "version": VERSION, "files": len(_scan_cache),
            "scanned_at": int(_scan_at), "scanning": bool(_scan_state["running"])}


class PasswordBody(BaseModel):
    old_password: str = ""
    new_password: str = ""


@app.post("/api/change_password")
def change_password(body: PasswordBody, user: str = Depends(get_current_user)):
    """修改自己的密码（含默认管理员）。

    旧版 admin 密码无法修改 —— NAS 上默认 admin/admin123 暴露在局域网
    是真实风险，所以单独开这个口，同时保留「默认管理员不可被他人改」的约束。
    """
    if len(body.new_password) < 6:
        raise HTTPException(status_code=400, detail="新密码至少 6 位")
    if not verify_password(user, body.old_password):
        raise HTTPException(status_code=400, detail="原密码不正确")
    users = load_users()
    target = None
    for u in users.get("users", []):
        if u["username"] == user:
            target = u
            break
    if not target:
        raise HTTPException(status_code=404, detail="用户不存在")
    set_password(target, body.new_password)
    save_users(users)
    return {"ok": True}


class RenameBody(BaseModel):
    old_password: str = ""
    new_username: str = ""


@app.post("/api/rename_username")
def rename_username(body: RenameBody, user: str = Depends(get_current_user)):
    """修改自己的账号名（含默认管理员 admin）。

    安全闸：必须提供**当前密码**，防止会话被劫持后改名锁死管理员。
    改名后前端需要更新 localStorage 中的 username；当前 token 继续有效
    （token 映射的是 session → username，改名不影响）。
    """
    new_name = (body.new_username or "").strip()
    if len(new_name) < 2 or len(new_name) > 32:
        raise HTTPException(status_code=400, detail="账号长度 2–32 字符")
    if not verify_password(user, body.old_password):
        raise HTTPException(status_code=400, detail="当前密码不正确")
    users = load_users()
    target = None
    for u in users.get("users", []):
        if u["username"] == user:
            target = u
        elif u["username"] == new_name:
            raise HTTPException(status_code=400, detail=f"账号 {new_name} 已存在")
    if not target:
        raise HTTPException(status_code=404, detail="用户不存在")
    if new_name == user:
        return {"ok": True, "username": new_name}   # 名字没变，直接返回
    target["username"] = new_name
    save_users(users)
    # session 里的用户名也更新，保证同 token 后续请求能命中新名字
    token = None
    for t, name in list(_sessions.items()):
        if name == user:
            _sessions[t] = new_name
            token = t
    return {"ok": True, "username": new_name, "token": token}


def _is_under(real: str, base: str) -> bool:
    """True if `real` (absolute, realpath'd) is inside `base` directory."""
    if not base:
        return False
    try:
        return Path(real).is_relative_to(Path(base))
    except ValueError:
        return False


# 文件接口统一安全闸（飞牛审核要求）：真实路径必须落在 /vol* 存储卷内。
# 防止旧配置误填 /、/etc 等系统路径后，download / zip / upload 被用来读 /etc/shadow。
def _is_inside_vol(real: str) -> bool:
    """规范化路径后必须位于某个 /vol* 存储卷下。Windows 直跑时不限制。"""
    if os.name == "nt":
        return True
    if not real:
        return False
    import glob
    r = os.path.realpath(real)
    for v in glob.glob("/vol*"):
        if not os.path.isdir(v):
            continue
        vr = os.path.realpath(v)
        if r == vr or r.startswith(vr + "/"):
            return True
    return False


def _allowed_bases(cfg: dict) -> list:
    """All directories a file may be served from: scan roots + (if enabled) upload dir."""
    bases = []
    for r in cfg.get("scan_roots", []):
        if r and r.strip():
            bases.append(os.path.realpath(r))
    if cfg.get("scan_upload", True):
        up = (cfg.get("upload_dir") or "").strip()
        if up:
            bases.append(os.path.realpath(up))
    return bases


# ---------- download ----------
@app.get("/api/download")
def download(path: str = Query(...), user: str = Depends(get_current_user)):
    return _download_impl(path, user)


class DownloadBody(BaseModel):
    path: str


@app.post("/api/download")
def download_post(body: DownloadBody, user: str = Depends(get_current_user)):
    """POST 版本：文件下载统一走请求体，避免超长 URL 被网关 414 拒绝。"""
    return _download_impl(body.path, user)


def _download_impl(path: str, user: str):
    bases = get_user_allowed_roots(user)
    real = os.path.realpath(path)
    # 安全: only allow files the user is permitted to access
    if not any(_is_under(real, b) for b in bases):
        raise HTTPException(status_code=403, detail="无权访问该路径")
    # 安全闸（飞牛审核）：真实路径必须在 /vol* 存储卷内
    if not _is_inside_vol(real):
        raise HTTPException(status_code=403, detail="仅允许访问存储卷 /vol* 下的文件")
    if not os.path.isfile(real):
        raise HTTPException(status_code=404, detail="文件不存在")
    filename = os.path.basename(real)
    return FileResponse(real, filename=filename,
                        media_type="application/octet-stream")


# ---------- batch download (zip) ----------
@app.get("/api/download_zip")
def download_zip(paths: List[str] = Query(default=[]),
                 user: str = Depends(get_current_user)):
    return _zip_impl(paths, user)


class ZipBody(BaseModel):
    paths: List[str] = []


@app.post("/api/download_zip")
def download_zip_post(body: ZipBody, user: str = Depends(get_current_user)):
    """POST 版本：批量打包走 JSON 请求体（几十个长路径拼 URL 会被 nginx 414）。"""
    return _zip_impl(body.paths, user)


def _zip_impl(paths: List[str], user: str):
    if not paths:
        raise HTTPException(status_code=400, detail="未选择任何文件")
    bases = get_user_allowed_roots(user)
    stream = io.BytesIO()
    added = 0
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in paths:
            real = os.path.realpath(p)
            if not any(_is_under(real, b) for b in bases):
                continue
            # 安全闸：必须落在 /vol* 下
            if not _is_inside_vol(real):
                continue
            if not os.path.isfile(real):
                continue
            try:
                arc = os.path.basename(real)
                for b in bases:
                    if _is_under(real, b):
                        arc = os.path.relpath(real, b)
                        break
                zf.write(real, arc)
                added += 1
            except Exception:
                continue
    if added == 0:
        raise HTTPException(status_code=404, detail="没有可打包的文件")
    stream.seek(0)
    fname = f"QDD_selected_{int(time.time())}.zip"
    return StreamingResponse(
        iter([stream.getvalue()]),
        media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}"},
    )


# ---------- batch download: async zip job with real progress ----------
# 大批量打包（几百上千个文件）同步请求会让浏览器一直干等甚至超时，
# 改成后台任务：前端轮询 done/total 显示「打包中 12/300」，完成后单独下载。
_ZIP_JOB_EXPIRE = 3600          # 任务与临时文件保留 1 小时
_zip_jobs: dict = {}
_zip_jobs_lock = threading.Lock()


def _zip_jobs_purge() -> None:
    now = time.time()
    with _zip_jobs_lock:
        for jid in list(_zip_jobs):
            job = _zip_jobs[jid]
            if now - job.get("created", now) > _ZIP_JOB_EXPIRE:
                path = job.get("file")
                if path:
                    try:
                        os.remove(path)
                    except OSError:
                        pass
                _zip_jobs.pop(jid, None)


def _zip_job_worker(job_id: str, paths: list, bases: list) -> None:
    job = _zip_jobs.get(job_id)
    if job is None:
        return
    tmp_path = job["file"]
    try:
        with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for p in paths:
                if job.get("cancel"):
                    job["status"] = "canceled"
                    break
                real = os.path.realpath(p)
                try:
                    if not any(_is_under(real, b) for b in bases):
                        continue
                    if not _is_inside_vol(real):
                        continue
                    if not os.path.isfile(real):
                        continue
                    arc = os.path.basename(real)
                    for b in bases:
                        if _is_under(real, b):
                            arc = os.path.relpath(real, b)
                            break
                    zf.write(real, arc)
                    job["added"] = job.get("added", 0) + 1
                except Exception:
                    continue
                finally:
                    job["done"] = job.get("done", 0) + 1
        if job.get("status") != "canceled":
            job["status"] = "done" if job.get("added") else "error"
            if not job.get("added"):
                job["error"] = "没有可打包的文件"
            else:
                try:
                    job["size"] = os.path.getsize(tmp_path)
                except OSError:
                    job["size"] = 0
    except Exception as exc:  # noqa: BLE001 - 后台线程异常必须自消化
        job["status"] = "error"
        job["error"] = str(exc)[:300] or "打包失败"
    finally:
        if job.get("status") == "canceled":
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            job["file"] = ""
        job["finished_at"] = time.time()


@app.post("/api/zipjob")
def zipjob_create(body: ZipBody, user: str = Depends(get_current_user)):
    """创建打包任务，立即返回 job_id；前端轮询进度。"""
    if not body.paths:
        raise HTTPException(status_code=400, detail="未选择任何文件")
    _zip_jobs_purge()
    bases = get_user_allowed_roots(user)
    valid = []
    for p in body.paths:
        real = os.path.realpath(p)
        if any(_is_under(real, b) for b in bases) \
                and _is_inside_vol(real) \
                and os.path.isfile(real):
            valid.append(real)
    if not valid:
        raise HTTPException(status_code=404, detail="没有可打包的文件")
    job_id = secrets.token_hex(8)
    with _zip_jobs_lock:
        _zip_jobs[job_id] = {
            "total": len(valid), "done": 0, "added": 0,
            "status": "packing", "error": "", "cancel": False,
            "file": os.path.join(str(DATA_DIR), f"zipjob_{job_id}.zip"),
            "size": 0, "created": time.time(),
        }
    threading.Thread(target=_zip_job_worker, args=(job_id, valid, bases),
                     daemon=True).start()
    return {"job_id": job_id, "total": len(valid)}


@app.get("/api/zipjob/{job_id}")
def zipjob_status(job_id: str, user: str = Depends(get_current_user)):
    job = _zip_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="任务不存在或已过期")
    total = job.get("total", 0) or 1
    return {
        "status": job.get("status", "packing"),
        "total": job.get("total", 0),
        "done": job.get("done", 0),
        "added": job.get("added", 0),
        "size": job.get("size", 0),
        "error": job.get("error", ""),
        "percent": min(100, int(job.get("done", 0) * 100 / total)),
    }


@app.post("/api/zipjob/{job_id}/cancel")
def zipjob_cancel(job_id: str, user: str = Depends(get_current_user)):
    job = _zip_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="任务不存在或已过期")
    job["cancel"] = True
    return {"canceled": True}


@app.get("/api/zipjob/{job_id}/download")
def zipjob_download(job_id: str, user: str = Depends(get_current_user)):
    job = _zip_jobs.get(job_id)
    if not job or job.get("status") != "done":
        raise HTTPException(status_code=404, detail="打包尚未完成")
    path = job.get("file") or ""
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="打包文件已被清理")

    def _cleanup() -> None:
        try:
            os.remove(path)
        except OSError:
            pass
        with _zip_jobs_lock:
            _zip_jobs.pop(job_id, None)

    fname = f"QDD_selected_{int(time.time())}.zip"
    return FileResponse(
        path, filename=fname, media_type="application/zip",
        background=BackgroundTask(_cleanup),
    )


# ---------- export ----------
@app.get("/api/export")
def export(
    q: str = "",
    category: str = "",
    kw_category: str = "",
    date_from: str = "",
    date_to: str = "",
    size_min: int = 0,
    size_max: int = 0,
    user: str = Depends(get_current_user),
):
    return _export_impl(q, category, kw_category, date_from, date_to,
                        size_min, size_max, user)


class ExportBody(BaseModel):
    q: str = ""
    category: str = ""
    kw_category: str = ""
    date_from: str = ""
    date_to: str = ""
    size_min: int = 0
    size_max: int = 0
    paths: List[str] = []   # 已勾选的文件路径；非空时只导出这些文件
    root: str = ""          # 当前浏览的根目录；非空时只导出该目录范围


@app.post("/api/export")
def export_post(body: ExportBody, user: str = Depends(get_current_user)):
    """POST 版本：导出走 JSON 请求体，避免网关 414 / 鉴权头缺失。"""
    return _export_impl(body.q, body.category, body.kw_category,
                        body.date_from, body.date_to,
                        body.size_min, body.size_max, user,
                        paths=body.paths, root=body.root)


def _export_impl(q, category, kw_category, date_from, date_to,
                 size_min, size_max, user, paths=None, root=""):
    allowed = get_user_allowed_roots(user)
    if root and root in allowed:
        allowed = [root]
    scoped = [f for f in _scan_cache if f.get("root") in allowed] if allowed else []
    if paths:
        # 只导出用户勾选的文件（且必须在授权范围内）
        wanted = {os.path.realpath(p) for p in paths}
        items = [f for f in scoped if os.path.realpath(f.get("path", "")) in wanted]
    else:
        items = filter_files(scoped, q, category, kw_category,
                             date_from, date_to, size_min, size_max)
    if not items:
        raise HTTPException(status_code=400, detail="没有可导出的数据")
    data = export_to_excel(items)
    fname = f"QDD_export_{int(time.time())}.xlsx"
    return StreamingResponse(
        iter([data]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}"},
    )


# ---------- upload ----------
@app.post("/api/upload")
async def upload(files: list[UploadFile] = File(...),
                 user: str = Depends(get_current_user)):
    cfg = load_config()
    upload_dir = cfg.get("upload_dir", "").strip()
    if not upload_dir or not os.path.isdir(upload_dir):
        raise HTTPException(status_code=400, detail="上传目录未配置或不存在")
    # 安全闸（飞牛审核）：上传目录必须在 /vol* 存储卷内
    if not _is_inside_vol(upload_dir):
        raise HTTPException(status_code=403, detail="上传目录必须位于存储卷 /vol* 下")
    up_base = Path(upload_dir).resolve()
    saved = []
    for f in files:
        dest = (up_base / (f.filename or "")).resolve()
        # prevent path traversal: resolved path must stay inside upload_dir
        if not _is_under(str(dest), str(up_base)):
            continue
        try:
            with dest.open("wb") as out:
                while chunk := await f.read(1024 * 1024):
                    out.write(chunk)
        except OSError:
            continue
        saved.append(f.filename)
    return {"ok": True, "saved": saved, "count": len(saved)}


# ---------- dir browser (for picking scan/upload dir in UI) ----------
@app.get("/api/browse")
def browse(path: str = Query(""), user: str = Depends(get_current_user)):
    """List subdirectories of a given path, for the config picker.

    安全约束（飞牛审核要求）：
    - 只允许列出 /vol* 存储卷下的目录，禁止访问 /、/etc、/usr 等系统路径。
    - 规范化路径后按真实路径校验，防止 ../ 与符号链接绕过。
    - 空路径返回 /vol* 存储卷列表（不再回落到 /）。
    """
    _ensure_admin(user)

    if os.name == "nt":
        # Windows 开发机：保留盘符根行为（审核不涉及）
        roots = [f"{c}:\\" for c in string.ascii_uppercase
                 if os.path.exists(f"{c}:\\")]
        if not path.rstrip("/"):
            return {"path": "", "dirs": roots, "parent": ""}
        clean = path.rstrip("/")
        if len(clean) == 2 and clean[1] == ":":
            clean += "/"
        if not os.path.isdir(clean):
            raise HTTPException(status_code=404, detail="目录不存在")
        dirs = []
        try:
            base = clean if clean.endswith(("/", "\\")) else clean + "/"
            for name in sorted(os.listdir(clean)):
                full = base + name
                if os.path.isdir(full) and not name.startswith("."):
                    dirs.append(full.replace("\\", "/") + "/")
        except PermissionError:
            raise HTTPException(status_code=403, detail="无权限访问")
        parent = os.path.dirname(clean)
        if not parent:
            parent = clean[0] + ":/"
        return {"path": clean.replace("\\", "/") + "/",
                "dirs": dirs,
                "parent": parent.replace("\\", "/")}

    # ---- Linux / fnOS：严格限制在 /vol* 下 ----
    import glob

    def _is_allowed(p: str) -> bool:
        """规范化路径后必须落在某个 /vol* 卷根下。"""
        if not p:
            return False
        real = os.path.realpath(p)
        # 必须是 /vol<数字>/... 形态，且 real 本身被 /vol 卷覆盖
        vols = sorted(v for v in glob.glob("/vol*") if os.path.isdir(v))
        for v in vols:
            vreal = os.path.realpath(v)
            if real == vreal or real.startswith(vreal + "/"):
                return True
        return False

    if not path.rstrip("/"):
        # 根请求：只返回存储卷列表
        vols = sorted(p for p in glob.glob("/vol*") if os.path.isdir(p))
        if not vols:
            raise HTTPException(status_code=404, detail="未找到任何存储卷（/vol*）")
        return {"path": "", "dirs": [v + "/" for v in vols], "parent": ""}

    clean = os.path.normpath(path.rstrip("/"))
    # 必须先落在允许范围内，再读目录
    if not _is_allowed(clean):
        raise HTTPException(status_code=403,
                           detail="仅允许访问存储卷 /vol* 下的目录")
    if not os.path.isdir(clean):
        raise HTTPException(status_code=404, detail="目录不存在")

    dirs = []
    try:
        for name in sorted(os.listdir(clean)):
            full = os.path.join(clean, name)
            # 跳过隐藏目录、符号链接（符号链接可能指向卷外，必须拦下）
            if name.startswith("."):
                continue
            if os.path.islink(full):
                continue
            if os.path.isdir(full):
                # 二次校验每个子目录的真实路径仍在 /vol* 下
                if _is_allowed(full):
                    dirs.append(full.replace("\\", "/") + "/")
    except PermissionError:
        raise HTTPException(status_code=403, detail="无权限访问")

    # parent：当前目录在 /vol* 下时，父目录若落到卷根就回空（不再上探到 /）
    parent = os.path.dirname(clean)
    if parent == "/" or not _is_allowed(parent):
        parent = ""   # 卷根的「上一级」就是根请求
    return {"path": clean.replace("\\", "/") + "/",
            "dirs": dirs,
            "parent": parent.replace("\\", "/")}


# ---------- admin: user management ----------
class UserBody(BaseModel):
    username: str = ""
    password: str = ""
    role: str = "user"
    allowed_roots: list = []


@app.get("/api/users")
def list_users(user: str = Depends(get_current_user)):
    _ensure_admin(user)
    users = load_users()
    return [{"username": u["username"], "role": u["role"],
             "allowed_roots": list(u.get("allowed_roots", []))}
            for u in users["users"]]


@app.post("/api/users")
def add_user(body: UserBody, user: str = Depends(get_current_user)):
    _ensure_admin(user)
    username = body.username.strip()
    if not username:
        raise HTTPException(status_code=400, detail="用户名不能为空")
    if find_user(username):
        raise HTTPException(status_code=400, detail="用户名已存在")
    users = load_users()
    new_user = {
        "username": username,
        "password": "",
        "role": body.role if body.role == "admin" else "user",
        "allowed_roots": [r for r in body.allowed_roots if r and r.strip()],
    }
    set_password(new_user, body.password or "123456")
    users["users"].append(new_user)
    save_users(users)
    return {"ok": True}


@app.post("/api/users/delete")
def delete_user(body: UserBody, user: str = Depends(get_current_user)):
    _ensure_admin(user)
    username = body.username.strip()
    if username == "admin":
        raise HTTPException(status_code=400, detail="不能删除默认管理员")
    if username == user:
        raise HTTPException(status_code=400, detail="不能删除自己的账号")
    users = load_users()
    users["users"] = [u for u in users["users"] if u["username"] != username]
    save_users(users)
    return {"ok": True}


@app.post("/api/users/update")
def update_user(body: UserBody, user: str = Depends(get_current_user)):
    _ensure_admin(user)
    username = body.username.strip()
    users = load_users()
    target = None
    for u in users["users"]:
        if u["username"] == username:
            target = u
            break
    if not target:
        raise HTTPException(status_code=404, detail="用户不存在")
    if username == "admin":
        raise HTTPException(status_code=400, detail="默认管理员不能修改")
    if body.role:
        target["role"] = body.role if body.role == "admin" else "user"
    if body.password:
        set_password(target, body.password)
    if body.allowed_roots is not None:
        target["allowed_roots"] = [r for r in body.allowed_roots if r and r.strip()]
    save_users(users)
    return {"ok": True}


# ---------- static frontend ----------
# 入口页单独渲染：把版本号占位符换成真实版本，页面右下角常显，
# 任何一张故障截图都能自证「装的是哪一版」。
@app.get("/", include_in_schema=False)
@app.get("/index.html", include_in_schema=False)
def index_page():
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    # 占位符用 %%…%% 而不是 __…__：后者会误伤 JS 变量名 window.__QDD_VERSION__
    return HTMLResponse(html.replace("%%QDD_VERSION%%", VERSION))


app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")


if __name__ == "__main__":
    # 统一交给 server.py：它负责 TCP + Unix 套接字双监听。
    from server import main as _serve
    _serve()
