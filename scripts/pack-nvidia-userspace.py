#!/usr/bin/env python3
"""Locally package proprietary NVIDIA userspace libraries and GSP firmware from the
official NVIDIA-Linux-x86_64-<version>.run installer into a Debian .deb.

Also supports --verify-only for CI compatibility checking without retaining or
publishing any proprietary binaries.

SPDX-License-Identifier: AGPL-3.0-only
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

LIB_DIR = "/usr/lib/x86_64-linux-gnu"

# Libraries owned by Debian system packages (libglvnd / ocl-icd / independent EGL platforms)
EXCLUDED_LIB_PREFIXES = (
    "libGL.so",
    "libGLX.so",
    "libGLdispatch.so",
    "libEGL.so",
    "libOpenGL.so",
    "libGLESv1_CM.so",
    "libGLESv2.so",
    "libOpenCL.so",
    "libnvidia-egl-gbm.so",
    "libnvidia-egl-wayland.so",
    "libnvidia-egl-wayland2.so",
    "libnvidia-egl-xcb.so",
    "libnvidia-egl-xlib.so",
    "libnvidia-gtk2.so",
    "libnvidia-pkcs11.so",  # keep openssl3 variant only
)

# Independent Debian packages that should NOT be replaced/conflicted
KEEP_SEPARATE_PKGS = {
    "libxnvctrl0",
    "libnvidia-egl-gbm1",
    "libnvidia-egl-wayland1",
    "libnvidia-egl-wayland21",
    "libnvidia-egl-xcb1",
    "libnvidia-egl-xlib1",
    "nvidia-vaapi-driver",
}

DEFAULT_MODPROBE_CONF = """# Managed by nvidia-userspace local package.
# Run "update-initramfs -u" after editing.
blacklist nouveau
blacklist nova-core

options nvidia NVreg_UseKernelSuspendNotifiers=1
options nvidia NVreg_TemporaryFilePath=/var/tmp
options nvidia NVreg_EnableS0ixPowerManagement=1
options nvidia NVreg_PreserveVideoMemoryAllocations=1
"""

DEFAULT_UDEV_NVIDIA = """# Create NVIDIA device nodes via nvidia-modprobe / permissions
KERNEL=="nvidia", RUN+="/usr/bin/nvidia-modprobe -c 0"
KERNEL=="nvidia_modeset", RUN+="/usr/bin/nvidia-modprobe -m"
KERNEL=="nvidia_uvm", RUN+="/usr/bin/nvidia-modprobe -u"
"""

DEFAULT_PERSISTENCED_UNIT = """[Unit]
Description=NVIDIA Persistence Daemon
Wants=syslog.target

[Service]
Type=forking
ExecStart=/usr/bin/nvidia-persistenced --user nvidia-persistenced --no-persistence-mode --verbose
ExecStopPost=/bin/rm -rf /var/run/nvidia-persistenced

