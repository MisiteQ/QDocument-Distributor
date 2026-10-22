#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""桌面入口同步（移植自 fnMonitor apply_launcher_entry / sync_launcher_db）。

为什么需要它（真机实证的 fnOS 生效链路）：
- 磁盘上的 ui/config 只在**安装 / 升级时**被 fnOS 物化进 PostgreSQL 数据库；
  此后桌面点击行为、应用中心「打开方式」、FN Connect 中继的子域名映射，
  完全由数据库决定——appcenter.app_service 是终极数据源（应用中心重启约
  20 秒后系统据此全量重建 trim_sac.entry 表），trim_sac.entry 是桌面会话
  当前的入口数据。
- 升级 / 重装会把库重置为包内 ui/config 的默认值；而 QDD 早期版本（1.0.0
  ~1.0.2）是网关套接字模式、无端口型入口——只升级包不刷新库的话，桌面 /
  中继仍然按旧入口拼地址（如 http://<中继域名>:9585 这种直连回退形态），
  中继并不会把 qdd 子域名映射到 9585，表现为「中继 / 公网打不开」。
- 因此应用启动时把实际监听的桌面端口回写进全部 ui/config 候选位置并同步
  数据库，把旧入口拉齐为端口模式。应用以 root 运行，经
  `sudo -u postgres psql` 执行（SQL 走 stdin 避开 shell 引号转义），逐表
  SELECT 当前值、不一致才 UPDATE。非 fnOS 环境（Windows 开发机）或非 root
  运行时跳过并视为成功。

