"""pxeserver 协议层测试: 红绿循环的绿侧. 全部本机回环高位端口, 不碰真接口."""

import errno
import io
import socket
import struct
import threading

import pytest

from pxeserver import (
    DhcpServer, TftpServer, arch_bootfile, build_dhcp_reply, encode_opt,
    parse_dhcp, tftp_safe_name,
)


def make_discover(mac=b"\xaa\xbb\xcc\xdd\xee\x01", arch=7, with_arch=True):
    msg = bytearray(240)
    msg[0] = 1  # BOOTREQUEST
    msg[1] = 1  # ethernet
    msg[2] = 6  # hlen
    msg[4:8] = b"\x99\x88\x77\x66"  # xid
    msg[28:34] = mac
    msg[236:240] = b"\x63\x82\x53\x63"
    opts = encode_opt(53, b"\x01")
    if with_arch:
        opts += encode_opt(93, struct.pack("!H", arch))
    return bytes(msg) + opts + b"\xff"


class FakeLog:
    def info(self, *a, **k): pass
    def warning(self, *a, **k): pass
    def exception(self, *a, **k): pass
    def error(self, *a, **k): pass


def dhcp_for_test():
    return DhcpServer("192.0.2.1", "192.0.2.10", "192.0.2.12",
                      "shimx64.efi", "pxelinux.0", FakeLog(), port=1167)


# ---- DHCP 报文层

def test_parse_dhcp_roundtrip():
    xid, mac, opts = parse_dhcp(make_discover())
    assert xid == b"\x99\x88\x77\x66"
    assert mac == b"\xaa\xbb\xcc\xdd\xee\x01"
    assert opts[53] == b"\x01"
    assert struct.unpack("!H", opts[93])[0] == 7


def test_parse_rejects_garbage():
    assert parse_dhcp(b"\x01" * 100) is None
    assert parse_dhcp(b"\x00" * 240) is None  # 无 magic cookie


def test_arch_bootfile_dispatch():
    assert arch_bootfile({93: struct.pack("!H", 7)}, "shim.efi", "pxelinux.0") == "shim.efi"
    assert arch_bootfile({93: struct.pack("!H", 9)}, "shim.efi", "pxelinux.0") == "shim.efi"
    assert arch_bootfile({93: struct.pack("!H", 0)}, "shim.efi", "pxelinux.0") == "pxelinux.0"
    assert arch_bootfile({}, "shim.efi", "pxelinux.0") == "shim.efi"


def test_offer_has_bootfile_and_next_server():
    d = dhcp_for_test()
    reply = d.handle(make_discover(), ("127.0.0.1", 68))
    assert reply is not None
    _, _, opts = parse_dhcp(reply)
    assert opts[53] == b"\x02"  # OFFER
    assert opts[67] == b"shimx64.efi"
    assert socket.inet_ntoa(reply[20:24]) == "192.0.2.1"  # siaddr = TFTP


def make_ipxe_discover():
    """iPXE 自己发的 DHCP: option 77 (user class) = "iPXE"."""
    return make_discover()[:-1] + encode_opt(77, b"iPXE") + b"\xff"


def test_ipxe_client_gets_script_url():
    # GRUB 链式加载 iPXE 后, iPXE 再要一次地址: 给脚本 URL, 不然又拿 shim 绕回 GRUB
    d = dhcp_for_test()
    reply = d.handle(make_ipxe_discover(), ("127.0.0.1", 68))
    _, _, opts = parse_dhcp(reply)
    assert opts[67] == b"http://192.0.2.1/boot.ipxe"
    assert reply[108:236].split(b"\x00")[0] == b"http://192.0.2.1/boot.ipxe"


def test_ipxe_client_via_proxy_gets_script_url():
    d = dhcp_for_test()
    reply = d.handle_proxy(make_ipxe_discover(), ("192.0.2.10", 4011))
    _, _, opts = parse_dhcp(reply)
    assert opts[67] == b"http://192.0.2.1/boot.ipxe"


def test_firmware_pxe_still_gets_shim():
    d = dhcp_for_test()
    _, _, opts = parse_dhcp(d.handle(make_discover(), ("127.0.0.1", 68)))
    assert opts[67] == b"shimx64.efi"


def test_offer_has_option_60_pxeclient():
    d = dhcp_for_test()
    reply = d.handle(make_discover(), None)
    _, _, opts = parse_dhcp(reply)
    assert opts[60] == b"PXEClient"


def test_request_ack_has_option_60():
    d = dhcp_for_test()
    d.handle(make_discover(mac=b"\x0a\x0b\x0c\x0d\x0e\x0f"), None)
    req = bytes(bytearray(make_discover(mac=b"\x0a\x0b\x0c\x0d\x0e\x0f"))[:240] +
                encode_opt(53, b"\x03") + encode_opt(50, ("192.0.2.10",)) + encode_opt(54, ("192.0.2.1",)) + b"\xff")
    reply = d.handle(req, None)
    _, _, opts = parse_dhcp(reply)
    assert opts[60] == b"PXEClient"


def test_offer_subnet_mask_is_packed_ip():
    d = dhcp_for_test()
    reply = d.handle(make_discover(), None)
    _, _, opts = parse_dhcp(reply)
    assert opts[1] == b"\xff\xff\xff\x00"  # 255.255.255.0, 必须是 4 字节
    assert opts[3] == socket.inet_aton("192.0.2.1")


def test_proxy_request_gets_ack_with_zero_yiaddr():
    d = dhcp_for_test()
    req = bytearray(make_discover(mac=b"\x0a\x0b\x0c\x0d\x0e\x0f"))
    req[12:16] = socket.inet_aton("192.0.2.10")  # ciaddr
    req = bytes(bytearray(req)[:240] + encode_opt(53, b"\x03") + b"\xff")
    reply = d.handle_proxy(req, ("192.0.2.10", 4011))
    _, _, opts = parse_dhcp(reply)
    assert opts[53] == b"\x05"  # ACK
    assert socket.inet_ntoa(reply[16:20]) == "0.0.0.0"  # yiaddr 不分 IP
    assert opts[60] == b"PXEClient"
    assert opts[67] == b"shimx64.efi"
    assert socket.inet_ntoa(reply[20:24]) == "192.0.2.1"  # siaddr TFTP


def test_proxy_discover_gets_offer():
    d = dhcp_for_test()
    reply = d.handle_proxy(make_discover(), ("192.0.2.10", 4011))
    _, _, opts = parse_dhcp(reply)
    assert opts[53] == b"\x02"  # OFFER
    assert socket.inet_ntoa(reply[16:20]) == "0.0.0.0"


def test_reply_bootfile_in_header_file_field():
    d = dhcp_for_test()
    reply = d.handle(make_discover(), None)
    field = reply[108:236].split(b"\x00")[0]  # BOOTP file 字段
    assert field == b"shimx64.efi"


def test_offer_yiaddr_from_pool():
    d = dhcp_for_test()
    reply = d.handle(make_discover(), None)
    ip = socket.inet_ntoa(reply[16:20])  # yiaddr
    assert ip.startswith("192.0.2.")
    assert 10 <= int(ip.rsplit(".", 1)[1]) <= 12


def test_same_mac_gets_same_ip():
    d = dhcp_for_test()
    r1 = d.handle(make_discover(mac=b"\x01\x02\x03\x04\x05\x06"), None)
    r2 = d.handle(make_discover(mac=b"\x01\x02\x03\x04\x05\x06"), None)
    assert r1[16:20] == r2[16:20]  # yiaddr


def test_pool_prefix_mismatch_rejected():
    with pytest.raises(ValueError):
        DhcpServer("192.0.2.1", "192.0.2.10", "198.51.100.20",
                   "shim.efi", "pxelinux.0", FakeLog())


def test_request_acks_offered_ip():
    d = dhcp_for_test()
    d.handle(make_discover(mac=b"\x0a\x0b\x0c\x0d\x0e\x0f"), None)
    req = bytearray(make_discover(mac=b"\x0a\x0b\x0c\x0d\x0e\x0f"))
    opts = encode_opt(53, b"\x03") + encode_opt(50, ("192.0.2.10",)) + encode_opt(54, ("192.0.2.1",))
    req = bytes(bytearray(req[:240]) + opts + b"\xff")
    reply = d.handle(req, None)
    _, _, ropts = parse_dhcp(reply)
    assert ropts[53] == b"\x05"  # ACK
    assert socket.inet_ntoa(reply[16:20]) == "192.0.2.10"


def test_request_outside_pool_naks_when_we_are_selected():
    d = dhcp_for_test()
    req = bytes(bytearray(make_discover())[:240] + encode_opt(53, b"\x03") +
                encode_opt(50, ("198.51.100.99",)) + encode_opt(54, ("192.0.2.1",)) + b"\xff")
    reply = d.handle(req, None)
    assert parse_dhcp(reply)[2][53] == b"\x06"  # NAK: 客户端选的是我们, 地址又不对


def test_build_reply_preserves_xid_and_chaddr():
    msg = make_discover(mac=b"\xde\xad\xbe\xef\x00\x01")
    reply = build_dhcp_reply(msg, 2, "192.0.2.10", "192.0.2.1", [encode_opt(53, b"\x02")])
    assert reply[4:8] == msg[4:8]      # xid
    assert reply[28:34] == b"\xde\xad\xbe\xef\x00\x01"


# ---- TFTP 路径安全

def test_tftp_safe_name_rejects_traversal(tmp_path):
    with pytest.raises(PermissionError):
        tftp_safe_name(str(tmp_path), "../../etc/passwd")
    with pytest.raises(PermissionError):
        tftp_safe_name(str(tmp_path), "..\\..\\windows\\system32\\config\\sam")


def test_tftp_safe_name_accepts_plain(tmp_path):
    (tmp_path / "shimx64.efi").write_bytes(b"efi")
    assert tftp_safe_name(str(tmp_path), "shimx64.efi").endswith("shimx64.efi")


# ---- TFTP 传输 (真实回环 UDP)

