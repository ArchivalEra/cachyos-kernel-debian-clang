#!/bin/bash
#
# Build and verify NVIDIA open-gpu-kernel-modules against a kernel headers
# package released in this repository.
# SPDX-License-Identifier: AGPL-3.0-only
#
# Usage:
#   build-nvidia-open-ci.sh <driver_version> <kernel_tag> <headers_deb> <out_dir> [publish_mode]
#
# Arguments:
#   driver_version  tag in NVIDIA/open-gpu-kernel-modules, e.g. 620.73.04
#   kernel_tag      release tag in this repo, e.g. 7.4.0-5-cachyos
#   headers_deb     path to linux-headers-*.deb
#   out_dir         directory where compat JSON, optional .deb, and logs go
#   publish_mode    compat-and-debs (default) or compat-only
#
# Never applies custom compatibility patches: this measures unmodified upstream
# compatibility with the repository's kernel releases.
#
set -euo pipefail

DRIVER_VER="${1:?usage: build-nvidia-open-ci.sh <driver_version> <kernel_tag> <headers_deb> <out_dir> [publish_mode]}"
KERNEL_TAG="${2:?missing kernel_tag}"
HEADERS_DEB="${3:?missing headers_deb}"
OUT_DIR="${4:?missing out_dir}"
PUBLISH_MODE="${5:-compat-and-debs}"

case "${PUBLISH_MODE}" in
  compat-and-debs|compat-only) ;;
  *) echo "ERROR: publish_mode must be compat-and-debs or compat-only, got '${PUBLISH_MODE}'" >&2; exit 1 ;;
esac

mkdir -p "${OUT_DIR}"
WORK="${CI_NVIDIA_WORK:-$(mktemp -d)}"
trap 'rm -rf "${WORK}"' EXIT

echo ">>> Installing kernel headers from ${HEADERS_DEB}..."
KREL="$(dpkg-deb -c "${HEADERS_DEB}" | awk 'match($0, /\.\/lib\/modules\/[^\/]+\/build([[:space:]]|$)/) { s = substr($0, RSTART + 14, RLENGTH - 14); sub(/\/build.*$/, "", s); if (!found) { print s; found=1 } }')"
if [ -z "${KREL}" ]; then
  echo "ERROR: could not determine kernel release from ${HEADERS_DEB}" >&2
  exit 1
fi
echo ">>> Kernel release: ${KREL}"

sudo dpkg -i "${HEADERS_DEB}"
KBUILD="/lib/modules/${KREL}/build"
[ -d "${KBUILD}" ] || { echo "ERROR: ${KBUILD} missing after installing headers" >&2; exit 1; }

# Detect the clang version that originally built this kernel release.
KERNEL_LLVM_VER=""
if [ -f "${KBUILD}/include/generated/compile.h" ]; then
  KERNEL_LLVM_VER="$(sed -n 's/.*clang version \([0-9][0-9.]*\).*/\1/p' "${KBUILD}/include/generated/compile.h" | sed -n '1p')"
fi
echo ">>> Kernel built with LLVM: ${KERNEL_LLVM_VER:-unknown}"

# Install matching LLVM release when available; otherwise fall back to latest stable.
USE_LLVM_VER=""
LLVM_MATCH="fallback"
if [ -n "${KERNEL_LLVM_VER}" ]; then
  LLVM_URL="https://github.com/llvm/llvm-project/releases/download/llvmorg-${KERNEL_LLVM_VER}/LLVM-${KERNEL_LLVM_VER}-Linux-X64.tar.xz"
  if curl -fsI -L "${LLVM_URL}" >/dev/null 2>&1; then
    USE_LLVM_VER="${KERNEL_LLVM_VER}"
    LLVM_MATCH="exact"
  fi
fi

if [ -z "${USE_LLVM_VER}" ]; then
  LATEST_TAG="$(curl -fsSL --retry 3 https://api.github.com/repos/llvm/llvm-project/releases/latest | jq -r '.tag_name')"
  USE_LLVM_VER="${LATEST_TAG#llvmorg-}"
  LLVM_URL="https://github.com/llvm/llvm-project/releases/download/${LATEST_TAG}/LLVM-${USE_LLVM_VER}-Linux-X64.tar.xz"
