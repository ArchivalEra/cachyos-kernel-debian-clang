# cachyos-kernel-driver-debian

[![Kernel CI](https://github.com/ArchivalEra/cachyos-kernel-driver-debian/actions/workflows/build.yml/badge.svg)](https://github.com/ArchivalEra/cachyos-kernel-driver-debian/actions/workflows/build.yml)
[![NVIDIA Open CI](https://github.com/ArchivalEra/cachyos-kernel-driver-debian/actions/workflows/nvidia-open.yml/badge.svg)](https://github.com/ArchivalEra/cachyos-kernel-driver-debian/actions/workflows/nvidia-open.yml)
[![Latest Release](https://img.shields.io/github/v/release/ArchivalEra/cachyos-kernel-driver-debian?label=latest%20kernel)](https://github.com/ArchivalEra/cachyos-kernel-driver-debian/releases/latest)
![ISA](https://img.shields.io/badge/ISA-x86--64--v3-blue)
![Toolchain](https://img.shields.io/badge/clang-ThinLTO%20%2B%20O3-orange)

CachyOS kernels for Debian and unmodified `NVIDIA/open-gpu-kernel-modules`, built on GitHub Actions because waiting for LLVM ThinLTO locally only stays charming once.

## Workflows

Read `.github/workflows/` for the details. Short version:

| Workflow | Trigger | Release tags | Ships |
|---|---|---|---|
| `build.yml` | `workflow_dispatch` (`kernel_version`, `scheduler`) | `<ver>-cachyos` (BORE, `Latest`), `<ver>-cachyos-eevdf` (stock EEVDF) | `linux-image`, `linux-headers`, `-dbg`, `linux-libc-dev`, `SHA256SUMS` |
| `nvidia-open.yml` | `workflow_dispatch` (`driver_version`, `kernel_tags`) | `nvidia-open-<drv>` (never `Latest`) | Kernel + userspace `.run` compat matrix in Release body, `compat-matrix.json`, `pack-nvidia-userspace.py`, failure logs (`build-log-*.txt`) |

CPU floor: **x86-64-v3** (AVX2 + BMI2, Haswell/Zen1 or newer). Older CPUs get `SIGILL` instead of a desktop.

## Install

```bash
sudo apt install ./linux-image-*.deb ./linux-headers-*.deb
sudo reboot
```

NVIDIA open modules require matching userspace libraries and `firmware-nvidia-gsp`. Check the `nvidia-open-<drv>` Release description before upgrading your kernel unless you enjoy debugging `nvidia-drm` in a TTY.

No NVIDIA binaries are shipped in Releases; grab `pack-nvidia-userspace.py` from the matching `nvidia-open-<drv>` Release if you want to repackage the official `.run` locally.

## License

- Scripts and docs: `AGPL-3.0-only` (`LICENSE-AGPL-3.0`)
- Kernel `.deb` packages: `GPL-2.0-only` (`LICENSE-GPL-2.0`)
- `nvidia-open-*` Releases: metadata, build logs, and `pack-nvidia-userspace.py` only (no NVIDIA binaries)

Upstream kernel source pointer: `SOURCE.txt`.