def start_tftp(tmp_path, **kw):
    """临时端口: 别和并行跑的其他测试抢固定端口."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    srv = TftpServer("127.0.0.1", str(tmp_path), FakeLog(), port=sock.getsockname()[1], **kw)
    ev = threading.Event()
    threading.Thread(target=srv.serve, args=(ev, sock), daemon=True).start()
    assert ev.wait(3)
    return srv, srv.port


def test_tftp_transfer_with_options(tmp_path):
    payload = bytes(range(256)) * 40  # 10240 bytes
    (tmp_path / "grubx64.efi").write_bytes(payload)
    _, port = start_tftp(tmp_path, blksize=512)
    c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    c.settimeout(3)
    c.sendto(b"\x00\x01grubx64.efi\x00octet\x00blksize\x00512\x00tsize\x000\x00",
             ("127.0.0.1", port))
    oack, srv_addr = c.recvfrom(2048)
    assert oack[0:2] == b"\x00\x06"
    assert b"blksize\x00512" in oack
    assert b"tsize\x0010240" in oack
    c.sendto(b"\x00\x04" + struct.pack("!H", 0), srv_addr)  # ACK0 回源地址
    got = b""
    block = 0
    while True:
        pkt, _ = c.recvfrom(2048)
        assert pkt[0:2] == b"\x00\x03"
        block = struct.unpack("!H", pkt[2:4])[0]
        got += pkt[4:]
        c.sendto(b"\x00\x04" + struct.pack("!H", block), srv_addr)
        if len(pkt) < 4 + 512:
            break
    assert got == payload
    assert block in (20, 21)  # 整除时最后收到的是 0 字节 EOF 块 21


def test_tftp_missing_file_gets_error(tmp_path):
    _, port = start_tftp(tmp_path)
    c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    c.settimeout(3)
    c.sendto(b"\x00\x01nope.efi\x00octet\x00", ("127.0.0.1", port))
    pkt, _ = c.recvfrom(2048)
    assert pkt[0:2] == b"\x00\x05"  # ERROR


def test_tftp_transfer_no_options(tmp_path):
    payload = b"x" * 300
    (tmp_path / "initrd.img").write_bytes(payload)
    _, port = start_tftp(tmp_path)
    c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    c.settimeout(3)
    c.sendto(b"\x00\x01initrd.img\x00octet\x00", ("127.0.0.1", port))
    got = b""
    while True:
        pkt, srv_addr = c.recvfrom(2048)
        blk = struct.unpack("!H", pkt[2:4])[0]
        got += pkt[4:]
        c.sendto(b"\x00\x04" + struct.pack("!H", blk), srv_addr)
        if len(pkt) < 4 + 512:
            break
    assert got == payload


# ---- 套接字绑定 (2026-10-21 实机暴露: Linux 上绑具体 IP 收不到 255.255.255.255 的 DISCOVER;
#      开机时网线没插, 绑 192.0.2.1 报 EADDRNOTAVAIL, 线程静默死掉)

class FakeSock:
    def __init__(self, fail_times=0, errno_=errno.EADDRNOTAVAIL):
        self.opts, self.binds, self.fail_times, self.errno_ = [], [], fail_times, errno_

    def setsockopt(self, level, opt, val):
        self.opts.append((level, opt, val))

    def bind(self, addr):
        self.binds.append(addr)
        if self.fail_times:
            self.fail_times -= 1
            raise OSError(self.errno_, "Cannot assign requested address")


SO_BINDTODEVICE = 25


def test_dhcp_linux_binds_any_locked_to_iface():
    from pxeserver import open_dhcp_socket
    s = FakeSock()
    open_dhcp_socket(s, "192.0.2.1", 67, iface="eno1", platform="linux")
    assert s.binds == [("", 67)]                                     # 收得到广播
    assert (socket.SOL_SOCKET, SO_BINDTODEVICE, b"eno1") in s.opts   # 只在装机口, 绝不漏到 LAN2
    assert (socket.SOL_SOCKET, socket.SO_BROADCAST, 1) in s.opts


def test_dhcp_windows_keeps_ip_bind():
    from pxeserver import open_dhcp_socket
    s = FakeSock()
    open_dhcp_socket(s, "192.0.2.1", 67, iface="eno1", platform="win32")
    assert s.binds == [("192.0.2.1", 67)]
    assert not [o for o in s.opts if o[1] == SO_BINDTODEVICE]


def test_dhcp_linux_without_iface_never_binds_any():
    """没给网卡名时宁可收不到广播, 也不能绑 0.0.0.0 变成全网口的野 DHCP."""
    from pxeserver import open_dhcp_socket
    s = FakeSock()
    open_dhcp_socket(s, "192.0.2.1", 67, iface=None, platform="linux")
    assert s.binds == [("192.0.2.1", 67)]


def test_bind_retry_waits_for_address():
    from pxeserver import bind_retry
    s, sleeps = FakeSock(fail_times=2), []
    bind_retry(s, ("192.0.2.1", 69), sleep=sleeps.append, log=FakeLog())
    assert s.binds == [("192.0.2.1", 69)] * 3 and len(sleeps) == 2


def test_bind_retry_reraises_other_errors():
    from pxeserver import bind_retry
    s = FakeSock(fail_times=1, errno_=errno.EADDRINUSE)     # 端口被占, 等也没用
    with pytest.raises(OSError):
        bind_retry(s, ("192.0.2.1", 69), sleep=lambda _: None, log=FakeLog())


# ---- 地址池 / 子网 / 别人的 DHCP

def _request(mac, ip, server_id=None):
    opts = encode_opt(53, b"\x03") + encode_opt(50, (ip,))
    if server_id:
        opts += encode_opt(54, (server_id,))
    return bytes(bytearray(make_discover(mac=mac))[:240] + opts + b"\xff")


def test_pool_exhausted_sends_no_offer():
    d = dhcp_for_test()                         # 池子 3 个地址
    macs = [bytes([2, 0, 0, 0, 0, i]) for i in range(4)]
    ips = [d.handle(make_discover(mac=m), None) for m in macs]
    assert all(ips[:3]) and ips[3] is None      # 用完了不再重复发第一个地址
    assert len({r[16:20] for r in ips[:3]}) == 3


def test_request_for_other_server_is_ignored():
    d = dhcp_for_test()
    assert d.handle(_request(b"\x02\x00\x00\x00\x00\x01", "192.0.2.10", "198.51.100.1"), None) is None


def test_mask_and_broadcast_follow_prefix():
    d = DhcpServer("192.0.2.1", "192.0.2.10", "192.0.2.20", "shim.efi", "pxelinux.0",
                   FakeLog(), prefix=25)
    assert d.broadcast == "192.0.2.127"
    _, _, opts = parse_dhcp(d.handle(make_discover(), None))
    assert socket.inet_ntoa(opts[1]) == "255.255.255.128"


def test_default_prefix_is_24():
    d = dhcp_for_test()
    assert d.broadcast == "192.0.2.255"


def test_pool_must_sit_inside_subnet():
    with pytest.raises(ValueError):
        DhcpServer("192.0.2.1", "192.0.2.10", "192.0.2.200", "shim.efi", "pxelinux.0",
                   FakeLog(), prefix=25)


def test_pool_must_not_contain_server_ip():
    with pytest.raises(ValueError):
        DhcpServer("192.0.2.1", "192.0.2.1", "192.0.2.5", "shim.efi", "pxelinux.0", FakeLog())


# ---- A1: 租约 / 静默 / RELEASE / DECLINE

M1, M2 = b"\x02\x00\x00\x00\x00\x01", b"\x02\x00\x00\x00\x00\x02"


def _msg(mac, mtype, ip=None, server_id=None, ciaddr=None):
    head = bytearray(make_discover(mac=mac))[:240]
    if ciaddr:
        head[12:16] = socket.inet_aton(ciaddr)
    opts = encode_opt(53, mtype)
    if ip:
        opts += encode_opt(50, (ip,))
    if server_id:
        opts += encode_opt(54, (server_id,))
    return bytes(head + opts + b"\xff")


def _yiaddr(reply):
    return socket.inet_ntoa(reply[16:20])


def test_request_without_server_id_for_unknown_lease_is_silent():
    """INIT-REBOOT: 客户端拿着别处的旧地址来问, 不是我们的租约就不吭声 (不发 NAK 抢戏)."""
    d = dhcp_for_test()
    assert d.handle(_msg(M1, b"\x03", "198.51.100.99"), None, now=0) is None
    assert d.handle(_msg(M1, b"\x03", "192.0.2.10"), None, now=0) is None     # 池里但没租给它


def test_request_without_server_id_renews_own_lease():
    d = dhcp_for_test()
    d.handle(make_discover(mac=M1), None, now=0)
    assert d.handle(_msg(M1, b"\x03", "192.0.2.10", "192.0.2.1"), None, now=1)[242] == 5
    r = d.handle(_msg(M1, b"\x03", ciaddr="192.0.2.10"), None, now=1000)     # RENEWING: 只填 ciaddr
    assert parse_dhcp(r)[2][53] == b"\x05" and _yiaddr(r) == "192.0.2.10"


def test_request_for_ip_leased_to_someone_else_naks():
    d = dhcp_for_test()
    d.handle(make_discover(mac=M1), None, now=0)
    d.handle(_msg(M1, b"\x03", "192.0.2.10", "192.0.2.1"), None, now=0)
    d.handle(make_discover(mac=M2), None, now=0)
    r = d.handle(_msg(M2, b"\x03", "192.0.2.10", "192.0.2.1"), None, now=0)
    assert parse_dhcp(r)[2][53] == b"\x06"


def test_twelve_macs_eleven_addresses_last_gets_no_offer():
    d = DhcpServer("192.0.2.1", "192.0.2.10", "192.0.2.20", "shim.efi", "pxelinux.0", FakeLog())
    replies = [d.handle(make_discover(mac=bytes([2, 0, 0, 0, 1, i])), None, now=0) for i in range(12)]
    assert all(replies[:11]) and replies[11] is None
    assert len({_yiaddr(r) for r in replies[:11]}) == 11


def test_expired_lease_is_reclaimed():
    d = DhcpServer("192.0.2.1", "192.0.2.10", "192.0.2.10", "shim.efi", "pxelinux.0", FakeLog())
    d.handle(make_discover(mac=M1), None, now=0)
    d.handle(_msg(M1, b"\x03", "192.0.2.10", "192.0.2.1"), None, now=0)
    assert d.handle(make_discover(mac=M2), None, now=3599) is None           # 还在租期内
    r = d.handle(make_discover(mac=M2), None, now=3601)                       # 3600 秒到期回收
    assert _yiaddr(r) == "192.0.2.10"


def test_unrequested_offer_is_held_briefly_only():
    d = DhcpServer("192.0.2.1", "192.0.2.10", "192.0.2.10", "shim.efi", "pxelinux.0", FakeLog())
    d.handle(make_discover(mac=M1), None, now=0)                              # 只 DISCOVER 不 REQUEST
    assert d.handle(make_discover(mac=M2), None, now=10) is None
    assert d.handle(make_discover(mac=M2), None, now=d.OFFER_HOLD_S + 1) is not None


def test_ack_lease_time_is_3600():
    d = dhcp_for_test()
    d.handle(make_discover(mac=M1), None, now=0)
    r = d.handle(_msg(M1, b"\x03", "192.0.2.10", "192.0.2.1"), None, now=0)
    assert struct.unpack("!I", parse_dhcp(r)[2][51])[0] == 3600


def test_release_frees_address():
    d = DhcpServer("192.0.2.1", "192.0.2.10", "192.0.2.10", "shim.efi", "pxelinux.0", FakeLog())
    d.handle(make_discover(mac=M1), None, now=0)
    d.handle(_msg(M1, b"\x03", "192.0.2.10", "192.0.2.1"), None, now=0)
    assert d.handle(_msg(M1, b"\x07", server_id="192.0.2.1", ciaddr="192.0.2.10"), None, now=5) is None
    assert _yiaddr(d.handle(make_discover(mac=M2), None, now=6)) == "192.0.2.10"


def test_release_of_someone_elses_address_ignored():
    d = DhcpServer("192.0.2.1", "192.0.2.10", "192.0.2.10", "shim.efi", "pxelinux.0", FakeLog())
    d.handle(make_discover(mac=M1), None, now=0)
    d.handle(_msg(M1, b"\x03", "192.0.2.10", "192.0.2.1"), None, now=0)
    d.handle(_msg(M2, b"\x07", server_id="192.0.2.1", ciaddr="192.0.2.10"), None, now=5)
    assert d.handle(make_discover(mac=M2), None, now=6) is None


def test_decline_quarantines_address():
    d = DhcpServer("192.0.2.1", "192.0.2.10", "192.0.2.11", "shim.efi", "pxelinux.0", FakeLog())
    d.handle(make_discover(mac=M1), None, now=0)
    d.handle(_msg(M1, b"\x03", "192.0.2.10", "192.0.2.1"), None, now=0)
    assert d.handle(_msg(M1, b"\x04", "192.0.2.10", "192.0.2.1"), None, now=1) is None   # ARP 撞了
    assert _yiaddr(d.handle(make_discover(mac=M1), None, now=2)) == "192.0.2.11"     # 换一个
    assert d.handle(make_discover(mac=M2), None, now=3) is None                       # .10 隔离中
    assert _yiaddr(d.handle(make_discover(mac=M2), None, now=d.DECLINE_HOLD_S + 2)) == "192.0.2.10"


# ---- A6: TFTP 块号回绕 / 流式读 / blksize 校验

class AckingSock:
    """假 TFTP 会话套接字: 发 DATA 就排一个对应 ACK, 发 OACK 就排 ACK0; 全程记账."""

    def __init__(self, client=("192.0.2.10", 2000), refuse_oack=False):
        self.client, self.refuse_oack = client, refuse_oack
        self.sent, self.inbox, self.closed = [], [], False

    def settimeout(self, t):
        pass

    def sendto(self, pkt, addr):
        assert addr == self.client
        self.sent.append(pkt)
        if pkt[:2] == b"\x00\x03":
            self.inbox.append(b"\x00\x04" + pkt[2:4])
        elif pkt[:2] == b"\x00\x06":
            self.inbox.append(b"\x00\x05\x00\x08nope\x00" if self.refuse_oack else b"\x00\x04\x00\x00")

    def recvfrom(self, n):
        if not self.inbox:
            raise socket.timeout()
        return self.inbox.pop(0), self.client

    def close(self):
        self.closed = True


class ReadSpy(io.BytesIO):
    def __init__(self, data, limit):
        super().__init__(data)
        self.limit, self.biggest = limit, 0

    def read(self, n=-1):
        assert 0 <= n <= self.limit, n          # 只按块读, 不整文件读进内存
        self.biggest = max(self.biggest, n)
        return super().read(n)


def _tftp(tmp_path, sock):
    return TftpServer("192.0.2.1", str(tmp_path), FakeLog(), sock_factory=lambda: sock)


def test_tftp_block_number_wraps_past_65535(tmp_path):
    blk = 8
    payload = bytes(i % 251 for i in range(65537 * blk + 3))       # 65538 块: 超过 16 位
    (tmp_path / "big.img").write_bytes(payload)
    sock = AckingSock()
    _tftp(tmp_path, sock)._rrq(b"\x00\x01big.img\x00octet\x00blksize\x008\x00", sock.client)
    data = [p for p in sock.sent if p[:2] == b"\x00\x03"]
    assert b"".join(p[4:] for p in data) == payload
    wire = [struct.unpack("!H", p[2:4])[0] for p in data]
    assert len(wire) == 65538 and wire[65534:65538] == [65535, 0, 1, 2]
    assert sock.closed


def test_tftp_transfer_reads_block_by_block():
    from pxeserver import tftp_send_file
    spy = ReadSpy(b"z" * 5000, 512)
    sock = AckingSock()
    assert tftp_send_file(sock, sock.client, spy, 5000, 512, retries=2)
    assert spy.biggest == 512


def test_tftp_empty_file_sends_one_empty_block(tmp_path):
    (tmp_path / "empty").write_bytes(b"")
    sock = AckingSock()
    _tftp(tmp_path, sock)._rrq(b"\x00\x01empty\x00octet\x00", sock.client)
    assert [p for p in sock.sent if p[:2] == b"\x00\x03"] == [b"\x00\x03\x00\x01"]


@pytest.mark.parametrize("bad", [b"7", b"65465", b"abc", b""])
def test_tftp_bad_blksize_gets_error(tmp_path, bad):
    (tmp_path / "f").write_bytes(b"x" * 100)
    sock = AckingSock()
    _tftp(tmp_path, sock)._rrq(b"\x00\x01f\x00octet\x00blksize\x00" + bad + b"\x00", sock.client)
    assert len(sock.sent) == 1 and sock.sent[0][:2] == b"\x00\x05"


@pytest.mark.parametrize("msg", [b"\x00\x01", b"\x00\x01noterminator", b"\x00\x01f\x00octet\x00tsize\x00"])
def test_tftp_malformed_rrq_gets_error(tmp_path, msg):
    (tmp_path / "f").write_bytes(b"x")
    sock = AckingSock()
    _tftp(tmp_path, sock)._rrq(msg, sock.client)
    assert len(sock.sent) == 1 and sock.sent[0][:2] == b"\x00\x05"


def test_tftp_blksize_limits_accepted(tmp_path):
    from pxeserver import parse_rrq
    assert parse_rrq(b"\x00\x01f\x00octet\x00blksize\x008\x00")[2]["blksize"] == 8
    assert parse_rrq(b"\x00\x01f\x00octet\x00BLKSIZE\x0065464\x00")[2]["blksize"] == 65464


def test_tftp_client_refusing_oack_aborts(tmp_path):
    (tmp_path / "f").write_bytes(b"x" * 100)
    sock = AckingSock(refuse_oack=True)
    _tftp(tmp_path, sock)._rrq(b"\x00\x01f\x00octet\x00tsize\x000\x00", sock.client)
    assert not [p for p in sock.sent if p[:2] == b"\x00\x03"]       # 客户端回 ERROR 就别再发数据


# ---- A7: serve 循环不静默死, 主线程盯着工作线程

class StopLoop(BaseException):
    pass


class ScriptedSock:
    def __init__(self, script):
        self.script, self.sent = list(script), []

    def recvfrom(self, n):
        step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step

    def sendto(self, pkt, addr):
        self.sent.append((pkt, addr))


def test_serve_loop_survives_recv_and_handler_errors():
    from pxeserver import serve_loop
    seen = []

    def handler(sock, msg, addr):
        if msg == b"boom":
            raise ValueError("bad packet")
        seen.append(msg)

    sock = ScriptedSock([OSError("ENETDOWN"), (b"boom", ("192.0.2.9", 68)),
                         (b"ok", ("192.0.2.9", 68)), StopLoop()])
    with pytest.raises(StopLoop):
        serve_loop(sock, handler, FakeLog(), "测试", sleep=lambda s: None)
    assert seen == [b"ok"]


class FakeThread:
    def __init__(self, name, alive=True):
        self.name, self.alive = name, alive

    def is_alive(self):
        return self.alive


def test_supervise_exits_1_when_worker_dies():
    from pxeserver import EXIT_THREAD_DIED, supervise
    ts = [FakeThread("dhcp"), FakeThread("tftp")]
    ticks = []

    def sleep(s):
        ticks.append(s)
        if len(ticks) == 3:
            ts[1].alive = False
    assert supervise(ts, FakeLog(), sleep=sleep) == EXIT_THREAD_DIED == 1
    assert len(ticks) == 3


# ---- A2: 别在别人的网段上发 DHCP

import json  # noqa: E402

from pxeserver import PxeGuard, supervise  # noqa: E402


class Box:
    """可变的假环境: carrier / 网口地址 / 探测结果, 测试里随时改."""

    def __init__(self, link=True, addr="192.0.2.1", found=()):
        self.link, self.addr, self.found, self.probes = link, addr, list(found), []

    def probe(self, iface, timeout=4.0, ignore=()):
        self.probes.append((iface, ignore))
        return [o for o in self.found if o["server"] not in ignore]


def guard_for(tmp_path, box, events=None):
    return PxeGuard("192.0.2.1", "eno1", FakeLog(), prefix=24, probe=box.probe, carrier=lambda: box.link,
                    addr=lambda: box.addr, state_path=str(tmp_path / "pxe-guard.json"),
                    event=(events.append if events is not None else lambda m: None))


def guard_state(tmp_path):
    return json.loads((tmp_path / "pxe-guard.json").read_text())


def test_guard_probes_at_start_and_serves_when_alone(tmp_path):
    box = Box()
    g = guard_for(tmp_path, box)
    assert not g.may_reply()                      # 没探测过之前不回包
    g.tick()
    assert box.probes == [("eno1", ("192.0.2.1",))]
    assert g.may_reply() and guard_state(tmp_path)["state"] == "serving"


def test_guard_goes_proxy_on_foreign_offer_at_start(tmp_path):
    """#11: 探到别人的 DHCP 不停服, 转代理模式: 不发地址, 只回引导信息."""
    box, events = Box(found=[{"server": "198.51.100.1", "yiaddr": "198.51.100.50"}]), []
    g = guard_for(tmp_path, box, events)
    g.tick()
    assert g.state == "proxy" and not g.may_reply() and g.may_proxy()
    st = guard_state(tmp_path)
    assert st["state"] == "proxy" and st["server"] == "198.51.100.1" and st["leases"] is False
    assert st["offered"] == "198.51.100.50" and st["prefix"] == 24
    assert events and "198.51.100.1" in events[0] and "不发地址" in events[0]