[Install]
WantedBy=multi-user.target
"""

FALLBACK_PROVIDES = [
    "cuda-drivers", "egl-icd", "firmware-nvidia-gsp", "libcuda.so.1", "libcuda1",
    "libcudadebugger1", "libegl-nvidia0", "libegl-vendor", "libgles-nvidia1",
    "libgles-nvidia2", "libglx-nvidia0", "libglx-vendor", "libnvcuvid1",
    "libnvidia-allocator1", "libnvidia-api1", "libnvidia-cfg.so.1", "libnvidia-cfg1",
    "libnvidia-eglcore", "libnvidia-encode1", "libnvidia-fbc1", "libnvidia-fmdrv1",
    "libnvidia-glcore", "libnvidia-glvkspirv", "libnvidia-gpucomp", "libnvidia-imex1",
    "libnvidia-ml.so.1", "libnvidia-ml1", "libnvidia-ngx1", "libnvidia-nvvm4",
    "libnvidia-nvvm704", "libnvidia-opticalflow1", "libnvidia-pkcs11-openssl3",
    "libnvidia-present", "libnvidia-ptxjitcompiler1", "libnvidia-rtcore",
    "libnvidia-sandboxutils", "libnvidia-tileiras", "libnvidia-vksc-core", "libnvoptix1",
    "nvidia-alternative", "nvidia-cuda-mps", "nvidia-driver", "nvidia-driver-bin",
    "nvidia-driver-cuda", "nvidia-driver-libs", "nvidia-egl-common", "nvidia-egl-icd",
    "nvidia-kernel-common", "nvidia-kernel-open-dkms", "nvidia-kernel-support",
    "nvidia-libopencl1", "nvidia-modprobe", "nvidia-open", "nvidia-opencl-common",
    "nvidia-opencl-icd", "nvidia-persistenced", "nvidia-powerd", "nvidia-settings",
    "nvidia-smi", "nvidia-support", "nvidia-suspend-common", "nvidia-vdpau-driver",
    "nvidia-vulkan-common", "nvidia-vulkan-icd", "nvidia-xconfig",
    "opencl-icd", "vdpau-driver", "vulkan-icd", "xorg-driver-video",
    "xserver-xorg-video-nvidia",
]

BIN_DESTS = {
    "nvidia-bug-report.sh": ("/usr/bin/nvidia-bug-report.sh", 0o755),
    "nvidia-cuda-mps-control": ("/usr/bin/nvidia-cuda-mps-control", 0o755),
    "nvidia-cuda-mps-server": ("/usr/sbin/nvidia-cuda-mps-server", 0o755),
    "nvidia-debugdump": ("/usr/bin/nvidia-debugdump", 0o755),
    "nvidia-modprobe": ("/usr/bin/nvidia-modprobe", 0o4755),  # MUST stay setuid root
    "nvidia-networking-bug-report.py": ("/usr/bin/nvidia-networking-bug-report.py", 0o755),
    "nvidia-ngx-updater": ("/usr/bin/nvidia-ngx-updater", 0o755),
    "nvidia-pcc": ("/usr/bin/nvidia-pcc", 0o755),
    "nvidia-persistenced": ("/usr/bin/nvidia-persistenced", 0o755),
    "nvidia-powerd": ("/usr/bin/nvidia-powerd", 0o755),
    "nvidia-settings": ("/usr/bin/nvidia-settings", 0o755),
    "nvidia-smi": ("/usr/bin/nvidia-smi", 0o755),
    "nvidia-xconfig": ("/usr/bin/nvidia-xconfig", 0o755),
}

# Manifest symlink types to translate from .run into Debian multiarch layout
SYMLINK_TYPES = {
    "OPENGL_SYMLINK",
    "CUDA_SYMLINK",
    "UTILITY_LIB_SYMLINK",
    "NVCUVID_LIB_SYMLINK",
    "ENCODEAPI_LIB_SYMLINK",
    "OPTIX_LIB_SYMLINK",
    "NVIDIA_NGX_SYMLINK",
    "NVIDIA_NVVM_SYMLINK",
    "VDPAU_SYMLINK",
    "XMODULE_SYMLINK",
}

LIB_TYPES = {
    "OPENGL_LIB",
    "CUDA_LIB",
    "UTILITY_LIB",
    "NVCUVID_LIB",
    "ENCODEAPI_LIB",
    "OPTIX_LIB",
    "NVIDIA_NGX_LIB",
    "NVIDIA_NVVM_LIB",
    "VDPAU_LIB",
    "GBM_BACKEND_LIB_SYMLINK",
}


def run_url(version: str) -> str:
    return f"https://us.download.nvidia.com/XFree86/Linux-x86_64/{version}/NVIDIA-Linux-x86_64-{version}.run"


def is_excluded_lib(name: str) -> bool:
    return any(name == p or name.startswith(p + ".") for p in EXCLUDED_LIB_PREFIXES)


def copy_file(src: Path, stage: Path, dst_rel: str, mode: int | None = None) -> None:
    dst = stage / dst_rel.lstrip("/")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    if mode is not None:
        os.chmod(dst, mode)


def write_text(stage: Path, dst_rel: str, content: str, mode: int = 0o644) -> None:
    dst = stage / dst_rel.lstrip("/")
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(content, encoding="utf-8")
    os.chmod(dst, mode)


def make_link(stage: Path, target: str, dst_rel: str) -> None:
    dst = stage / dst_rel.lstrip("/")
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() or dst.is_symlink():
        dst.unlink()
    dst.symlink_to(target)


def download_run(version: str, dest: Path) -> None:
    url = run_url(version)
    print(f">>> Downloading {url} ...")
    if shutil.which("curl"):
        subprocess.check_call(["curl", "-fL", "--retry", "3", "-o", str(dest), url])
    else:
        urllib.request.urlretrieve(url, dest)


def parse_manifest(ext: Path) -> tuple[list[tuple[str, str]], list[tuple[str, str, str]], list[str]]:
    """Return (libs, symlinks, wine_files) discovered from .manifest (native x86_64 only)."""
    libs: list[tuple[str, str]] = []
    symlinks: list[tuple[str, str, str]] = []
    wine_files: list[str] = []

    manifest = (ext / ".manifest").read_text(encoding="utf-8", errors="replace").splitlines()
    for line in manifest[8:]:
        parts = line.split()
        if len(parts) < 3:
            continue
        name, _perm, ftype = parts[0], parts[1], parts[2]
        if "COMPAT32" in parts:
            continue
        if name.startswith("32/") or "/32/" in name:
            continue
        if name.startswith(("kernel/", "kernel-open/")):
            continue

        base = Path(name).name
        if ftype == "WINE_LIB":
            wine_files.append(name)
            continue

        if is_excluded_lib(base):
            continue

        if ftype in {"XMODULE_SHARED_LIB", "XMODULE_NEWSYM"}:
            libs.append((name, ftype))
            continue

        if ftype == "VDPAU_LIB" and base.endswith(".so." + base.split(".so.")[-1]):
            libs.append((name, ftype))
            continue

        if ftype in LIB_TYPES or (
            base.endswith(".so") or ".so." in base
        ) and ftype.endswith("_LIB") and ftype not in {
            "GLVND_LIB", "GLX_CLIENT_LIB", "EGL_CLIENT_LIB",
            "OPENCL_WRAPPER_LIB", "INTERNAL_UTILITY_LIB",
        }:
            libs.append((name, ftype))
            continue

        if ftype in SYMLINK_TYPES or (
            ftype.endswith("_SYMLINK")
            and ftype not in {
                "GLVND_SYMLINK", "GLX_CLIENT_SYMLINK", "EGL_CLIENT_SYMLINK",
                "OPENCL_WRAPPER_SYMLINK", "SYSTEMD_UNIT_SYMLINK",
            }
        ):
            # Target is usually the token right before MODULE:...
            target = ""
            for idx, tok in enumerate(parts):
                if tok.startswith("MODULE:") and idx > 0:
                    target = parts[idx - 1]
                    break
            if target and not target.startswith(("http", "/")):
                symlinks.append((base, target, ftype))

    return libs, symlinks, wine_files


def detect_local_nvidia_pkgs(driver_hint: str = "") -> tuple[list[str], list[str]]:
    """Detect installed NVIDIA driver packages on this host (if dpkg-query exists)."""
    if not shutil.which("dpkg-query"):
        return sorted(set(FALLBACK_PROVIDES)), sorted(set(FALLBACK_PROVIDES))

    out = subprocess.check_output(
        ["dpkg-query", "-W", "-f=${Package}\t${Version}\t${Status}\n"],
        text=True,
    )
    installed = []
    for line in out.splitlines():
        cols = line.split("\t")
        if len(cols) != 3:
            continue
        pkg, ver, status = cols
        if "install ok installed" not in status:
            continue
        if pkg in KEEP_SEPARATE_PKGS or pkg.startswith(("nvidia-open-modules-", "nvidia-userspace")):
            continue
        if pkg in {"cuda-drivers", "firmware-nvidia-gsp", "xserver-xorg-video-nvidia"} or pkg.startswith((
            "nvidia-", "libnvidia-", "libcuda", "libcudadebugger", "libnvcuvid",
            "libnvoptix", "libegl-nvidia", "libgles-nvidia", "libglx-nvidia",
        )):
            # Only replace packages belonging to the NVIDIA driver stack (matching a common 3-part driver ver)
            if re.match(r"^\d+\.\d+\.\d+", ver) and (not driver_hint or ver.startswith(driver_hint)):
                installed.append(pkg)

    if not installed:
        return sorted(set(FALLBACK_PROVIDES)), []

    provides = set(installed)
    old_ver_prefix = ""
    for pkg in installed:
        ver_out = subprocess.check_output(["dpkg-query", "-W", "-f=${Version}", pkg], text=True).strip()
        m = re.match(r"^(\d+\.\d+\.\d+)", ver_out)
        if m:
            old_ver_prefix = m.group(1)
            break

    for pkg in installed:
        pout = subprocess.check_output(["dpkg-query", "-W", "-f=${Provides}", pkg], text=True).strip()
        if pout:
            for item in pout.split(","):
                name = item.strip().split()[0]
                if name:
                    provides.add(name)

    return sorted(provides), sorted(installed)


def stage_from_extracted(
    ext: Path,
    stage: Path,
    version: str,
    preserve_local_configs: bool,
) -> dict:
    """Copy extracted files into Debian multiarch layout and return stats."""
    deb_libs_copied = 0
    symlinks_created = 0
    missing_expected: list[str] = []

    libs, symlinks, wine_files = parse_manifest(ext)

    # 1. Shared libraries discovered from manifest
    for rel_name, ftype in libs:
        src = ext / rel_name
        if not src.exists():
            continue
        base = Path(rel_name).name
        if ftype == "GBM_BACKEND_LIB_SYMLINK":
            continue  # handled explicitly below
        if base == "nvidia_drv.so":
            copy_file(src, stage, "/usr/lib/xorg/modules/drivers/nvidia_drv.so", 0o755)
        elif base.startswith("libglxserver_nvidia.so"):
            copy_file(src, stage, f"/usr/lib/xorg/modules/extensions/{base}", 0o755)
        elif base.startswith("libvdpau_nvidia.so"):
            copy_file(src, stage, f"{LIB_DIR}/vdpau/{base}", 0o755)
        else:
            copy_file(src, stage, f"{LIB_DIR}/{base}", 0o755)
        deb_libs_copied += 1

    # Ensure primary versioned libs present via fallback glob if manifest format shifts
    for p in sorted(ext.glob(f"*.so.{version}")):
        base = p.name
        if is_excluded_lib(base):
            continue
        if base.startswith("libglxserver_nvidia.so"):
            dst = f"/usr/lib/xorg/modules/extensions/{base}"
        elif base.startswith("libvdpau_nvidia.so"):
            dst = f"{LIB_DIR}/vdpau/{base}"
        else:
            dst = f"{LIB_DIR}/{base}"
        if not (stage / dst.lstrip("/")).exists():
            copy_file(p, stage, dst, 0o755)
            deb_libs_copied += 1

    # 2. Create soname and dev symlinks for every versioned library staged
    for base, target, ftype in symlinks:
        if is_excluded_lib(base) or is_excluded_lib(Path(target).name):
            continue
        if base == "libGLX_indirect.so.0":
            continue  # Debian manages indirect GLX via GLVND
        if base.startswith("libglxserver_nvidia.so"):
            dst = f"/usr/lib/xorg/modules/extensions/{base}"
            tgt = Path(target).name
        elif base.startswith("libvdpau_nvidia.so"):
            dst = f"{LIB_DIR}/vdpau/{base}"
            tgt = Path(target).name
        elif base == "nvidia-drm_gbm.so":
            dst = f"{LIB_DIR}/gbm/nvidia-drm_gbm.so"
            tgt = f"../libnvidia-allocator.so.{version}"
        else:
            dst = f"{LIB_DIR}/{base}"
            tgt = Path(target).name
        # Skip symlinks whose immediate target is neither already staged nor another symlink we're about to make
        target_path = (stage / dst.lstrip("/")).parent / tgt
        if target_path.exists() or target_path.is_symlink():
            make_link(stage, tgt, dst)
            symlinks_created += 1

    # Explicitly guarantee critical Debian symlinks exist
    explicit_links = [
        (f"libEGL_nvidia.so.{version}", f"{LIB_DIR}/libEGL_nvidia.so.0"),
        (f"libGLESv1_CM_nvidia.so.{version}", f"{LIB_DIR}/libGLESv1_CM_nvidia.so.1"),
        (f"libGLESv2_nvidia.so.{version}", f"{LIB_DIR}/libGLESv2_nvidia.so.2"),
        (f"libGLX_nvidia.so.{version}", f"{LIB_DIR}/libGLX_nvidia.so.0"),
        (f"libcuda.so.{version}", f"{LIB_DIR}/libcuda.so.1"),
        ("libcuda.so.1", f"{LIB_DIR}/libcuda.so"),
        (f"libnvidia-allocator.so.{version}", f"{LIB_DIR}/libnvidia-allocator.so.1"),
        (f"../libnvidia-allocator.so.{version}", f"{LIB_DIR}/gbm/nvidia-drm_gbm.so"),
        (f"libnvidia-encode.so.{version}", f"{LIB_DIR}/libnvidia-encode.so.1"),
        ("libnvidia-encode.so.1", f"{LIB_DIR}/libnvidia-encode.so"),
        (f"libnvcuvid.so.{version}", f"{LIB_DIR}/libnvcuvid.so.1"),
        ("libnvcuvid.so.1", f"{LIB_DIR}/libnvcuvid.so"),
        (f"libnvidia-opencl.so.{version}", f"{LIB_DIR}/libnvidia-opencl.so.1"),
        (f"libnvidia-ml.so.{version}", f"{LIB_DIR}/libnvidia-ml.so.1"),
        (f"libvdpau_nvidia.so.{version}", f"{LIB_DIR}/vdpau/libvdpau_nvidia.so.1"),
        (f"libglxserver_nvidia.so.{version}", "/usr/lib/xorg/modules/extensions/libglxserver_nvidia.so"),
    ]
    for tgt, dst in explicit_links:
        tpath = (stage / dst.lstrip("/")).parent / tgt
        dpath = stage / dst.lstrip("/")
        if (tpath.exists() or tpath.is_symlink()) and not (dpath.exists() or dpath.is_symlink()):
            make_link(stage, tgt, dst)
            symlinks_created += 1

    # 3. Wine / NGX DLLs
    for rel_name in wine_files:
        src = ext / rel_name
        if not src.exists():
            continue
        base = Path(rel_name).name
        if base == "nvngx_dlssd.dll":
            copy_file(src, stage, f"{LIB_DIR}/nvidia/wine/ngx-builtins/{base}", 0o755)
        else:
            copy_file(src, stage, f"{LIB_DIR}/nvidia/wine/{base}", 0o755)

    # 4. Binaries
    bins_staged = 0
    for src_name, (dst_rel, mode) in BIN_DESTS.items():
        src = ext / src_name
        if src.exists():
            copy_file(src, stage, dst_rel, mode)
            bins_staged += 1
        elif src_name in {"nvidia-smi", "nvidia-modprobe", "nvidia-persistenced"}:
            missing_expected.append(src_name)

    # 5. Firmware (GSP & ucodes)
    fw_files = sorted((ext / "firmware").glob("*.bin")) if (ext / "firmware").is_dir() else []
    for fw in fw_files:
        copy_file(fw, stage, f"/lib/firmware/nvidia/{version}/{fw.name}", 0o644)
    if not fw_files:
        missing_expected.append("firmware/*.bin")

    # 6. ICD / Vulkan / EGL / OpenCL / DBus / Application data
    static_map = [
        ("nvidia_icd.json", "/usr/share/vulkan/icd.d/nvidia_icd.json"),
        ("nvidia_layers.json", "/usr/share/vulkan/implicit_layer.d/nvidia_layers.json"),
        ("10_nvidia.json", "/usr/share/glvnd/egl_vendor.d/10_nvidia.json"),
        ("nvidia.icd", "/etc/OpenCL/vendors/nvidia.icd"),
        ("nvidia-dbus.conf", "/usr/share/dbus-1/system.d/nvidia-dbus.conf"),
        ("nvoptix.bin", "/usr/share/nvidia/nvoptix.bin"),
        ("sandboxutils-filelist.json", "/usr/share/nvidia/files.d/sandboxutils-filelist.json"),
        (f"nvidia-application-profiles-{version}-key-documentation", f"/usr/share/nvidia/nvidia-application-profiles-{version}-key-documentation"),
        (f"nvidia-application-profiles-{version}-rc", f"/usr/share/nvidia/nvidia-application-profiles-{version}-rc"),
        ("dlsnetparams.csv", "/usr/share/nvidia/nvidia-powerd/dlsnetparams.csv"),
        ("nvidia-settings.desktop", "/usr/share/applications/nvidia-settings.desktop"),
        ("nvidia-settings.png", "/usr/share/icons/hicolor/128x128/apps/nvidia-settings.png"),
    ]
    for src_name, dst_rel in static_map:
        src = ext / src_name
        if src.exists():
            copy_file(src, stage, dst_rel, 0o644)
        elif preserve_local_configs and Path(dst_rel).is_file():
            copy_file(Path(dst_rel), stage, dst_rel, 0o644)

    # 7. modprobe.d / udev / systemd units
    if preserve_local_configs and Path("/etc/modprobe.d/nvidia.conf").is_file():
        copy_file(Path("/etc/modprobe.d/nvidia.conf"), stage, "/etc/modprobe.d/nvidia.conf", 0o644)
    else:
        write_text(stage, "/etc/modprobe.d/nvidia.conf", DEFAULT_MODPROBE_CONF, 0o644)

    if preserve_local_configs and Path("/usr/lib/udev/rules.d/60-nvidia.rules").is_file():
        for rule in ("60-nvidia.rules", "60-nvidia-persistenced.rules", "60-nvidia-powerd.rules"):
            if Path(f"/usr/lib/udev/rules.d/{rule}").is_file():
                copy_file(Path(f"/usr/lib/udev/rules.d/{rule}"), stage, f"/usr/lib/udev/rules.d/{rule}", 0o644)
    else:
        write_text(stage, "/usr/lib/udev/rules.d/60-nvidia.rules", DEFAULT_UDEV_NVIDIA, 0o644)

    if preserve_local_configs and Path("/usr/lib/systemd/system/nvidia-persistenced.service").is_file():
        copy_file(Path("/usr/lib/systemd/system/nvidia-persistenced.service"), stage, "/usr/lib/systemd/system/nvidia-persistenced.service", 0o644)
    else:
        write_text(stage, "/usr/lib/systemd/system/nvidia-persistenced.service", DEFAULT_PERSISTENCED_UNIT, 0o644)

    if preserve_local_configs and Path("/usr/lib/systemd/system/nvidia-powerd.service").is_file():
        copy_file(Path("/usr/lib/systemd/system/nvidia-powerd.service"), stage, "/usr/lib/systemd/system/nvidia-powerd.service", 0o644)
    elif (ext / "systemd/system/nvidia-powerd.service").is_file():
        copy_file(ext / "systemd/system/nvidia-powerd.service", stage, "/usr/lib/systemd/system/nvidia-powerd.service", 0o644)

    for unit in (
        "systemd-hibernate.service.d",
        "systemd-hybrid-sleep.service.d",
        "systemd-suspend.service.d",
        "systemd-suspend-then-hibernate.service.d",
    ):
        local_dropin = Path(f"/usr/lib/systemd/system/{unit}/nvidia-suspend-nofreeze.conf")
        if preserve_local_configs and local_dropin.is_file():
            copy_file(local_dropin, stage, f"/usr/lib/systemd/system/{unit}/nvidia-suspend-nofreeze.conf", 0o644)

    if preserve_local_configs and Path("/etc/xdg/autostart/nvidia-settings-autostart.desktop").is_file():
        copy_file(Path("/etc/xdg/autostart/nvidia-settings-autostart.desktop"), stage, "/etc/xdg/autostart/nvidia-settings-autostart.desktop", 0o644)

    # Verify critical files exist
    for req in (
        "/usr/bin/nvidia-smi",
        "/usr/bin/nvidia-modprobe",
        "/usr/lib/xorg/modules/drivers/nvidia_drv.so",
        f"/usr/lib/xorg/modules/extensions/libglxserver_nvidia.so.{version}",
        f"{LIB_DIR}/libGLX_nvidia.so.{version}",
        f"{LIB_DIR}/libEGL_nvidia.so.{version}",
        f"{LIB_DIR}/libcuda.so.{version}",
        "/usr/share/vulkan/icd.d/nvidia_icd.json",
        "/usr/share/glvnd/egl_vendor.d/10_nvidia.json",
        "/etc/OpenCL/vendors/nvidia.icd",
        "/etc/modprobe.d/nvidia.conf",
    ):
        if not (stage / req.lstrip("/")).exists():
            missing_expected.append(req)

    # Check symlink integrity in staged tree
    broken_links = []
    for p in sorted(stage.rglob("*")):
        if p.is_symlink():
            if not (p.parent / p.readlink()).exists():
                broken_links.append(f"/{p.relative_to(stage)} -> {p.readlink()}")

    # Check nvidia-modprobe setuid bit
    modprobe_path = stage / "usr/bin/nvidia-modprobe"
    modprobe_mode = oct(modprobe_path.stat().st_mode & 0o7777) if modprobe_path.exists() else "missing"

    return {
        "libs_count": deb_libs_copied,
        "symlinks_count": symlinks_created,
        "bins_count": bins_staged,
        "firmware_files": [f.name for f in fw_files],
        "missing_expected": sorted(set(missing_expected)),
        "broken_symlinks": broken_links,
        "modprobe_mode": modprobe_mode,
    }


def write_debian_metadata(
    stage: Path,
    version: str,
    replace_pkgs: list[str],
    provides_names: list[str],
    require_module_dep: bool,
) -> None:
    deb_ver = f"{version}-1"
    debian_dir = stage / "DEBIAN"
    debian_dir.mkdir(parents=True, exist_ok=True)

    # Normalize version-suffixed virtual package names to target driver version
    norm_provides = set()
    for name in provides_names:
        norm_provides.add(re.sub(r"-\d+\.\d+\.\d+$", f"-{version}", name))
    provides_list = [f"{name} (= {deb_ver})" for name in sorted(norm_provides)]

    deps = ["libglvnd0 | libgl1", "ocl-icd-libopencl1", "libvulkan1"]
    if require_module_dep:
        deps.insert(0, f"nvidia-open-modules-{version}")

    recommends = [
        "libxnvctrl0",
        "libnvidia-egl-gbm1",
        "libnvidia-egl-wayland21",
        "libnvidia-egl-xcb1",
        "libnvidia-egl-xlib1",
    ]

    installed_kb = subprocess.check_output(["du", "-sk", str(stage)], text=True).split()[0]
    lines = [
        "Package: nvidia-userspace",
        f"Version: {deb_ver}",
        "Section: non-free/x11",
        "Priority: optional",
        "Architecture: amd64",
        f"Installed-Size: {installed_kb}",
        f"Depends: {', '.join(deps)}",
        f"Recommends: {', '.join(recommends)}",
        f"Provides: {', '.join(provides_list)}",
    ]
    if replace_pkgs:
        lines.append(f"Conflicts: {', '.join(replace_pkgs)}")
        lines.append(f"Replaces: {', '.join(replace_pkgs)}")
    lines.extend([
        "Maintainer: local-build <root@localhost>",
        "Homepage: https://www.nvidia.com/",
        f"Description: Local NVIDIA proprietary userspace & GSP firmware ({version})",
        f" Locally packaged from official NVIDIA-Linux-x86_64-{version}.run.",
        f" Contains NO kernel modules; pair with nvidia-open-modules-*_{deb_ver}_amd64.deb.",
        " DO NOT redistribute publicly.",
    ])
    (debian_dir / "control").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (debian_dir / "conffiles").write_text("/etc/modprobe.d/nvidia.conf\n", encoding="utf-8")

    postinst = """#!/bin/sh
