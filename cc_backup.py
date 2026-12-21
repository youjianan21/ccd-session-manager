"""Back up Claude Code session transcripts (raw jsonl + readable markdown) and memory files.

Rule: sessions with activity in the last DAYS days are backed up.
Incremental: unchanged transcripts are skipped. Stale markdown left behind by a
renamed session is moved to _trash.
"""

import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
import datetime

# 备份根目录：默认 ~/ccd-backup，可用环境变量 CCD_BACKUP_ROOT 指定
BACKUP_ROOT = os.environ.get("CCD_BACKUP_ROOT") or os.path.join(os.path.expanduser("~"), "ccd-backup")
RAW_DIR = os.path.join(BACKUP_ROOT, "raw")
MD_DIR = os.path.join(BACKUP_ROOT, "md")
INDEX_DIR = os.path.join(BACKUP_ROOT, "index")
MEMORY_DIR = os.path.join(BACKUP_ROOT, "memory")
TRASH_DIR = os.path.join(BACKUP_ROOT, "_trash")
LOG_PATH = os.path.join(BACKUP_ROOT, "backup.log")
LAST_RUN = os.path.join(BACKUP_ROOT, "last_run.txt")
TRACK_FILE = os.path.join(BACKUP_ROOT, "deleted_tracking.json")
SETTINGS_PATH = os.path.join(BACKUP_ROOT, "settings.json")


def _load_settings():
    """规则由 CCD 对话管理器「设置」写入 settings.json；没有或用坏了就用默认值。"""
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _posint(value, default):
    try:
        value = int(value)
        return value if value > 0 else default
    except (TypeError, ValueError):
        return default


_cfg = _load_settings()
DAYS = _posint(_cfg.get("backup_days"), 90)       # 有活动就备份的时间窗
GRACE_DAYS = _posint(_cfg.get("grace_days"), 30)  # 会话被删后，备份再保留多少天
HOME = os.path.expanduser("~")
PROJECTS = os.path.join(HOME, ".claude", "projects")
SESSION_INDEX_GLOB = os.path.join(
    os.environ.get("LOCALAPPDATA", os.path.join(HOME, "AppData", "Local")),
    "Claude-3p", "claude-code-sessions", "**", "local_*.json",
)


