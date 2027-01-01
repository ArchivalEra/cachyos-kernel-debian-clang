#!/bin/bash
#
# CI build of a requested CachyOS kernel release into Debian .deb packages.
# Downloads the matching CachyOS source tarball, optionally applies the BORE
# scheduler patch, then builds with the clang/LLVM toolchain on PATH (CI
# installs the latest LLVM release).
# SPDX-License-Identifier: AGPL-3.0-only
#
# Usage:
#   build-kernel-ci.sh <version>
#   build-kernel-ci.sh 7.3.6-1
#
# Environment:
#   CI_WORKSPACE  working directory (default: ./ci-build)
#   JOBS          parallel make jobs (default: nproc)
#   MAKE_ARGS     extra arguments passed to make (default: empty)
#   SCHEDULER     scheduler flavour: bore or eevdf (default: bore)
#                 eevdf leaves the CachyOS tree's stock scheduler untouched,
#                 i.e. no BORE patch and CONFIG_SCHED_BORE disabled
#   CPU_LEVEL     x86-64 compiler ISA level for redistributable CI packages
#                 (default: 3)
#
# LLVM=1 is exported so the toolchain selection survives every recursive make
# invoked by dpkg-buildpackage / debian/rules.
#
set -euo pipefail

VER="${1:?usage: build-kernel-ci.sh <major.minor.patch-tagrel>}"
VER="${VER#cachyos-}"

TAGREL="${VER##*-}"
KVER="${VER%-*}"
MAJORMINOR="${KVER%.*}"

REPO="$(cd "$(dirname "$0")/.." && pwd)"
WORK="${CI_WORKSPACE:-"${REPO}/ci-build"}"
SRC="${WORK}/src"
JOBS="${JOBS:-$(nproc)}"
MAKE_ARGS="${MAKE_ARGS:-}"
CPU_LEVEL="${CPU_LEVEL:-3}"
SCHEDULER="${SCHEDULER:-bore}"
export LLVM="${LLVM:-1}"

case "${SCHEDULER}" in
  bore|eevdf) ;;
  *) echo "ERROR: SCHEDULER must be 'bore' or 'eevdf', got '${SCHEDULER}'" >&2; exit 1 ;;
esac

mkdir -p "${SRC}"
cd "${SRC}"

SRCNAME="cachyos-${KVER}-${TAGREL}"

echo ">>> Fetching ${SRCNAME} source..."
if [ ! -d "${SRCNAME}" ]; then
  [ -f "${SRCNAME}.tar.gz" ] || \
    curl -fL --retry 3 -o "${SRCNAME}.tar.gz" \
      "https://github.com/CachyOS/linux/releases/download/cachyos-${KVER}-${TAGREL}/cachyos-${KVER}-${TAGREL}.tar.gz"
  tar xzf "${SRCNAME}.tar.gz"
fi

cd "${SRCNAME}"

# The CachyOS tree ships EEVDF unpatched; BORE lives in kernel-patches and is
# gated behind CONFIG_SCHED_BORE. So "eevdf" simply means: do not patch.
if [ "${SCHEDULER}" = "bore" ]; then
  echo ">>> Applying BORE scheduler patch..."
  if [ ! -f kernel/sched/bore.c ]; then
    curl -fL --retry 3 -o "${SRC}/bore.patch" \
      "https://raw.githubusercontent.com/cachyos/kernel-patches/master/${MAJORMINOR}/sched/0001-bore-cachy.patch"
    patch -p1 < "${SRC}/bore.patch"
  fi
  find . -name '*.orig' -delete
else
  # A previously extracted tree may still be patched from an earlier BORE run;
  # unpatched source, not a disabled config, is what makes this stock EEVDF.
  echo ">>> Keeping stock EEVDF scheduler (no BORE patch)..."
  if [ -f kernel/sched/bore.c ]; then
    echo ">>> Reverting BORE patch left over from an earlier build..."
    curl -fL --retry 3 -o "${SRC}/bore.patch" \
      "https://raw.githubusercontent.com/cachyos/kernel-patches/master/${MAJORMINOR}/sched/0001-bore-cachy.patch"
    patch -p1 -R < "${SRC}/bore.patch"
    find . -name '*.orig' -delete
  fi
  if [ -f kernel/sched/bore.c ]; then
    echo "ERROR: kernel/sched/bore.c is still present; source is not stock EEVDF" >&2
    exit 1
  fi
