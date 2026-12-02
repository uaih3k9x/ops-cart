#!/usr/bin/env python3
"""单文件 PXE 服务端: DHCP + TFTP. Windows/Linux 通用, 无第三方依赖.

用法:
  python pxeserver.py serve --ip 192.0.2.1 --prefix 24 --pool 192.0.2.10,192.0.2.20 \
      --tftp-root D:/pxe/tftp --log D:/pxe/pxeserver.log

DHCP: 按 option 93 (client system architecture) 分发 bootloader:
  0007/0009 -> shimx64.efi (UEFI x86-64),  0000 -> pxelinux.0 (BIOS),  000b -> aa64/grubaa64.efi (UEFI ARM64)
  别的架构 (UEFI HTTP boot、32 位、RISC-V...) 一个包都不回; 没带 option 93 的照旧给 UEFI x86-64
  option 77 带 iPXE (GRUB 链式加载的 iPXE) 且是 x86-64 UEFI -> http://<ip>/boot.ipxe
TFTP: 支持 blksize / tsize 协商, octet 模式, 拒绝根目录穿越.
"""

import argparse
import errno
import io
import ipaddress
import json
import logging
import math
import os
import re
import socket
import stat
import struct
import sys
import threading
import time

MAGIC = b"\x63\x82\x53\x63"

try:                    # 推车上和 cartlog.py 放在一起; Windows 单文件用时没有, 就不记
    import cartlog
except ImportError:     # pragma: no cover
    cartlog = None


def cart_event(msg):
    """装机相关事件进推车的 events.log ([pxe]); 写不了就算了."""
    if cartlog is not None:
        cartlog.event("pxe", msg)


# ---------------------------------------------------------------- DHCP

def build_dhcp_reply(msg, op, yiaddr, siaddr, opts, bootfile=None):
    """在收到的客户端报文基础上构造 BOOTREPLY. bootfile 同时写入 file 头字段."""
    reply = bytearray(msg[:236])  # 头部原样回: xid/flags/chaddr 一致
    if bootfile:
        reply[108:236] = (bootfile.encode() + b"\x00" * 128)[:128]
    reply[0] = op  # 2 = BOOTREPLY
    reply[1] = msg[1]
    reply[2] = msg[2]
    reply[3] = 0  # hops
    reply[16:20] = socket.inet_aton(yiaddr)  # yiaddr 分给客户端的 IP
    reply[20:24] = socket.inet_aton(siaddr)  # siaddr next-server (TFTP)
    reply[24:28] = b"\x00" * 4               # giaddr
    reply[236:240] = MAGIC
    for opt in opts:
        reply += opt
    reply += b"\xff"
    return bytes(reply)


def encode_opt(num, value):
    if isinstance(value, str):
        value = value.encode()
    elif isinstance(value, (tuple, list)):  # IP 列表
        value = b"".join(socket.inet_aton(v) for v in value)
    return bytes([num, len(value)]) + value


def parse_dhcp(msg):
    """返回 (xid, client_mac, option dict). 非 DHCP 报文返回 None."""
    if len(msg) < 240 or msg[236:240] != MAGIC:
        return None
    xid = msg[4:8]
    mac = msg[28:34]
    opts = {}
    i = 240
    while i < len(msg):
        if msg[i] == 0:  # pad
            i += 1
            continue
        if msg[i] == 255:  # end
            break
        num, ln = msg[i], msg[i + 1]
        opts[num] = msg[i + 2:i + 2 + ln]
        i += 2 + ln
    return xid, mac, opts


ARCH_BIOS, ARCH_X64_UEFI, ARCH_ARM64_UEFI = (0,), (7, 9), (11,)    # option 93 (RFC 4578 / IANA)
ARM64_DIR = "aa64"
ARM64_EFI = f"{ARM64_DIR}/grubaa64.efi"     # Rocky 的 grubaa64.efi, 不过 shim (ARM 板子一般不开安全启动, 见 docs/ARM64_PXE.md)
# ARM64 Windows PE 冒烟测试 (docs/ARM64_WINPE.md): 微软的文件放 aa64/winpe/<build>/, 不进仓库.
# 按 MAC 一次性开关 (arm64-winpe 子命令写这个文件): 那台 ARM64 下次 PXE 时固件直接拿 Windows 启动管理器.
ARM64_WINPE_DIR = f"{ARM64_DIR}/winpe"
ARM64_WINPE_STATE = "/opt/pxe/arm64-winpe.json"
ARM64_WINPE_BUILDS = {"22621": "Windows PE ARM64 23H2 (smoke test)",
                      "26100": "Windows PE ARM64 24H2 (expect fail: no LSE)"}
ARM64_WINPE_MAX_MIN = 60
# #128: 同一个一次性开关也能让固件直接拿 MemTest86 (build = "mt86"): 有的板子经 GRUB chainloader 拉它时固件异常挂死,
# 固件直接 PXE 是 PassMark 官方做法. 子命令 arm64-mt86; 跟 WinPE 共用状态文件, 同时只开一个目标.
ARM64_MT86 = "mt86"
ARM64_ONESHOT = (*ARM64_WINPE_BUILDS, ARM64_MT86)


def client_arch(opts):
    """option 93 -> 第一个架构号 (RFC 4578 允许列多个); 没带 None; 长度不对 -1 (当不认识)."""
    arch = opts.get(93)
    if arch is None:
        return None
    return struct.unpack("!H", arch[:2])[0] if len(arch) >= 2 else -1


def arch_bootfile(opts, uefi_file, bios_file, arm64_file=None):
    """按 option 93 精确选 bootloader 文件名; 不认识的架构 (或 arm64_file 没给) -> None, 调用方一个包都不回.
    没带 option 93 照旧给 UEFI x86-64 (老行为, 不是 PXE 固件的普通 DHCP 客户端也走这条)."""
    kind = client_arch(opts)
    if kind is None or kind in ARCH_X64_UEFI:
        return uefi_file
    if kind in ARCH_BIOS:
        return bios_file
    if kind in ARCH_ARM64_UEFI:
        return arm64_file or None
    return None


def is_ipxe(opts):
    """option 77 (user class) 带 iPXE: 是被 GRUB 链式加载起来的 iPXE 在要地址."""
    return b"iPXE" in opts.get(77, b"")


SO_BINDTODEVICE = 25   # Linux; Python 的 socket 模块不一定导出这个常量


def bind_retry(sock, addr, sleep=time.sleep, log=None, every_s=2):
    """地址还没配上 (开机时网线没插) 就等它出现; 其他错误照常抛."""
    waited = False
    while True:
        try:
            sock.bind(addr)
            if waited and log:
                log.info("%s:%d 绑定成功", *addr)
            return
        except OSError as e:
            if e.errno != errno.EADDRNOTAVAIL:
                raise
            if not waited and log:
                log.warning("%s:%d 暂不可用 (网口没插线?), 每 %ds 重试", addr[0], addr[1], every_s)
            waited = True
            sleep(every_s)