def log(msg):
    line = f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line)
    with open(LOG_PATH, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def find_transcript(cli_id):
    hits = glob.glob(os.path.join(PROJECTS, "*", cli_id + ".jsonl"))
    return hits[0] if hits else None


def safe_name(title, cli_id):
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", title).strip(" .") or "untitled"
    return f"{name[:40]}_{cli_id[:8]}.md"


def text_of(content):
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        out = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                out.append(block.get("text", ""))
        return "\n\n".join(x.strip() for x in out if x.strip())
    return ""


def tool_summary(content):
    names = []
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                names.append(block.get("name", "?"))
    return "\n".join(f"> [工具] {n}" for n in names)


def convert_to_md(src, dst, title, cli_id):
    sections = [f"# {title}", "", f"- 会话 ID: `{cli_id}`", ""]
    started = ended = None
    with open(src, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("isMeta"):
                continue
            ts = rec.get("timestamp")
            if ts:
                started = started or ts
                ended = ts
            rtype = rec.get("type")
            msg = rec.get("message") or {}
            content = msg.get("content")
            if rtype == "user":
                body = text_of(content)
                if body:
                    sections += ["## 你", "", body, ""]
            elif rtype == "assistant":
                body = text_of(content)
                tools = tool_summary(content)
                parts = [p for p in (body, tools) if p]
                if parts:
                    sections += ["## Claude", "", "\n\n".join(parts), ""]
    if started:
        sections.insert(2, f"- 时间: {started[:19]} ~ {(ended or started)[:19]}")
    with open(dst, "w", encoding="utf-8") as fh:
        fh.write("\n".join(sections).rstrip() + "\n")


def backup_memory():
    updated = 0
    for src_dir in glob.glob(os.path.join(PROJECTS, "*", "memory")):
        dst_dir = os.path.join(MEMORY_DIR, os.path.basename(os.path.dirname(src_dir)))
        os.makedirs(dst_dir, exist_ok=True)
        for src in glob.glob(os.path.join(src_dir, "*")):
            if not os.path.isfile(src):
                continue
            dst = os.path.join(dst_dir, os.path.basename(src))
            if not os.path.exists(dst) or os.path.getmtime(dst) < os.path.getmtime(src):
                shutil.copy2(src, dst)
                updated += 1
    return updated


def cleanup_stale_md(expected):
    """Move markdown of renamed sessions to _trash (only when the new file exists)."""
    trashed = []
    for fn in os.listdir(MD_DIR):
        m = re.match(r".*_([0-9a-f]{8})\.md$", fn)
        if not m:
            continue
        current = expected.get(m.group(1))
        if not current or current == fn:
            continue
        if not os.path.exists(os.path.join(MD_DIR, current)):
            continue
        os.makedirs(TRASH_DIR, exist_ok=True)
        shutil.move(os.path.join(MD_DIR, fn), os.path.join(TRASH_DIR, fn))
        trashed.append(fn)
    return trashed


def sweep_deleted():
    """Track sessions whose card disappeared; purge backup after GRACE_DAYS."""
    live_ids = set()
    live_clis = set()
    for f in glob.glob(SESSION_INDEX_GLOB, recursive=True):
        try:
            with open(f, encoding="utf-8") as fh:
                meta = json.load(fh)
        except (OSError, json.JSONDecodeError):
            continue
        live_ids.add(meta.get("sessionId"))
        if meta.get("cliSessionId"):
            live_clis.add(meta["cliSessionId"])
    cli_to_sid = {}
    for f in glob.glob(os.path.join(INDEX_DIR, "local_*.json")):
        try:
            with open(f, encoding="utf-8") as fh:
                meta = json.load(fh)
        except (OSError, json.JSONDecodeError):
            continue
        if meta.get("cliSessionId"):
            cli_to_sid[meta["cliSessionId"]] = meta.get("sessionId")

    try:
        with open(TRACK_FILE, encoding="utf-8") as fh:
            tracking = json.load(fh)
    except (OSError, json.JSONDecodeError):
        tracking = {}

    now = time.time()
    newly = 0
    for raw in glob.glob(os.path.join(RAW_DIR, "*.jsonl")):
        cli = os.path.basename(raw)[:-6]
        sid = cli_to_sid.get(cli)
        if sid is None:
            continue  # unknown origin: never touch
        if sid in live_ids or cli in live_clis:
            tracking.pop(cli, None)
        elif cli not in tracking:
            tracking[cli] = now
            newly += 1

    purged = 0
    for cli, missing_since in list(tracking.items()):
        if now - missing_since < GRACE_DAYS * 86400:
            continue
        os.makedirs(TRASH_DIR, exist_ok=True)
        raw = os.path.join(RAW_DIR, cli + ".jsonl")
        if os.path.exists(raw):
            shutil.move(raw, os.path.join(TRASH_DIR, cli + ".jsonl"))
            purged += 1
        for md in glob.glob(os.path.join(MD_DIR, f"*_{cli[:8]}.md")):
            shutil.move(md, os.path.join(TRASH_DIR, os.path.basename(md)))
            purged += 1
        tracking.pop(cli, None)

    with open(TRACK_FILE, "w", encoding="utf-8") as fh:
        json.dump(tracking, fh, ensure_ascii=False, indent=1)
    return newly, purged, len(tracking)


def sweep_recycle():
    """回收站（<备份目录>/recycle）里删除超过 GRACE_DAYS 天的会话，挪进 _trash 彻底清掉。"""
    rec_root = os.path.join(BACKUP_ROOT, "recycle")
    purged = 0
    if not os.path.isdir(rec_root):
        return purged
    now = time.time()
    for meta_path in glob.glob(os.path.join(rec_root, "*", "*", "meta.json")):
        try:
            with open(meta_path, encoding="utf-8") as fh:
                meta = json.load(fh)
            dt = datetime.datetime.strptime(meta.get("deletedAt", ""), "%Y-%m-%d %H:%M:%S")
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        if now - dt.timestamp() < GRACE_DAYS * 86400:
            continue
        entry_dir = os.path.dirname(meta_path)
        os.makedirs(TRASH_DIR, exist_ok=True)
        dst = os.path.join(TRASH_DIR, f"recycle_{os.path.basename(entry_dir)}_{datetime.datetime.now():%Y%m%d}")
        shutil.move(entry_dir, dst)
        purged += 1
    for proj in glob.glob(os.path.join(rec_root, "*")):
        try:
            os.rmdir(proj)
        except OSError:
            pass
    return purged


def notify(text):
    with open(LAST_RUN, "w", encoding="utf-8") as fh:
        fh.write(text)
    ps = (
        f"$t=[IO.File]::ReadAllText('{LAST_RUN}',[Text.Encoding]::UTF8);"
        "$s=New-Object -ComObject WScript.Shell;"
        "$null=$s.Popup($t,120,'CCD 对话备份',64)"
    )
    subprocess.Popen(
        ["powershell", "-NoProfile", "-STA", "-Command", ps],
        creationflags=0x08000000,
    )


def main():
    for d in (RAW_DIR, MD_DIR, INDEX_DIR, MEMORY_DIR):
        os.makedirs(d, exist_ok=True)
    cutoff = time.time() - DAYS * 86400

    copied = skipped = dead = md_updated = 0
    dead_sessions = []
    expected_md = {}

    # 归档器里归档/删除的会话：正文不在 ~/.claude/projects，不算“无记录可备”
    skip_ids = set()
    for bucket in ("archive", "recycle"):
        for d in glob.glob(os.path.join(BACKUP_ROOT, bucket, "*", "*")):
            if os.path.isdir(d):
                skip_ids.add(os.path.basename(d))

    for meta_path in glob.glob(SESSION_INDEX_GLOB, recursive=True):
        try:
            with open(meta_path, encoding="utf-8") as fh:
                meta = json.load(fh)
        except (OSError, json.JSONDecodeError):
            continue
        title = meta.get("title") or "(无标题)"
        cli_id = meta.get("cliSessionId")
        if cli_id:
            expected_md[cli_id[:8]] = safe_name(title, cli_id)
        if cli_id and cli_id in skip_ids:
            continue
        if meta.get("lastActivityAt", 0) / 1000 < cutoff:
            continue
        src = find_transcript(cli_id) if cli_id else None
        if not src:
            dead += 1
            dead_sessions.append(title)
            continue

        raw_dst = os.path.join(RAW_DIR, cli_id + ".jsonl")
        md_dst = os.path.join(MD_DIR, expected_md[cli_id[:8]])
        src_mtime = os.path.getmtime(src)

        if not os.path.exists(raw_dst) or os.path.getmtime(raw_dst) < src_mtime:
            shutil.copy2(src, raw_dst)
            copied += 1
        else:
            skipped += 1
        if not os.path.exists(md_dst) or os.path.getmtime(md_dst) < src_mtime:
            convert_to_md(src, md_dst, title, cli_id)
            md_updated += 1

        with open(os.path.join(INDEX_DIR, os.path.basename(meta_path)), "w", encoding="utf-8") as fh:
            json.dump(meta, fh, ensure_ascii=False, indent=1)

    mem_updated = backup_memory()
    trashed = cleanup_stale_md(expected_md)
    newly_deleted, purged, pending = sweep_deleted()
    recycle_purged = sweep_recycle()

    log(f"raw copied={copied} unchanged={skipped} md_updated={md_updated} "
        f"memory_updated={mem_updated} trashed={len(trashed)} unreadable={dead} "
        f"deleted_new={newly_deleted} purged={purged} pending={pending} "
        f"recycle_purged={recycle_purged}")
    for t in dead_sessions:
        log(f"  no transcript: {t}")

    if "--no-popup" not in sys.argv:
        notify(
            f"本次备份完成\n\n"
            f"会话记录：新增/更新 {copied} 个，无变化 {skipped} 个\n"
            f"Markdown：更新 {md_updated} 份\n"
            f"记忆文件：更新 {mem_updated} 个\n"
            f"清理旧文件：{len(trashed)} 个\n"
            f"无记录可备：{dead} 个\n"
            f"已删除会话：新标记 {newly_deleted}，宽限期满清理 {purged}，观察中 {pending}\n"
            f"回收站过期清理：{recycle_purged} 个"
        )


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass
    main()