fi

# The scheduler is part of the package identity: an EEVDF build must not
# overwrite (or be mistaken for) a BORE build of the same kernel version.
if [ "${SCHEDULER}" = "eevdf" ]; then
  PKGNAME_SUFFIX="-cachyos-eevdf"
else
  PKGNAME_SUFFIX="-cachyos"
fi

echo ">>> Setting version..."
echo "-${TAGREL}"       > localversion.10-pkgrel
echo "${PKGNAME_SUFFIX}" > localversion.20-pkgname

echo ">>> Installing config..."
CFG="${REPO}/config/config-${KVER}-${TAGREL}-cachyos"
if [ ! -f "${CFG}" ]; then
  echo ">>> No exact config for ${KVER}-${TAGREL}; using newest committed config"
  CFG="$(ls "${REPO}"/config/config-* | sort -V | tail -1)"
fi
echo ">>> Using config: ${CFG}"
cp "${CFG}" .config

# CI runners have an unpredictable CPU. Never use -march=native for packages
# that will be installed on other machines; target a documented ISA level.
echo ">>> Overriding CPU target to x86-64-v${CPU_LEVEL}..."
[ -x scripts/config ] || { echo "ERROR: scripts/config missing from kernel source" >&2; exit 1; }
scripts/config --disable X86_NATIVE_CPU \
               --enable GENERIC_CPU \
               --set-val X86_64_VERSION "${CPU_LEVEL}"

# Kconfig probes the compiler, so LLVM must be visible here too: without it
# the clang-only LTO choices are dropped during olddefconfig.
make ${MAKE_ARGS} olddefconfig

# Fail early if the effective config lost any of the defining features.
for sym in CC_IS_CLANG LTO_CLANG_THIN GENERIC_CPU \
           X86_64_VERSION CC_OPTIMIZE_FOR_PERFORMANCE_O3; do
  grep -q "^CONFIG_${sym}=" .config || {
    echo "ERROR: CONFIG_${sym} is not enabled in the effective config" >&2
    exit 1
  }
done

# The committed configs carry CONFIG_SCHED_BORE=y, which only exists once the
# patch is applied. Verify the effective config matches the requested scheduler.
if [ "${SCHEDULER}" = "bore" ]; then
  grep -q '^CONFIG_SCHED_BORE=y' .config || {
    echo "ERROR: CONFIG_SCHED_BORE is not enabled in the effective config" >&2
    exit 1
  }
else
  if grep -q '^CONFIG_SCHED_BORE' .config; then
    echo "ERROR: CONFIG_SCHED_BORE survived in an EEVDF build's config" >&2
    exit 1
  fi
fi

grep -q '^# CONFIG_X86_NATIVE_CPU is not set' .config || {
  echo "ERROR: CONFIG_X86_NATIVE_CPU is still enabled" >&2
  exit 1
}
echo ">>> Effective config: clang + ThinLTO + O3 + ${SCHEDULER} + x86-64-v${CPU_LEVEL}"

# The release tag and the source tarball must agree on the base kernel version.
ACTUAL_KVER="$(make ${MAKE_ARGS} -s kernelversion | tail -n 1)"
if [ "${ACTUAL_KVER}" != "${KVER}" ]; then
  echo "ERROR: source base version ${ACTUAL_KVER} does not match requested ${KVER}" >&2
  exit 1
fi
echo ">>> Source base version: ${ACTUAL_KVER}"
echo ">>> Kernel release will be: $(make ${MAKE_ARGS} -s kernelrelease | tail -n 1)"

CLANG_DESC="$(clang --version | sed -n '1p')"
echo ">>> Building debs with ${JOBS} jobs (LLVM: ${CLANG_DESC})..."
# NOTE: scripts/Makefile.package hardcodes `-j1` in the dpkg-buildpackage
# invocation. DPKG_FLAGS is appended after it, and dpkg-buildpackage honors the
# last -j, so this overrides serial builds with full parallelism.
export DEB_BUILD_OPTIONS="parallel=${JOBS}"
make ${MAKE_ARGS} DPKG_FLAGS="-j${JOBS} --no-check-builddeps" bindeb-pkg

echo ">>> Done. Packages in ${SRC}/"
ls -lh "${SRC}"/*.deb