fnMonitor 的 apply_launcher_entry 同时支持 iframe/url 两种打开方式切换；
QDD 固定 iframe（内嵌窗口），这里只同步端口与 URL。
"""
from __future__ import annotations

import json
import os
import re

_APP_PORT_URL_RE = re.compile(r"^([a-z]+)://\$\{host\}:(\d+)/$")


def _launcher_cfg_candidates():
    """桌面入口 ui/config 的全部候选位置。

    关键：应用可执行目录（server.py 所在）下的 ui/config 与应用基础目录
    /var/apps/{appname}/ui/config 是两个不同位置——fnOS 桌面 / 应用中心从
    基础目录读取入口配置。QDD 安装脚本在基础目录建了指向 APPDEST/ui 的软
    链接，两者通常同一文件；这里仍按 fnMonitor 的方式全部列出，缺的基础
    目录文件允许补建（软链接失效时兜底）。
    """
    app_dir = os.path.dirname(os.path.abspath(__file__))
    app_name = os.environ.get("TRIM_APPNAME", "") or "qdd"
    cands = [(os.path.join(app_dir, "ui", "config"), False)]
    seen = {os.path.abspath(os.path.normpath(c[0])) for c in cands}
    for base in (os.path.dirname(app_dir),            # target 父目录布局
                 "/var/apps/%s" % app_name,           # fnOS 应用基础目录（桌面实际读取）
                 "/usr/trim/apps/%s" % app_name,
                 "/var/lib/fnos/apps/%s" % app_name):
        if not base or not base.strip("/"):
            continue
        p = os.path.join(base, "ui", "config")
        ap = os.path.abspath(os.path.normpath(p))
        if ap in seen:
            continue
        seen.add(ap)
        # 仅 /var/apps 基础目录允许缺失时补建（桌面实际读取的位置）
        cands.append((p, ap.replace("\\", "/").startswith("/var/apps/")))
    return cands


def _launcher_launchname():
    """桌面入口标识（manifest 的 desktop_applaunchname，即 ui/config .url 的 key）。
    fnOS 数据库以该标识定位应用的入口记录（app_service.service_name 等）。"""
    for cfg_path, _allow_new in _launcher_cfg_candidates():
        try:
            if os.path.isfile(cfg_path):
                with open(cfg_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                keys = [k for k in (data.get(".url") or {}) if k]
                if keys:
                    return keys[0]
        except Exception:
            continue
    return None


def _default_entry_raw():
    """应用内原始 ui/config 文本（基础目录缺文件时补建用）。"""
    app_dir = os.path.dirname(os.path.abspath(__file__))
    p = os.path.join(app_dir, "ui", "config")
    try:
        if os.path.isfile(p):
            with open(p, "r", encoding="utf-8") as f:
                return f.read()
    except Exception:
        pass
    return None


def sync_launcher_db(port=None):
    """把端口同步进 fnOS 的 PostgreSQL 数据库（appcenter / trim_sac）。

    与 fnMonitor 的差异：fnMonitor 只在库里的 url 已是端口型
    （http://${host}:<port>/）时改写端口，以保留用户的反代地址；QDD 历史
    版本是网关套接字模式，库里的 url 是非端口型旧入口，必须一并拉齐为
    端口型，否则桌面 / 中继永远按旧地址打开。
    返回 (是否成功, 说明)。
    """
    if os.name == "nt":
        return True, ""
    try:
        if os.geteuid() != 0:
            return True, ""
    except Exception:
        pass
    if port is None:
        return True, ""
    port = int(port)
    launch = _launcher_launchname()
    if not launch:
        return True, ""

    import subprocess

    def psql(db, sql):
        r = subprocess.run(
            ["sudo", "-u", "postgres", "psql", "-U", "postgres", "-d", db,
             "-At", "-v", "ON_ERROR_STOP=1"],
            input=sql.encode("utf-8"), capture_output=True, timeout=25)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.decode("utf-8", "ignore").strip()
                               or "psql 退出码 %d" % r.returncode)
        return r.stdout.decode("utf-8", "ignore").strip()

    def lit(v):
        # SQL 字符串字面量用 dollar-quoting，避开引号转义问题
        return "$qdd$%s$qdd$" % v

    changed = []
    try:
        # 1) 应用中心库 app_service.url / default_url：端口型改端口；非端口型
        #    （套接字模式旧入口、空值）整体拉齐为 http://${host}:<port>/
        cur = psql("appcenter",
                   "SELECT COALESCE((SELECT url FROM app_service "
                   "WHERE service_name = %s), '');" % lit(launch))
        m = _APP_PORT_URL_RE.match(cur or "")
        if m and int(m.group(2)) != port:
            new_url = "%s://${host}:%d/" % (m.group(1), port)
            psql("appcenter",
                 "UPDATE app_service SET url = %s, default_url = %s "
                 "WHERE service_name = %s;"
                 % (lit(new_url), lit(new_url), lit(launch)))
            changed.append("app_service.url(%s→%d)" % (m.group(2), port))
        elif not m:
            new_url = "http://${host}:%d/" % port
            psql("appcenter",
                 "UPDATE app_service SET url = %s, default_url = %s "
                 "WHERE service_name = %s;"
                 % (lit(new_url), lit(new_url), lit(launch)))
            changed.append("app_service.url(旧入口拉齐→%d)" % port)
        # 2) 桌面入口表 entry.url 为 JSON（protocol/port/path），桌面据此拼地址
        cur = psql("trim_sac",
                   "SELECT COALESCE((SELECT url FROM entry "
                   "WHERE service_name = %s), '');" % lit(launch))
        try:
            eurl = json.loads(cur) if cur else {}
        except Exception:
            eurl = {}
        if not isinstance(eurl, dict) or str(eurl.get("port") or "") != str(port):
            base = eurl if isinstance(eurl, dict) else {}
            new_eurl = json.dumps(
                {"protocol": base.get("protocol") or "http",
                 "port": str(port),
                 "path": base.get("path") or "/"},
                separators=(",", ":"), ensure_ascii=False)
            psql("trim_sac",
                 "UPDATE entry SET url = %s WHERE service_name = %s;"
                 % (lit(new_eurl), lit(launch)))
            changed.append("entry.url")
    except Exception as e:
        return False, "桌面入口数据库同步失败: %s" % e
    if changed:
        return True, "桌面入口数据库已更新: %s" % "、".join(changed)
    return True, "入口数据库已一致"


def apply_launcher_entry(port=None):
    """把桌面入口端口写入全部 ui/config 候选位置，并同步 fnOS 应用中心数据库。

    port: 服务实际监听的桌面端口（manifest service_port，常驻保活那个）。
    返回 (是否成功, 说明)，说明含各位置写入与数据库同步结果，便于排查。
    """
    try:
        port = None if port is None else int(port)
    except Exception:
        return False, "端口无效: %r" % (port,)
    if port is not None and port <= 0:
        port = None
    if port is None:
        return True, "无变更"

    default_raw = _default_entry_raw()
    wrote, any_change, failed = [], False, []
    for cfg_path, allow_new in _launcher_cfg_candidates():
        try:
            if os.path.isfile(cfg_path):
                with open(cfg_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            elif allow_new and default_raw:
                # 基础目录缺 ui/config：以应用内原始配置补建（桌面从此读取）
                data = json.loads(default_raw)
                os.makedirs(os.path.dirname(cfg_path), exist_ok=True)
            else:
                continue
        except Exception as e:
            failed.append("%s: %s" % (cfg_path, e))
            continue
        try:
            changed = False
            for entry in (data.get(".url") or {}).values():
                if not isinstance(entry, dict):
                    continue
                # QDD 固定 iframe 端口模式，磁盘文件一律拉齐
                if entry.get("type") != "iframe":
                    entry["type"] = "iframe"
                    changed = True
                if "gatewaySocket" in entry:
                    entry.pop("gatewaySocket", None)   # 清掉套接字模式残留
                    changed = True
                if str(entry.get("port") or "") != str(port):
                    entry["port"] = str(port)
                    changed = True
            if changed:
                any_change = True
                tmp = cfg_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=4)
                os.replace(tmp, cfg_path)
            wrote.append(cfg_path)
        except Exception as e:
            failed.append("%s: %s" % (cfg_path, e))
    file_ok = not failed
    if not wrote:
        file_msg = ("桌面入口写入失败: %s" % "; ".join(failed)) if failed else \
            "未找到任何可写的桌面入口配置 ui/config"
    elif not any_change:
        file_msg = "桌面入口已一致（%d 处）" % len(wrote)
    else:
        file_msg = "桌面入口已更新 %d 处" % len(wrote)
        if failed:
            file_msg += "；部分失败: %s" % "; ".join(failed)
    db_ok, db_msg = sync_launcher_db(port=port)
    msg = file_msg + (("；" + db_msg) if db_msg else "")
    return (file_ok and db_ok), msg
