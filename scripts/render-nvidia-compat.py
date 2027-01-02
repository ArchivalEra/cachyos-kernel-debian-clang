#!/usr/bin/env python3
"""Aggregate per-kernel NVIDIA open compatibility JSON files into a matrix and Release notes.

SPDX-License-Identifier: AGPL-3.0-only
"""
import argparse
import datetime as dt
import json
from pathlib import Path
import re


def version_key(tag: str):
    nums = [int(x) for x in re.findall(r"\d+", tag)]
    # Sort newer kernel versions first, tie-break bore before eevdf.
    is_eevdf = 1 if tag.endswith("-eevdf") else 0
    return (tuple(nums), -is_eevdf, tag)


def sanitize_cell(text: str) -> str:
    text = (text or "").replace("\r", " ").replace("\n", " ").replace("|", "\\|").strip()
    if len(text) > 160:
        text = text[:157] + "..."
    return text


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--driver-version", required=True)
    ap.add_argument("--release-tag", required=True)
    ap.add_argument("--input-dir", required=True)
    ap.add_argument("--out-json", required=True)
    ap.add_argument("--out-notes", required=True)
    ap.add_argument("--publish-mode", required=True)
    ap.add_argument("--repo", required=True)
    ap.add_argument("--existing-json", default="")
    ap.add_argument("--userspace-json", default="")
    args = ap.parse_args()

    merged: dict[str, dict] = {}
    existing_userspace = None
    if args.existing_json and Path(args.existing_json).is_file():
        old = json.loads(Path(args.existing_json).read_text(encoding="utf-8"))
        existing_userspace = old.get("userspace")
        for row in old.get("results", []):
            ktag = row.get("kernel_tag")
            if ktag:
                merged[ktag] = row

    userspace = existing_userspace
    if args.userspace_json and Path(args.userspace_json).is_file():
        userspace = json.loads(Path(args.userspace_json).read_text(encoding="utf-8"))

    new_rows = []
    for p in sorted(Path(args.input_dir).rglob("compat-*.json")):
        row = json.loads(p.read_text(encoding="utf-8"))
        merged[row["kernel_tag"]] = row
        new_rows.append(row["kernel_tag"])

    rows = sorted(merged.values(), key=lambda r: version_key(r["kernel_tag"]), reverse=True)
    passed = [r for r in rows if r.get("status") == "pass"]
    failed = [r for r in rows if r.get("status") != "pass"]
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    matrix = {
        "driver_version": args.driver_version,
        "release_tag": args.release_tag,
        "updated_at": now,
        "publish_mode": args.publish_mode,
        "tested_this_run": sorted(new_rows, key=version_key, reverse=True),
        "summary": {
            "total": len(rows),
            "compatible": len(passed),
            "incompatible": len(failed),
        },
        "userspace": userspace,
        "results": rows,
    }
    Path(args.out_json).write_text(
        json.dumps(matrix, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    lines = [
        f"Unmodified upstream [NVIDIA/open-gpu-kernel-modules `{args.driver_version}`]"
        f"(https://github.com/NVIDIA/open-gpu-kernel-modules/releases/tag/{args.driver_version}) "
        f"compatibility check against kernel releases in `{args.repo}`.",
        "",
        f"**Summary:** {len(passed)}/{len(rows)} compatible "
        f"({len(failed)} incompatible) · updated {now}",
        "",
        "## Kernel Compatibility Matrix",
        "",
        "| Kernel Release Tag | Kernel Release | LLVM | Status | Time | Notes / Package |",
        "|---|---|---|---|---:|---|",
    ]

    for r in rows:
        ktag = r["kernel_tag"]
        ktag_link = f"[`{ktag}`](https://github.com/{args.repo}/releases/tag/{ktag})"
        krel = f"`{r.get('kernel_release', '')}`"
        llvm = r.get("build_llvm_version", "unknown")
        if r.get("llvm_match") == "fallback":
            llvm_cell = f"`{llvm}` (fallback; kernel `{r.get('kernel_llvm_version', 'unknown')}`)"
        else:
            llvm_cell = f"`{llvm}`"
        dur = f"{r.get('duration_s', 0)}s"
        if r.get("status") == "pass":
            status = "✅ Compatible"
            pkg = r.get("package") or ""
            notes = f"`{pkg}`" if pkg else "build passed (compat-only)"
        else:
            status = "❌ Incompatible"
            err = sanitize_cell(r.get("error_summary", ""))
            log_name = f"build-log-{ktag}.txt"
            notes = f"`{err}` (see `{log_name}`)" if err else f"see `{log_name}`"
        lines.append(f"| {ktag_link} | {krel} | {llvm_cell} | {status} | {dur} | {notes} |")

    if userspace:
        u_status = "✅ Compatible" if userspace.get("status") == "pass" else "❌ Incompatible"
        u_chk = "OK" if userspace.get("check_ok") else "FAIL"
        u_fw = len(userspace.get("firmware_files", []))
        u_libs = userspace.get("libs_count", 0)
        u_broken = len(userspace.get("broken_symlinks", []))
        u_dur = f"{userspace.get('duration_s', 0)}s"
        u_note = (
            f"modprobe `{userspace.get('modprobe_mode', 'unknown')}`"
            if userspace.get("status") == "pass"
            else sanitize_cell(userspace.get("error_summary", ""))
        )
        lines.extend([
            "",
            "## Userspace `.run` Packaging Check (Verification Only)",
            "",
            "| Installer | `--check` | Libs | Firmware | Broken links | Status | Time | Notes |",
            "|---|---|---:|---:|---:|---|---:|---|",
            f"| `NVIDIA-Linux-x86_64-{args.driver_version}.run` | {u_chk} | {u_libs} | {u_fw} | {u_broken} | {u_status} | {u_dur} | {u_note} |",
            "",
            "No proprietary userspace binaries or GSP firmware are uploaded to this Release. "
            "To build the matching local `.deb` on your own machine using the attached `pack-nvidia-userspace.py`:",
            "",
            "```bash",
            f"python3 pack-nvidia-userspace.py {args.driver_version}",
            f"sudo apt install ./nvidia-userspace_{args.driver_version}-1_amd64.deb ./nvidia-open-modules-<krel>_{args.driver_version}-1_amd64.deb",
            "```",
        ])

    lines.extend([
        "",
        "## Notes & Licensing",
        "",
        "- **No custom patches are applied** during verification: results reflect unmodified upstream `NVIDIA/open-gpu-kernel-modules`.",
        "- **Kernel modules only (`Dual MIT/GPL`)**: this Release never includes proprietary NVIDIA userspace libraries or GSP firmware.",
        "- `pack-nvidia-userspace.py` (`AGPL-3.0-only`) downloads and repackages the official `.run` locally on your machine.",
        f"- Your userspace driver stack and `firmware-nvidia-gsp` must match `{args.driver_version}`.",
    ])

    if any(r.get("package") for r in rows):
        lines.extend([
            "- Prebuilt module `.deb` packages install into `/lib/modules/<krel>/updates/nvidia-open/` and run `depmod -a <krel>` automatically. "
            "If you also have `nvidia-kernel-open-dkms` installed, do not install both for the same kernel release.",
        ])

    Path(args.out_notes).write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