fi

echo ">>> Installing LLVM ${USE_LLVM_VER} (${LLVM_MATCH})..."
mkdir -p "${WORK}/llvm"
curl -fL --retry 3 -o "${WORK}/llvm.tar.xz" "${LLVM_URL}"
tar -xJf "${WORK}/llvm.tar.xz" -C "${WORK}/llvm" --strip-components=1
export PATH="${WORK}/llvm/bin:${PATH}"
export LLVM=1
export CC=clang
export CXX=clang++
export LD=ld.lld
export AR=llvm-ar
export NM=llvm-nm
export OBJCOPY=llvm-objcopy
export OBJDUMP=llvm-objdump
export READELF=llvm-readelf
export STRIP=llvm-strip
export HOSTCC=clang
export HOSTCXX=clang++

clang --version | sed -n '1p'
ld.lld --version | sed -n '1p'

echo ">>> Fetching NVIDIA open-gpu-kernel-modules ${DRIVER_VER}..."
SRC_TAR="${WORK}/nvidia-open-${DRIVER_VER}.tar.gz"
curl -fL --retry 3 -o "${SRC_TAR}" \
  "https://github.com/NVIDIA/open-gpu-kernel-modules/archive/refs/tags/${DRIVER_VER}.tar.gz"
mkdir -p "${WORK}/src"
tar -xzf "${SRC_TAR}" -C "${WORK}/src" --strip-components=1

LOG_FILE="${WORK}/build.log"
JOBS="${JOBS:-$(nproc)}"
START_TS="$(date +%s)"

echo ">>> Building open-gpu-kernel-modules ${DRIVER_VER} against ${KREL} (${JOBS} jobs)..."
set +e
make -C "${WORK}/src" \
  -j"${JOBS}" \
  KERNEL_UNAME="${KREL}" \
  SYSSRC="${KBUILD}" \
  IGNORE_PREEMPT_RT_PRESENCE=1 \
  IGNORE_XEN_PRESENCE=1 \
  LLVM=1 \
  CC=clang \
  CXX=clang++ \
  LD=ld.lld \
  AR=llvm-ar \
  NM=llvm-nm \
  OBJCOPY=llvm-objcopy \
  OBJDUMP=llvm-objdump \
  READELF=llvm-readelf \
  STRIP=llvm-strip \
  HOSTCC=clang \
  HOSTCXX=clang++ \
  modules >"${LOG_FILE}" 2>&1
BUILD_RC=$?
set -e

END_TS="$(date +%s)"
DURATION_S="$((END_TS - START_TS))"

MODULES=(nvidia nvidia-modeset nvidia-drm nvidia-peermem nvidia-uvm)
STATUS="fail"
ERROR_SUMMARY=""
DEB_NAME=""

if [ "${BUILD_RC}" -eq 0 ]; then
  MISSING=0
  for m in "${MODULES[@]}"; do
    if [ ! -f "${WORK}/src/kernel-open/${m}.ko" ]; then
      echo "ERROR: expected module kernel-open/${m}.ko missing" >&2
      ERROR_SUMMARY="missing expected module kernel-open/${m}.ko"
      MISSING=1
      break
    fi
  done
  if [ "${MISSING}" -eq 0 ]; then
    STATUS="pass"
    echo ">>> Build PASSED in ${DURATION_S}s"
  fi
else
  echo ">>> Build FAILED (rc=${BUILD_RC}) in ${DURATION_S}s"
  ERROR_SUMMARY="$(awk '/(fatal error:|error:)/ { gsub(/^[[:space:]]+/, ""); if (!seen[$0]++ && c < 3) out = (c++ ? out " " : "") $0 } END { print out }' "${LOG_FILE}")"
  if [ -z "${ERROR_SUMMARY}" ]; then
    ERROR_SUMMARY="$(tail -n 5 "${LOG_FILE}" | tr '\n' ' ' | sed 's/[[:space:]]*$//')"
  fi
  echo ">>> Error summary: ${ERROR_SUMMARY}"
  cp "${LOG_FILE}" "${OUT_DIR}/build-log-${KERNEL_TAG}.txt"
