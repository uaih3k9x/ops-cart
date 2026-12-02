"""ARM64 诊断盘的备料 (arm64_diag_core.py): APKINDEX 依赖闭包、apkovl (收集脚本 + 开机自启)、.treeinfo / sha256 校验."""

import io
import os
import tarfile

import pytest

import arm64_diag_core as core
import pxeserver as ps

INDEX = """C:Q1x
P:alpine-base
V:3.24.4-r0
D:busybox openrc

P:busybox
V:1.37.0-r31
p:cmd:sh=1.37.0-r31 /bin/sh

P:openrc
V:0.63.2-r0
D:so:libcap.so.2 !openrc-legacy

P:libcap2
V:2.78-r0
p:so:libcap.so.2=2

P:pciutils
V:3.15.0-r0
D:pciutils-libs>=3.15 hwdata-pci

P:pciutils-libs
V:3.15.0-r0

P:hwdata-pci
V:0.408-r0

P:busybox-openrc
V:1.37.0-r31
i:busybox=1.37.0-r31 openrc

P:unrelated
V:1-r0
"""
COMMUNITY = """P:lshw
V:02.20-r1
D:so:libcap.so.2
"""


def tgz(text):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        data = text.encode()
        info = tarfile.TarInfo("APKINDEX")
        info.size = len(data)
        t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_parse_apkindex():
    pk = core.parse_apkindex(INDEX)
    assert pk[0]["P"] == "alpine-base" and pk[0]["D"] == "busybox openrc"
    assert len(pk) == 9


def test_resolve_closure_with_provides_versions_and_install_if():
    got = core.resolve([("main", core.parse_apkindex(INDEX)), ("community", core.parse_apkindex(COMMUNITY))],
                       ["alpine-base", "pciutils", "lshw"])
    assert got == [("main", "alpine-base-3.24.4-r0.apk"), ("main", "busybox-1.37.0-r31.apk"),
                   ("main", "busybox-openrc-1.37.0-r31.apk"), ("main", "hwdata-pci-0.408-r0.apk"),
                   ("main", "libcap2-2.78-r0.apk"), ("community", "lshw-02.20-r1.apk"),
                   ("main", "openrc-0.63.2-r0.apk"), ("main", "pciutils-3.15.0-r0.apk"),
                   ("main", "pciutils-libs-3.15.0-r0.apk")]


def test_resolve_picks_highest_provider_priority():
    """apk 按 k: (provider_priority) 选虚拟包的提供者; 选错了板子上 apk 会去要子集仓库里没有的包."""
    idx = core.parse_apkindex("P:alpine-conf\nV:1-r0\nD:ifupdown-any\n\n"
                              "P:busybox-ifupdown\nV:1-r0\np:ifupdown-any\nk:100\n\n"
                              "P:ifupdown-ng\nV:2-r0\np:ifupdown-any\nk:900\nD:bridge\n\n"
                              "P:bridge\nV:1-r0\n")
    assert core.resolve([("main", idx)], ["alpine-conf"]) == [
        ("main", "alpine-conf-1-r0.apk"), ("main", "bridge-1-r0.apk"), ("main", "ifupdown-ng-2-r0.apk")]


def test_resolve_missing_raises():
    with pytest.raises(KeyError):
        core.resolve([("main", core.parse_apkindex(INDEX))], ["nope"])


def test_load_index_from_tgz(tmp_path):
    p = tmp_path / "APKINDEX.tar.gz"
    p.write_bytes(tgz(INDEX))
    assert core.load_index(str(p))[0]["P"] == "alpine-base"


def test_wanted_packages_follow_menu():
    assert set(ps.ARM64_DIAG_PKGS) <= set(core.wanted())
    assert {"alpine-base", "openssl"} <= set(core.wanted())
    for tool in ("acpica", "iasl", "dmidecode", "pciutils", "usbutils", "nvme-cli", "efibootmgr", "lshw", "python3"):
        assert tool in ps.ARM64_DIAG_PKGS, tool


def test_apkovl_contents(tmp_path):
    out = core.build_apkovl(str(tmp_path / "ops-diag.apkovl.tar.gz"))
    with tarfile.open(out) as t:
        m = {i.name: i for i in t.getmembers()}
        start = t.extractfile("etc/local.d/ops-diag.start").read().decode()
        script = t.extractfile("usr/local/bin/ops-diag-collect").read()
    assert "etc/.default_boot_services" in m                     # 带 apkovl 时 initramfs 照样加默认开机服务
    assert m["etc/runlevels/default/local"].issym() and m["etc/runlevels/default/local"].linkname == "/etc/init.d/local"
    assert m["etc/local.d/ops-diag.start"].mode & 0o111 and m["usr/local/bin/ops-diag-collect"].mode & 0o111
    assert "--auto" in start and "&" in start                    # 后台跑, 不挡登录
    assert script == open(core.COLLECTOR, "rb").read()
    assert all(not n.startswith(("/", "..")) and ".." not in n.split("/") for n in m)
    assert all(i.uid == 0 and i.gid == 0 for i in m.values())