def test_guard_serving_state_file_says_leases(tmp_path):
    g = guard_for(tmp_path, Box())
    g.tick()
    assert g.may_proxy() and guard_state(tmp_path)["leases"] is True


def test_guard_ignores_own_offer_in_probe(tmp_path):
    box = Box(found=[{"server": "192.0.2.1", "yiaddr": "192.0.2.10"}])
    g = guard_for(tmp_path, box)
    g.tick()
    assert g.state == "serving" and g.may_reply()


def test_guard_reprobes_on_carrier_up(tmp_path):
    box = Box(link=False)
    g = guard_for(tmp_path, box)
    g.tick()
    assert box.probes == [] and not g.may_reply() and guard_state(tmp_path)["state"] == "no-link"
    box.link = True
    g.tick()
    assert len(box.probes) == 1 and g.may_reply()
    g.tick()
    assert len(box.probes) == 1                   # 一直插着不重复探测
    box.link = False
    g.tick()
    box.link, box.found = True, [{"server": "203.0.113.1", "yiaddr": "203.0.113.9"}]
    g.tick()                                      # 拔了插到别处: 0 -> 1 再探测一次
    assert len(box.probes) == 2 and g.state == "proxy"
    g.tick()
    assert len(box.probes) == 2 and g.state == "proxy"      # 插着不动: 不重探, 也不自己变回去
    box.link = False
    g.tick()
    assert not g.may_proxy() and guard_state(tmp_path)["state"] == "no-link"
    box.link, box.found = True, []
    g.tick()                                      # 又插回直连: 重探没人, 恢复发地址
    assert len(box.probes) == 3 and g.state == "serving" and g.may_reply()
    assert guard_state(tmp_path)["server"] is None


def test_guard_passive_hit_during_probe_wins_over_empty_probe(tmp_path):
    """探测那 4 秒里被动监听先看到别人: 探测自己没收到也不能当没有."""
    box = Box(link=False)
    g = guard_for(tmp_path, box)
    g.tick()

    def probe(iface, timeout=4.0, ignore=()):
        g.foreign("198.51.100.1", "被动监听")     # 模拟另一个线程
        return []
    g.probe, box.link = probe, True
    g.tick()
    assert g.state == "proxy" and not g.may_reply()


def test_guard_no_ip_even_with_foreign_dhcp(tmp_path):
    box = Box(addr=None, found=[{"server": "198.51.100.1", "yiaddr": "198.51.100.50"}])
    g = guard_for(tmp_path, box)
    g.tick()
    assert not g.may_proxy() and guard_state(tmp_path)["state"] == "no-ip"
    box.addr = "192.0.2.1"
    g.tick()
    assert g.state == "proxy"


def test_guard_silent_when_iface_lacks_our_ip(tmp_path):
    box = Box(addr="198.51.100.7")
    g = guard_for(tmp_path, box)
    g.tick()
    assert not g.may_reply() and guard_state(tmp_path)["state"] == "no-ip"
    box.addr = "192.0.2.1"
    g.tick()
    assert g.may_reply()


def test_guard_unknown_probe_result_does_not_trip(tmp_path):
    box = Box()
    box.probe = lambda iface, timeout=4.0, ignore=(): None          # 探测说不准 (如没插线)
    g = guard_for(tmp_path, box)
    g.tick()
    assert g.state == "probing" and not g.may_proxy()


def test_guard_probe_result_unknown_holds_and_retries(tmp_path):
    """netprof_core.dhcp_probe 读不到 carrier 时给空的 ProbeResult(unknown): 不能当"没有别人"放行."""
    from netprof_core import ProbeResult
    box, results = Box(), [ProbeResult(carrier=None), ProbeResult()]

    def probe(iface, timeout=4.0, ignore=()):
        box.probes.append((iface, ignore))
        return results.pop(0)
    box.probe = probe
    g = guard_for(tmp_path, box)
    g.tick()
    assert not g.may_proxy() and guard_state(tmp_path)["state"] == "probing"
    g.tick()                                      # 下一轮重探, 这次算数
    assert len(box.probes) == 2 and g.may_reply()


def test_guard_probe_error_falls_back_to_proxy(tmp_path):
    """探测坏了 = 不知道有没有别人: 偏向不发地址."""
    box = Box()

    def boom(*a, **k):
        raise PermissionError("need root")
    box.probe = boom
    g = guard_for(tmp_path, box)
    g.tick()
    assert g.state == "proxy" and not g.may_reply() and g.may_proxy()
    assert guard_state(tmp_path)["server"] is None


def test_guard_without_probe_function_falls_back_to_proxy(tmp_path):
    g = PxeGuard("192.0.2.1", "eno1", FakeLog(), probe=None, carrier=lambda: True,
                 addr=lambda: "192.0.2.1", state_path=str(tmp_path / "pxe-guard.json"),
                 event=lambda m: None)
    g.tick()
    assert g.state == "proxy" and not g.may_reply()


def test_guard_state_write_failure_is_swallowed(tmp_path):
    box = Box()
    g = PxeGuard("192.0.2.1", "eno1", FakeLog(), probe=box.probe, carrier=lambda: True,
                 addr=lambda: "192.0.2.1", state_path=str(tmp_path / "file" / "x.json"),
                 event=lambda m: None)
    (tmp_path / "file").write_text("not a dir")
    g.tick()
    assert g.may_reply()


def _reply_from(server, kind=b"\x02", mac=M1):
    head = bytearray(make_discover(mac=mac))[:240]
    head[0] = 2                                   # BOOTREPLY
    return bytes(head + encode_opt(53, kind) + encode_opt(54, (server,)) + b"\xff")


PXE_VENDOR = b"PXEClient:Arch:00007:UNDI:003016"


def make_pxe_discover(mac=M2, extra=b"", arch=7, with_arch=True):
    """固件 PXE 的 DISCOVER: 带 option 60 PXEClient 和 option 93."""
    return make_discover(mac=mac, arch=arch, with_arch=with_arch)[:-1] + encode_opt(60, PXE_VENDOR) + \
        extra + b"\xff"


