"""Restore backed-up Claude Code sessions into the current CCD.

Run with CCD closed: it copies transcripts back and re-links the CCD index.
Only sessions whose card still exists in the live index are restored, so
sessions the user intentionally deleted are not resurrected.

Usage:  python restore_sessions.py [--dry-run]
"""

import glob
import json
import os
import re
import shutil
import subprocess
import sys

# 备份根目录：默认 ~/ccd-backup，可用环境变量 CCD_BACKUP_ROOT 指定
BACKUP_ROOT = os.environ.get("CCD_BACKUP_ROOT") or os.path.join(os.path.expanduser("~"), "ccd-backup")
RAW_DIR = os.path.join(BACKUP_ROOT, "raw")
BACKUP_INDEX = os.path.join(BACKUP_ROOT, "index")
HOME = os.path.expanduser("~")
PROJECTS = os.path.join(HOME, ".claude", "projects")
LIVE_INDEX_GLOB = os.path.join(
    os.environ.get("LOCALAPPDATA", os.path.join(HOME, "AppData", "Local")),
    "Claude-3p", "claude-code-sessions", "**", "local_*.json",
)


def encode_project_dir(cwd):
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def ccd_running():
    try:
        out = subprocess.run(
            ["tasklist"], capture_output=True, text=True, errors="replace"
        ).stdout.lower()
    except OSError:
        return False
    return "claude.exe" in out


def main():
    dry = "--dry-run" in sys.argv
    if ccd_running() and not dry:
        print("CCD 正在运行，恢复会失败（退出时索引会被覆盖）。")
        print("请先完全关闭 Claude 桌面端，再重新运行本脚本。")
        return 1

    restored = relinked = 0
    for bak in sorted(glob.glob(os.path.join(BACKUP_INDEX, "local_*.json"))):
        name = os.path.basename(bak)
        live_hits = glob.glob(os.path.join(
            os.environ.get("LOCALAPPDATA", os.path.join(HOME, "AppData", "Local")),
            "Claude-3p", "claude-code-sessions", "**", name), recursive=True)
        if not live_hits:
            print(f"跳过（卡片已不存在）: {name}")
            continue
        live_path = live_hits[0]
        with open(live_path, encoding="utf-8") as fh:
            live = json.load(fh)
        with open(bak, encoding="utf-8") as fh:
            bak_data = json.load(fh)
        cli_id = live.get("cliSessionId") or bak_data.get("cliSessionId")
        if not cli_id:
            continue
        raw_src = os.path.join(RAW_DIR, cli_id + ".jsonl")
        if not os.path.exists(raw_src):
            continue

        cwd = live.get("cwd") or bak_data.get("cwd") or HOME
        dst_dir = os.path.join(PROJECTS, encode_project_dir(cwd))
        dst = os.path.join(dst_dir, cli_id + ".jsonl")
        title = live.get("title") or bak_data.get("title") or "(无标题)"

        # Never overwrite a live transcript: it may be newer than the backup.
        need_copy = not os.path.exists(dst)
        need_link = not live.get("cliSessionId")
        if not (need_copy or need_link):
            continue

        print(f"{'[dry] ' if dry else ''}恢复: {title}")
        print(f"   {raw_src} -> {dst}")
        if dry:
            restored += 1
            relinked += int(need_link)
            continue

        os.makedirs(dst_dir, exist_ok=True)
        if need_copy:
            shutil.copy2(raw_src, dst)
            restored += 1
        if need_link:
            live["cliSessionId"] = cli_id
            with open(live_path, "w", encoding="utf-8") as fh:
                json.dump(live, fh, ensure_ascii=False, indent=1)
            relinked += 1

    print(f"\n{'[dry-run] ' if dry else ''}完成：恢复记录 {restored} 个，修复索引 {relinked} 个")
    print("现在可以重新打开 Claude 桌面端，recents 里应能看到这些会话。")
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass
    sys.exit(main())