def test_apkovl_is_reproducible(tmp_path):
    a = core.build_apkovl(str(tmp_path / "a.tar.gz"))
    b = core.build_apkovl(str(tmp_path / "b.tar.gz"))
    assert open(a, "rb").read() == open(b, "rb").read()


def test_treeinfo_checksum():
    text = "[checksums]\nEFI/BOOT/grubaa64.efi = sha256:abc\nimages/install.img = sha256:def\n\n[general]\narch = aarch64\n"
    assert core.treeinfo_sha256(text, "EFI/BOOT/grubaa64.efi") == "abc"
    with pytest.raises(KeyError):
        core.treeinfo_sha256(text, "EFI/BOOT/BOOTAA64.EFI")


# ---- #127: Rocky 的 aarch64 GRUB 镜像没编进 chain, 同版本模块放 TFTP 根 EFI/BOOT/arm64-efi/ 让它自动加载

SBAT = (b"\x00sbat,1,SBAT Version,sbat,1,https://github.com/rhboot/shim/blob/main/SBAT.md\n"
        b"grub,5,Free Software Foundation,grub,2.06,https//www.gnu.org/software/grub/\n"
        b"grub.rh,2,Red Hat,grub2,2.06-134.el9,mailto:secalert@redhat.com\n"
        b"grub.rocky,2,Rocky Linux,grub2,2.06-134.el9.rocky.0.2,mail:security@rockylinux.org\n\x00")


def test_grub_rpm_version_from_sbat():
    assert core.grub_rpm_version(b"MZ" + b"\x00" * 64 + SBAT) == "2.06-134.el9.rocky.0.2"
    rh_only = SBAT.replace(b"grub.rocky", b"grub.other")
    assert core.grub_rpm_version(rh_only) == "2.06-134.el9"          # 没有 rocky 行就退回 rh 行
    with pytest.raises(ValueError):
        core.grub_rpm_version(b"MZ no sbat here")


def test_grub_modules_rpm_name_and_dir():
    assert core.grub_modules_rpm("2.06-134.el9.rocky.0.2") == "grub2-efi-aa64-modules-2.06-134.el9.rocky.0.2.noarch.rpm"
    assert core.ARM64_GRUB_MODDIR == "EFI/BOOT/arm64-efi"     # 镜像内置前缀 /EFI/BOOT, 网络启动时在 TFTP 根下


REPOMD = """<?xml version="1.0"?><repomd xmlns="http://linux.duke.edu/metadata/repo">
<data type="filelists"><location href="repodata/aaa-filelists.xml.gz"/></data>
<data type="primary"><checksum type="sha256">x</checksum><location href="repodata/bbb-primary.xml.gz"/></data>
</repomd>"""

PRIMARY = """<metadata>
<package type="rpm"><name>grub2-efi-aa64</name>
<checksum type="sha256" pkgid="YES">1111</checksum>
<location href="Packages/g/grub2-efi-aa64-2.06-134.el9.rocky.0.2.aarch64.rpm"/></package>
<package type="rpm"><name>grub2-efi-aa64-modules</name>
<checksum type="sha256" pkgid="YES">2222</checksum>
<location href="Packages/g/grub2-efi-aa64-modules-2.06-134.el9.rocky.0.2.noarch.rpm"/></package>
</metadata>"""


def test_repodata_primary_and_package_checksum():
    assert core.repomd_primary(REPOMD) == "repodata/bbb-primary.xml.gz"
    href, sha = core.primary_package(PRIMARY, "grub2-efi-aa64-modules-2.06-134.el9.rocky.0.2.noarch.rpm")
    assert href == "Packages/g/grub2-efi-aa64-modules-2.06-134.el9.rocky.0.2.noarch.rpm" and sha == "2222"
    with pytest.raises(KeyError):
        core.primary_package(PRIMARY, "grub2-efi-aa64-modules-9.99-1.noarch.rpm")