def proxy_dhcp(tmp_path, found=(("198.51.100.1", "192.0.2.150"),)):
    g = guard_for(tmp_path, Box(found=[{"server": s, "yiaddr": y} for s, y in found]))
    g.tick()
    d = dhcp_for_test()
    d.guard = g
    return d, g


def test_passive_foreign_offer_switches_to_proxy(tmp_path):
    box = Box()
    g = guard_for(tmp_path, box)
    g.tick()
    d = dhcp_for_test()
    d.guard = g
    d.watch_reply(_reply_from("192.0.2.1"))       # 自己的回包: 不算
    assert g.may_reply()
    d.watch_reply(_reply_from("198.51.100.1", b"\x05"))
    assert g.state == "proxy" and guard_state(tmp_path)["server"] == "198.51.100.1"
    assert d.handle(make_discover(mac=M2), None) is None      # 不是 PXE 客户端: 一个字都不回
    assert d.leases == {}
    assert d.handle_proxy(make_discover(mac=M2), ("192.0.2.10", 4011)) is not None


def test_request_selecting_foreign_server_switches_to_proxy(tmp_path):
    g = guard_for(tmp_path, Box())
    g.tick()
    d = dhcp_for_test()
    d.guard = g
    assert d.handle(_msg(M1, b"\x03", "198.51.100.50", "198.51.100.1"), None) is None
    assert g.state == "proxy"


def test_proxy_mode_67_offer_has_no_address(tmp_path):
    """PXE 2.1 / dnsmasq proxy: 67 口只对 PXEClient 的 DISCOVER 回 yiaddr=0 的 OFFER,
    带 option 60 + 54, 不带掩码/网关/租期; 客户端地址照用正式 DHCP 的."""
    d, _ = proxy_dhcp(tmp_path)
    reply = d.handle(make_pxe_discover(), None)
    _, _, opts = parse_dhcp(reply)
    assert reply[0] == 2 and opts[53] == b"\x02"
    assert _yiaddr(reply) == "0.0.0.0"
    assert socket.inet_ntoa(reply[20:24]) == "192.0.2.1"          # siaddr = TFTP
    assert opts[60] == b"PXEClient" and opts[54] == socket.inet_aton("192.0.2.1")
    assert not ({1, 3, 6, 28, 50, 51, 58, 59} & set(opts))         # 一点地址信息都不给
    assert d.leases == {}


def test_proxy_mode_67_offer_echoes_client_uuid(tmp_path):
    d, _ = proxy_dhcp(tmp_path)
    uuid = encode_opt(97, b"\x00" + bytes(range(16)))
    _, _, opts = parse_dhcp(d.handle(make_pxe_discover(extra=uuid), None))
    assert opts[97] == b"\x00" + bytes(range(16))


def test_proxy_mode_67_ignores_everything_but_pxe_discover(tmp_path):
    d, _ = proxy_dhcp(tmp_path)
    pxe = lambda mtype, **kw: _msg(M2, mtype, **kw)[:-1] + encode_opt(60, PXE_VENDOR) + b"\xff"
    for msg in (pxe(b"\x03", ip="192.0.2.10", server_id="192.0.2.1"),    # 选了我们也不 ACK/NAK
                pxe(b"\x03", ip="192.0.2.10"),                           # INIT-REBOOT
                pxe(b"\x04", ip="192.0.2.10", server_id="192.0.2.1"),    # DECLINE
                pxe(b"\x07", ciaddr="192.0.2.10", server_id="192.0.2.1"),  # RELEASE
                pxe(b"\x08", ciaddr="192.0.2.10"),                       # INFORM
                make_discover(mac=M2),                                   # 没有 option 60
                make_pxe_discover(with_arch=False),                      # 没有 option 93 (dnsmasq 也不回)
                make_pxe_discover(arch=0),                               # BIOS: 仓库里没有 BIOS 引导
                make_pxe_discover(arch=0x13)):                           # ARM64 HTTP boot: 不支持 (ARM64 PXE 见 test_arm64_pxe)
        assert d.handle(msg, None) is None
    assert d.leases == {}


def test_proxy_mode_answers_efi_x64_arch_9(tmp_path):
    d, _ = proxy_dhcp(tmp_path)
    assert _yiaddr(d.handle(make_pxe_discover(arch=9), None)) == "0.0.0.0"


def test_proxy_mode_ipxe_gets_script(tmp_path):
    d, _ = proxy_dhcp(tmp_path)
    reply = d.handle(make_pxe_discover(extra=encode_opt(77, b"iPXE")), None)
    assert parse_dhcp(reply)[2][67] == b"http://192.0.2.1/boot.ipxe"
    assert _yiaddr(reply) == "0.0.0.0"


def test_proxy_mode_4011_still_answers(tmp_path):
    d, _ = proxy_dhcp(tmp_path)
    reply = d.handle_proxy(_msg(M2, b"\x03", ciaddr="192.0.2.150"), ("192.0.2.150", 4011))
    assert parse_dhcp(reply)[2][53] == b"\x05" and _yiaddr(reply) == "0.0.0.0"


def test_4011_drops_clients_outside_our_subnet(tmp_path):
    """单播回包到别的网段会走默认路由从管理口出去: 不回."""
    d, _ = proxy_dhcp(tmp_path)
    assert d.handle_proxy(_msg(M2, b"\x03", ciaddr="198.51.100.50"), ("198.51.100.50", 4011)) is None
    d.guard = None
    assert d.handle_proxy(make_discover(), ("198.51.100.50", 4011)) is None


def test_serving_mode_unchanged_for_pxe_discover(tmp_path):
    d, _ = proxy_dhcp(tmp_path, found=())
    reply = d.handle(make_pxe_discover(), None)
    assert _yiaddr(reply) == "192.0.2.10" and parse_dhcp(reply)[2][51]


def test_dhcp_does_not_answer_before_guard_ready(tmp_path):
    d = dhcp_for_test()
    d.guard = guard_for(tmp_path, Box())
    assert d.handle(make_discover(mac=M1), None) is None     # 还没 tick: 没探测过
    assert d.handle(make_pxe_discover(mac=M1), None) is None
    assert d.handle_proxy(make_discover(mac=M1), ("192.0.2.10", 4011)) is None
    assert d.leases == {}                                    # 也不占地址


def test_supervise_keeps_running_when_guard_goes_proxy(tmp_path):
    box = Box()
    g = guard_for(tmp_path, box)
    ticks = []

    def sleep(s):
        ticks.append(s)
        box.link = False if box.link else True
        box.found = [{"server": "198.51.100.1", "yiaddr": "198.51.100.2"}]
        if len(ticks) == 3:                       # 第 2 轮 tick 已重插线、探到别人
            raise StopLoop
    with pytest.raises(StopLoop):
        supervise([FakeThread("dhcp")], FakeLog(), guard=g, sleep=sleep)
    assert g.state == "proxy"


def test_pxe_unit_no_longer_blocks_restart_on_foreign_dhcp():
    import pathlib
    u = (pathlib.Path(__file__).resolve().parent.parent / "deploy" / "systemd" /
         "pxe-server.service").read_text()
    line = next(l for l in u.splitlines() if l.startswith("RestartPreventExitStatus="))
    assert line.split("=", 1)[1].split() == ["2", "4"]      # 3 (别人的 DHCP 就退出) 已不用
    assert "--iface eno1" in u


# ---- A4: 服务端兜底, 发装机菜单前看 pxe-mode.json

from pxeserver import grub_menu, pxe_mode  # noqa: E402

ARMED_MAC = "02:00:00:00:00:01"
ARMED_CFG = "grub.cfg-01-02-00-00-00-00-01"


def _tree(tmp_path, armed_until=None, mac=ARMED_MAC):
    root = tmp_path / "tftp"
    (root / "EFI" / "BOOT").mkdir(parents=True)
    install = grub_menu("192.0.2.1", install=True)
    (root / ARMED_CFG).write_text(install)
    (root / "grub.cfg-01-02-00-00-00-00-02").write_text(install)       # 没解锁的那台
    (root / "EFI" / "BOOT" / "grub.cfg").write_text(install)           # 老部署留下的自动装机菜单
    (root / "grub.cfg").write_text(grub_menu("192.0.2.1"))
    mode = tmp_path / "pxe-mode.json"
    if armed_until is not None:
        mode.write_text(json.dumps({"mac": mac, "since": 0, "until": armed_until}))
    return root, mode


def _fetch(root, mode, name, now=100):
    sock = AckingSock()
    srv = TftpServer("192.0.2.1", str(root), FakeLog(), sock_factory=lambda: sock,
                     pxe_mode_path=str(mode), now=lambda: now, event=lambda m: None)
    srv._rrq(b"\x00\x01" + name.encode() + b"\x00octet\x00", sock.client)
    return b"".join(p[4:] for p in sock.sent if p[:2] == b"\x00\x03").decode()


def test_tftp_serves_install_menu_to_armed_mac(tmp_path):
    root, mode = _tree(tmp_path, armed_until=1000)
    assert "inst.ks=" in _fetch(root, mode, "/" + ARMED_CFG)


@pytest.mark.parametrize("name", ["/grub.cfg-01-02-00-00-00-00-02", "EFI/BOOT/grub.cfg"])
def test_tftp_rescue_for_other_mac_or_shared_menu(tmp_path, name):
    root, mode = _tree(tmp_path, armed_until=1000)
    got = _fetch(root, mode, name)
    assert "inst.ks" not in got and "inst.rescue" in got


def test_tftp_rescue_when_expired(tmp_path):
    root, mode = _tree(tmp_path, armed_until=50)
    assert "inst.ks" not in _fetch(root, mode, "/" + ARMED_CFG, now=51)


def test_tftp_rescue_when_not_armed(tmp_path):
    root, mode = _tree(tmp_path)                                         # 没有 pxe-mode.json
    assert "inst.ks" not in _fetch(root, mode, "/" + ARMED_CFG)


def test_tftp_plain_files_untouched_by_gate(tmp_path):
    root, mode = _tree(tmp_path)
    (root / "vmlinuz").write_bytes(b"kernel inst.ks= not a menu")
    assert _fetch(root, mode, "vmlinuz") == "kernel inst.ks= not a menu"


def test_tftp_consumed_log_line_only_for_real_install_menu(tmp_path):
    """车机靠 'TFTP RRQ /<菜单> (' 这行判断菜单被取走, 回救援时不能写成同样的行."""
    root, mode = _tree(tmp_path, armed_until=1000)
    lines = []

    class L(FakeLog):
        def info(self, fmt, *a, **k):
            lines.append(fmt % a)
    for name, armed in (("/" + ARMED_CFG, True), ("/grub.cfg-01-02-00-00-00-00-02", False)):
        sock = AckingSock()
        TftpServer("192.0.2.1", str(root), L(), sock_factory=lambda: sock, pxe_mode_path=str(mode),
                   now=lambda: 100, event=lambda m: None)._rrq(
            b"\x00\x01" + name.encode() + b"\x00octet\x00", sock.client)
        hit = [l for l in lines if l.startswith(f"TFTP RRQ {name} (")]
        assert bool(hit) == armed, lines


def test_tftp_install_menu_fetch_is_logged_to_cartlog(tmp_path):
    root, mode = _tree(tmp_path, armed_until=1000)
    events, sock = [], AckingSock()
    TftpServer("192.0.2.1", str(root), FakeLog(), sock_factory=lambda: sock, pxe_mode_path=str(mode),
               now=lambda: 100, event=events.append)._rrq(
        b"\x00\x01/" + ARMED_CFG.encode() + b"\x00octet\x00", sock.client)
    assert events and ARMED_MAC in events[0]


def test_pxe_mode_reader():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        p = f"{d}/m.json"
        assert pxe_mode(p, now=0) == {"mode": "rescue"}
        with open(p, "w") as f:
            json.dump({"mac": "02-00-00-00-00-01", "since": 1, "until": 10}, f)
        assert pxe_mode(p, now=5)["mac"] == ARMED_MAC and pxe_mode(p, now=5)["mode"] == "install"
        assert pxe_mode(p, now=11)["mode"] == "expired"


def test_grub_menu_rescue_and_install():
    r, i = grub_menu("198.51.100.1"), grub_menu("198.51.100.1", install=True)
    assert "inst.ks" not in r and "inst.rescue" in r and "198.51.100.1" in r
    assert r.split("menuentry ")[1] == f"'{_px_local_title()}' {{\n    exit\n}}\n\n"   # #70 默认本地盘
    assert "inst.ks=http://198.51.100.1:8000/ks.cfg" in i and "inst.ks.sendmac" in i


def _px_local_title():
    import pxeserver
    return pxeserver.LOCAL_TITLE


