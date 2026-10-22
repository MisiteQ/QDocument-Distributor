#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""QDD 服务入口：TCP 端口 + 飞牛统一网关 Unix 套接字双监听。

为什么要两个入口：
- 飞牛桌面图标 / 域名 / 中继访问都经**统一网关**转发，网关连的是应用自己的
  Unix 套接字（ui/config 里的 gatewaySocket）。这条链路与桌面同源，
  不依赖应用端口对客户端可达 —— 域名访问能打开靠的就是它。
- TCP 端口（默认 9585，可在网页「目录配置」里改，改完立即生效）保留给
  局域网直连、公网端口转发与自建代理，两个入口共用同一套 FastAPI 路由。

用法：
    python3 server.py                                  # 0.0.0.0:9585
    python3 server.py --port 9585 --socket ./qdd.sock  # 同时监听套接字
    python3 server.py --data-dir /vol1/@appdata/qdd    # 指定数据目录
"""
from __future__ import annotations

import argparse
import asyncio
import os
import socket
import sys
import threading
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# fpk 包内自带离线依赖（vendor/），必须排在系统 site-packages 之前：
# NAS 上不装 pip / venv，也不要求联网。
_VENDOR = os.path.join(BASE_DIR, "vendor")
if os.path.isdir(_VENDOR) and _VENDOR not in sys.path:
    sys.path.insert(0, _VENDOR)
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)


def _parse_args(argv):
    ap = argparse.ArgumentParser(description="QDD - Document Distributor")
    ap.add_argument("--host", default=os.environ.get("QDD_HOST", "0.0.0.0"),
                    help="TCP 监听地址（默认 0.0.0.0）")
    ap.add_argument("--port", type=int,
                    default=int(os.environ.get("PORT", "9585") or 9585),
                    help="TCP 监听端口（默认 9585，配置文件 web_port 优先）")
    ap.add_argument("--socket", default=os.environ.get("QDD_SOCKET", ""),
                    help="Unix 域套接字路径（飞牛网关桌面入口用）")
    ap.add_argument("--data-dir", default=os.environ.get("QDD_DATA_DIR", ""),
                    help="数据目录（配置 / 用户 / 扫描缓存）")
    ap.add_argument("--version", action="store_true", help="打印版本号后退出")
    return ap.parse_args(argv)


class TcpManager:
    """TCP 监听管理器（fnMonitor 同款端口模式 + 运行期改端口）。

    - **桌面入口端口**（manifest service_port，默认 9585）常驻保活：
      飞牛桌面图标 / 应用中心 iframe 固定指向 <当前主机>:<该端口>，
      局域网 IP、公网域名加端口、飞牛统一中继三条链路都走它。
    - **自定义网页端口**（配置 web_port）：额外直连入口；0 = 关闭自定义端口
      （桌面入口不受影响）。换端口时先绑新端口、成功后再停旧监听；
      新端口被占用时抛 OSError，原监听不受影响，调用方可把错误返回给前端。
    """

    def __init__(self, app, host: str, log_level: str):
        self._app = app
        self._host = host
        self._log_level = log_level
        self._lock = threading.Lock()
        self.listeners = {}    # port -> uvicorn.Server
        self.desktop_port = 0  # 桌面入口端口

    def _bind(self, port: int):
        """绑定并启动一个监听线程（失败抛 OSError）。

        双栈优先（移植自 fnmonitor v2.6.4）：AF_INET6 + IPV6_V6ONLY=0 的
        单个 socket 同时接收 IPv4 与 IPv6 连接，IPv6 公网域名 + 端口 /
        IPv6 中继均可达。系统不支持 IPv6 时自动回退到 AF_INET + 0.0.0.0。
        """
        import uvicorn  # main() 里做了版本检查后才导入，这里惰性取同一模块
        # 不能用 uvicorn.Config.bind_socket()：它绑定失败时直接 sys.exit(3)，
        # SystemExit 会顺着线程池传回事件循环，把整个监听线程带崩。
        # 这里手工 bind，失败抛 OSError，由 /api/config 捕获后向前端报错。
        sock = None
        last_exc = None

        def _try(family, addr):
            nonlocal sock, last_exc
            try:
                sk = socket.socket(family, socket.SOCK_STREAM)
            except OSError as e:
                last_exc = e
                return False
            try:
                if sys.platform == "win32":
                    # Windows 的 SO_REUSEADDR 语义是「允许抢占同端口」，
                    # 检测不出占用；用 SO_EXCLUSIVEADDRUSE 才可靠。
                    sk.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                else:
                    # Linux：避免 TIME_WAIT 导致重绑失败。
                    sk.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if family == socket.AF_INET6:
                    try:
                        # 0 = 同时接收 IPv4 映射地址 + IPv6
                        sk.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                    except OSError:
                        pass
                sk.bind((addr, port))
                sk.listen(2048)
                sock = sk
                return True
            except OSError as e:
                sk.close()
                last_exc = e
                return False

        # 显式指定 host（非通配）时，不做双栈探测，直接按指定 family 绑定。
        if self._host not in ("0.0.0.0", "", None, "::"):
            # 简单判定：含冒号 → IPv6，否则 IPv4。
            family = socket.AF_INET6 if ":" in self._host else socket.AF_INET
            if _try(family, self._host):
                pass
            else:
                raise last_exc if last_exc else OSError("bind failed")
        else:
            # 通配 host：双栈优先，IPv6 不可用则回退 IPv4。
            if not _try(socket.AF_INET6, "::"):
                # errno 97 (EAFNOSUPPORT) / 99 (EADDRNOTAVAIL) / 22 (EINVAL)
                # 都表示系统没有可用的 IPv6，回退到 IPv4。
                if getattr(last_exc, "errno", None) in (97, 99, 22) \
                        or sys.platform == "win32":
                    if not _try(socket.AF_INET, "0.0.0.0"):
                        raise last_exc if last_exc else OSError("bind failed")
                else:
                    # 真正的端口占用等错误，不再试探，直接抛。
                    raise last_exc if last_exc else OSError("bind failed")

        if sock is None:
            raise last_exc if last_exc else OSError("bind failed")

        cfg = uvicorn.Config(self._app, log_level=self._log_level,
                             access_log=True, timeout_keep_alive=30)
        srv = uvicorn.Server(cfg)
        threading.Thread(target=srv.run, kwargs={"sockets": [sock]},
                         daemon=True, name=f"qdd-tcp-{port}").start()
        return srv

    def start_all(self, desktop_port: int, web_port: int) -> None:
        """启动时监听：桌面端口必绑，自定义网页端口按配置叠加。"""
        self.desktop_port = int(desktop_port or 0)
        with self._lock:
            if self.desktop_port > 0:
                try:
                    self.listeners[self.desktop_port] = self._bind(self.desktop_port)
                except OSError as exc:
                    print(f"[qdd] 桌面端口 {self.desktop_port} 绑定失败（{exc}）", flush=True)
            web_port = int(web_port or 0)
            if web_port > 0 and web_port != self.desktop_port:
                try:
                    self.listeners[web_port] = self._bind(web_port)
                except OSError as exc:
                    print(f"[qdd] 网页端口 {web_port} 绑定失败（{exc}），"
                          f"可在网页「目录配置」中换一个端口", flush=True)

    def change_web(self, new_port: int) -> None:
        """运行期改自定义网页端口（0 = 关闭）。失败抛 OSError。"""
        new_port = int(new_port)
        with self._lock:
            targets = set()
            if self.desktop_port > 0:
                targets.add(self.desktop_port)
            if new_port > 0 and new_port != self.desktop_port:
                targets.add(new_port)
            newly = []
            try:
                for p in sorted(targets - set(self.listeners)):
                    self.listeners[p] = self._bind(p)
                    newly.append(p)
            except OSError:
                for p in newly:                       # 回滚本次新绑的
                    srv = self.listeners.pop(p, None)
                    if srv is not None:
                        srv.should_exit = True
                raise
            for p in [p for p in self.listeners if p not in targets]:
                srv = self.listeners.pop(p)
                srv.should_exit = True                # 平滑停掉多余监听

    def listening_ports(self):
        with self._lock:
            return sorted(self.listeners)


def main(argv=None) -> int:
    args = _parse_args(argv if argv is not None else sys.argv[1:])

    # config.py / users.py 在 import 时读取数据目录，必须先设好环境变量再导入
    if args.data_dir:
        os.environ["QDD_DATA_DIR"] = args.data_dir

    if sys.version_info < (3, 10):
        sys.stderr.write(
            "QDD 需要 Python 3.10 及以上，当前为 %s\n" % sys.version.split()[0])
        return 1

    import uvicorn
    try:
        from main import app, VERSION
    except ImportError as exc:
        sys.stderr.write(
            "[qdd] 依赖加载失败：%s\n"
            "      应用包自带离线依赖目录 vendor/，出现本错误通常意味着：\n"
            "      ① 安装包与 NAS CPU 架构不匹配（x86 / arm 装错包）；\n"
            "      ② NAS 系统 Python 版本低于 3.11（离线 wheel 按 3.11 打包）。\n"
            "      请核对后重新安装对应架构的 fpk 包。\n" % exc)
        return 1

    if args.version:
        print(VERSION)
        return 0

    log_level = os.environ.get("QDD_LOG_LEVEL", "info").strip() or "info"

    # 把监听管理器交给 main 模块：/api/config 修改网页端口时运行期热切换
    import main as qdd_main
    tcp_manager = TcpManager(app, args.host, log_level)
    qdd_main.tcp_manager = tcp_manager
    qdd_main.tcp_desktop_port = args.port

    # 网页直连端口：配置文件 web_port 优先，缺省回落到 --port。
    try:
        from config import load_config
        web_port = int(load_config().get("web_port") or 0)
    except Exception:
        web_port = 0
    if web_port <= 0:
        web_port = args.port

    specs = []  # (cfg, socket, kind)

    # 1) 网关套接字（旧版桌面接入兼容保留；端口模式后网关不再依赖它）。
    if args.socket and hasattr(socket, "AF_UNIX"):
        try:
            if os.path.exists(args.socket):
                os.unlink(args.socket)   # 上次进程被强杀时残留的文件会让 bind 失败
        except OSError:
            pass
        uds_cfg = uvicorn.Config(app, uds=args.socket, log_level=log_level,
                                 access_log=True, timeout_keep_alive=30)
        try:
            uds_sock = uds_cfg.bind_socket()
            # 网关以自身身份连接套接字，必须对所有用户可读写
            try:
                os.chmod(args.socket, 0o666)
            except OSError:
                pass
            specs.append((uds_cfg, uds_sock, "uds"))
        except OSError as exc:
            print(f"[qdd] 套接字 {args.socket} 建立失败（{exc}），仅使用端口访问", flush=True)

    # 2) TCP 端口（TcpManager 线程里跑，支持运行期换端口）：
    #    桌面入口端口常驻 + 自定义网页端口叠加。
    tcp_manager.start_all(args.port, web_port)

    # 3) 桌面入口同步（fnMonitor 同款机制）：磁盘 ui/config 只在安装/升级时被
    #    fnOS 物化进 PostgreSQL，此后桌面点击、中继子域名映射全由数据库决定。
    #    早期版本是套接字模式无端口入口，必须在启动时把桌面端口拉齐进库，
    #    否则中继 / 公网按旧地址打开。Windows / 非 root 环境内部自动跳过。
    try:
        from launcher import apply_launcher_entry
        ok_l, msg_l = apply_launcher_entry(port=args.port)
        print(f"[qdd] 桌面入口同步: {msg_l}", flush=True)
    except Exception as exc:
        print(f"[qdd] 桌面入口同步异常: {exc}", flush=True)

    if not specs and not tcp_manager.listeners:
        sys.stderr.write("[qdd] 没有可用的监听入口，启动中止\n")
        return 1

    where = "、".join(
        [f"unix://{args.socket}" for _ in specs]
        + [f"tcp://{args.host}:{p}" for p in tcp_manager.listening_ports()])
    print(f"[qdd] QDD v{VERSION} 数据目录 {os.environ.get('QDD_DATA_DIR') or BASE_DIR}；"
          f"监听 {where}", flush=True)

    # 主线程：有套接字就跑套接字服务（uvicorn 在主线程才接管 SIGTERM 优雅退出）；
    # 否则（如 Windows 直跑）主线程驻守，TCP 服务跑在管理线程里。
    try:
        if specs:
            cfg, sock, _kind = specs[0]
            asyncio.run(uvicorn.Server(cfg).serve(sockets=[sock]))
        else:
            while True:
                time.sleep(3600)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
