# cachyos-kernel-driver-debian

Build the [CachyOS kernel](https://github.com/CachyOS/linux) on Debian-based
distributions with **clang + ThinLTO + O3** (in both **BORE** and stock
**EEVDF** flavours), package it as `apt`-installable `.deb` files, and verify
/ publish matching **NVIDIA open GPU kernel modules** (`Dual MIT/GPL`) in
separate Releases with a per-kernel compatibility matrix.

This project exists because the ready-made third-party Debian CachyOS kernels
(such as various GitHub CI builds) generally use GCC with `GENERIC_CPU`. They
lack the BORE scheduler, `sched_ext`, clang LTO, and O3 optimizations, so they
are far from the upstream CachyOS desktop tuning. To keep the full feature set,
you have to build it yourself.

## Features

- **BORE & stock EEVDF flavours** — build both in parallel (`<ver>-cachyos`
  with the BORE patch from CachyOS `kernel-patches`, and
  `<ver>-cachyos-eevdf` unpatched stock EEVDF)
- **clang + ThinLTO + `-O3`** build (not a generic GCC build)
- **x86-64-v3 target** — released `.deb` packages are built with
  `CONFIG_GENERIC_CPU=y` and `CONFIG_X86_64_VERSION=3` (AVX2 + BMI2,
  Haswell/Zen1 or newer). CI overrides the committed native-CPU config so the
  runner's `-march=native` cannot leak unsupported instructions.
- `CONFIG_HZ=1000` / `PREEMPT_DYNAMIC` — low-latency desktop tuning
- ZSTD-compressed kernel modules
- Optional BBRv2 / BBRv3 congestion-control switching (see `docs/`)
- Complete headers package for DKMS and external module builds
- **Independent NVIDIA open driver workflow** — tests unmodified upstream
  [NVIDIA/open-gpu-kernel-modules](https://github.com/NVIDIA/open-gpu-kernel-modules)
  against every kernel release in this repo using each kernel's matching LLVM
  version, publishing a compatibility matrix directly in the driver Release
  description

## CI builds

All workflows are triggered manually (`workflow_dispatch`). There are no
schedules or automatic upstream polling.

### 1. Kernel packages (`build.yml`)

Run **Actions → Build CachyOS kernel debs → Run workflow**:

- `kernel_version`: CachyOS release version, e.g. `7.4.0-5`
- `scheduler`: `both` (default, runs `bore` and `eevdf` in parallel via a
  matrix), `eevdf`, or `bore`

The workflow fetches the matching CachyOS source (and BORE patch for `bore`),
installs the latest stable LLVM toolchain, builds the `.deb` packages, tags
each flavour, and publishes separate GitHub Releases:

- `<version>-cachyos` (BORE, marked `Latest`)
- `<version>-cachyos-eevdf` (stock EEVDF, `--latest=false`)

If a target tag already exists, that matrix job skips the duplicate build.

### 2. NVIDIA open kernel modules (`nvidia-open.yml`)

Run **Actions → Build and verify NVIDIA open modules → Run workflow**:

- `driver_version`: tag in `NVIDIA/open-gpu-kernel-modules` (e.g.
  `620.85.02`, `621.73.07`, or `latest`)
- `kernel_tags`: `all` (default, discovers every non-draft repo Release that
  contains a `linux-headers-*.deb`) or a comma-separated list of release tags
- `publish_mode`: `compat-and-debs` (default) or `compat-only`

For each target kernel release, CI installs its `linux-headers-*.deb`, reads
the kernel's original clang version from `include/generated/compile.h`, builds
**unmodified** upstream `NVIDIA/open-gpu-kernel-modules` with the full
matching LLVM toolchain, and publishes/updates an independent Release tagged
`nvidia-open-<driver_version>` (`--latest=false`, so it never replaces the
latest kernel Release). The full compatibility matrix is written directly into
the Release description.

## Artifacts

### Kernel Releases (`<ver>-cachyos` / `<ver>-cachyos-eevdf`)

| Package | Description |
|---|---|
| `linux-image-<krel>_*.deb` | Kernel image and modules |
| `linux-headers-<krel>_*.deb` | Headers for DKMS/external module builds |
| `linux-image-<krel>-dbg_*.deb` | Debug symbols (optional, large) |
| `linux-libc-dev_*.deb` | User-space headers |

All kernel Releases include `SHA256SUMS`.

### NVIDIA Open Releases (`nvidia-open-<driver_version>`)

| Asset | Description |
|---|---|
| `nvidia-open-modules-<krel>_<drv>-1_amd64.deb` | Prebuilt `Dual MIT/GPL` kernel modules for compatible kernels (`compat-and-debs` mode) |
| `compat-matrix.json` | Machine-readable compatibility matrix across tested kernel tags |
| `build-log-<kernel_tag>.txt` | Full build log for any incompatible kernel release |
| `SHA256SUMS` | Checksums for included `.deb` packages |

## Installation

```bash
sudo apt install ./linux-image-*-cachyos_*.deb ./linux-headers-*-cachyos_*.deb
sudo reboot
```

> **NVIDIA users:** your userspace driver stack and `firmware-nvidia-gsp` must
> match the kernel module version. Either let `nvidia-kernel-open-dkms`
> rebuild modules automatically (check the corresponding `nvidia-open-<ver>`
> Release description first for kernel compatibility), **or** install the
> matching prebuilt `nvidia-open-modules-<krel>_*.deb` (do not install both for
> the same kernel release).

## License

- **Build scripts, docs, repository tooling**: AGPL-3.0-only (see
  `LICENSE-AGPL-3.0`)
- **The kernel itself and kernel `.deb` artifacts**: GPL-2.0-only (Linux
  kernel license, see `LICENSE-GPL-2.0`)
- **NVIDIA open GPU kernel modules (`nvidia-open-*` Releases)**: Dual MIT/GPL
  (from [NVIDIA/open-gpu-kernel-modules](https://github.com/NVIDIA/open-gpu-kernel-modules);
  never includes proprietary NVIDIA userspace libraries or GSP firmware)

Because the kernel is released under GPL-2.0, **the kernel artifacts in a
Release cannot be relicensed as AGPL**. The AGPL license in this repository
covers only the original scripts and documentation. The corresponding kernel
source is available from the upstream address listed in `SOURCE.txt`.