def test_parse_args_defaults_point_at_cart_state_files():
    from pxeserver import GUARD_STATE, PXE_MODE, parse_args
    a = parse_args(["serve", "--ip", "192.0.2.1", "--pool", "192.0.2.10,192.0.2.20", "--tftp-root", "/x"])
    assert (a.prefix, a.pxe_mode, a.guard_state, a.iface) == (24, PXE_MODE, GUARD_STATE, None)


def test_tmpfiles_log_dir_readable_by_wheel_and_run_dir_exists():
    import pathlib
    t = (pathlib.Path(__file__).resolve().parent.parent / "deploy" / "tmpfiles.d" / "ops-cart.conf").read_text()
    rows = {l.split()[1]: l.split() for l in t.splitlines() if l.strip() and not l.startswith("#")}
    for d in ("/var/log/ops-cart", "/var/log/ops-cart/reports"):
        assert rows[d][2:5] == ["0750", "root", "wheel"], rows[d]
    assert rows["/run/ops-cart"][0] == "d"                  # pxe-guard.json / pin-gate.json 放这


def test_guard_state_sticks_at_proxy(tmp_path):
    g = guard_for(tmp_path, Box())
    g.tick()
    g.foreign("198.51.100.1", "被动监听")
    g._set("serving", "")                          # 模拟另一线程晚到的 tick
    assert g.state == "proxy" and not g.may_reply()
    g.tick()
    assert g.state == "proxy"


# ---- #11: Windows PE (GRUB -> iPXE -> wimboot), 只进解锁后的 MAC 菜单

import pxeserver as _px  # noqa: E402


def _winpe_entry(cfg):
    return [b for b in cfg.split("menuentry ")[1:] if "WinPE" in b]


def test_grub_menu_rocky_and_rescue_have_no_winpe():
    for cfg in (grub_menu("192.0.2.1"), grub_menu("192.0.2.1", install=True)):
        assert not _winpe_entry(cfg) and _px.WINPE_CHAIN not in cfg


def test_grub_menu_winpe_default_winpe_then_local_then_rescue_no_ks():
    """解锁用途 winpe: 第 0 项 (默认) WinPE, 第 1 项本地盘, 后面救援, 不带任何自动装机项, timeout 15."""
    cfg = _px.grub_menu_winpe("192.0.2.1")
    entries = cfg.split("menuentry ")[1:]
    assert "set default=0" in cfg and "set timeout=15" in cfg
    assert entries[0].startswith("'WinPE (GRUB -> iPXE -> wimboot)'")
    assert "chainloader (http,192.0.2.1)/win/ipxe.efi" in entries[0]
    assert entries[1].startswith(f"'{_px.LOCAL_TITLE}'") and "exit" in entries[1]
    assert all("inst.rescue" in e for e in entries[2:]) and len(entries) == 4   # 救援 HTTP + TFTP
    assert "inst.ks" not in cfg and "inst.repo" not in cfg


def test_ipxe_script_template():
    s = _px.ipxe_script()
    assert s.startswith("#!ipxe\n") and s.rstrip().endswith("boot")
    assert "kernel win/wimboot" in s
    for name in ("bootmgfw.efi", "bcd", "boot.sdi", "boot.wim"):
        assert f"initrd -n {name} win/{name}" in s
    assert set(_px.WINPE_FILES) >= {"ipxe.efi", "wimboot", "bootmgfw.efi", "bcd", "boot.sdi", "boot.wim"}


def test_dhcp_ipxe_url_uses_script_constant():
    d = DhcpServer("192.0.2.1", "192.0.2.10", "192.0.2.20", "shimx64.efi", "pxelinux.0", FakeLog())
    assert d.ipxe_script == f"http://192.0.2.1/{_px.IPXE_SCRIPT}" and _px.IPXE_SCRIPT == "boot.ipxe"


def test_winpe_missing_lists_absent_or_empty_files(tmp_path):
    assert _px.winpe_missing(str(tmp_path)) == [f"win/{n}" for n in _px.WINPE_FILES]
    (tmp_path / "win").mkdir()
    for n in _px.WINPE_FILES:
        (tmp_path / "win" / n).write_bytes(b"x")
    assert _px.winpe_missing(str(tmp_path)) == []
    (tmp_path / "win" / "boot.wim").write_bytes(b"")                    # 空文件 (拷到一半) 也算缺
    assert _px.winpe_missing(str(tmp_path)) == ["win/boot.wim"]


@pytest.mark.parametrize("text,want", [
    ("linux /vmlinuz inst.ks=http://192.0.2.1:8000/ks.cfg", True),
    ("chainloader (http,192.0.2.1)/win/ipxe.efi", True),
    ("chainloader /win/ipxe.efi", True),
    ("linux /vmlinuz inst.rescue", False),
])
def test_unlock_only_menu(text, want):
    assert _px.unlock_only_menu(text) is want


def test_tftp_winpe_menu_only_for_armed_mac(tmp_path):
    """带 WinPE 项、不带 ks 的 MAC 菜单 (10/30 手写的那种) 也只给解锁的那台."""
    root, mode = _tree(tmp_path, armed_until=1000)
    winpe = "set default=0\nmenuentry 'WinPE' {\n    chainloader (http,192.0.2.1)/win/ipxe.efi\n}\n"
    (root / ARMED_CFG).write_text(winpe)
    (root / "grub.cfg-01-02-00-00-00-00-02").write_text(winpe)
    assert "ipxe.efi" in _fetch(root, mode, "/" + ARMED_CFG)
    got = _fetch(root, mode, "/grub.cfg-01-02-00-00-00-00-02")
    assert "ipxe.efi" not in got and "inst.rescue" in got
    assert "ipxe.efi" not in _fetch(root, mode, "/" + ARMED_CFG, now=1001)   # 过期


# ---- #18: Clonezilla 克隆菜单, 同 WinPE: 只进解锁后的 MAC 菜单

CLONE_PARAMS = ["boot=live", "noprompt", 'ocs_live_run="ocs-sr -batch restoredisk lab-img SERIALNO=SN-EXAMPLE-1"',
                'ocs_repository="smb://192.0.2.1/clone-ro/"']


def test_grub_menu_clone_restore_defaults_to_local_disk():
    """恢复会写盘, 默认落到本地盘 (第 1 项, #70 前是救援), 要人在屏幕前手选恢复项; 抓镜像只读, 仍默认克隆."""
    restore = _px.grub_menu_clone("192.0.2.1", "clone-restore", CLONE_PARAMS)
    assert "set default=1" in restore and "set default=0" not in restore
    assert restore.split("menuentry ")[1:][1].startswith(f"'{_px.LOCAL_TITLE}'")
    save = _px.grub_menu_clone("192.0.2.1", "clone-save", CLONE_PARAMS)
    assert "set default=0" in save and "set timeout=15" in save


def test_grub_menu_clone_entries_clone_then_rescue_no_ks():
    cfg = _px.grub_menu_clone("192.0.2.1", "clone-restore", CLONE_PARAMS)
    entries = cfg.split("menuentry ")[1:]
    assert "set timeout=15" in cfg
    assert entries[0].startswith(f"'{_px.CLONE_TITLES['clone-restore']}'")
    assert "linux (http,192.0.2.1)/clonezilla/vmlinuz boot=live noprompt " in entries[0]
    assert 'ocs_live_run=\\"ocs-sr -batch restoredisk lab-img SERIALNO=SN-EXAMPLE-1\\"' in entries[0]
    assert "fetch=http://192.0.2.1/clonezilla/filesystem.squashfs" in entries[0]
    assert "initrd (http,192.0.2.1)/clonezilla/initrd.img" in entries[0]
    assert entries[1].startswith(f"'{_px.LOCAL_TITLE}'")
    assert all("inst.rescue" in e for e in entries[2:]) and len(entries) == 4
    assert "inst.ks" not in cfg and _px.WINPE_CHAIN not in cfg


def test_grub_menu_clone_titles_say_what_happens():
    assert "save" in _px.grub_menu_clone("192.0.2.1", "clone-save", CLONE_PARAMS).split("menuentry ")[1].lower()
    assert "overwrite" in _px.CLONE_TITLES["clone-restore"].lower()


@pytest.mark.parametrize("bad", ["x$y", "a;b", "a\\b", "a'b", "a`b", "a{b", "a}b", "a#b", "a\nb", 'a"b',
                                 "a|b", "a&b", "a<b", ""])
def test_grub_menu_clone_refuses_unsafe_tokens(bad):
    with pytest.raises(ValueError):
        _px.grub_menu_clone("192.0.2.1", "clone-restore", CLONE_PARAMS + [bad])


def test_grub_menu_clone_refuses_unknown_purpose():
    with pytest.raises(ValueError):
        _px.grub_menu_clone("192.0.2.1", "rocky", CLONE_PARAMS)


def test_clone_missing_lists_absent_or_empty_files(tmp_path):
    assert _px.clone_missing(str(tmp_path)) == [f"clonezilla/{n}" for n in _px.CLONE_FILES]
    assert set(_px.CLONE_FILES) == {"vmlinuz", "initrd.img", "filesystem.squashfs"}
    (tmp_path / "clonezilla").mkdir()
    for n in _px.CLONE_FILES:
        (tmp_path / "clonezilla" / n).write_bytes(b"x")
    assert _px.clone_missing(str(tmp_path)) == []
    (tmp_path / "clonezilla" / "filesystem.squashfs").write_bytes(b"")
    assert _px.clone_missing(str(tmp_path)) == ["clonezilla/filesystem.squashfs"]


@pytest.mark.parametrize("text,want", [
    ("linux (http,192.0.2.1)/clonezilla/vmlinuz boot=live", True),
    ("linux /clonezilla/vmlinuz", True),
    ('linux /vmlinuz ocs_live_run=\\"ocs-sr\\"', True),              # 换了目录名的手写克隆菜单也拦
])
def test_unlock_only_menu_clone(text, want):
    assert _px.unlock_only_menu(text) is want


def test_rescue_and_rocky_menus_have_no_clone():
    for cfg in (grub_menu("192.0.2.1"), grub_menu("192.0.2.1", install=True), _px.grub_menu_winpe("192.0.2.1")):
        assert "clonezilla" not in cfg and "ocs_live_run" not in cfg


def test_tftp_clone_menu_only_for_armed_mac(tmp_path):
    root, mode = _tree(tmp_path, armed_until=1000)
    clone = _px.grub_menu_clone("192.0.2.1", "clone-restore", CLONE_PARAMS)
    (root / ARMED_CFG).write_text(clone)
    (root / "grub.cfg-01-02-00-00-00-00-02").write_text(clone)
    assert "ocs_live_run" in _fetch(root, mode, "/" + ARMED_CFG)
    got = _fetch(root, mode, "/grub.cfg-01-02-00-00-00-00-02")
    assert "ocs_live_run" not in got and "inst.rescue" in got
    assert "ocs_live_run" not in _fetch(root, mode, "/" + ARMED_CFG, now=1001)   # 过期


def test_pxe_mode_batch_macs(tmp_path):
    """恢复一批: pxe-mode.json 带 macs, 名单里的每台都放行, 名单外的不放."""
    p = tmp_path / "m.json"
    p.write_text(json.dumps({"mac": "02:00:00:00:00:01", "macs": ["02-00-00-00-00-01", "02:00:00:00:00:02"],
                             "since": 1, "until": 10}))
    st = pxe_mode(str(p), now=5)
    assert st["macs"] == ["02:00:00:00:00:01", "02:00:00:00:00:02"]
    assert _px.install_allowed("02:00:00:00:00:02", st) and _px.install_allowed("02:00:00:00:00:01", st)
    assert not _px.install_allowed("02:00:00:00:00:03", st)
    assert not _px.install_allowed("02:00:00:00:00:02", pxe_mode(str(p), now=11))   # 过期


def test_pxe_mode_single_mac_unchanged(tmp_path):
    p = tmp_path / "m.json"
    p.write_text(json.dumps({"mac": "02:00:00:00:00:01", "since": 1, "until": 10}))
    assert pxe_mode(str(p), now=5) == {"mode": "install", "mac": "02:00:00:00:00:01", "since": 1, "until": 10}


@pytest.mark.parametrize("macs", ["02:00:00:00:00:02", ["nope"], [None], [], {"a": 1}])
def test_pxe_mode_bad_macs_is_rescue(tmp_path, macs):
    """名单坏了 -> 整个当没解锁 (宁可谁都不给)."""
    p = tmp_path / "m.json"
    p.write_text(json.dumps({"mac": "02:00:00:00:00:01", "macs": macs, "since": 1, "until": 10}))
    assert pxe_mode(str(p), now=5) == {"mode": "rescue"}


