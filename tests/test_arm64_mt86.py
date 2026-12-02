"""#128: ARM64 MemTest86 一次性开关 (固件直接拿 mt86site/BOOTAA64.efi, 不过 GRUB).

有块板子经 GRUB chainloader 拉 MemTest86 时固件同步异常挂死 (TFTP 拉到一半); 同一块板子固件直接 PXE 拿
Windows 启动管理器是通的. PassMark 官方的 PXE 做法本来就是 DHCP 直接给 BOOTAA64.efi.
和 WinPE 共用 arm64-winpe 的状态文件 (build = "mt86"): 同时只对一块板、一个目标开, 传完一次自动关."""

import json
import socket

import pytest

import pxeserver as ps
from pxeserver import DhcpServer, parse_dhcp

from test_arm64_pxe import ARM_FILE, ARM_MAC, IP, FakeLog, ProxyGuard, bootfile_of, packet
from test_arm64_winpe import NOW, OTHER_MAC, FakeSock, opt252, rrq, tftp_for

MT86 = "mt86site/BOOTAA64.efi"


@pytest.fixture
def state(tmp_path):
    return str(tmp_path / "arm64-winpe.json")


def armed(state, **kw):
    ps.arm64_winpe_arm(state, ARM_MAC.hex(":"), "mt86", minutes=15, now=NOW)
    return DhcpServer(IP, "192.0.2.10", "192.0.2.12", "shimx64.efi", "pxelinux.0", FakeLog(), port=1167,
                      arm64_winpe_path=state, now=lambda: NOW, **kw)


def test_arm_mt86(state):
    ps.arm64_winpe_arm(state, "02:00:00:00:0B:01", "mt86", minutes=15, now=NOW)
    assert json.load(open(state))["build"] == "mt86"
    assert ps.arm64_winpe_armed(state, "02:00:00:00:0b:01", NOW) == "mt86"
    assert ps.arm64_oneshot_efi("mt86") == MT86
    assert ps.arm64_oneshot_efi("22621") == "aa64/winpe/22621/bootaa64.efi"


def test_armed_mac_gets_memtest_without_bcd_option(state):
    d = armed(state)
    offer = d.handle(packet(), None)
    assert bootfile_of(offer) == (MT86,) * 2 and opt252(offer) is None


def test_other_machines_and_x86_unchanged(state):
    d = armed(state)
    assert bootfile_of(d.handle(packet(mac=OTHER_MAC), None))[0] == ARM_FILE
    x86 = d.handle(packet(arch=7, vendor=b"PXEClient", mac=ARM_MAC), None)
    assert bootfile_of(x86)[0] == "shimx64.efi"


def test_expired_unchanged(state):
    d = armed(state)
    d.now = lambda: NOW + 3600
    assert bootfile_of(d.handle(packet(), None))[0] == ARM_FILE


def test_proxy_and_4011(state):
    d = armed(state)
    d.guard = ProxyGuard()
    offer = d.handle(packet(), ("0.0.0.0", 68))
    assert socket.inet_ntoa(offer[16:20]) == "0.0.0.0" and bootfile_of(offer)[0] == MT86
    ack = d.handle_proxy(packet(msg_type=3, ciaddr="192.0.2.10"), ("192.0.2.10", 4011))
    assert bootfile_of(ack)[0] == MT86 and opt252(ack) is None


@pytest.fixture
def mt86_tree(tmp_path):
    d = tmp_path / "mt86site"
    d.mkdir()
    (d / "BOOTAA64.efi").write_bytes(b"MZ" + b"\0" * 3000)
    (d / "mt86.cfg").write_text("SKIPSPLASH=1\n")
    return tmp_path


def test_memtest_transfer_disarms(mt86_tree, state):
    ps.arm64_winpe_arm(state, ARM_MAC.hex(":"), "mt86", minutes=15, now=NOW)
    events = []
    tftp_for(mt86_tree, state, events)._session(FakeSock(), rrq("/mt86site/BOOTAA64.efi", blksize=1428),
                                                ("192.0.2.10", 2000))
    assert ps.arm64_winpe_armed(state, ARM_MAC.hex(":"), NOW) is None
    assert any("MemTest86" in e for e in events)


def test_support_files_and_tsize_probe_do_not_disarm(mt86_tree, state):
    ps.arm64_winpe_arm(state, ARM_MAC.hex(":"), "mt86", minutes=15, now=NOW)
    t = tftp_for(mt86_tree, state, [])
    t._session(FakeSock(), rrq("mt86site/mt86.cfg"), ("192.0.2.10", 2000))

    class Probe(FakeSock):
        def recvfrom(self, n):
            return b"\x00\x05\x00\x08tsize only\x00", ("192.0.2.10", 2000)
    t._session(Probe(), rrq("mt86site/BOOTAA64.efi", tsize=0), ("192.0.2.10", 2000))
    assert ps.arm64_winpe_armed(state, ARM_MAC.hex(":"), NOW) == "mt86"


def test_winpe_transfer_does_not_disarm_memtest(tmp_path, state):
    """开的是 MemTest86 时, 别的一次性目标的文件传完不算 (只认开着的那个)."""
    d = tmp_path / "aa64" / "winpe" / "22621"
    d.mkdir(parents=True)
    (d / "bootaa64.efi").write_bytes(b"MZ" + b"\0" * 100)
    ps.arm64_winpe_arm(state, ARM_MAC.hex(":"), "mt86", minutes=15, now=NOW)
    tftp_for(tmp_path, state, [])._session(FakeSock(), rrq("aa64/winpe/22621/bootaa64.efi"), ("192.0.2.10", 2000))
    assert ps.arm64_winpe_armed(state, ARM_MAC.hex(":"), NOW) == "mt86"


def test_cli_arm64_mt86(state, capsys):
    assert ps.main(["arm64-mt86", "--mac", "02-00-00-00-0B-01", "--state", state]) is None
    assert ps.arm64_winpe_armed(state, "02:00:00:00:0b:01", ps.time.time()) == "mt86"
    assert MT86 in capsys.readouterr().out
    ps.main(["arm64-mt86", "--off", "--state", state])
    assert ps.arm64_winpe_armed(state, "02:00:00:00:0b:01", ps.time.time()) is None


def test_cli_arm64_mt86_needs_mac(state):
    with pytest.raises(SystemExit):
        ps.main(["arm64-mt86", "--state", state])