def open_dhcp_socket(sock, ip, port, iface=None, platform=sys.platform, sleep=time.sleep, log=None):
    """DISCOVER 是发往 255.255.255.255 的广播. Linux 上绑具体 IP 收不到广播, 要绑 0.0.0.0;
    但必须同时 SO_BINDTODEVICE 锁死在装机口, 否则就成了管理口上的野 DHCP.
    没给网卡名时宁可收不到广播也不绑 0.0.0.0. Windows 绑具体 IP 就收得到广播, 保持原样."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    if iface and platform.startswith("linux"):
        sock.setsockopt(socket.SOL_SOCKET, SO_BINDTODEVICE, iface.encode())
        sock.bind(("", port))
    else:
        bind_retry(sock, (ip, port), sleep=sleep, log=log)
    return sock


# ---------------------------------------------------------------- 守卫: 别在别人的网段上发 DHCP

GUARD_STATE = "/run/ops-cart/pxe-guard.json"
CLIENTS_PATH = "/run/ops-cart/pxe-clients.json"
RENEW_PATH = "/run/ops-cart/pxe-renew.json"     # 车机写 {"ts": ...} 请求续期, 守卫每轮 tick 看一眼
SERVE_S = 30 * 60       # 自己发地址的限时 (--serve-minutes / pxe.env 的 PXE_SERVE_MINUTES 改); 0 = 不限时
REPLUG_S = 60           # 拔线这么久再插 = 人换了地方接, 新开一段限时; iPXE 接管网卡只断几秒, 不算


def read_carrier(iface):
    """/sys/class/net/<iface>/carrier: 1 插着; 读不到 (网口 down 时内核回 EINVAL) 当没插."""
    try:
        with open(f"/sys/class/net/{iface}/carrier") as f:
            return f.read().strip() == "1"
    except OSError:
        return False


def read_mac(iface):
    """/sys/class/net/<iface>/address -> 6 字节; 读不到 None (推车自己探测 DHCP 用这个 MAC, #125 不算客户端)."""
    try:
        with open(f"/sys/class/net/{iface}/address") as f:
            return bytes.fromhex(f.read().strip().replace(":", ""))
    except (OSError, ValueError, TypeError):
        return None


def iface_ipv4(iface):
    """网口的主 IPv4 地址 (SIOCGIFADDR, 不起子进程); 没有/不是 Linux 返回 None.
    只看主地址: 装机口按约定只配 PXE_IP 一个地址, 配成次地址时这里会当成没有, 宁可不回包."""
    try:
        import fcntl
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            res = fcntl.ioctl(s.fileno(), 0x8915, struct.pack("256s", iface.encode()[:15]))
        finally:
            s.close()
        return socket.inet_ntoa(res[20:24])
    except (OSError, ImportError):
        return None


def default_probe():
    """netprof_core.dhcp_probe (推车上有); 拿不到就不做主动探测."""
    try:
        from netprof_core import dhcp_probe
        return dhcp_probe
    except ImportError:
        return None


class PxeGuard:
    """装机口守卫, 决定 67 口发不发地址 (#11: 探到别人的 DHCP 不再停服, 转代理模式):
    - serving: 链路上没别的 DHCP, 自己发地址 (67 完整 DHCP) + 4011 proxyDHCP. 限时 serve_s 秒:
               整个网段的机器都可能拿到推车的地址, 车机/副屏醒目倒计时, 人可以续期.
               单机直连 (#125: 这段插线里向 67 口要过地址的只有一台, 推车自己探测的不算) 不限时;
               出现第 2 台就回到限时, 到期时间照旧从第一次发地址算, 已经过了就马上转 expired
    - expired: 限时到了, 停发: 新机器一个地址都不给 (DISCOVER 只按代理模式回引导), 4011 照回;
               已经拿到地址的机器 (多半装到一半) RENEWING/REBINDING 照常续租, 不让它中途断网;
               窗口里经 PXE 拿到过地址的机器 (known, #125) 照常走完整 DHCP: 被测机重启再 PXE、进系统再要地址都给
    - proxy:   链路上有别的 DHCP, 不发地址; 67 只对 PXEClient 的 DISCOVER 回 yiaddr=0 的引导 OFFER, 4011 照回
    - starting / probing / no-link / no-ip: 一个包都不回
    限时从第一次进 serving 算起; 掉线又插上 (iPXE 接管网卡那几秒) 不重来, 拔线超过 REPLUG_S 再插才重新计时,
    known / clients 也只在这时清空 (换了地方接); 续期不清.
    续期: 车机写 renew_path, 或调 renew(); 从当前起再给 serve_s 秒. 有别人的 DHCP 时续期也不发地址.
    别人的证据: 启动时和 carrier 从 0 变 1 时主动探测 (probe 广播 DISCOVER, 收别人的 OFFER),
    被动看到 server-id 不是自己的 OFFER/ACK, 或客户端 REQUEST 选了别的服务器.
    证据只在重新插线、重探时清掉; 探测报错/没有探测函数也按"有别人"处理. 拿不准就不发地址.
    网口上得真有 --ip. 状态写 state_path (JSON), 车机自检和排障时看."""

    def __init__(self, ip, iface, log, probe=None, carrier=None, addr=None, state_path=GUARD_STATE,
                 event=cart_event, now=time.time, prefix=None, serve_s=SERVE_S, renew_path=RENEW_PATH,
                 own_mac=None):
        self.ip, self.iface, self.log = ip, iface, log
        self.prefix = prefix        # 只写进状态文件, 车机拿它和 offered 比是不是同一网段
        self.probe = probe
        self.carrier = carrier or (lambda: read_carrier(iface))
        self.addr = addr or (lambda: iface_ipv4(iface))
        self.state_path, self.event, self.now = state_path, event, now
        self.state, self.detail = "starting", ""
        self.other = None           # 别人 DHCP 的证据 {"server", "offered", "how"}; None = 没看到
        self._link = False
        self._lock = threading.RLock()
        self.serve_s, self.renew_path = serve_s, renew_path
        self.until = None           # 这段限时到什么时候; None = 还没开始发 (或不限时)
        self._expired_told = False  # 这段限时的"到时"已经记过了
        self.known = set()          # #125: 经 PXE 拿到过地址的 MAC (bytes), 到时后照常给; 重新插线才清
        self.clients = set()        # #125: 向 67 口要过地址的 MAC; 只有一台 = 单机直连, 不限时; 重新插线才清
        self.own_mac = own_mac if own_mac is not None else (read_mac(iface) if iface else None)
        self._down_at = None        # 上次掉线的时刻, 判断是不是重新插线
        self._renew_seen = now()    # 只认启动之后的续期请求, 上一次进程留下的不算

    def may_reply(self):
        """67 口能不能发地址. 限时到点就不发, 不等下一轮 tick 改状态; 单机直连不限时."""
        return self.state == "serving" and (self.until is None or self.now() < self.until or self.single())

    def single(self):
        """单机直连 (#125): 这段插线里要过地址的不超过一台."""
        return len(self.clients) <= 1

    def note_client(self, mac):
        """DhcpServer 每收到一个请求报一次 MAC. 第 2 台出现时回到限时 (已过期就马上停发)."""
        with self._lock:
            if mac == self.own_mac or mac in self.clients:
                return
            self.clients.add(mac)
            if len(self.clients) != 2 or not self.serve_s or not self.iface:
                return
            when = f", 到 {_hhmm(self.until)} 自动停" if self.until else ""
            self.log.warning("装机口 %s 出现第 2 台机器 %s, 不算单机直连了, 恢复限时", self.iface, mac.hex(":", 1))
            self.event(f"装机口 {self.iface} 出现第 2 台机器, 不算单机直连了: 恢复 {self.serve_s // 60} 分钟限时 "
                       f"(从第一次发地址算{when})")
            if self.state in ("serving", "expired"):
                self._serve()

    def may_proxy(self):
        """能不能回引导信息 (4011, 和代理模式下 67 口的 yiaddr=0 OFFER)."""
        return self.state in ("serving", "expired", "proxy")

    def may_renew(self):
        """已经发出去的租约能不能续 (到时停发后也续, 别让装到一半的机器断网)."""
        return self.state in ("serving", "expired")

    def may_serve_known(self, mac):
        """限时到了以后, 这台还给不给完整 DHCP: 窗口里经 PXE 拿到过地址, 且没有别人 DHCP 的证据
        (证据一出现就不给, 不等 tick 转代理). proxy / no-link / probing / no-ip 一律不给."""
        with self._lock:
            return self.other is None and self.may_renew() and mac in self.known

    def pxe_acked(self, mac):
        """DhcpServer 给 PXE 客户端 (option 60 PXEClient) ACK 了地址: 记进 known."""
        with self._lock:
            if mac not in self.known:
                self.known.add(mac)
                self.log.info("装机口记下 PXE 机器 %s: 限时到了也照常给它地址 (重新插线才清)", mac.hex(":", 1))

    def foreign(self, server, how, offered=None):
        with self._lock:
            if self.other is None:
                self.other = {"server": server, "offered": offered, "how": how}
            if self.state == "serving":     # 正在发地址: 马上停, 不等下一轮 tick
                self._set_proxy()

    def tick(self):
        with self._lock:
            if not self.iface:
                self._set("serving", "没指定网卡, 不做探测")
                return
            self._poll_renew()
            link = self.carrier()
            if not link and self._link:
                self._down_at = self.now()
            if link and not self._link:
                self.other = None           # 插到别处了: 旧证据作废, 以这次探测 + 探测期间的被动监听为准
                if self._down_at is not None and self.now() - self._down_at >= REPLUG_S:
                    self.until = None       # 人重新插的线: 新开一段限时
                    self.known.clear()      # 换了地方接: 上一处 PXE 过的机器不再放行
                    self.clients.clear()    # 新地方从单机直连重新算
                    self._down_at = None
                self._set("probing", f"{self.iface} 刚接上, 探测有没有别的 DHCP")
        if link and not self._link and not self._run_probe():
            return                          # 探测不算数: 不记"已接上", 下一轮重探, 这期间不回包
        with self._lock:
            self._link = link
            if not link:
                self._set("no-link", f"{self.iface} 没插线")
            elif self.addr() != self.ip:
                self._set("no-ip", f"{self.iface} 上没有 {self.ip}")
            elif self.other:
                self._set_proxy()
            else:
                self._serve()

    def _serve(self):
        """没有别人的 DHCP: 限时内自己发地址, 到时转 expired (停发)."""
        if not self.serve_s:
            self._set("serving", "")
            return
        now = self.now()
        if self.until is None:
            self.until, self._expired_told = now + self.serve_s, False
            self.log.warning("装机口 %s 上没有别的 DHCP, 自己给整个网段发地址, 限时 %d 分钟",
                             self.iface, self.serve_s // 60)
            self.event(f"装机口 {self.iface} 上没有别的 DHCP, 推车开始给整个网段发地址, "
                       f"限时 {self.serve_s // 60} 分钟 (到 {_hhmm(self.until)} 自动停, 车机上可续期; "
                       f"只有一台机器要地址时不限时)")
        if self.single():
            self._set("serving", f"单机直连, 不限时 (出现第 2 台机器就恢复 {self.serve_s // 60} 分钟限时)")
            return
        if now < self.until:
            self._set("serving", f"自己给整个网段发地址, 到 {_hhmm(self.until)} 自动停")
            return
        self._set("expired", f"自己发地址 {self.serve_s // 60} 分钟到时, 已停发新机器 "
                             f"(已发出的租约照续, 窗口里 PXE 过的 {len(self.known)} 台照常给)")
        if not self._expired_told:
            self._expired_told = True
            self.log.warning("装机口 %s %s", self.iface, self.detail)
            self.event(f"装机口 {self.iface} 自己发地址 {self.serve_s // 60} 分钟到时, 已停发: "
                       f"新机器不给地址, 已发出的租约照常续, 窗口里 PXE 过的 {len(self.known)} 台照常给; "
                       f"车机上可续期")

    def renew(self, by="车机"):
        """续期: 从现在起再发 serve_s 秒. 有别人的 DHCP / 没插线时只记下新的到期时间, 状态不变."""
        with self._lock:
            if not self.serve_s or not self.iface:
                return
            self.until, self._expired_told = self.now() + self.serve_s, False
            self.log.info("装机口 %s 自己发地址续期 %d 分钟 (%s)", self.iface, self.serve_s // 60, by)
            self.event(f"装机口 {self.iface} 自己发地址续期 {self.serve_s // 60} 分钟, "
                       f"到 {_hhmm(self.until)} 自动停 ({by})")
            if self.state in ("serving", "expired"):
                self._serve()
            self._write()

    def _poll_renew(self):
        """车机的续期请求 (renew_path 里的 ts 比上次认过的新才算); 没有/坏了就当没有."""
        try:
            with open(self.renew_path) as f:
                ts = float(json.load(f)["ts"])
        except (OSError, ValueError, TypeError, KeyError):
            return
        if ts > self._renew_seen:
            self._renew_seen = ts
            self.renew()

    def _run_probe(self):
        """-> 探测算不算数. 结果未知 (None, 或 netprof_core.ProbeResult.unknown: 探测那一刻读不到插线)
        返回 False 让下一轮重探; 没有探测函数或探测本身报错, 当成"可能有别人", 按代理模式走.
        探测要 4 秒, 不拿锁, 被动监听这期间照常报 foreign."""
        if self.probe is None:
            self.log.warning("没有 dhcp_probe, 不知道有没有别的 DHCP, 按代理模式 (不发地址)")
            self.foreign(None, "没有探测函数")
            return True
        try:
            found = self.probe(self.iface, timeout=4.0, ignore=(self.ip,))
        except Exception as e:      # noqa: BLE001  探测坏了不拖垮服务, 但也不敢发地址
            self.log.warning("主动探测失败: %s, 按代理模式 (不发地址)", e)
            self.foreign(None, "探测失败")
            return True
        if found is None or getattr(found, "unknown", False):
            self.log.warning("主动探测结果未知, 下一轮重探")
            return False
        others = [o for o in found if o.get("server") != self.ip]
        if others:
            self.foreign(others[0].get("server"), "主动探测", others[0].get("yiaddr"))
        return True

    def _set_proxy(self):
        o = self.other
        who = f"别的 DHCP 服务器 {o['server']}" if o["server"] else "可能有别的 DHCP"
        self._set("proxy", f"{o['how']}: {who}, 代理模式 (不发地址, 只回引导信息)")

    def _set(self, state, detail):
        with self._lock:
            if state == "serving" and self.other:   # 有别人的证据就绝不发地址 (防别的线程晚到的 tick)
                return
            if (state, detail) == (self.state, self.detail):
                return
            was, self.state, self.detail = self.state, state, detail
            self.log.info("守卫状态 %s %s", state, detail)
            self._write()
        if state == "proxy" and was != "proxy":
            self.log.warning("装机口 %s %s", self.iface, detail)
            self.event(f"装机口 {self.iface} {detail}")
        elif state == "serving" and was == "proxy":
            self.event(f"装机口 {self.iface} 上没探到别的 DHCP, 恢复自己发地址 ({self.detail})")

    def _write(self):
        o = self.other or {}
        single = bool(self.serve_s and self.iface) and self.single()
        doc = {"state": self.state, "detail": self.detail, "leases": self.state == "serving",
               "until": self.until if self.serve_s and not single else None, "window": self.serve_s,
               "single": single,
               "server": o.get("server"), "offered": o.get("offered"),
               "iface": self.iface, "ip": self.ip, "prefix": self.prefix, "since": self.now(), "pid": os.getpid()}
        tmp = f"{self.state_path}.tmp"
        try:
            os.makedirs(os.path.dirname(self.state_path) or ".", exist_ok=True)
            with open(tmp, "w") as f:
                json.dump(doc, f)
            os.replace(tmp, self.state_path)
        except OSError as e:
            self.log.warning("守卫状态写不了 %s: %s", self.state_path, e)


def _hhmm(ts):
    return time.strftime("%H:%M", time.localtime(ts))


EXPIRED_NOTICE_S = 600          # #33: 到时停发的横条挂这么久就收起 (之后只留 PXE 灯 / 自检 WARN, 点 PXE 灯续期)


def serve_notice(doc, now):
    """守卫状态 (pxe-guard.json) -> 车机/副屏上醒目的那一句; 不在自己发地址/刚到时停发就 None.
    到时停发超过 EXPIRED_NOTICE_S (从 until 算, 没有就从 since 算; 都没有就一直显示) 也 None.
    -> {"level": "serving" | "expired", "left": 剩几秒 (不限时 None), "window": 限时秒, "text"}"""
    if not isinstance(doc, dict) or doc.get("state") not in ("serving", "expired"):
        return None
    until, window = doc.get("until"), doc.get("window")
    timed = isinstance(until, (int, float)) and not isinstance(until, bool)
    if doc["state"] == "serving" and doc.get("single") is True:     # #125
        return {"level": "serving", "left": None, "window": window,
                "text": "单机直连, 不限时发地址 (出现第 2 台机器就恢复限时)"}
    if doc["state"] == "serving" and not timed:
        return {"level": "serving", "left": None, "window": window, "text": "正在给整个网段发地址 (不限时)"}
    left = max(0, int(until - now)) if timed else 0
    if doc["state"] == "expired" or left <= 0:
        t0 = until if timed else doc.get("since")
        if isinstance(t0, (int, float)) and not isinstance(t0, bool) and now - t0 > EXPIRED_NOTICE_S:
            return None
        return {"level": "expired", "left": 0, "window": window, "text": "自己发地址已到时, 已停发"}
    return {"level": "serving", "left": left, "window": window,
            "text": f"正在给整个网段发地址 剩 {left // 60:02d}:{left % 60:02d}"}


def request_renew(path=RENEW_PATH, now=None):
    """车机请求续期: 写 {"ts": now}, 守卫下一轮 tick (2 秒内) 认. 写不了抛 OSError 给车机显示."""
    tmp = f"{path}.tmp"
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(tmp, "w") as f:
        json.dump({"ts": time.time() if now is None else now}, f)
    os.replace(tmp, path)


def foreign_server(msg, my_ip):
    """别人的 OFFER/ACK (BOOTREPLY, server-id 不是 my_ip) -> 它的地址; 否则 None."""
    parsed = parse_dhcp(msg)
    if not parsed or msg[0] != 2:
        return None
    opts = parsed[2]
    sid = opts.get(54, b"")
    if opts.get(53, b"")[0:1] not in (b"\x02", b"\x05") or len(sid) != 4:
        return None
    sid = socket.inet_ntoa(sid)
    return None if sid == my_ip else sid



EXIT_THREAD_DIED = 1        # 工作线程死了: 交给 systemd 重启
EXIT_CONFIG = 4             # 参数不对: 重启也没用 (3 以前是"有别人的 DHCP 就退出", #11 起改成代理模式, 不再用)


def serve_loop(sock, handler, log, what, sleep=time.sleep):
    """收包 -> handler(sock, msg, addr). 收、处理、回包整体兜住, 一个坏包/一次网卡抖动不让线程静默死掉."""
    while True:
        try:
            msg, addr = sock.recvfrom(2048)
            handler(sock, msg, addr)
        except Exception:
            log.exception("%s 收发/处理异常, 继续", what)
            sleep(0.2)          # 套接字持续出错时别空转


def supervise(threads, log, guard=None, sleep=time.sleep, every_s=2):
    """主线程: 每 every_s 秒看一眼, 顺便让守卫看插线/重探. 工作线程死了 -> EXIT_THREAD_DIED."""
    while True:
        if guard is not None:
            guard.tick()
        dead = [t.name for t in threads if not t.is_alive()]
        if dead:
            log.error("工作线程退出: %s, 整个进程退出交给 systemd 重启", ", ".join(dead))
            return EXIT_THREAD_DIED
        sleep(every_s)


class ClientLog:
    """最近要过地址的机器 -> JSON 文件, 给 MCP pxe_clients (#41). 只留最新 cap 台; 写不了就算了, 不影响发地址."""

    def __init__(self, path=CLIENTS_PATH, clock=time.time, cap=32):
        self.path, self.clock, self.cap = path, clock, cap
        self._lock = threading.Lock()

    def __call__(self, mac, vendor, arch):
        with self._lock:
            try:
                try:
                    with open(self.path, encoding="utf-8") as f:
                        doc = json.load(f)
                    doc = doc if isinstance(doc, dict) else {}
                except (OSError, ValueError):
                    doc = {}
                old = doc.get(mac) if isinstance(doc.get(mac), dict) else {}
                doc[mac] = {"vendor": vendor, "arch": arch, "t": self.clock(), "n": int(old.get("n", 0)) + 1}
                keep = sorted(doc, key=lambda m: doc[m].get("t", 0) if isinstance(doc[m], dict) else 0)[-self.cap:]
                tmp = f"{self.path}.tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump({m: doc[m] for m in keep}, f)
                os.replace(tmp, self.path)
            except (OSError, ValueError, TypeError):
                pass


class DhcpServer:
    LEASE_S = 3600          # ACK 给的租期; 到期不续就回收
    OFFER_HOLD_S = 60       # 只 DISCOVER 不 REQUEST 的机器, 地址先替它留这么久
    DECLINE_HOLD_S = 600    # 客户端 DECLINE (ARP 发现有人占着) 的地址隔离这么久

    def __init__(self, ip, pool_start, pool_end, uefi_file, bios_file, log, port=67, iface=None,
                 prefix=24, arm64_file=ARM64_EFI, arm64_winpe_path=ARM64_WINPE_STATE, now=time.time):
        self.ip = ip
        self.iface = iface
        net = ipaddress.ip_interface(f"{ip}/{prefix}").network
        lo, hi = ipaddress.ip_address(pool_start), ipaddress.ip_address(pool_end)
        if lo not in net or hi not in net or lo > hi:
            raise ValueError(f"地址池 {pool_start}-{pool_end} 必须在 {net} 内且起 <= 止")
        if lo <= ipaddress.ip_address(ip) <= hi:
            raise ValueError("地址池不能包含推车自己的地址")
        self.pool = [str(ipaddress.ip_address(i)) for i in range(int(lo), int(hi) + 1)]
        self.net = net
        self.netmask, self.broadcast = str(net.netmask), str(net.broadcast_address)
        self.port = port
        self.uefi_file, self.bios_file, self.arm64_file = uefi_file, bios_file, arm64_file
        self.arm64_winpe_path, self.now = arm64_winpe_path, now
        self.ipxe_script = f"http://{ip}/{IPXE_SCRIPT}"
        self.log = log
        self.leases = {}        # mac(bytes) -> [ip, 到期时间]
        self.declined = {}      # ip -> 隔离到什么时候
        self._lock = threading.Lock()
        self.guard = None       # PxeGuard; None = 不设防 (测试/Windows)
        self.on_client = None   # ClientLog: 谁在要地址, 不发地址时也记 (#41)

    def _leasing(self):
        """67 口能发地址 (守卫 serving, 或不设防)."""
        return self.guard is None or self.guard.may_reply()

    def _booting(self):
        """能回引导信息 (守卫 serving / expired / proxy, 或不设防)."""
        return self.guard is None or self.guard.may_proxy()

    def _renewing(self):
        """不发新地址时, 还给不给已发出的租约续期 (守卫 expired)."""
        return self.guard is not None and self.guard.may_renew()

    def watch_reply(self, msg):
        """收到的 BOOTREPLY: 别人的 OFFER/ACK 就报给守卫."""
        sid = foreign_server(msg, self.ip)
        if sid and self.guard is not None:
            self.guard.foreign(sid, "被动监听", socket.inet_ntoa(msg[16:20]))

    # ---- 租约表

    def _holder(self, ip, now):
        """ip 现在被谁占着 (租约没过期); 没人占返回 None."""
        for mac, (lip, until) in self.leases.items():
            if lip == ip and until > now:
                return mac
        return None

    def _usable(self, ip, mac, now):
        return self.declined.get(ip, 0) <= now and self._holder(ip, now) in (None, mac)

    def offer_ip(self, mac, now=None):
        now = time.time() if now is None else now
        lease = self.leases.get(mac)
        if lease and self._usable(lease[0], mac, now):
            lease[1] = max(lease[1], now + self.OFFER_HOLD_S)
            return lease[0]
        for ip in self.pool:
            if self._usable(ip, mac, now):
                for other in [m for m, (lip, _) in self.leases.items() if lip == ip and m != mac]:
                    del self.leases[other]          # 过期的旧租约, 回收
                self.leases[mac] = [ip, now + self.OFFER_HOLD_S]
                return ip
        return None             # 池子用完: 宁可不回, 也不把同一个地址发给两台机器

    def _bootfile(self, opts, mac=None):
        """-> 引导文件; None = 不认识的架构, 不回. iPXE 再要地址时给脚本, 不然又拿到 shim 绕回 GRUB
        (Windows PE 走 GRUB -> iPXE -> wimboot); boot.ipxe 是 x86 的, 只给 x86-64 UEFI (或没报架构) 的 iPXE.
        ARM64 WinPE 开关对这台 MAC 打开时 (_winpe_build) 给 Windows 启动管理器."""
        return self._boot(opts, mac)[0]

    def _boot(self, opts, mac):
        """-> (引导文件, 多带的 option). 状态文件每个回包只读一次: 引导文件和 option 252 用同一个结果,
        不会读两次之间开关被关, 发出"bootaa64.efi 但没有 252"的包."""
        if is_ipxe(opts) and (client_arch(opts) is None or client_arch(opts) in ARCH_X64_UEFI):
            return self.ipxe_script, []
        build = self._winpe_build(opts, mac)
        if build == ARM64_MT86:
            return arm64_oneshot_efi(build), []
        if build:       # option 252: WDS 用来告诉启动管理器 BCD 在 TFTP 上的路径 (不带就去取 \\Boot\\BCD), 结尾带 NUL 同 WDS
            return arm64_winpe_efi(build), [encode_opt(252, arm64_winpe_bcd(build) + "\0")]
        return arch_bootfile(opts, self.uefi_file, self.bios_file, self.arm64_file), []

    def _winpe_build(self, opts, mac):
        """报 ARM64 UEFI、且 ARM64 WinPE 开关正对这台 MAC 打开 (没过期) -> build 号; 否则 None."""
        if mac is None or client_arch(opts) not in ARCH_ARM64_UEFI or not self.arm64_file:
            return None
        return arm64_winpe_armed(self.arm64_winpe_path, mac.hex(":"), self.now())

    def _unsupported(self, opts, mac, where):
        """不认识的架构: 记一笔, 调用方不回 (不发地址也不给引导文件, 免得固件拿 x86 的文件去起)."""
        if self._bootfile(opts) is not None:
            return False
        self.log.info("%s %s arch=%s vendor=%r: 架构不支持, 不回", where, mac.hex(":", 1),
                      opts.get(93, b"").hex(), opts.get(60, b"").decode("ascii", "replace"))
        return True

    def _reply(self, msg, kind, ip, opts):
        mac = msg[28:34]
        bootfile, winpe = self._boot(opts, mac)
        return build_dhcp_reply(msg, 2, ip, self.ip, [
            encode_opt(53, kind),
            encode_opt(60, "PXEClient"),
            encode_opt(54, (self.ip,)),
            encode_opt(51, struct.pack("!I", self.LEASE_S)),
            encode_opt(1, (self.netmask,)),
            encode_opt(3, (self.ip,)),
            encode_opt(66, self.ip),
            encode_opt(67, bootfile),
        ] + winpe, bootfile)

    def handle(self, msg, addr, now=None):
        parsed = parse_dhcp(msg)
        if not parsed:
            return None
        if msg[0] == 2:                     # 67 口上看到别人的回包 (中继之类)
            self.watch_reply(msg)
            return None
        if msg[0] != 1:
            return None
        if self.guard is not None:          # #125: 数有几台在要地址 (第 2 台出现就回到限时, 先于下面的判断)
            self.guard.note_client(parsed[1])
        if self.on_client is not None and parsed[2].get(53, b"")[0:1] == b"\x01":
            self.on_client(parsed[1].hex(":"), parsed[2].get(60, b"").decode("ascii", "replace"),
                           parsed[2].get(93, b"").hex())
        sid = parsed[2].get(54, b"")
        if self.guard is not None and parsed[2].get(53, b"")[0:1] == b"\x03" and len(sid) == 4 \
                and sid != socket.inet_aton(self.ip):
            # SELECTING 时才带 server-id: 客户端在这个网段上收到过别人的 OFFER
            self.guard.foreign(socket.inet_ntoa(sid), "客户端选了")
        if self._unsupported(parsed[2], parsed[1], "DHCP"):
            return None
        now = time.time() if now is None else now
        if not self._leasing():
            if self._renewing() and self.guard.may_serve_known(parsed[1]):
                with self._lock:
                    return self._handle(msg, addr, parsed, now, known=True)
            if self._renewing() and parsed[2].get(53, b"")[0:1] == b"\x03" and msg[12:16] != bytes(4):
                with self._lock:
                    return self._renew_only(msg, parsed, now)
            return self._proxy_offer(msg, parsed) if self._booting() else None
        with self._lock:
            return self._handle(msg, addr, parsed, now)

    def _renew_only(self, msg, parsed, now):
        """限时到了 (守卫 expired): 只给 RENEWING/REBINDING (ciaddr 就是它现有的、还没过期的租约) 续期,
        别的一概不回 (不 NAK: 不是我们的事就不吭声). 新机器、INIT-REBOOT 都拿不到地址."""
        _, mac, opts = parsed
        ciaddr = socket.inet_ntoa(msg[12:16])
        lease = self.leases.get(mac)
        if not lease or lease[0] != ciaddr or lease[1] <= now:
            return None
        lease[1] = now + self.LEASE_S
        self.log.info("DHCP REQUEST %s -> ACK %s (限时已到, 只续已发出的租约)", mac.hex(":", 1), ciaddr)
        return self._reply(msg, b"\x05", ciaddr, opts)

    def _handle(self, msg, addr, parsed, now, known=False):
        """known: 限时已到, 这台是窗口里 PXE 过的 (守卫 may_serve_known), 照常给, 日志标一下."""
        xid, mac, opts = parsed
        mac_hex = mac.hex(":", 1)
        msg_type = opts.get(53, b"")[0:1]
        vendor = opts.get(60, b"").decode("ascii", "replace")
        server_id = opts.get(54)
        ours = server_id == socket.inet_aton(self.ip)
        ciaddr = socket.inet_ntoa(msg[12:16])
        req_ip = socket.inet_ntoa(opts[50]) if len(opts.get(50, b"")) == 4 else \
            (ciaddr if ciaddr != "0.0.0.0" else None)
        lease = self.leases.get(mac)
        tag = " (限时已到, 窗口里 PXE 过的机器照常给)" if known else ""
        if vendor and msg_type == b"\x01" and addr:
            self.log.info("DHCP 客户端 %s vendor=%r arch=%s src=%s:%d", mac_hex,
                          vendor, opts.get(93, b"").hex(), addr[0], addr[1])
        if msg_type == b"\x01":  # DISCOVER
            ip = self.offer_ip(mac, now)
            if ip is None:
                self.log.warning("DHCP DISCOVER %s: 地址池已用完, 不回 OFFER", mac_hex)
                return None
            self.log.info("DHCP DISCOVER %s -> OFFER %s bootfile=%s%s", mac_hex, ip,
                          self._bootfile(opts, mac), tag)
            return self._reply(msg, b"\x02", ip, opts)
        if msg_type == b"\x03":  # REQUEST
            if server_id and not ours:
                return None     # 客户端选了别的 DHCP 服务器: 不 ACK 也不 NAK
            mine = lease is not None and (req_ip is None or req_ip == lease[0]) and \
                self._usable(lease[0], mac, now)
            if not mine:
                if not ours:    # INIT-REBOOT / 续租, 但不是我们的租约: 不是我们的事, 不吭声
                    return None
                self.log.info("DHCP REQUEST %s 拒绝 %s", mac_hex, req_ip)
                return build_dhcp_reply(msg, 2, "0.0.0.0", self.ip, [
                    encode_opt(53, b"\x06"), encode_opt(54, (self.ip,))])  # NAK
            lease[1] = now + self.LEASE_S
            self.log.info("DHCP REQUEST %s -> ACK %s%s", mac_hex, lease[0], tag)
            if self.guard is not None and vendor.startswith("PXEClient"):
                self.guard.pxe_acked(mac)
            return self._reply(msg, b"\x05", lease[0], opts)
        if msg_type in (b"\x04", b"\x07") and (ours or not server_id):  # DECLINE / RELEASE
            ip = req_ip if msg_type == b"\x04" else ciaddr
            if lease and lease[0] == ip:
                del self.leases[mac]
                if msg_type == b"\x04":
                    self.declined[ip] = now + self.DECLINE_HOLD_S
                    self.log.warning("DHCP DECLINE %s %s: 地址有冲突, 隔离 %ds", mac_hex, ip,
                                     self.DECLINE_HOLD_S)
                else:
                    self.log.info("DHCP RELEASE %s %s", mac_hex, ip)
        return None

    PROXY_ARCHES = ARCH_X64_UEFI + ARCH_ARM64_UEFI   # option 93: x86-64 / ARM64 UEFI. BIOS 不答 (代理模式下 pxelinux 没试过)

    def _proxy_offer(self, msg, parsed):
        """代理模式下的 67 口, 照 dnsmasq dhcp-range=...,proxy 对 UEFI 客户端的做法:
        只理带 option 60 PXEClient + option 93 的 DISCOVER, 回 yiaddr=0 的 OFFER (只有 siaddr / bootfile /
        option 54 60 97), 不带掩码/网关/租期, 也不带 option 43. 客户端地址照用正式 DHCP 的:
        UEFI 固件 (EDK2) 把它当 ProxyBinl, 拿到地址后单播到 siaddr:4011 要引导文件 (handle_proxy 回);
        iPXE 见 siaddr + bootfile 直接用. 两家都不会把 yiaddr=0 的 OFFER 当地址用. REQUEST/RELEASE 等一概不理."""
        _, mac, opts = parsed
        arch = opts.get(93, b"")
        if opts.get(53, b"")[0:1] != b"\x01" or not opts.get(60, b"").startswith(b"PXEClient") \
                or len(arch) != 2 or struct.unpack("!H", arch)[0] not in self.PROXY_ARCHES:
            return None
        bootfile, winpe = self._boot(opts, mac)
        if bootfile is None:            # ARM64 但没配引导文件
            return None
        extra = [encode_opt(97, opts[97])] if 97 in opts else []    # 规范: 客户端带了 UUID 就原样带回
        self.log.info("DHCP DISCOVER %s -> 代理 OFFER (不发地址) bootfile=%s", mac.hex(":", 1), bootfile)
        return build_dhcp_reply(msg, 2, "0.0.0.0", self.ip, [
            encode_opt(53, b"\x02"),
            encode_opt(60, "PXEClient"),
            encode_opt(54, (self.ip,)),
        ] + extra + [
            encode_opt(66, self.ip),
            encode_opt(67, bootfile),
        ] + winpe, bootfile)

    def handle_proxy(self, msg, addr):
        """proxyDHCP (UDP 4011): PXE 二阶段, 只回引导信息不租 IP (yiaddr=0).
        回包是单播回源: 源地址不在装机网段的不回, 不然会走默认路由从管理口出去."""
        parsed = parse_dhcp(msg)
        if not parsed or msg[0] != 1 or not self._booting():
            return None
        if ipaddress.ip_address(addr[0]) not in self.net:
            self.log.warning("proxyDHCP 来自 %s, 不在 %s, 不回", addr[0], self.net)
            return None
        xid, mac, opts = parsed
        msg_type = opts.get(53, b"")[0:1]
        if msg_type not in (b"\x01", b"\x03"):
            return None
        if self._unsupported(opts, mac, "proxyDHCP"):     # 不按 PROXY_ARCHES 卡: 自己发地址时 BIOS 的 ROM 也会来
            return None
        reply_type = b"\x02" if msg_type == b"\x01" else b"\x05"
        kind = "OFFER" if msg_type == b"\x01" else "ACK"
        bootfile, winpe = self._boot(opts, mac)
        self.log.info("proxyDHCP %s %s -> %s:%s bootfile=%s", kind, mac.hex(":", 1),
                      addr[0], addr[1], bootfile)
        return build_dhcp_reply(msg, 2, "0.0.0.0", self.ip, [
            encode_opt(53, reply_type),
            encode_opt(60, "PXEClient"),
            encode_opt(54, (self.ip,)),
            encode_opt(66, self.ip),
            encode_opt(67, bootfile),
        ] + winpe, bootfile)

    def serve_proxy(self, ready_event=None, sock=None):
        if sock is None:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            bind_retry(sock, (self.ip, 4011), log=self.log)
        if ready_event:
            ready_event.set()
        serve_loop(sock, self._on_proxy, self.log, "proxyDHCP")

    def _on_proxy(self, sock, msg, addr):
        reply = self.handle_proxy(msg, addr)
        if reply:
            sock.sendto(reply, addr)  # 单播回源

    def serve_watch(self, sock=None, sleep=time.sleep):
        """被动监听 UDP/68 (锁在装机口): 看别人的 OFFER/ACK. 和 dhcp_probe 一样带 SO_REUSEADDR 共用端口;
        绑不上 (端口被别的程序独占) 就每 30 秒再试, 不让线程死掉."""
        while sock is None:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                s.setsockopt(socket.SOL_SOCKET, SO_BINDTODEVICE, self.iface.encode())
                s.bind(("", 68))
                sock = s
            except OSError as e:
                s.close()
                self.log.warning("被动监听 UDP/68 绑不上: %s, 30 秒后重试", e)
                sleep(30)
        serve_loop(sock, lambda _s, msg, _a: self.watch_reply(msg), self.log, "DHCP 被动监听")

    def serve(self, ready_event=None, sock=None):
        if sock is None:
            sock = open_dhcp_socket(socket.socket(socket.AF_INET, socket.SOCK_DGRAM),
                                    self.ip, self.port, self.iface, log=self.log)
        if ready_event:
            ready_event.set()
        serve_loop(sock, self._on_dhcp, self.log, "DHCP")

    def _on_dhcp(self, sock, msg, addr):
        result = self.handle(msg, addr)
        if result:
            port = addr[1] if addr[1] != 67 else 68
            self.log.info("DHCP 回包 -> 255.255.255.255:%d + %s:%d", port, self.broadcast, port)
            sock.sendto(result, ("255.255.255.255", port))
            sock.sendto(result, (self.broadcast, port))


# ---------------------------------------------------------------- 装机菜单与装机模式
# 默认菜单超时后从本地盘启动, 救援只能手选 (#70); 推车上解锁时 kiosk_core 只给选定 MAC 写 grub.cfg-01-<mac>, 状态在 pxe-mode.json.
# 菜单模板只在这里一份 (kiosk_core 也用它); TFTP/HTTP 发菜单和 ks 之前再看一遍 pxe-mode.json 兜底,
# 车机界面不在时也不会误装.

PXE_MODE = "/opt/pxe/pxe-mode.json"

# Windows PE: GRUB 链式加载 iPXE (Rocky 的 GRUB 直接 linux wimboot 报 kernel too old), iPXE 二次 DHCP
# 拿到 boot.ipxe, 再用 wimboot 起 PE. 文件都在 tftp 根目录下, 由 80 口的 httpserve 出.
# ipxe.efi 必须是完整版 ipxe-x86_64.efi (snponly 被 GRUB 链式加载时认不到网卡);
# 微PE 的 wim 里没有 bootmgfw.efi, 要单独放.
WINPE_DIR = "win"
WINPE_FILES = ("ipxe.efi", "wimboot", "bootmgfw.efi", "bcd", "boot.sdi", "boot.wim")
WINPE_CHAIN = f"{WINPE_DIR}/ipxe.efi"
IPXE_SCRIPT = "boot.ipxe"
WINPE_TITLE = "WinPE (GRUB -> iPXE -> wimboot)"


# 本地盘: GRUB (EFI) 的 exit 退回固件, 固件按 BootOrder 接着试下一项 (一般就是硬盘), 跟没 PXE 时一样.
# 不 chainloader 某个 .efi: 路径因机器而异 (有的机器 bootmgfw.efi 还被换过), 开了安全启动时也未必让加载.
LOCAL_TITLE = "Boot from local disk"
LOCAL_ENTRY = f"menuentry '{LOCAL_TITLE}' {{\n    exit\n}}\n"

# Memtest86+ (#55): 官方 x86_64 文件既是 EFI 程序又是 Linux bzImage, 一个文件 UEFI / BIOS 两边都用.
# 放 tftp 根目录下 memtest/, 由 memtest_core.py 按固定版本下载校验后写入 (二进制不进仓库).
# 不动硬盘, 挂在默认菜单 (超时本地盘) 最后一项, 只能手选; EFI 文件没有签名, 开着安全启动会被 shim/GRUB 拒绝.
MEMTEST_EFI = "memtest/memtest64.efi"
MEMTEST_TITLE = "Memtest86+ memory test (HTTP; turn Secure Boot OFF first)"

# PassMark MemTest86 Site Edition: 商业授权, 要自备, 文件一律不进仓库 (docs/ARM64_PXE.md). 解压出的 EFI/BOOT/* 放 tftp 根下
# mt86site/, GRUB 经 TFTP chainloader (留着 PXE 的 DHCP 信息给它找 TFTP 服务器). 只能手选, 不在装机菜单里.
MT86_SITE_DIR = "mt86site"
MT86_SITE_TITLE = "MemTest86 (PassMark Site)"


def _mt86_site_entry(efi):
    return f"menuentry '{MT86_SITE_TITLE}' {{\n    chainloader /{MT86_SITE_DIR}/{efi}\n}}\n"


def grub_menu(ip, install=False):
    """GRUB 菜单: 默认 (第 0 项本地盘, 后面救援、MemTest86 Site, 最后 Memtest86+) / 自动装机. 救援是 root 带 sshd (可能无密码),
    只能人在屏幕前手选 (#70); Memtest 同样手选 (chainloader, 只走 HTTP). Linux 项都给 HTTP (快) 和 TFTP (慢) 两条路.
    装机菜单倒计时短, 不加 Memtest.
    装机项带 inst.ks.sendmac: anaconda 取 ks 时报 MAC, httpserve 据此核对是不是解锁的那台
    (防误装; MAC 头是客户端自报的, 不当访问控制)."""
    repo = f"http://{ip}:8000"
    if install:
        return ("set default=0\nset timeout=5\n\n" +
                _linux_entries(ip, "Rocky 9.8 auto install",
                               f"inst.repo={repo}/rocky inst.ks={repo}/ks.cfg inst.ks.sendmac"))
    return ("set default=0\nset timeout=10\n\n" + LOCAL_ENTRY + "\n" + _rescue_entries(ip) +
            "\n" + _mt86_site_entry("BOOTX64.efi") +
            f"\nmenuentry '{MEMTEST_TITLE}' {{\n    chainloader (http,{ip})/{MEMTEST_EFI}\n}}\n")


# ARM64 UEFI (#ARM64): 固件 TFTP 取 aa64/grubaa64.efi (Rocky 签名的 GRUB), GRUB 按自己所在目录取 aa64/grub.cfg.
# aa64/grub.cfg 不读盘, TFTP 发 grub_menu_arm64 生成的 (arm64_cfg_gate); aa64/ 下按 MAC 的菜单一律找不到:
# ARM 板子没有装机 / 解锁用途, x86 的 grub.cfg-01-<mac> 在根下, ARM 的 GRUB 不会去取.
# 诊断 Linux = Alpine aarch64 netboot (整个跑在内存 tmpfs 里), 包从推车上的本地子集仓库装, 不连外网.
ARM64_DIAG = f"{ARM64_DIR}/alpine"
ARM64_DIAG_FILES = ("vmlinuz-lts", "initramfs-lts", "modloop-lts")
# 包都在推车上的本地子集仓库 (arm64_diag_core.py fetch 备料), 装机口那边不保证能上外网
ARM64_DIAG_PKGS = ("python3", "acpica", "iasl", "dmidecode", "pciutils", "usbutils", "lsblk", "nvme-cli",
                   "smartmontools", "efibootmgr", "lshw", "ethtool", "iproute2")
ARM64_APKOVL = f"{ARM64_DIAG}/ops-diag.apkovl.tar.gz"    # 收集脚本 + 开机自启 (arm64_diag_core.build_apkovl)
# 飞腾 D2000 板载网卡 (ACPI FTGM0001) 驱动的附加 initrd (#119, scripts/arm64_nic_initrd.py 生成, 不进 git):
# 级联在 initramfs-lts 后面, initramfs 阶段取网前由 Alpine init 的 /etc/modules 加载. 别的板子上只是多装几个用不上的模块.
ARM64_NIC_INITRD = f"{ARM64_DIAG}/ftgm-initrd.cpio.gz"
DIAG_UPLOAD_PORT = 8081                                  # diag_upload.py 收诊断包
ARM64_DIAG_TITLE = "Diagnostic Linux in RAM (Alpine aarch64, console login root)"
# 串口: 显式给 PL011 的 ttyAMA0 (最后一个 console= 当 /dev/console), tty0 给屏幕; earlycon 无参数 = 按 ACPI SPCR / DT 自动.
# 实际是 ttyAMA 几要实机核对, 不对就在 GRUB 里按 e 改.
ARM64_CONSOLE = "earlycon console=tty0 console=ttyAMA0,115200"


def grub_menu_arm64(ip):
    """aa64/grub.cfg: 第 0 项本地盘 (exit 退回固件按 BootOrder 往下走), 超时 10 秒; 后面诊断 Linux 两条路, TFTP 在前 (#129:
    飞腾板上 GRUB 的 HTTP 拉大文件反复卡死, 成功时也慢; TFTP 13 + 28 MB 只要 5 秒), HTTP 标明可能卡住;
    modloop 和包总是 HTTP (Linux 自己下, 不经 GRUB); initrd 级联 ARM64_NIC_INITRD 带飞腾板载网卡驱动). 诊断项只能手选 (_manual_only 认 aa64/alpine), 不带 ssh_key (不开 sshd).
    起来后 apkovl 里的 ops-diag-collect 自动只读收集一遍, 打包 PUT 到 ops_diag= 给的推车地址."""
    http = f"http://{ip}/{ARM64_DIAG}"
    args = (f"ip=dhcp alpine_repo={http}/repo/main,{http}/repo/community modloop={http}/modloop-lts "
            f"pkgs={','.join(ARM64_DIAG_PKGS)} apkovl=http://{ip}/{ARM64_APKOVL} "
            f"ops_diag=http://{ip}:{DIAG_UPLOAD_PORT}/diag/ {ARM64_CONSOLE}")
    out = []
    for src, label in (("", "TFTP"), (f"(http,{ip})", "HTTP, GRUB may stall on large files")):
        out.append(f"menuentry '{ARM64_DIAG_TITLE} ({label})' {{\n"
                   f"    linux {src}/{ARM64_DIAG}/vmlinuz-lts {args}\n"
                   f"    initrd {src}/{ARM64_DIAG}/initramfs-lts {src}/{ARM64_NIC_INITRD}\n}}\n")
    return ("set default=0\nset timeout=10\n\n" + LOCAL_ENTRY + "\n" + "\n".join(out) +
            "\n" + _mt86_site_entry("BOOTAA64.efi") + "\n" + _arm64_winpe_entries())


def _arm64_winpe_entries():
    """ARM64 WinPE 冒烟测试 (只能手选, _manual_only 认 aa64/winpe): GRUB 经 TFTP 链式加载 Windows 启动管理器.
    启动管理器能不能认出自己是网络启动、接着经 TFTP 取 BCD / boot.wim, 要实机验 (docs/ARM64_WINPE.md);
    走不通就用 arm64-winpe 一次性开关让固件直接拿它."""
    return "\n".join(f"menuentry '{title}' {{\n    chainloader /{arm64_winpe_efi(build)}\n}}\n"
                     for build, title in ARM64_WINPE_BUILDS.items())


def arm64_winpe_efi(build):
    return f"{ARM64_WINPE_DIR}/{build}/bootaa64.efi"


def arm64_oneshot_efi(build):
    """一次性开关的目标 -> 固件直接拿的引导文件."""
    return f"{MT86_SITE_DIR}/BOOTAA64.efi" if build == ARM64_MT86 else arm64_winpe_efi(build)


def arm64_winpe_bcd(build):
    """option 252 里的 BCD 路径 (启动管理器的写法: 反斜杠, 从 TFTP 根算); 跟 scripts/arm64_winpe_bcd.py 生成的布局一致."""
    return "\\" + f"{ARM64_WINPE_DIR}/{build}/boot/bcd".replace("/", "\\")


def arm64_winpe_armed(path, mac, now):
    """ARM64 WinPE 一次性开关: 正对这台 MAC 打开、没过期 -> build 号; 别的 (没有、坏了、过期、别的 MAC) None.
    只有一个状态文件: 同时只能对一块板开, 再开会覆盖前一块."""
    try:
        with open(path) as f:
            st = json.load(f)
        build, until = st["build"], float(st["until"])
        # NaN / Infinity 时 now > until 恒假; 推车时钟回跳会把窗口拉长: 只认 [now, now + 上限] 里的 until
        if norm_mac(st["mac"]) != norm_mac(mac) or build not in ARM64_ONESHOT \
                or not (math.isfinite(until) and now <= until <= now + ARM64_WINPE_MAX_MIN * 60):
            return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return build


def arm64_winpe_arm(path, mac, build, minutes=15, now=None):
    """打开开关: 这台 MAC 在 minutes 分钟内下一次 ARM64 PXE 拿 Windows 启动管理器 / MemTest86 (传完一次自动关)."""
    if build not in ARM64_ONESHOT:
        raise ValueError(f"build 只能是 {'/'.join(ARM64_ONESHOT)}: {build!r}")
    if not 1 <= minutes <= ARM64_WINPE_MAX_MIN:
        raise ValueError(f"分钟数 1..{ARM64_WINPE_MAX_MIN}: {minutes}")
    now = time.time() if now is None else now
    doc = {"mac": norm_mac(mac), "build": build, "since": now, "until": now + minutes * 60}
    tmp = f"{path}.tmp"                 # 单文件可用, 不依赖 atomicfile; 改名是原子的
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f)
    os.replace(tmp, path)
    return doc


def arm64_winpe_disarm(path):
    """关掉开关; 本来就没开返回 False."""
    try:
        os.unlink(path)
        return True
    except FileNotFoundError:
        return False


def arm64_winpe_fetched(name, path=ARM64_WINPE_STATE):
    """TFTP 请求名是不是开关当前目标的引导文件 (正反斜杠、大小写都认) -> 目标名; 不是 / 没开 None.
    只认开着的那个: 开的是 MemTest86 时 WinPE 的文件传完不算, 反之亦然."""
    try:
        with open(path) as f:
            build = json.load(f)["build"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if build not in ARM64_ONESHOT:
        return None
    n = name.replace("\\", "/").lstrip("/").lower()
    return build if n == arm64_oneshot_efi(build).lower() else None


def pxelinux_menu(ip):
    """BIOS 机器的 pxelinux.cfg/default: 默认本地盘 (10 秒超时, LOCALBOOT 0 交回 BIOS 按启动顺序往下试),
    救援和 Memtest86+ 只能在 boot: 提示符下手敲标签名 (#70 同一条门禁). 不用 menu.c32.
    pxelinux.0 只会 TFTP, 路径相对 tftp 根. 没有任何自动装机项.
    ALLOWOPTIONS 0: 不能给标签加内核参数; IMPLICIT 0: 只能起 LABEL 里写的, 不能敲任意内核 / 配置文件名."""
    return ("DEFAULT local\nPROMPT 1\nTIMEOUT 100\nALLOWOPTIONS 0\nIMPLICIT 0\n"
            "SAY Local disk in 10 s. Type rescue or memtest and Enter to pick one.\n\n"
            "LABEL local\n    LOCALBOOT 0\n\n"
            "LABEL rescue\n    KERNEL vmlinuz\n"
            f"    APPEND initrd=initrd.img ip=dhcp {_rescue_args(f'http://{ip}:8000')}\n\n"
            f"LABEL memtest\n    LINUX {MEMTEST_EFI}\n")


def _rescue_args(repo):
    return f"inst.stage2={repo}/rocky inst.rescue inst.sshd inst.text"


def _rescue_entries(ip):
    return _linux_entries(ip, "Rescue shell", _rescue_args(f"http://{ip}:8000"))


def _linux_entries(ip, title, args):
    out = []
    for src, label in ((f"(http,{ip})", "HTTP fast"), ("", "TFTP slow")):
        out.append(f"menuentry '{title} ({label})' {{\n"
                   f"    linux {src}/vmlinuz ip=dhcp {args}\n"
                   f"    initrd {src}/initrd.img\n}}\n")
    return "\n".join(out)


def grub_menu_winpe(ip):
    """解锁用途 winpe 的 MAC 菜单: 默认 WinPE, 后面本地盘、救援; 不带任何自动装机项 (跟 rocky 用途分开,
    免得倒计时误装). timeout 放长到 15 秒, 被测机那头有时间看清."""
    return (f"set default=0\nset timeout=15\n\n"
            f"menuentry '{WINPE_TITLE}' {{\n    chainloader (http,{ip})/{WINPE_CHAIN}\n}}\n\n" +
            LOCAL_ENTRY + "\n" + _rescue_entries(ip))


def ipxe_script():
    """boot.ipxe: 路径相对脚本自己的 URL (http://<ip>/boot.ipxe), 不用写地址."""
    lines = ["#!ipxe", f"kernel {WINPE_DIR}/wimboot"]
    lines += [f"initrd -n {n} {WINPE_DIR}/{n}" for n in WINPE_FILES if n not in ("ipxe.efi", "wimboot")]
    return "\n".join(lines + ["boot"]) + "\n"


def _missing(root, sub, names):
    missing = []
    for n in names:
        try:
            ok = os.path.getsize(os.path.join(root, sub, n)) > 0
        except OSError:
            ok = False
        if not ok:
            missing.append(f"{sub}/{n}")
    return missing


def winpe_missing(root):
    """tftp 根目录下 win/ 缺的 (或空的, 拷到一半) 文件, 按 WINPE_FILES 顺序. 空列表 = 齐了."""
    return _missing(root, WINPE_DIR, WINPE_FILES)


# 整盘克隆 (#18): Clonezilla Live 的 live/ 三个文件放 tftp 根目录下 clonezilla/, 80 口 HTTP 出.
# GRUB 经 HTTP 取 kernel/initrd, live-boot 再按 fetch= 经 HTTP 取 squashfs (几百 MB, 不走 TFTP).
# 启动参数 (ocs-sr 命令、镜像仓库、目标盘) 由 clone_core 生成, 这里只管模板和 GRUB 转义.
CLONE_DIR = "clonezilla"
CLONE_FILES = ("vmlinuz", "initrd.img", "filesystem.squashfs")
CLONE_KERNEL = f"{CLONE_DIR}/vmlinuz"
CLONE_TITLES = {"clone-save": "Clonezilla save disk image to cart (reads this disk)",
                "clone-restore": "Clonezilla RESTORE image (overwrites this disk)"}
# GRUB 里会展开/截断/转义的字符, 以及 shell 元字符: 参数里一概不许 (clone_core 已经收紧, 这里再拦一道)
_GRUB_BAD = set("$\\'`;{}#|&<>\n\t\r")


def clone_missing(root):
    """tftp 根目录下 clonezilla/ 缺的 (或空的) 文件. 空列表 = 齐了, 才能按克隆用途解锁."""
    return _missing(root, CLONE_DIR, CLONE_FILES)


def _grub_arg(token):
    """一个内核参数 -> GRUB linux 行里的写法: 双引号转义成 \\" (Clonezilla 自己的 grub.cfg 也这么写),
    GRUB 不去引号, 原样交给内核, ocs_live_run="ocs-sr ..." 才是一个参数."""
    if not isinstance(token, str) or not token.strip() or any(c in _GRUB_BAD for c in token) \
            or token.count('"') not in (0, 2) or (token.count('"') == 2 and not token.endswith('"')):
        raise ValueError(f"启动参数不能进 GRUB 菜单: {token!r}")
    return token.replace('"', '\\"')


def grub_menu_clone(ip, purpose, params):
    """解锁用途 clone-save / clone-restore 的 MAC 菜单: 第 0 项 Clonezilla, 第 1 项本地盘, 后面救援,
    timeout 15, 不带任何自动装机项. 抓镜像默认第 0 项; 恢复要写盘, 默认第 1 项本地盘 (#70 前是救援),
    人在屏幕前手选才写.
    params 是 clone_core.boot_params 的 token 列表; 只走 HTTP."""
    if purpose not in CLONE_TITLES:
        raise ValueError(f"克隆用途不对: {purpose!r}")
    args = " ".join(_grub_arg(t) for t in params)
    default = 1 if purpose == "clone-restore" else 0
    return (f"set default={default}\nset timeout=15\n\n"
            f"menuentry '{CLONE_TITLES[purpose]}' {{\n"
            f"    linux (http,{ip})/{CLONE_KERNEL} {args} fetch=http://{ip}/{CLONE_DIR}/filesystem.squashfs\n"
            f"    initrd (http,{ip})/{CLONE_DIR}/initrd.img\n}}\n\n" +
            LOCAL_ENTRY + "\n" + _rescue_entries(ip))


_RESCUE_KW = ("inst.rescue", "inst.sshd")


def _manual_only(text):
    """只能手选的项: 救援 (inst.rescue / inst.sshd, 区分大小写同 GRUB 参数)、Memtest86+ (#58 审查; 不分大小写,
    认 memtest 这个词, 路径 memtest/memtest64.efi、mt86plus 都算) 、ARM64 诊断 Linux (路径 aa64/alpine)、MemTest86 Site (路径 mt86site)
    或 ARM64 WinPE (路径 aa64/winpe; 后三者不分大小写)."""
    low = text.lower()
    return (any(k in text for k in _RESCUE_KW) or "memtest" in low or "mt86plus" in low or ARM64_DIAG in low
            or MT86_SITE_DIR in low or ARM64_WINPE_DIR in low)


MENU_MAX = 64 * 1024        # GRUB 菜单是小文本; 比这大的 grub.cfg* 不发 (TFTP 换默认菜单, HTTP 403), 上锁时删
_TOP_DEFAULT = re.compile(r"set default=(0|[1-9][0-9]*)")
_TOP_TIMEOUT = re.compile(r"set timeout=[0-9]+")
_TOP_ENTRY = re.compile(r"menuentry '[^'\\]*' \{")
_BODY_BAD = set(";{}$\"'\\")


def rescue_default_menu(text):
    r"""默认项可能是救援 (inst.rescue / inst.sshd: root 可能无密码) 或 Memtest86+ 的菜单 (都只能手选; #70 之前的老菜单、
    手写的 Memtest 默认菜单就是). 不带这些关键字 (_manual_only) 的放过. 带的话用正向语法白名单, 只有完全落在这个子集里、且默认项不带关键字才放过:
      顶层每行 (去掉首尾空白, CRLF 当 LF) 只能是: 空行; # 注释; set default=<十进制, 无前导零> (至多一次);
      set timeout=<数字>; menuentry '<不含引号和反斜杠的标题>' {
      菜单项里每行任意命令, 但不许出现 ; { } $ " ' \ (只许 \" 这种转义引号, 克隆参数要用), 不许再开 menuentry
      / submenu; 收尾的 } 必须独占一行; 文末不能有没闭合的项.
    default 没设按 0, 越界按 GRUB 回落第 0 项. 推车生成的所有菜单和 windows/grub.cfg 都在这个子集里.
    只针对 #70 之前的老菜单和普通手写菜单, 不防能写 tftp 树的对抗者 (发送时兜底, 不是访问控制).
    关键字被 GRUB 转义藏起来 (inst.res\cue 这种) 认不出, 同理不防."""
    text = text.lstrip("\ufeff").replace("\r\n", "\n")
    if not _manual_only(text):
        return False
    entries, body, default = [], None, None
    for line in text.split("\n"):
        s = line.strip()
        if body is not None:
            if s == "}":
                entries.append("\n".join(body))
                body = None
            elif _BODY_BAD & set(s.replace('\\"', "")) or re.match(r"(menuentry|submenu)\b", s):
                return True
            else:
                body.append(s)
            continue
        if not s or s.startswith("#") or _TOP_TIMEOUT.fullmatch(s):
            continue
        m = _TOP_DEFAULT.fullmatch(s)
        if m and default is None:
            default = int(m.group(1))
        elif _TOP_ENTRY.fullmatch(s):
            body = []
        else:
            return True
    if body is not None or not entries:
        return True
    idx = default if default is not None and default < len(entries) else 0
    return _manual_only(entries[idx])


def unlock_only_menu(text):
    """只能给解锁那台机器的菜单: 带自动装机 (inst.ks=)、WinPE 链式加载项或 Clonezilla 克隆项."""
    return "inst.ks=" in text or WINPE_CHAIN in text or CLONE_KERNEL in text or "ocs_live_run" in text



def norm_name(name):
    """门禁比较用的文件名: 截掉 ":" 之后 (NTFS 备用数据流 ks.cfg::$DATA), 去尾部点和空格, 转小写.
    只为门禁比较 (ks / grub.cfg* / pxelinux.cfg / 备份名) 照 NTFS 的规则归一, 不是通用的文件名归一函数, 别拿去拼路径或开文件.
    Windows 部署 (NTFS 大小写不敏感、自动去尾点) 上 KS.CFG / Grub.cfg-01-… / ks.cfg. 都是同一个文件."""
    return name.split(":", 1)[0].rstrip(". ").lower()


def private_name(name):
    """两个服务都不发的: *.bak* (ks_write 轮换的备份, 有旧密码哈希) 和 *.tmp (atomicfile 写到一半的临时文件)."""
    n = norm_name(name)
    return ".bak" in n or n.endswith(".tmp")


def pxelinux_cfg_gate(root, path):
    """pxelinux 门禁 (#55, 白名单): "default" = 根下 pxelinux.cfg/default (发 pxelinux_menu 生成的, 不读盘);
    "deny" = 请求路径或解开符号链接后的真实路径里任何一级叫 pxelinux.cfg (子目录、bios/pxelinux.cfg、别名);
    None = 跟 pxelinux.cfg 无关. 每一级先过 norm_name (Windows 部署的文件系统会这么归一).
    不防硬链接 (os.link 出来的别名, 真实路径不含 pxelinux.cfg): 无害, 因为 pxelinux 只会自己去取 pxelinux.cfg/ 下的名字,
    别的文件只有菜单点名才会被取, 而菜单是生成的 (没有 INCLUDE/CONFIG, IMPLICIT 0). 前提同 TftpServer: tftp 根只有 root 能写."""
    def parts(p, r):
        return [norm_name(c) for c in os.path.relpath(p, r).replace(os.sep, "/").split("/")]
    rel = parts(path, root)
    if rel == ["pxelinux.cfg", "default"]:
        return "default"
    real = parts(os.path.realpath(path), os.path.realpath(root))
    return "deny" if "pxelinux.cfg" in rel or "pxelinux.cfg" in real else None


def arm64_cfg_gate(root, path):
    """ARM64 菜单门禁 (白名单, 同 pxelinux_cfg_gate): "default" = 根下 aa64/grub.cfg (发 grub_menu_arm64 生成的, 不读盘);
    "deny" = aa64/ 下 (请求路径或解开符号链接后的真实路径) 任何一级以 grub.cfg 开头的别的名字
    (grub.cfg-01-<mac>、grub.cfg-<IP 十六进制>、子目录里的、备份); None = 无关."""
    def parts(p, r):
        return [norm_name(c) for c in os.path.relpath(p, r).replace(os.sep, "/").split("/")]
    rel = parts(path, root)
    if rel == [ARM64_DIR, "grub.cfg"]:
        return "default"
    real = parts(os.path.realpath(path), os.path.realpath(root))
    for ps in (rel, real):
        if ps[0] == ARM64_DIR and any(c.startswith("grub.cfg") for c in ps[1:]):
            return "deny"
    return None


def norm_mac(mac):
    m = mac.strip().lower().replace("-", ":")
    if len(m.split(":")) != 6 or not all(len(p) == 2 and all(c in "0123456789abcdef" for c in p)
                                          for p in m.split(":")):
        raise ValueError(f"不是 MAC 地址: {mac!r}")
    return m


def pxe_mode(path=PXE_MODE, now=None):
    """{"mode": "rescue"} / {"mode": "install", mac, since, until} / 过期则 mode="expired".
    恢复一批 (#18) 时文件里多一个 macs 名单, 结果里也带 macs. 文件没有、坏了、字段不对
    (含 macs 不是非空 MAC 列表) 一律当没解锁 (mode 仍叫 "rescue", 发默认菜单)."""
    now = time.time() if now is None else now
    try:
        with open(path) as f:
            st = json.load(f)
        mac, since, until = norm_mac(st["mac"]), st["since"], st["until"]
        armed = now <= until
        macs = None
        if "macs" in st:
            if not isinstance(st["macs"], list) or not st["macs"]:
                raise ValueError("macs")
            macs = [norm_mac(m) for m in st["macs"]]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {"mode": "rescue"}
    out = {"mode": "install" if armed else "expired", "mac": mac, "since": since, "until": until}
    if macs is not None:
        out["macs"] = macs
    return out


def menu_mac(name):
    """grub.cfg-01-<mac> -> mac; 别的名字 None."""
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    if not base.startswith("grub.cfg-01-"):
        return None
    try:
        return norm_mac(base[len("grub.cfg-01-"):])
    except ValueError:
        return None


def install_allowed(mac, mode):
    """mac 现在能不能拿解锁菜单: 没过期, 且是解锁的那台 (一批时在 macs 名单里)."""
    return bool(mac) and mode.get("mode") == "install" and mac in mode.get("macs", [mode.get("mac")])


# ---------------------------------------------------------------- TFTP

TFTP_MIN_BLKSIZE, TFTP_MAX_BLKSIZE = 8, 65464     # RFC 2348


def tftp_error(code, text):
    return b"\x00\x05" + struct.pack("!H", code) + text.encode() + b"\x00"


def parse_rrq(msg):
    """RRQ -> (文件名, mode, {选项: 值}); blksize 转成 int 并校验范围. 格式不对抛 ValueError."""
    if msg[0:2] != b"\x00\x01" or not msg.endswith(b"\x00"):
        raise ValueError("RRQ 格式不对")
    parts = msg[2:-1].split(b"\x00")
    if len(parts) < 2 or len(parts) % 2 or not parts[0]:
        raise ValueError("RRQ 缺文件名/模式, 或选项不成对")
    name = parts[0].decode("utf-8", "replace")
    mode = parts[1].decode("ascii", "replace").lower()
    opts = {}
    for i in range(2, len(parts), 2):
        opts[parts[i].decode("ascii", "replace").lower()] = parts[i + 1].decode("ascii", "replace")
    if "blksize" in opts:
        b = opts["blksize"]
        if not b.isdigit() or not TFTP_MIN_BLKSIZE <= int(b) <= TFTP_MAX_BLKSIZE:
            raise ValueError(f"blksize 不合法: {b!r}")
        opts["blksize"] = int(b)
    return name, mode, opts


def _await_ack(sock, client, block):
    """等对方的 ACK block. True=收到; False=超时/对方报错; 别处来的包忽略."""
    while True:
        try:
            pkt, src = sock.recvfrom(2048)
        except socket.timeout:
            return False
        if src != client:
            continue
        if pkt[0:2] == b"\x00\x05":
            raise ConnectionAbortedError(pkt[4:].split(b"\x00")[0].decode("utf-8", "replace"))
        if pkt[0:2] == b"\x00\x04" and len(pkt) >= 4 and struct.unpack("!H", pkt[2:4])[0] == block:
            return True
        # 重复的旧 ACK: 接着等, 超时后外层重发


def _send_and_wait(sock, client, pkt, block, retries):
    for _ in range(retries):
        sock.sendto(pkt, client)
        if _await_ack(sock, client, block):
            return True
    return False


def tftp_send_file(sock, client, f, size, blksize, retries=5):
    """按块 seek+read 发出去, 块号按 16 位回绕 (大于 32MB 的 initrd 在 blksize=512 时会超).
    最后一块不足 blksize (整除时补一个空块). 返回是否传完; 对方报错抛 ConnectionAbortedError."""
    total = size // blksize + 1
    for n in range(1, total + 1):
        f.seek((n - 1) * blksize)
        chunk = f.read(blksize)
        wire = n & 0xFFFF
        if not _send_and_wait(sock, client, b"\x00\x03" + struct.pack("!H", wire) + chunk, wire, retries):
            return False
    return True


def tftp_safe_name(root, name):
    name = name.replace("\\", "/").lstrip("/")
    path = os.path.normpath(os.path.join(root, name))
    if not path.startswith(os.path.abspath(root) + os.sep) and path != os.path.abspath(root):
        raise PermissionError(name)
    return path


class TftpServer:
    MENU_MAX = MENU_MAX

    def __init__(self, ip, root, log, blksize=1428, timeout=2.0, retries=5, port=69,
                 sock_factory=None, pxe_mode_path=PXE_MODE, now=time.time, event=cart_event,
                 arm64_winpe_path=ARM64_WINPE_STATE):
        self.ip, self.root, self.log = ip, os.path.abspath(root), log
        self.blksize, self.timeout, self.retries = blksize, timeout, retries
        self.port = port
        self.sock_factory = sock_factory or (lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
        self.pxe_mode_path, self.now, self.event = pxe_mode_path, now, event
        self.arm64_winpe_path = arm64_winpe_path

    def serve(self, ready_event=None, sock=None):
        if sock is None:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            bind_retry(sock, (self.ip, self.port), log=self.log)
        if ready_event:
            ready_event.set()
        serve_loop(sock, self._dispatch, self.log, "TFTP")

    def _dispatch(self, sock, msg, addr):
        if msg[0:2] == b"\x00\x01":  # RRQ
            threading.Thread(target=self._rrq, args=(msg, addr), daemon=True).start()
        else:
            self.log.warning("TFTP 未知 opcode %s from %s", msg[0:2].hex(), addr)
            sock.sendto(tftp_error(4, "Only RRQ supported"), addr)

    def open_file(self, name, client):
        """-> (文件对象, 大小, 日志前缀). 找不到/越界抛 OSError.
        GRUB 会取的菜单 (grub.cfg*) 里带 inst.ks= 或 WinPE 项的 (unlock_only_menu), 只有已解锁、
        没过期、文件名就是那台 MAC 时才照发, 否则换成默认菜单 (超时本地盘; 日志前缀不同, 车机不会当成菜单被取走).
        默认项可能是救援的 (rescue_default_menu, #70 之前留下的; 已放行的解锁菜单也查), 一律换成默认菜单.
        pxelinux (#55, 白名单, pxelinux_cfg_gate): pxelinux.cfg/default 不读盘, 发 pxelinux_menu 生成的;
        pxelinux.cfg 下别的 (任意深度、别名) 一律找不到, pxelinux 会落到 default.
        文件名判断都先过 norm_name (大小写不敏感的文件系统). grub.cfg.* (GRUB 不会去取的备份) 和 private_name 一律找不到.
        前提: tftp 根只有 root 能写 (不用 O_NOFOLLOW 防"检查后换成链接"; 能在根下放链接的人本来就能改菜单)."""
        path = tftp_safe_name(self.root, name)
        cfg = pxelinux_cfg_gate(self.root, path)
        if cfg == "default":
            data = pxelinux_menu(self.ip).encode()
            return io.BytesIO(data), len(data), f"TFTP RRQ {name} (推车生成)"
        if cfg == "deny":
            raise FileNotFoundError(f"{name} 不发 (pxelinux 只出推车生成的 default)")
        arm = arm64_cfg_gate(self.root, path)
        if arm == "default":
            data = grub_menu_arm64(self.ip).encode()
            return io.BytesIO(data), len(data), f"TFTP RRQ {name} (推车生成, ARM64)"
        if arm == "deny":
            raise FileNotFoundError(f"{name} 不发 (aa64/ 只出推车生成的 grub.cfg)")
        base = norm_name(os.path.basename(path))
        if private_name(base) or base.startswith("grub.cfg."):
            raise FileNotFoundError(f"{name} 不发 (备份 / 临时文件)")
        if not base.startswith("grub.cfg"):
            f = open(path, "rb")
            return f, os.fstat(f.fileno()).st_size, f"TFTP RRQ {name}"
        why = None
        if not stat.S_ISREG(os.stat(path).st_mode):        # FIFO / 设备: 不打开 (会卡住), 不当菜单发
            why = "不是普通文件"
        else:
            with open(path, "rb") as f:
                data = f.read(self.MENU_MAX + 1)           # 按读到的长度判断, 不信 fstat (可能还在写)
            text = data.decode("utf-8", "replace")
            if len(data) > self.MENU_MAX:
                why = "菜单超长"
            elif unlock_only_menu(text) and not install_allowed(menu_mac(base),
                                                                pxe_mode(self.pxe_mode_path, self.now())):
                why = "未解锁"
            elif rescue_default_menu(text):
                why = "默认项是救援或 Memtest"
        if why:
            data = grub_menu(self.ip).encode()
            return io.BytesIO(data), len(data), f"TFTP RRQ {name} {why}, 回默认菜单"
        if unlock_only_menu(text):
            self.event(f"装机菜单被取走 mac={menu_mac(base)} from {client[0]}")
        return io.BytesIO(data), len(data), f"TFTP RRQ {name}"

    def _rrq(self, msg, addr):
        client = (addr[0], addr[1])
        sock = self.sock_factory()
        try:
            self._session(sock, msg, client)
        except Exception:
            self.log.exception("TFTP 会话异常 %s", client)
        finally:
            sock.close()

    def _session(self, sock, msg, client):
        sock.settimeout(self.timeout)
        try:
            name, mode, opts = parse_rrq(msg)
        except ValueError as e:
            self.log.info("TFTP 坏请求 from %s: %s", client[0], e)
            sock.sendto(tftp_error(8 if b"blksize" in msg.lower() else 4, str(e)), client)
            return
        if mode != "octet":
            self.log.warning("TFTP RRQ %s 非 octet 模式: %r", name, mode)
        blksize = min(opts.get("blksize", 512), self.blksize)
        try:
            f, size, what = self.open_file(name, client)
        except OSError as e:          # PermissionError 也是 OSError
            self.log.info("TFTP RRQ %s 失败: %s", name, e)
            sock.sendto(tftp_error(1, "File not found"), client)
            return
        with f:
            self.log.info("%s (%d bytes, blksize=%d) from %s", what, size, blksize, client[0])
            try:
                if "blksize" in opts or "tsize" in opts:
                    oack = b"\x00\x06"
                    if "blksize" in opts:
                        oack += b"blksize\x00" + str(blksize).encode() + b"\x00"
                    if "tsize" in opts:
                        oack += b"tsize\x00" + str(size).encode() + b"\x00"
                    if not _send_and_wait(sock, client, oack, 0, self.retries):
                        self.log.info("TFTP %s OACK 无 ACK0, 放弃", name)
                        return
                done = tftp_send_file(sock, client, f, size, blksize, self.retries)
            except ConnectionAbortedError as e:
                self.log.info("TFTP %s 客户端中止: %s", name, e)   # PXE ROM 先问 tsize 再断开是常态
                return
        self.log.info("TFTP %s %s", name, "传输完成" if done else "无 ACK, 放弃")
        target = arm64_winpe_fetched(name, self.arm64_winpe_path) if done else None
        if target and arm64_winpe_disarm(self.arm64_winpe_path):
            what = "MemTest86" if target == ARM64_MT86 else "WinPE 启动管理器"
            self.event(f"ARM64 {what}已传给 {client[0]}, 一次性开关已关")


# ---------------------------------------------------------------- main

def _env_arm64_file(default=ARM64_EFI):
    """pxe.env 里的 PXE_ARM64_FILE: ARM64 UEFI 的引导文件 (相对 tftp 根); 没写用 aa64/grubaa64.efi."""
    return os.environ.get("PXE_ARM64_FILE") or default


def _env_minutes(default=SERVE_S // 60):
    """pxe.env 里的 PXE_SERVE_MINUTES (单元的 EnvironmentFile 带进来); 没写/写坏了用默认."""
    try:
        return int(os.environ.get("PXE_SERVE_MINUTES") or default)
    except ValueError:
        return default


def parse_args(argv):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("serve")
    p.add_argument("--ip", required=True)
    p.add_argument("--prefix", type=int, default=24, help="装机网段前缀长度, 算掩码和广播地址")
    p.add_argument("--pool", required=True)
    p.add_argument("--tftp-root", required=True)
    p.add_argument("--uefi-file", default="shimx64.efi")
    p.add_argument("--bios-file", default="pxelinux.0")
    p.add_argument("--arm64-file", default=_env_arm64_file(),
                   help="ARM64 UEFI (option 93 = 000b) 的引导文件; 默认取 PXE_ARM64_FILE 或 aa64/grubaa64.efi")
    p.add_argument("--log", default=None)
    p.add_argument("--iface", default=None, help="装机口网卡名 (Linux 必填, 否则收不到 DHCP 广播)")
    p.add_argument("--guard-state", default=GUARD_STATE, help="守卫状态文件 (JSON)")
    p.add_argument("--serve-minutes", type=int, default=_env_minutes(),
                   help="网络里没别的 DHCP 时自己发地址的限时 (分钟, 0 = 不限时); 默认取 PXE_SERVE_MINUTES 或 30")
    p.add_argument("--renew-file", default=RENEW_PATH, help="车机写续期请求的文件")
    p.add_argument("--pxe-mode", default=PXE_MODE, help="装机模式状态文件 (kiosk 解锁时写)")
    p.add_argument("--arm64-winpe-state", default=ARM64_WINPE_STATE, help="ARM64 WinPE 一次性开关的状态文件")
    w = sub.add_parser("arm64-winpe", help="按 MAC 一次性: 那台 ARM64 下次 PXE 直接拿 Windows 启动管理器 (docs/ARM64_WINPE.md)")
    w.add_argument("--mac")
    w.add_argument("--build", choices=list(ARM64_WINPE_BUILDS))
    w.add_argument("--minutes", type=int, default=15, help=f"多久内有效 (1..{ARM64_WINPE_MAX_MIN}), 默认 15")
    w.add_argument("--off", action="store_true", help="关掉开关")
    w.add_argument("--state", default=ARM64_WINPE_STATE)
    m = sub.add_parser("arm64-mt86", help="按 MAC 一次性: 那台 ARM64 下次 PXE 固件直接拿 MemTest86, 不过 GRUB (docs/ARM64_PXE.md)")
    m.add_argument("--mac")
    m.add_argument("--minutes", type=int, default=15, help=f"多久内有效 (1..{ARM64_WINPE_MAX_MIN}), 默认 15")
    m.add_argument("--off", action="store_true", help="关掉开关 (WinPE 的也一起关, 同一个文件)")
    m.add_argument("--state", default=ARM64_WINPE_STATE)
    args = ap.parse_args(argv)
    if args.cmd == "arm64-mt86":
        if not args.off and not args.mac:
            ap.error("arm64-mt86 要 --mac (或 --off)")
        args.build = ARM64_MT86
    if args.cmd == "arm64-winpe" and not args.off and not (args.mac and args.build):
        ap.error("arm64-winpe 要 --mac 和 --build (或 --off)")
    return args


def arm64_winpe_cli(args):
    if args.off:
        print("已关" if arm64_winpe_disarm(args.state) else "本来就没开")
        return
    try:
        doc = arm64_winpe_arm(args.state, args.mac, args.build, args.minutes)
    except ValueError as e:
        sys.exit(f"参数不对: {e}")
    bcd = "" if doc["build"] == ARM64_MT86 else f" (BCD {arm64_winpe_bcd(doc['build'])})"
    print(f"已开: {doc['mac']} 下次 ARM64 PXE 拿 {arm64_oneshot_efi(doc['build'])}{bcd}, "
          f"{args.minutes} 分钟内有效, 传完一次自动关")


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if args.cmd in ("arm64-winpe", "arm64-mt86"):
        return arm64_winpe_cli(args)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(message)s",
        handlers=[logging.StreamHandler()] +
                 ([logging.FileHandler(args.log, encoding="utf-8")] if args.log else []),
    )
    log = logging.getLogger("pxe")
    log.info("PXE 服务启动 ip=%s/%d pool=%s tftp-root=%s 自己发地址限时 %s", args.ip, args.prefix, args.pool,
             args.tftp_root, f"{args.serve_minutes} 分钟" if args.serve_minutes > 0 else "不限")

    try:
        dhcp = DhcpServer(args.ip, *args.pool.split(","), args.uefi_file, args.bios_file, log,
                          iface=args.iface, prefix=args.prefix, arm64_file=args.arm64_file,
                          arm64_winpe_path=args.arm64_winpe_state)
    except (ValueError, TypeError) as e:
        log.error("参数不对: %s", e)
        sys.exit(EXIT_CONFIG)
    dhcp.on_client = ClientLog()
    linux = sys.platform.startswith("linux")
    if linux and not args.iface:
        log.warning("Linux 上没给 --iface: DHCP 只绑 %s, 收不到客户端的广播 DISCOVER", args.ip)
    guard = PxeGuard(args.ip, args.iface if linux else None, log, probe=default_probe(),
                     state_path=args.guard_state, prefix=args.prefix,
                     serve_s=max(0, args.serve_minutes) * 60, renew_path=args.renew_file)
    dhcp.guard = guard
    guard.tick()                    # 先探测: 探明之前一个包都不发, 有别人的 DHCP 就只当代理
    tftp = TftpServer(args.ip, args.tftp_root, log, pxe_mode_path=args.pxe_mode,
                      arm64_winpe_path=args.arm64_winpe_state)
    ev1, ev2, ev3 = threading.Event(), threading.Event(), threading.Event()
    threads = [threading.Thread(target=dhcp.serve, args=(ev1,), name="dhcp", daemon=True),
               threading.Thread(target=tftp.serve, args=(ev2,), name="tftp", daemon=True),
               threading.Thread(target=dhcp.serve_proxy, args=(ev3,), name="proxydhcp", daemon=True)]
    if linux and args.iface:
        threads.append(threading.Thread(target=dhcp.serve_watch, name="watch", daemon=True))
    for t in threads:
        t.start()
    for ev in (ev1, ev2, ev3):     # 真绑上了才报就绪; 地址没出现就一直等 (bind_retry 里会提示)
        while not ev.wait(2):
            guard.tick()
            if not all(t.is_alive() for t in threads):
                break
    log.info("DHCP UDP/67 + proxyDHCP UDP/4011 + TFTP UDP/69 就绪, 守卫 %s", guard.state)
    sys.exit(supervise(threads, log, guard=guard))


if __name__ == "__main__":
    main()