def test_tftp_clone_batch_members_each_get_their_menu(tmp_path):
    root, mode = _tree(tmp_path)
    mode.write_text(json.dumps({"mac": ARMED_MAC, "macs": [ARMED_MAC, "02:00:00:00:00:02"],
                                "since": 0, "until": 1000}))
    clone = _px.grub_menu_clone("192.0.2.1", "clone-restore", CLONE_PARAMS)
    for n in (ARMED_CFG, "grub.cfg-01-02-00-00-00-00-02", "grub.cfg-01-02-00-00-00-00-03"):
        (root / n).write_text(clone)
    assert "ocs_live_run" in _fetch(root, mode, "/" + ARMED_CFG)
    assert "ocs_live_run" in _fetch(root, mode, "/grub.cfg-01-02-00-00-00-00-02")
    assert "ocs_live_run" not in _fetch(root, mode, "/grub.cfg-01-02-00-00-00-00-03")


# ---- #11: 自己发地址限时 (网络里没别的 DHCP 时), 到点停发, 车机可续期

class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


OWN = b"\x02\xca\x00\x00\x00\x01"                         # 推车装机口自己的 MAC (探测 DISCOVER 用它)
SW1, SW2 = b"\x02\x00\x00\x00\x00\x0a", b"\x02\x00\x00\x00\x00\x0b"   # 交换机上另外两台机器


def _multi(g):
    """#125: 装机口上要过地址的不止一台 (接的是交换机): 走 #11 的限时."""
    g.note_client(SW1)
    g.note_client(SW2)


def timed_guard(tmp_path, box=None, events=None, serve_s=1800, clock=None, multi=True):
    box = box or Box()
    clock = clock or Clock()
    g = PxeGuard("192.0.2.1", "eno1", FakeLog(), prefix=24, probe=box.probe, carrier=lambda: box.link,
                 addr=lambda: box.addr, state_path=str(tmp_path / "pxe-guard.json"),
                 event=(events.append if events is not None else lambda m: None), now=clock,
                 serve_s=serve_s, renew_path=str(tmp_path / "pxe-renew.json"), own_mac=OWN)
    if multi:
        _multi(g)
    return g, box, clock


def test_serving_window_starts_and_is_in_state_file(tmp_path):
    events = []
    g, _, clock = timed_guard(tmp_path, events=events)
    g.tick()
    st = guard_state(tmp_path)
    assert g.state == "serving" and st["until"] == 1000 + 1800 and st["window"] == 1800
    assert any("整个网段" in e and "30 分钟" in e for e in events)


def test_serving_expires_to_safe_state(tmp_path):
    events = []
    g, _, clock = timed_guard(tmp_path, events=events)
    g.tick()
    clock.t += 1799
    g.tick()
    assert g.may_reply()
    clock.t += 1
    assert not g.may_reply()                 # 到点就不发地址, 不等下一轮 tick
    g.tick()
    st = guard_state(tmp_path)
    assert g.state == "expired" and st["state"] == "expired" and st["leases"] is False
    assert g.may_proxy() and g.may_renew()
    assert any("到时" in e for e in events)


def test_expired_sticks_across_short_link_flap(tmp_path):
    """iPXE 接管网卡时 LAN1 断几秒: 不算重新插线, 计时不重来, 到时了也不恢复."""
    g, box, clock = timed_guard(tmp_path)
    g.tick()
    clock.t += 1700
    box.link = False
    g.tick()
    clock.t += 5
    box.link = True
    g.tick()
    assert g.state == "serving" and guard_state(tmp_path)["until"] == 2800
    clock.t += 200
    g.tick()
    box.link = False
    g.tick()
    clock.t += 5
    box.link = True
    g.tick()
    assert g.state == "expired"


def test_long_unplug_starts_fresh_window(tmp_path):
    """拔线超过 REPLUG_S 再插 = 人换了地方接, 新开一段限时 (车机照样醒目提示)."""
    g, box, clock = timed_guard(tmp_path)
    g.tick()
    clock.t += 1900
    g.tick()
    assert g.state == "expired"
    box.link = False
    g.tick()
    clock.t += _px.REPLUG_S
    box.link = True
    g.tick()
    _multi(g)                                    # 重新插线后名单清空, 新地方照样多台
    assert g.state == "serving" and guard_state(tmp_path)["until"] == clock.t + 1800


def test_renew_by_request_file(tmp_path):
    events = []
    g, _, clock = timed_guard(tmp_path, events=events)
    g.tick()
    clock.t += 1900
    g.tick()
    assert g.state == "expired"
    clock.t += 10
    _px.request_renew(str(tmp_path / "pxe-renew.json"), now=clock.t)
    g.tick()
    assert g.state == "serving" and g.may_reply()
    assert guard_state(tmp_path)["until"] == clock.t + 1800
    assert any("续期" in e for e in events)
    n = len(events)
    clock.t += 60
    g.tick()                                  # 同一个续期请求只认一次
    assert guard_state(tmp_path)["until"] == clock.t - 60 + 1800 and len(events) == n


def test_renew_while_serving_extends_window(tmp_path):
    g, _, clock = timed_guard(tmp_path)
    g.tick()
    clock.t += 1000
    _px.request_renew(str(tmp_path / "pxe-renew.json"), now=clock.t)
    g.tick()
    assert g.state == "serving" and guard_state(tmp_path)["until"] == clock.t + 1800


def test_stale_renew_request_from_before_start_is_ignored(tmp_path):
    _px.request_renew(str(tmp_path / "pxe-renew.json"), now=500)
    g, _, clock = timed_guard(tmp_path)
    g.tick()
    clock.t += 1900
    g.tick()
    assert g.state == "expired"


def test_renew_never_overrides_foreign_dhcp(tmp_path):
    g, box, clock = timed_guard(tmp_path, box=Box(found=[{"server": "198.51.100.1", "yiaddr": "198.51.100.5"}]))
    g.tick()
    _px.request_renew(str(tmp_path / "pxe-renew.json"), now=clock.t + 1)
    clock.t += 1
    g.tick()
    assert g.state == "proxy" and not g.may_reply()


def test_bad_renew_file_is_ignored(tmp_path):
    g, _, clock = timed_guard(tmp_path)
    (tmp_path / "pxe-renew.json").write_text("{坏")
    g.tick()
    assert g.state == "serving"


def test_serve_s_zero_means_no_limit(tmp_path):
    g, _, clock = timed_guard(tmp_path, serve_s=0)
    g.tick()
    clock.t += 10 ** 6
    g.tick()
    assert g.state == "serving" and guard_state(tmp_path)["until"] is None


def test_no_iface_guard_has_no_limit(tmp_path):
    clock = Clock()
    g = PxeGuard("192.0.2.1", None, FakeLog(), state_path=str(tmp_path / "pxe-guard.json"), now=clock)
    g.tick()
    clock.t += 10 ** 6
    g.tick()
    assert g.may_reply()


def _expired_dhcp(tmp_path):
    g, _, clock = timed_guard(tmp_path)
    g.tick()
    d = dhcp_for_test()
    d.guard = g
    return d, g, clock


def test_expired_renews_existing_lease_but_offers_nothing_new(tmp_path):
    """到时后: 已经拿到地址的机器 (多半装到一半) 照常续租; 新机器一个地址都拿不到."""
    d, g, clock = _expired_dhcp(tmp_path)
    d.handle(make_discover(mac=M1), None, now=clock.t)
    assert d.handle(_msg(M1, b"\x03", "192.0.2.10", "192.0.2.1"), None, now=clock.t)[242] == 5
    clock.t += 1900
    g.tick()
    assert g.state == "expired"
    renew = d.handle(_msg(M1, b"\x03", ciaddr="192.0.2.10"), None, now=clock.t)    # RENEWING
    assert parse_dhcp(renew)[2][53] == b"\x05" and _yiaddr(renew) == "192.0.2.10"
    assert d.leases[M1][1] == clock.t + DhcpServer.LEASE_S
    assert d.handle(make_discover(mac=M2), None, now=clock.t) is None              # 新机器: 不 OFFER
    assert _yiaddr(d.handle(make_pxe_discover(mac=M2), None, now=clock.t)) == "0.0.0.0"   # 只回引导
    assert d.handle(_msg(M2, b"\x03", "192.0.2.11", "192.0.2.1"), None, now=clock.t) is None
    assert d.handle(_msg(M1, b"\x03", "192.0.2.10"), None, now=clock.t) is None    # INIT-REBOOT 也不给
    assert d.handle(_msg(M2, b"\x03", ciaddr="192.0.2.11"), None, now=clock.t) is None   # 没租给它
    assert M2 not in d.leases


def test_expired_does_not_revive_lapsed_lease(tmp_path):
    d, g, clock = _expired_dhcp(tmp_path)
    d.handle(make_discover(mac=M1), None, now=clock.t)
    d.handle(_msg(M1, b"\x03", "192.0.2.10", "192.0.2.1"), None, now=clock.t)
    clock.t += DhcpServer.LEASE_S + 1
    g.tick()
    assert d.handle(_msg(M1, b"\x03", ciaddr="192.0.2.10"), None, now=clock.t) is None


def test_proxy_state_does_not_renew(tmp_path):
    d, g = proxy_dhcp(tmp_path)
    d.leases[M1] = ["192.0.2.10", 10 ** 12]
    assert not g.may_renew()
    assert d.handle(_msg(M1, b"\x03", ciaddr="192.0.2.10"), None) is None


# ---- #125: 窗口里经 PXE 拿到过地址的机器, 到时后照常给 (整个网段的窗口不变)

def _pxe_msg(mac, mtype, ip=None, server_id=None, ciaddr=None):
    """固件 PXE / iPXE 的 REQUEST: 带 option 60 PXEClient."""
    return _msg(mac, mtype, ip, server_id, ciaddr)[:-1] + encode_opt(60, PXE_VENDOR) + b"\xff"


def _pxe_boot(d, clock, mac=M1, ip="192.0.2.10"):
    """窗口里 PXE 一轮: DISCOVER -> OFFER -> REQUEST -> ACK."""
    assert _yiaddr(d.handle(make_pxe_discover(mac=mac), None, now=clock.t)) == ip
    assert parse_dhcp(d.handle(_pxe_msg(mac, b"\x03", ip, "192.0.2.1"), None, now=clock.t))[2][53] == b"\x05"


def _expire(g, clock):
    clock.t += 1900
    g.tick()
    assert g.state == "expired"


def test_expired_keeps_serving_machine_that_pxe_booted_in_window(tmp_path):
    """到时后: 窗口里 PXE 过的被测机重启再 PXE、进系统后 (同一网卡, 不带 PXEClient) 要地址都给."""
    d, g, clock = _expired_dhcp(tmp_path)
    _pxe_boot(d, clock)
    _expire(g, clock)
    assert _yiaddr(d.handle(make_pxe_discover(mac=M1), None, now=clock.t)) == "192.0.2.10"   # 重启再 PXE
    assert parse_dhcp(d.handle(_pxe_msg(M1, b"\x03", "192.0.2.10", "192.0.2.1"), None,
                               now=clock.t))[2][53] == b"\x05"
    clock.t += DhcpServer.LEASE_S * 3                                                        # 跑了几个小时诊断
    assert _yiaddr(d.handle(make_discover(mac=M1), None, now=clock.t)) == "192.0.2.10"       # 系统里的 DHCP
    assert parse_dhcp(d.handle(_msg(M1, b"\x03", "192.0.2.10"), None, now=clock.t))[2][53] == b"\x05"  # INIT-REBOOT
    assert d.handle(make_discover(mac=M2), None, now=clock.t) is None                        # 新机器照旧不给
    assert _yiaddr(d.handle(make_pxe_discover(mac=M2), None, now=clock.t)) == "0.0.0.0"
    assert not g.may_reply() and guard_state(tmp_path)["leases"] is False                   # 整个网段照旧停发


def test_offer_alone_does_not_make_machine_known(tmp_path):
    """只 DISCOVER 没 REQUEST (没真拿到地址) 不算."""
    d, g, clock = _expired_dhcp(tmp_path)
    d.handle(make_pxe_discover(mac=M1), None, now=clock.t)
    _expire(g, clock)
    assert _yiaddr(d.handle(make_pxe_discover(mac=M1), None, now=clock.t)) == "0.0.0.0"