fi

if [ "${STATUS}" = "pass" ] && [ "${PUBLISH_MODE}" = "compat-and-debs" ]; then
  PKG_NAME="nvidia-open-modules-${KREL}"
  DEB_VER="${DRIVER_VER}-1"
  DEB_NAME="${PKG_NAME}_${DEB_VER}_amd64.deb"
  STAGE="${WORK}/pkg"
  MOD_DIR="${STAGE}/lib/modules/${KREL}/updates/nvidia-open"
  mkdir -p "${STAGE}/DEBIAN" "${MOD_DIR}"

  for m in "${MODULES[@]}"; do
    zstd -q -19 -f "${WORK}/src/kernel-open/${m}.ko" -o "${MOD_DIR}/${m}.ko.zst"
  done

  INSTALLED_KB="$(du -sk "${STAGE}/lib" | awk '{print $1}')"
  cat > "${STAGE}/DEBIAN/control" <<EOF
Package: ${PKG_NAME}
Version: ${DEB_VER}
Section: kernel
Priority: optional
Architecture: amd64
Installed-Size: ${INSTALLED_KB}
Depends: linux-image-${KREL}
Provides: nvidia-open-modules-${DRIVER_VER}
Maintainer: cachyos-kernel-driver-debian CI <noreply@github.com>
Homepage: https://github.com/NVIDIA/open-gpu-kernel-modules
Description: Prebuilt NVIDIA open kernel modules (${DRIVER_VER}) for ${KREL}
 Prebuilt Dual MIT/GPL kernel modules (nvidia, nvidia-modeset, nvidia-drm,
 nvidia-peermem, nvidia-uvm) built with LLVM ${USE_LLVM_VER} against ${KREL}.
 Does NOT include proprietary userspace libraries or GSP firmware.
EOF

  cat > "${STAGE}/DEBIAN/postinst" <<EOF
#!/bin/sh
set -e
if [ "\$1" = "configure" ] && command -v depmod >/dev/null 2>&1; then
  depmod -a ${KREL} || true
fi
exit 0
EOF
  cat > "${STAGE}/DEBIAN/postrm" <<EOF
#!/bin/sh
set -e
if command -v depmod >/dev/null 2>&1; then
  depmod -a ${KREL} || true
fi
exit 0
EOF
  chmod 0755 "${STAGE}/DEBIAN/postinst" "${STAGE}/DEBIAN/postrm"

  dpkg-deb --root-owner-group --build "${STAGE}" "${OUT_DIR}/${DEB_NAME}"
  echo ">>> Packaged ${OUT_DIR}/${DEB_NAME}"
fi

# Always emit structured compatibility metadata.
python3 - "${OUT_DIR}/compat-${KERNEL_TAG}.json" \
  "${KERNEL_TAG}" "${KREL}" "${DRIVER_VER}" \
  "${KERNEL_LLVM_VER}" "${USE_LLVM_VER}" "${LLVM_MATCH}" \
  "${STATUS}" "${DURATION_S}" "${BUILD_RC}" \
  "${DEB_NAME}" "${ERROR_SUMMARY}" <<'PY'
import json, sys
(out_path, ktag, krel, drv, kllvm, ullvm, match, status, dur, rc, deb, err) = sys.argv[1:]
data = {
    "kernel_tag": ktag,
    "kernel_release": krel,
    "driver_version": drv,
    "kernel_llvm_version": kllvm or "unknown",
    "build_llvm_version": ullvm,
    "llvm_match": match,
    "status": status,
    "duration_s": int(dur),
    "exit_code": int(rc),
    "package": deb,
    "error_summary": err[:400],
}
with open(out_path, "w", encoding="utf-8") as f:
    json.dump(data, f, ensure_ascii=False, indent=2)
    f.write("\n")
PY

cat "${OUT_DIR}/compat-${KERNEL_TAG}.json"