def test_extract_grub_modules_keeps_only_mod_and_lst(tmp_path):
    """bsdtar 解 rpm (libarchive 认 rpm, 也认 tar; 这里拿 tar 当替身), 只留 *.mod / *.lst."""
    import shutil
    import tarfile
    if not shutil.which("bsdtar"):
        pytest.skip("没有 bsdtar")
    src = tmp_path / "src" / "usr" / "lib" / "grub" / "arm64-efi"
    src.mkdir(parents=True)
    for n in ("chain.mod", "efinet.mod", "command.lst", "moddep.lst", "kernel.img", "gdb_grub", "config.h"):
        (src / n).write_text(n)
    (tmp_path / "src" / "usr" / "lib" / "other.mod").write_text("x")
    pkg = tmp_path / "fake.rpm"
    with tarfile.open(pkg, "w") as t:
        t.add(tmp_path / "src" / "usr", arcname="./usr")
    dest = tmp_path / "out" / "EFI" / "BOOT" / "arm64-efi"
    got = core.extract_grub_modules(str(pkg), str(dest))
    assert sorted(os.listdir(dest)) == ["chain.mod", "command.lst", "efinet.mod", "moddep.lst"] == sorted(got)
    assert (dest / "chain.mod").read_text() == "chain.mod"


def test_extract_grub_modules_refuses_package_without_chain(tmp_path):
    import shutil
    import tarfile
    if not shutil.which("bsdtar"):
        pytest.skip("没有 bsdtar")
    src = tmp_path / "usr" / "lib" / "grub" / "arm64-efi"
    src.mkdir(parents=True)
    (src / "command.lst").write_text("x")
    pkg = tmp_path / "fake.rpm"
    with tarfile.open(pkg, "w") as t:
        t.add(tmp_path / "usr", arcname="usr")
    with pytest.raises(ValueError):
        core.extract_grub_modules(str(pkg), str(tmp_path / "out"))


def test_sha256_line():
    assert core.sha256_line("9d10f9  alpine-netboot-3.24.4-aarch64.tar.gz\n") == "9d10f9"


def test_verify_sha256(tmp_path):
    p = tmp_path / "f"
    p.write_bytes(b"abc")
    core.verify_sha256(str(p), "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")
    with pytest.raises(ValueError):
        core.verify_sha256(str(p), "00")


def test_apkovl_never_writes_rtc(tmp_path):
    """关机时 hwclock 不把系统时间写回板子 RTC (同 MemTest86 的 RTCSYNC=0)."""
    out = core.build_apkovl(str(tmp_path / "o.tar.gz"))
    with tarfile.open(out) as t:
        conf = t.extractfile("etc/conf.d/hwclock").read().decode()
    assert 'clock_systohc="NO"' in conf and 'clock_systohc="YES"' not in conf


def test_tool_packages_in_repo_but_not_installed_at_boot():
    """本地盘 WinPE (docs/ARM64_WINPE.md 第 7 节) 要 sgdisk、mkfs.vfat: 进子集仓库, 手动 apk add; 开机不装 (诊断系统不写盘)."""
    assert {"sgdisk", "dosfstools"} <= set(core.wanted())
    assert not {"sgdisk", "dosfstools"} & set(ps.ARM64_DIAG_PKGS)


def test_repo_sync_downloads_only_missing(tmp_path):
    staging = tmp_path
    diag = staging / "tftp" / ps.ARM64_DIAG
    for repo, text in (("main", INDEX), ("community", COMMUNITY)):
        d = diag / "repo" / repo / "aarch64"
        d.mkdir(parents=True)
        (d / "APKINDEX.tar.gz").write_bytes(tgz(text))
    (diag / "repo/main/aarch64/busybox-1.37.0-r31.apk").write_bytes(b"have")
    got = []

    def fake_get(url, dest):
        got.append(url)
        open(dest, "wb").write(b"apk")
        return dest
    new = core.repo_sync(str(staging), ["pciutils", "lshw"], get=fake_get, log=lambda *_: None)
    names = sorted(os.path.basename(u) for u in got)
    assert names == ["hwdata-pci-0.408-r0.apk", "libcap2-2.78-r0.apk", "lshw-02.20-r1.apk",
                     "pciutils-3.15.0-r0.apk", "pciutils-libs-3.15.0-r0.apk"]
    assert all(u.startswith(core.ALPINE_MIRROR) for u in got)
    assert any("/community/aarch64/lshw-" in u for u in got)
    assert sorted(os.path.basename(p) for p in new) == names
    assert core.repo_sync(str(staging), ["pciutils", "lshw"], get=fake_get, log=lambda *_: None) == []