def test_non_pxe_ack_does_not_make_machine_known(tmp_path):
    """普通电脑 (不走 PXE) 窗口里拿了地址, 到时后重启照旧拿不到: 只续没过期的租约."""
    d, g, clock = _expired_dhcp(tmp_path)
    d.handle(make_discover(mac=M1), None, now=clock.t)
    d.handle(_msg(M1, b"\x03", "192.0.2.10", "192.0.2.1"), None, now=clock.t)
    _expire(g, clock)
    assert d.handle(make_discover(mac=M1), None, now=clock.t) is None
    assert d.handle(_msg(M1, b"\x03", "192.0.2.10"), None, now=clock.t) is None


def test_known_machines_never_bypass_foreign_dhcp(tmp_path):
    """有别人 DHCP 的证据 (代理模式) 时, 已知机器也一个地址都不给: 守卫原样."""
    d, g, clock = _expired_dhcp(tmp_path)
    _pxe_boot(d, clock)
    _expire(g, clock)
    g.foreign("198.51.100.1", "被动监听", "198.51.100.5")
    for _ in range(2):              # 一看到证据就不给, 不等下一轮 tick 转代理; tick 之后也不给
        assert d.handle(make_discover(mac=M1), None, now=clock.t) is None
        assert _yiaddr(d.handle(make_pxe_discover(mac=M1), None, now=clock.t)) == "0.0.0.0"
        assert d.handle(_pxe_msg(M1, b"\x03", "192.0.2.10", "192.0.2.1"), None, now=clock.t) is None
        g.tick()
    assert g.state == "proxy"


def test_known_machines_get_nothing_without_link(tmp_path):
    d, g, clock = _expired_dhcp(tmp_path)
    box = Box()
    g.carrier = lambda: box.link
    _pxe_boot(d, clock)
    _expire(g, clock)
    box.link = False
    g.tick()
    assert g.state == "no-link"
    assert d.handle(make_pxe_discover(mac=M1), None, now=clock.t) is None


def test_known_list_survives_short_flap_and_renew_but_not_replug(tmp_path):
    """iPXE 闪断和车机续期都不清名单; 拔线 >= REPLUG_S 重插 (换了地方接) 才清."""
    d, g, clock = _expired_dhcp(tmp_path)
    box = Box()
    g.carrier = lambda: box.link
    _pxe_boot(d, clock)
    _expire(g, clock)
    box.link = False
    g.tick()
    clock.t += 5
    box.link = True
    g.tick()
    assert g.state == "expired"
    assert _yiaddr(d.handle(make_pxe_discover(mac=M1), None, now=clock.t)) == "192.0.2.10"
    _px.request_renew(str(tmp_path / "pxe-renew.json"), now=clock.t + 1)
    clock.t += 1
    g.tick()
    assert g.state == "serving"
    _expire(g, clock)
    assert _yiaddr(d.handle(make_pxe_discover(mac=M1), None, now=clock.t)) == "192.0.2.10"
    box.link = False
    g.tick()
    clock.t += _px.REPLUG_S
    box.link = True
    g.tick()
    assert g.state == "serving"                                  # 新开一段窗口
    _multi(g)
    _expire(g, clock)
    assert _yiaddr(d.handle(make_pxe_discover(mac=M1), None, now=clock.t)) == "0.0.0.0"


# ---- #125 主规则: 装机口上自始至终只有一台机器要地址 (单机直连) 就不限时; 出现第 2 台回到 #11 的限时

def _single_dhcp(tmp_path, events=None):
    box = Box()
    g, _, clock = timed_guard(tmp_path, box=box, events=events, multi=False)
    g.tick()
    d = dhcp_for_test()
    d.guard = g
    return d, g, clock, box


def _lease(d, clock, mac=M1, ip="192.0.2.10"):
    """普通 DHCP (不带 PXEClient) 拿一轮地址."""
    assert _yiaddr(d.handle(make_discover(mac=mac), None, now=clock.t)) == ip
    assert parse_dhcp(d.handle(_msg(mac, b"\x03", ip, "192.0.2.1"), None, now=clock.t))[2][53] == b"\x05"


def test_single_client_never_expires(tmp_path):
    """只有一台被测机直连: 窗口过了也照常发, 不要求 PXEClient; 状态文件里没有到期时间, 标 single."""
    d, g, clock, _ = _single_dhcp(tmp_path)
    _lease(d, clock)
    clock.t += 1800 * 10
    g.tick()
    assert g.state == "serving" and g.may_reply()
    st = guard_state(tmp_path)
    assert st["leases"] is True and st["until"] is None and st["single"] is True and st["window"] == 1800
    _lease(d, clock)                                              # 重启后重新要 (DISCOVER) 照给
    assert parse_dhcp(d.handle(_msg(M1, b"\x03", "192.0.2.10"), None, now=clock.t))[2][53] == b"\x05"


def test_single_client_first_arrival_after_window_is_served(tmp_path):
    """插上线很久才开机: 窗口里一台都没来过, 到时后来的第一台照给 (还是一台)."""
    d, g, clock, _ = _single_dhcp(tmp_path)
    clock.t += 1800 * 3
    g.tick()
    assert g.state == "serving"
    _lease(d, clock)


def test_own_probe_mac_does_not_count(tmp_path):
    """推车自己探测 DHCP 发的 DISCOVER 也会落到 67 口, 不算第 2 台."""
    d, g, clock, _ = _single_dhcp(tmp_path)
    d.handle(make_discover(mac=OWN), None, now=clock.t)    # (真机上探测只在 probing 时发, 那时不回包)
    assert not g.clients
    _lease(d, clock, ip="192.0.2.11")                       # .10 刚被上面那个 OFFER 占着
    clock.t += 1900
    g.tick()
    assert g.state == "serving" and g.single()


def test_second_client_after_window_falls_back_to_expired(tmp_path):
    """到时后出现第 2 台: 按 #11 原规则 (从第一次发地址算 30 分钟), 已经过了就马上停发, 第 2 台拿不到."""
    events = []
    d, g, clock, _ = _single_dhcp(tmp_path, events=events)
    _lease(d, clock)
    clock.t += 1900
    g.tick()
    assert g.state == "serving"
    assert d.handle(make_discover(mac=M2), None, now=clock.t) is None    # 第 2 台: 不给
    assert g.state == "expired" and not g.may_reply() and not g.single()
    st = guard_state(tmp_path)
    assert st["state"] == "expired" and st["single"] is False and st["until"] == 1000 + 1800
    assert any("第 2 台" in e for e in events)
    renew = d.handle(_msg(M1, b"\x03", ciaddr="192.0.2.10"), None, now=clock.t)   # 第 1 台的租约照续
    assert parse_dhcp(renew)[2][53] == b"\x05"


def test_second_client_inside_window_keeps_original_deadline(tmp_path):
    d, g, clock, _ = _single_dhcp(tmp_path)
    _lease(d, clock)
    clock.t += 600
    _lease(d, clock, mac=M2, ip="192.0.2.11")                     # 窗口里第 2 台: 照给
    assert g.state == "serving" and guard_state(tmp_path)["until"] == 1000 + 1800
    clock.t += 1200
    g.tick()
    assert g.state == "expired"


def test_single_pxe_machine_keeps_address_after_second_client_shows_up(tmp_path):
    """单机 PXE 过 -> 到时后来了第 2 台 (转 expired) -> 第 1 台是窗口里 PXE 过的, 重启再要照给."""
    d, g, clock, _ = _single_dhcp(tmp_path)
    _pxe_boot(d, clock)
    clock.t += 1900
    g.tick()
    assert d.handle(make_discover(mac=M2), None, now=clock.t) is None
    assert g.state == "expired"
    assert _yiaddr(d.handle(make_pxe_discover(mac=M1), None, now=clock.t)) == "192.0.2.10"
    assert _yiaddr(d.handle(make_discover(mac=M1), None, now=clock.t)) == "192.0.2.10"


def test_single_client_stays_away_from_foreign_dhcp(tmp_path):
    """单机直连也一样: 有别人 DHCP 的证据就不给地址, 守卫原样."""
    d, g, clock, _ = _single_dhcp(tmp_path)
    _lease(d, clock)
    clock.t += 1900
    g.tick()
    g.foreign("198.51.100.1", "被动监听", "198.51.100.5")
    assert g.state == "proxy" and not g.may_reply()
    assert d.handle(make_discover(mac=M1), None, now=clock.t) is None


def test_single_client_stops_when_unplugged(tmp_path):
    d, g, clock, box = _single_dhcp(tmp_path)
    _lease(d, clock)
    clock.t += 1900
    box.link = False
    g.tick()
    assert g.state == "no-link" and not g.may_reply()
    assert d.handle(make_discover(mac=M1), None, now=clock.t) is None


def test_client_list_survives_short_flap_but_not_replug(tmp_path):
    """iPXE 闪断不清名单 (第 2 台还算数); 拔线 >= REPLUG_S 重插才清, 新地方又从单机算起."""
    d, g, clock, box = _single_dhcp(tmp_path)
    _lease(d, clock)
    _lease(d, clock, mac=M2, ip="192.0.2.11")
    box.link = False
    g.tick()
    clock.t += 5
    box.link = True
    g.tick()
    clock.t += 1900
    g.tick()
    assert g.state == "expired"
    box.link = False
    g.tick()
    clock.t += _px.REPLUG_S
    box.link = True
    g.tick()
    assert g.single()
    clock.t += 1900
    g.tick()
    assert g.state == "serving" and g.may_reply()


def test_serve_notice_single_client():
    n = _px.serve_notice({"state": "serving", "until": None, "window": 1800, "single": True}, 1000)
    assert n["level"] == "serving" and n["left"] is None and "单机直连" in n["text"] and "不限时" in n["text"]
    n = _px.serve_notice({"state": "serving", "until": 1000 + 754, "window": 1800, "single": False}, 1000)
    assert n["text"] == "正在给整个网段发地址 剩 12:34"


# 车机 / 副屏要显示的那一句 (两边共用)

def test_serve_notice_serving_countdown():
    n = _px.serve_notice({"state": "serving", "until": 1000 + 754, "window": 1800, "pid": 1}, 1000)
    assert n == {"level": "serving", "left": 754, "window": 1800,
                 "text": "正在给整个网段发地址 剩 12:34"}


def test_serve_notice_serving_unlimited_and_expired():
    assert _px.serve_notice({"state": "serving", "until": None}, 0)["text"] == "正在给整个网段发地址 (不限时)"
    n = _px.serve_notice({"state": "serving", "until": 900, "window": 1800}, 1000)
    assert n["level"] == "expired" and n["left"] == 0         # 守卫还没来得及改状态: 按到时显示
    n = _px.serve_notice({"state": "expired", "until": 900, "window": 1800}, 1000)
    assert n["level"] == "expired" and "到时" in n["text"] and "停发" in n["text"]


@pytest.mark.parametrize("doc", [None, {}, {"state": "proxy"}, {"state": "no-link"}, "x"])
def test_serve_notice_nothing_to_say(doc):
    assert _px.serve_notice(doc, 0) is None


def test_serve_notice_serving_with_bad_until_still_warns():
    assert _px.serve_notice({"state": "serving", "until": "bad"}, 0)["level"] == "serving"


def test_parse_args_serve_minutes(monkeypatch):
    monkeypatch.delenv("PXE_SERVE_MINUTES", raising=False)
    base = ["serve", "--ip", "192.0.2.1", "--pool", "192.0.2.10,192.0.2.20", "--tftp-root", "/x"]
    assert _px.parse_args(base).serve_minutes == 30
    assert _px.parse_args(base + ["--serve-minutes", "0"]).serve_minutes == 0
    monkeypatch.setenv("PXE_SERVE_MINUTES", "45")             # pxe.env 里配, 单元不用改
    assert _px.parse_args(base).serve_minutes == 45
    assert _px.parse_args(base).renew_file == _px.RENEW_PATH


def test_serve_notice_expired_hides_after_a_while():
    """#33: 到时停发的横条只挂 EXPIRED_NOTICE_S (10 分钟), 之后收起, 只留 PXE 灯 / 自检 WARN.
    时间起点是 until (到时那一刻); 没有 until 就看 since; 都没有就照旧一直显示 (宁可多提醒)."""
    S = _px.EXPIRED_NOTICE_S
    assert S == 600
    doc = {"state": "expired", "until": 1000, "window": 1800}
    assert _px.serve_notice(doc, 1000 + S)["level"] == "expired"
    assert _px.serve_notice(doc, 1000 + S + 1) is None
    assert _px.serve_notice({"state": "expired", "until": None, "since": 1000}, 1000 + S + 1) is None
    assert _px.serve_notice({"state": "expired", "until": None, "since": 1000}, 1000 + 5)["level"] == "expired"
    assert _px.serve_notice({"state": "expired"}, 10 ** 10)["level"] == "expired"
    # 守卫还没改状态 (serving 但已过 until) 也按同样规则收
    assert _px.serve_notice({"state": "serving", "until": 1000, "window": 1800}, 1000 + S + 1) is None