set -e
if [ "$1" = "configure" ]; then
  ldconfig
  if [ -f /usr/bin/nvidia-modprobe ]; then
    chown root:root /usr/bin/nvidia-modprobe
    chmod 4755 /usr/bin/nvidia-modprobe
  fi
  if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
    systemctl daemon-reload || true
  fi
  if command -v update-initramfs >/dev/null 2>&1; then
    update-initramfs -u -k all || true
  fi
fi
exit 0
"""
    postrm = """#!/bin/sh
set -e
ldconfig || true
if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
  systemctl daemon-reload || true
fi
exit 0
"""
    write_text(stage, "/DEBIAN/postinst", postinst, 0o755)
    write_text(stage, "/DEBIAN/postrm", postrm, 0o755)


def check_ldd_core(stage: Path, version: str) -> dict[str, list[str]]:
    """Run ldd on core non-GUI binaries/libs; return missing library names if any."""
    env = os.environ.copy()
    env["LD_LIBRARY_PATH"] = str(stage / LIB_DIR.lstrip("/"))
    targets = [
        stage / "usr/bin/nvidia-smi",
        stage / "usr/bin/nvidia-persistenced",
        stage / f"{LIB_DIR.lstrip('/')}/libcuda.so.{version}",
        stage / f"{LIB_DIR.lstrip('/')}/libGLX_nvidia.so.{version}",
        stage / f"{LIB_DIR.lstrip('/')}/libEGL_nvidia.so.{version}",
        stage / f"{LIB_DIR.lstrip('/')}/libnvidia-encode.so.{version}",
    ]
    missing: dict[str, list[str]] = {}
    if not shutil.which("ldd"):
        return missing
    for t in targets:
        if not t.exists():
            continue
        p = subprocess.run(["ldd", str(t)], env=env, text=True, capture_output=True)
        for line in p.stdout.splitlines():
            if "not found" in line:
                lib = line.strip().split()[0]
                missing.setdefault(t.name, []).append(lib)
    return missing


def main() -> int:
    ap = argparse.ArgumentParser(description="Package or verify NVIDIA .run userspace files for Debian.")
    ap.add_argument("version", help="NVIDIA driver version, e.g. 620.85.02")
    ap.add_argument("--run", dest="run_path", default="", help="Use an existing local .run file instead of downloading")
    ap.add_argument("--out-dir", default=".", help="Output directory for the built .deb (default: .)")
    ap.add_argument("--verify-only", action="store_true", help="Verify .run packaging layout and discard all proprietary files")
    ap.add_argument("--out-json", default="", help="Write structured check result JSON to this path")
    ap.add_argument("--no-auto-replace", action="store_true", help="Use fallback Provides list instead of inspecting local dpkg")
    ap.add_argument("--no-preserve-local-configs", action="store_true", help="Always emit built-in modprobe/udev/systemd configs")
    ap.add_argument("--require-module-dep", action="store_true", help="Add nvidia-open-modules-<ver> to Depends")
    args = ap.parse_args()

    version = args.version.strip()
    start = time.time()
    result = {
        "driver_version": version,
        "status": "fail",
        "check_ok": False,
        "libs_count": 0,
        "symlinks_count": 0,
        "bins_count": 0,
        "firmware_files": [],
        "modprobe_mode": "unknown",
        "broken_symlinks": [],
        "missing_expected": [],
        "ldd_missing": {},
        "duration_s": 0,
        "error_summary": "",
    }

    with tempfile.TemporaryDirectory(prefix="nvidia-userspace-") as td:
        work = Path(td)
        if args.run_path:
            run_file = Path(args.run_path).resolve()
            if not run_file.is_file():
                result["error_summary"] = f".run file not found: {run_file}"
                if args.out_json:
                    Path(args.out_json).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
                print(f"ERROR: {result['error_summary']}", file=sys.stderr)
                return 1
        else:
            run_file = work / f"NVIDIA-Linux-x86_64-{version}.run"
            try:
                download_run(version, run_file)
            except Exception as exc:
                result["error_summary"] = f"download failed: {exc}"
                result["duration_s"] = int(time.time() - start)
                if args.out_json:
                    Path(args.out_json).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
                print(f"ERROR: {result['error_summary']}", file=sys.stderr)
                return 1

        os.chmod(run_file, 0o755)
        print(">>> Running installer --check ...")
        chk = subprocess.run([str(run_file), "--check"], text=True, capture_output=True)
        if chk.returncode != 0:
            result["error_summary"] = f"--check failed: {(chk.stderr or chk.stdout).strip()[:200]}"
            result["duration_s"] = int(time.time() - start)
            if args.out_json:
                Path(args.out_json).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
            print(f"ERROR: {result['error_summary']}", file=sys.stderr)
            return 1
        result["check_ok"] = True

        ext = work / "extracted"
        print(">>> Extracting .run ...")
        subprocess.check_call([str(run_file), "--extract-only", "--target", str(ext)])

        if not (ext / ".manifest").is_file():
            result["error_summary"] = ".manifest missing from extracted archive"
            result["duration_s"] = int(time.time() - start)
            if args.out_json:
                Path(args.out_json).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
            return 1

        stage = work / "stage"
        preserve_local = not args.verify_only and not args.no_preserve_local_configs
        stats = stage_from_extracted(ext, stage, version, preserve_local_configs=preserve_local)
        result.update(stats)
        result["ldd_missing"] = check_ldd_core(stage, version)

        ok = (
            result["check_ok"]
            and not result["missing_expected"]
            and not result["broken_symlinks"]
            and result["modprobe_mode"] == "0o4755"
        )
        if not ok:
            errs = []
            if result["missing_expected"]:
                errs.append(f"missing: {', '.join(result['missing_expected'][:5])}")
            if result["broken_symlinks"]:
                errs.append(f"broken symlinks: {len(result['broken_symlinks'])}")
            if result["modprobe_mode"] != "0o4755":
                errs.append(f"nvidia-modprobe mode={result['modprobe_mode']}")
            result["error_summary"] = "; ".join(errs)
        else:
            result["status"] = "pass"

        if not args.verify_only:
            if not ok:
                result["duration_s"] = int(time.time() - start)
                if args.out_json:
                    Path(args.out_json).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
                print(f"ERROR: staging validation failed: {result['error_summary']}", file=sys.stderr)
                return 1

            if args.no_auto_replace:
                provides_names = sorted(set(FALLBACK_PROVIDES))
                replace_pkgs: list[str] = []
            else:
                provides_names, replace_pkgs = detect_local_nvidia_pkgs()

            write_debian_metadata(
                stage,
                version,
                replace_pkgs=replace_pkgs,
                provides_names=provides_names,
                require_module_dep=args.require_module_dep,
            )
            out_dir = Path(args.out_dir)
            out_dir.mkdir(parents=True, exist_ok=True)
            out_deb = out_dir / f"nvidia-userspace_{version}-1_amd64.deb"
            print(f">>> Building {out_deb} ...")
            subprocess.check_call(
                ["dpkg-deb", "--root-owner-group", "-Zgzip", "-z1", "--build", str(stage), str(out_deb)]
            )
            result["package"] = str(out_deb)
            print(f">>> Built {out_deb} ({out_deb.stat().st_size / (1024 * 1024):.1f} MiB)")
            print(f">>> Replaced local packages: {len(replace_pkgs)}")
            print(">>> DO NOT redistribute this .deb publicly.")

        result["duration_s"] = int(time.time() - start)
        if args.out_json:
            Path(args.out_json).parent.mkdir(parents=True, exist_ok=True)
            Path(args.out_json).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")

        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