import pxeserver as pxeserver_module  # noqa: E402


# ---- 记下谁在要地址, 给 MCP pxe_clients (#41)

def _dhcp_mac():
    return "aa:bb:cc:dd:ee:01"


def test_note_client_records_and_counts(tmp_path):
    path = tmp_path / "c.json"
    d = dhcp_for_test()
    d.on_client = pxeserver_module.ClientLog(str(path), clock=lambda: 50.0)
    d.handle(make_discover(), ("0.0.0.0", 68))
    d.handle(make_discover(), ("0.0.0.0", 68))
    doc = json.loads(path.read_text())
    assert doc[_dhcp_mac()]["n"] == 2 and doc[_dhcp_mac()]["t"] == 50.0 and doc[_dhcp_mac()]["arch"] == "0007"


def test_note_client_even_when_not_leasing(tmp_path):
    """到时停发时最需要知道谁在要, 不发地址也要记."""
    path = tmp_path / "c.json"
    d = dhcp_for_test()
    d.on_client = pxeserver_module.ClientLog(str(path), clock=lambda: 50.0)

    class Off:
        def may_reply(self): return False
        def may_proxy(self): return False
        def may_renew(self): return False
        def note_client(self, mac): pass
    d.guard = Off()
    assert d.handle(make_discover(), ("0.0.0.0", 68)) is None
    assert _dhcp_mac() in json.loads(path.read_text())


def test_client_log_keeps_newest_and_survives_bad_file(tmp_path):
    path = tmp_path / "c.json"
    path.write_text("{bad")
    t = [0.0]
    log = pxeserver_module.ClientLog(str(path), clock=lambda: t[0], cap=2)
    for i in range(3):
        t[0] = float(i)
        log(f"aa:00:00:00:00:0{i}", "PXEClient", "0007")
    assert sorted(json.loads(path.read_text())) == ["aa:00:00:00:00:01", "aa:00:00:00:00:02"]


def test_client_log_write_failure_does_not_break_dhcp(tmp_path):
    d = dhcp_for_test()
    d.on_client = pxeserver_module.ClientLog(str(tmp_path / "no" / "such" / "dir" / "x.json"), clock=lambda: 1.0)
    assert d.handle(make_discover(), ("0.0.0.0", 68)) is not None


# ---- #70 审查: #70 之前的老菜单 (默认/fallback 是救援 = root + sshd) 不能照发

from test_grub_templates import _is_local, default_entry  # noqa: E402

LEGACY_RESCUE = ("set default=0\nset timeout=10\n\n"
                 "menuentry 'Rescue shell (HTTP fast)' {\n"
                 "    linux (http,192.0.2.1)/vmlinuz ip=dhcp inst.stage2=http://192.0.2.1:8000/rocky "
                 "inst.rescue inst.sshd inst.text\n    initrd (http,192.0.2.1)/initrd.img\n}\n")
FALLBACK_RESCUE = ("set default=0\nset fallback=1\nset timeout=10\n\n" + _px.LOCAL_ENTRY + "\n" +
                   LEGACY_RESCUE.split("\n\n", 1)[1])


def test_rescue_default_menu_detects_default_and_fallback():
    assert _px.rescue_default_menu(LEGACY_RESCUE)
    assert _px.rescue_default_menu(FALLBACK_RESCUE)
    assert _px.rescue_default_menu(LEGACY_RESCUE.replace("set default=0", "set default=saved"))
    assert _px.rescue_default_menu(LEGACY_RESCUE.replace("inst.rescue ", ""))        # 只带 sshd 也算
    for cfg in (grub_menu("192.0.2.1"), grub_menu("192.0.2.1", install=True), _px.grub_menu_winpe("192.0.2.1"),
                _px.grub_menu_clone("192.0.2.1", "clone-restore", CLONE_PARAMS),
                _px.grub_menu_clone("192.0.2.1", "clone-save", CLONE_PARAMS)):
        assert not _px.rescue_default_menu(cfg)


@pytest.mark.parametrize("name", ["grub.cfg-C0000201", "EFI/BOOT/grub.cfg", "grub.cfg-01-02-00-00-00-00-09"])
@pytest.mark.parametrize("legacy", [LEGACY_RESCUE, FALLBACK_RESCUE])
def test_tftp_legacy_rescue_default_menu_replaced_with_local(tmp_path, name, legacy):
    root, mode = _tree(tmp_path)
    (root / name).write_text(legacy)
    got = _fetch(root, mode, name)
    assert got == grub_menu("192.0.2.1") and _is_local(default_entry(got))


def test_tftp_expired_mac_menu_falls_back_to_local_default(tmp_path):
    root, mode = _tree(tmp_path, armed_until=50)
    srv = TftpServer("192.0.2.1", str(root), FakeLog(), pxe_mode_path=str(mode), now=lambda: 51,
                     event=lambda m: None)
    f, size, tag = srv.open_file(ARMED_CFG, ("192.0.2.9", 1))
    got = f.read().decode()
    assert _is_local(default_entry(got)) and "inst.ks" not in got and "未解锁" in tag


# ---- #70 第二轮审查: rescue_default_menu 从严 (白名单: 只有能确认默认项不是救援的才放过)

_R = "menuentry 'Rescue' {\n linux /vmlinuz inst.stage2=x inst.rescue inst.sshd\n}\n"
_L = "menuentry 'Local' {\n exit\n}\n"


@pytest.mark.parametrize("cfg", [
    "default=1\ntimeout=10\n" + _L + _R,                                        # 不带 set
    "set default=7\nset timeout=10\n" + _R + _L,                                # 越界, GRUB 回落第 0 项
    "set default=0\nset timeout=10\nset a=\"inst.rescue inst.sshd\"\nmenuentry 'R' {\n linux /vmlinuz $a\n}\n",
    "set default=0\nset timeout=10\nif false; then\n" + _L + "fi\n" + _R,       # if 让下标错位
    "set default=1\nset timeout=3\n" + _L + "submenu 'S' {\n set default=1\n" + _L + _R + "}\n",
    ("set default=0\nset timeout=10\n" + _R).replace("\n", "\r\n"),             # CRLF
    "set default=\"1\"\nset default=0\n" + _R + _L,                             # 设了两次
    "set timeout=10\n" + _L.replace("exit", "linux /vmlinuz $x") + _R,         # 默认项引用变量
])
def test_rescue_default_menu_strict_cases(cfg):
    assert _px.rescue_default_menu(cfg)


def test_rescue_default_menu_plain_menus_without_rescue_pass():
    assert not _px.rescue_default_menu("set default=0\nmenuentry 'x' {\n linux /vmlinuz inst.text\n}\n")
    assert not _px.rescue_default_menu("set default=1\n" + _R + _L)            # 默认指向本地盘


def test_tftp_armed_unlock_menu_with_rescue_default_is_replaced(tmp_path):
    """已放行的解锁菜单也要查: 带 WinPE 项但默认是救援 -> 换默认菜单."""
    root, mode = _tree(tmp_path, armed_until=1000)
    winpe = _px.grub_menu_winpe("192.0.2.1").replace("set default=0", "set default=2")
    (root / ARMED_CFG).write_text(winpe)
    assert _fetch(root, mode, "/" + ARMED_CFG) == grub_menu("192.0.2.1")
    (root / ARMED_CFG).write_text(_px.grub_menu_winpe("192.0.2.1"))
    assert _fetch(root, mode, "/" + ARMED_CFG) == _px.grub_menu_winpe("192.0.2.1")


# ---- #70 第三轮审查: 正向语法白名单 + 超长菜单

def _all_generated_menus():
    import clone_core as cc
    conf = {"proto": "nfs", "save_share": "/x", "restore_share": "/x", "local_dir": "/x"}
    out = {"default": grub_menu("192.0.2.1"), "install": grub_menu("192.0.2.1", install=True),
           "winpe": _px.grub_menu_winpe("192.0.2.1")}
    for pur in ("clone-save", "clone-restore"):
        out[pur] = _px.grub_menu_clone("192.0.2.1", pur, cc.boot_params(pur, "img1", "SERIALNO=SN-EXAMPLE-1",
                                                                       conf, "192.0.2.1"))
        out[pur + " test params"] = _px.grub_menu_clone("192.0.2.1", pur, CLONE_PARAMS)
    import pathlib
    smb = [{"proto": "smb", "save_share": "clone-rw", "user": "u.s-r_1", "password": "p.w-d_9",
            "restore_share": "a/b.c", "local_dir": "/x"},
           {"proto": "smb", "smb_version": "smb3.1.1", "save_share": "s", "user": "u", "password": "p",
            "restore_share": "r", "restore_user": "ru", "restore_password": "rp", "local_dir": "/x"}]
    img = "Az09._-" + "a" * 57                                       # 用满允许字符集和长度
    ser = "SERIALNO=SN-EX.am_ple:01"
    for i, c in enumerate(smb):
        for pur in ("clone-save", "clone-restore"):
            head = f"# 推车生成: Clonezilla {pur}, 只下发给解锁时确认过的机器\n"     # kiosk 写的头
            out[f"{pur} smb{i} kiosk"] = head + _px.grub_menu_clone("192.0.2.1", pur,
                                                                     cc.boot_params(pur, img, ser, c, "192.0.2.1"))
    out["windows/grub.cfg"] = (pathlib.Path(__file__).resolve().parent.parent / "windows" / "grub.cfg").read_text()
    import kiosk_core as kc
    out["kiosk default"] = kc.grub_cfg_rescue()
    out.update({k + " crlf": v.replace("\n", "\r\n") for k, v in list(out.items())})
    return out


@pytest.mark.parametrize("name", sorted(_all_generated_menus()))
def test_generated_menus_pass_strict_whitelist(name):
    assert not _px.rescue_default_menu(_all_generated_menus()[name]), name


@pytest.mark.parametrize("cfg", [
    "set timeout=5; set default=1\n" + _L + _R,                                 # 分号后再设
    'set "default=1"\n' + _L + _R,                                              # 带引号
    "set default=010\n" + _L * 8 + _R + _L * 3,                                 # GRUB 按八进制 = 8
    "set default=0\neval set default=1\n" + _L + _R,
    "set default=0\n. (tftp)/x.cfg\n" + _L + _R,
    "set default=0\nload_env -f (tftp)/env\n" + _L + _R,
    "set default=0\nextract_entries_source (tftp)/x.cfg\n" + _L + _R,
    "set default=1\nmenuentry 'A' {\n exit\n}; " + _R + _L,                     # 一行多个 menuentry
    "set default=0\nuntil false; do set default=1; done\n" + _L + _R,
    "set \\\ndefault=1\n" + _L + _R,                                            # 续行
    "set default=0\nmenuentry 'L' {\n exit }\n" + _R,                           # } 不独占一行
    "set default=0\n" + _L.replace("exit", "exit; menuentry 'x' {") + _R,      # 项里开新项
    "set default=0\nset default=0\n" + _L + _R,                                 # 设两次
    "set default=0\n" + _L + _R.rstrip("}\n"),                                  # 没闭合
])
def test_rescue_default_menu_whitelist_catches_tricks(cfg):
    assert _px.rescue_default_menu(cfg)


def test_tftp_oversized_menu_replaced_with_default(tmp_path):
    root, mode = _tree(tmp_path)
    big = "# " + "x" * TftpServer.MENU_MAX + "\n" + LEGACY_RESCUE
    (root / "grub.cfg-C0000201").write_text(big)
    assert _fetch(root, mode, "grub.cfg-C0000201") == grub_menu("192.0.2.1")


# ---- #70 第四轮

def test_rescue_default_menu_ignores_utf8_bom():
    assert not _px.rescue_default_menu("﻿" + grub_menu("192.0.2.1"))
    assert _px.rescue_default_menu("﻿" + LEGACY_RESCUE)


def test_tftp_non_regular_menu_not_served(tmp_path):
    import os
    import threading
    root, mode = _tree(tmp_path)
    os.mkfifo(root / "grub.cfg-C0000201")
    got = {}
    t = threading.Thread(target=lambda: got.update(v=_fetch(root, mode, "grub.cfg-C0000201")), daemon=True)
    t.start()
    t.join(5)
    assert not t.is_alive(), "卡在打开 FIFO 上"
    assert got["v"] == grub_menu("192.0.2.1")
