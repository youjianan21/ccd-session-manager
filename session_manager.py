# -*- coding: utf-8 -*-
"""CCD 对话管理器

统一管理 CCD 对话的去留、自动备份和回收站清理：

  活跃 (~/.claude/projects)  <--归档/恢复-->  <备份目录>/archive   （手动归档，不过期）
          |                正文 jsonl + 子代理目录 + CCD 卡片 local_*.json 一起走
          |                卡片不拿走的话，CCD 点开会把卡片和对话的关联清掉 →「暂无消息」
          | 删除
          v
     <备份目录>/recycle  回收站独立窗口（cc_backup.py 每周检查，超过 GRACE_DAYS 天自动清进 _trash）

备份目录默认 ~/ccd-backup，可用环境变量 CCD_BACKUP_ROOT 指定。

「设置」窗口可改 — 自动备份时间窗(DAYS)、回收站保留天数(GRACE_DAYS)，写入 <备份目录>/settings.json，
cc_backup.py 启动时读取同一份；还可改计划任务时间和立即运行一次备份。

用法：双击同目录的 start_manager.cmd（或 pythonw session_manager.py）
"""
import glob
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
from datetime import datetime

import tkinter as tk
from tkinter import messagebox, ttk

HOME = os.path.expanduser("~")
PROJECTS = os.path.join(HOME, ".claude", "projects")
# 备份根目录：默认 ~/ccd-backup，可用环境变量 CCD_BACKUP_ROOT 指定
BACKUP_ROOT = os.environ.get("CCD_BACKUP_ROOT") or os.path.join(HOME, "ccd-backup")
ARCHIVE_ROOT = os.path.join(BACKUP_ROOT, "archive")
RECYCLE_ROOT = os.path.join(BACKUP_ROOT, "recycle")
LIVE_INDEX_GLOB = os.path.join(
    os.environ.get("LOCALAPPDATA", os.path.join(HOME, "AppData", "Local")),
    "Claude-3p", "claude-code-sessions", "**", "local_*.json",
)
BACKUP_INDEX_GLOB = os.path.join(BACKUP_ROOT, "index", "local_*.json")
SETTINGS_PATH = os.path.join(BACKUP_ROOT, "settings.json")
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BACKUP_SCRIPT = os.path.join(SCRIPT_DIR, "cc_backup.py")
RUN_BACKUP_CMD = os.path.join(SCRIPT_DIR, "run_backup.cmd")
DEFAULT_BACKUP_DAYS = 90
DEFAULT_GRACE_DAYS = 30
TASK_NAME = "CC_Session_Backup"

STATE_LIVE = "live"
STATE_ARCHIVED = "archived"
STATE_DELETED = "deleted"
STATE_TEXT = {
    STATE_LIVE: "● 活跃",
    STATE_ARCHIVED: "○ 已归档",
    STATE_DELETED: "✕ 已删除",
}
PENDING_TEXT = {
    STATE_LIVE: " →归档",
    STATE_ARCHIVED: " →恢复",
    STATE_DELETED: " →还原",
}
# 状态列排序用：降序时 活跃 在前，升序时 已归档 在前
STATE_RANK = {STATE_LIVE: 1, STATE_ARCHIVED: 0, STATE_DELETED: 0}
TIME_FMT = "%Y-%m-%d %H:%M:%S"
WEEKDAYS_CN = {1: "周日", 2: "周一", 3: "周二", 4: "周三", 5: "周四", 6: "周五", 7: "周六"}
WEEKDAYS_PS = {1: "Sunday", 2: "Monday", 3: "Tuesday", 4: "Wednesday",
               5: "Thursday", 6: "Friday", 7: "Saturday"}


# ---------- 规则设置（settings.json，与 cc_backup.py 共用） ----------

def load_settings():
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(data):
    os.makedirs(BACKUP_ROOT, exist_ok=True)
    with open(SETTINGS_PATH, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)


def _posint(value, default):
    try:
        value = int(value)
        return value if value > 0 else default
    except (TypeError, ValueError):
        return default


_cfg = load_settings()
DAYS = _posint(_cfg.get("backup_days"), DEFAULT_BACKUP_DAYS)      # 自动备份时间窗
GRACE_DAYS = _posint(_cfg.get("grace_days"), DEFAULT_GRACE_DAYS)  # 回收站保留天数


def _powershell(cmd):
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(
        ["powershell", "-NoProfile", "-Command", cmd],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        creationflags=flags,
    )


def get_backup_schedule():
    """读计划任务的 (星期编号 1=周日..7=周六, 'HH:MM')；读取失败返回 (None, None)。"""
    r = _powershell(
        f"$t=(Get-ScheduledTask -TaskName '{TASK_NAME}').Triggers[0];"
        "Write-Output (\"{0}|{1}\" -f $t.DaysOfWeek, $t.StartBoundary)"
    )
    if r.returncode != 0:
        return None, None
    out = r.stdout.strip().splitlines()
    if not out or "|" not in out[-1]:
        return None, None
    day_s, start = out[-1].split("|", 1)
    try:
        day = int(day_s)
    except ValueError:
        name = day_s.strip().lower()
        day = next((k for k, v in WEEKDAYS_PS.items() if v.lower() == name), None)
    time_s = start[11:16] if len(start) >= 16 else ""
    if day not in WEEKDAYS_CN or not re.match(r"^\d{2}:\d{2}$", time_s):
        return None, None
    return day, time_s


def set_backup_schedule(day, time_s):
    """把计划任务改为 每周 day(1=周日..7=周六) time_s(HH:MM)，返回 (ok, 错误信息)。"""
    cmd = RUN_BACKUP_CMD.replace("'", "''")
    ps = (
        f"$a = New-ScheduledTaskAction -Execute '{cmd}';"
        f"$t = New-ScheduledTaskTrigger -Weekly -DaysOfWeek {WEEKDAYS_PS[day]} -At '{time_s}';"
        f"Set-ScheduledTask -TaskName '{TASK_NAME}' -Action $a -Trigger $t | Out-Null"
    )
    r = _powershell(ps)
    if r.returncode != 0:
        return False, ((r.stderr or "") + (r.stdout or "")).strip()[:300]
    return True, ""


def run_backup_now():
    """立即运行一次 cc_backup.py（不弹系统弹窗），返回 (退出码, 输出文本)。"""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    r = subprocess.run(
        [sys.executable, BACKUP_SCRIPT, "--no-popup"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        creationflags=flags,
    )
    return r.returncode, (r.stdout or "") + (r.stderr or "")


# ---------- 数据层 ----------

def load_indices():
    """读会话索引。

    返回 (titles, live_cards, card_paths):
      titles     {cliSessionId: {"title": str, "last": ms}}  实时+备份索引合并，实时优先
      live_cards {cliSessionId: isArchived(bool)}            仅实时 CCD 索引里的卡片
      card_paths {cliSessionId: 卡片文件路径}
    """
    titles = {}
    for pattern in (BACKUP_INDEX_GLOB, LIVE_INDEX_GLOB):
        for p in glob.glob(pattern, recursive=True):
            try:
                with open(p, encoding="utf-8") as fh:
                    d = json.load(fh)
            except (OSError, ValueError):
                continue
            cid = d.get("cliSessionId")
            if not cid:
                continue
            old = titles.get(cid, {})
            titles[cid] = {
                "title": d.get("title") or old.get("title") or "",
                "last": d.get("lastActivityAt") or old.get("last") or 0,
            }
    live_cards = {}
    card_paths = {}
    for p in glob.glob(LIVE_INDEX_GLOB, recursive=True):
        try:
            with open(p, encoding="utf-8") as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            continue
        cid = d.get("cliSessionId")
        if cid:
            live_cards[cid] = bool(d.get("isArchived"))
            card_paths[cid] = p
    return titles, live_cards, card_paths


def guess_title_from_file(path):
    """索引里没有时，从 jsonl 头部找 summary 或第一条用户消息当标题。"""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for i, line in enumerate(fh):
                if i > 40:
                    break
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if d.get("type") == "summary" and d.get("summary"):
                    return str(d["summary"]).strip()[:80]
                if d.get("type") == "user":
                    msg = d.get("message", {}).get("content")
                    if isinstance(msg, list):
                        msg = " ".join(
                            c.get("text", "") for c in msg if isinstance(c, dict)
                        )
                    text = " ".join(str(msg or "").split())
                    if text and not text.startswith("<"):
                        return text[:80]
    except OSError:
        pass
    return ""


def fmt_size(n):
    if n >= 1024 * 1024:
        return f"{n / 1048576:.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n} B"


def fmt_time(ms):
    if not ms:
        return "—"
    try:
        return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return "—"


def parse_time(s):
    try:
        return datetime.strptime(s, TIME_FMT)
    except (TypeError, ValueError):
        return None


def days_left(deleted_at):
    """回收站里还剩多少天被自动清理（向上取整，至少 0）。"""
    dt = parse_time(deleted_at)
    if dt is None:
        return None
    elapsed = (datetime.now() - dt).total_seconds() / 86400
    return max(0, math.ceil(GRACE_DAYS - elapsed))


def dir_size(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def scan_all():
    """把活跃 / 已归档 / 回收站 三种会话合成一张表，按最后活动时间倒序。"""
    titles, live_cards, _card_paths = load_indices()
    rows = []

    if os.path.isdir(PROJECTS):
        for proj in os.listdir(PROJECTS):
            proj_dir = os.path.join(PROJECTS, proj)
            if not os.path.isdir(proj_dir):
                continue
            for name in os.listdir(proj_dir):
                if not name.endswith(".jsonl"):
                    continue
                cid = name[: -len(".jsonl")]
                f = os.path.join(proj_dir, name)
                if not os.path.isfile(f):
                    continue
                size = os.path.getsize(f)
                sub = os.path.join(proj_dir, cid)
                has_sub = os.path.isdir(sub)
                if has_sub:
                    size += dir_size(sub)
                mtime = os.path.getmtime(f) * 1000
                meta = titles.get(cid, {})
                rows.append({
                    "id": cid,
                    "project": proj,
                    "title": meta.get("title") or guess_title_from_file(f) or "(无标题)",
                    "last": max(meta.get("last") or 0, mtime),
                    "size": size,
                    "state": STATE_LIVE,
                    "when": "",
                    "has_sub": has_sub,
                    "has_card": cid in live_cards,
                    "ccd_archived": bool(live_cards.get(cid)),
                    "card_saved": False,
                })

    if os.path.isdir(ARCHIVE_ROOT):
        for proj in os.listdir(ARCHIVE_ROOT):
            proj_dir = os.path.join(ARCHIVE_ROOT, proj)
            if not os.path.isdir(proj_dir):
                continue
            for cid in os.listdir(proj_dir):
                entry = os.path.join(proj_dir, cid)
                if not os.path.isdir(entry):
                    continue
                meta = {}
                try:
                    with open(os.path.join(entry, "meta.json"), encoding="utf-8") as fh:
                        meta = json.load(fh)
                except (OSError, ValueError):
                    pass
                idx_meta = titles.get(cid, {})
                card_saved = os.path.isfile(os.path.join(entry, "card.json"))
                rows.append({
                    "id": cid,
                    "project": proj,
                    "title": meta.get("title") or idx_meta.get("title") or "(无标题)",
                    "last": meta.get("last") or idx_meta.get("last") or 0,
                    "size": dir_size(entry),
                    "state": STATE_ARCHIVED,
                    "when": meta.get("archivedAt", ""),
                    "has_sub": os.path.isdir(os.path.join(entry, cid)),
                    "has_card": cid in live_cards or card_saved,
                    "card_saved": card_saved,
                })

    if os.path.isdir(RECYCLE_ROOT):
        for proj in os.listdir(RECYCLE_ROOT):
            proj_dir = os.path.join(RECYCLE_ROOT, proj)
            if not os.path.isdir(proj_dir):
                continue
            for cid in os.listdir(proj_dir):
                entry = os.path.join(proj_dir, cid)
                if not os.path.isdir(entry):
                    continue
                meta = {}
                try:
                    with open(os.path.join(entry, "meta.json"), encoding="utf-8") as fh:
                        meta = json.load(fh)
                except (OSError, ValueError):
                    pass
                idx_meta = titles.get(cid, {})
                rows.append({
                    "id": cid,
                    "project": proj,
                    "title": meta.get("title") or idx_meta.get("title") or "(无标题)",
                    "last": meta.get("last") or idx_meta.get("last") or 0,
                    "size": dir_size(entry),
                    "state": STATE_DELETED,
                    "when": meta.get("deletedAt", ""),
                    "has_sub": os.path.isdir(os.path.join(entry, cid)),
                    "has_card": False,
                    "card_saved": os.path.isfile(os.path.join(entry, "card.json")),
                })

    rows.sort(key=lambda x: x["last"], reverse=True)
    return rows


def claude_running():
    """检查 claude.exe 是否在跑（不弹控制台窗口）。"""
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        out = subprocess.run(
            ["tasklist"], capture_output=True, text=True,
            errors="replace", creationflags=flags,
        ).stdout.lower()
    except OSError:
        return False
    return "claude.exe" in out


# ---------- 状态迁移 ----------

def _now_str():
    return datetime.now().strftime(TIME_FMT)


def _card_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def _live_index_dirs():
    """实时 CCD 索引目录列表：优先从现有卡片推断；索引里一张卡片都没有时，再认目录里的固定文件。"""
    dirs = []
    for p in glob.glob(LIVE_INDEX_GLOB, recursive=True):
        d = os.path.dirname(p)
        if d not in dirs:
            dirs.append(d)
    if not dirs and LIVE_INDEX_GLOB.endswith("local_*.json"):
        base = LIVE_INDEX_GLOB[: -len("local_*.json")]
        for name in ("archived-sessions.idx", "scheduled-tasks.json"):
            for p in glob.glob(base + name):
                d = os.path.dirname(p)
                if d not in dirs:
                    dirs.append(d)
    return dirs


def _ccd_idx_forget(sid):
    """从新版 CCD 的归档清单 archived-sessions.idx 里去掉某个卡片 sessionId。

    20.3155 起 CCD 自己也有归档：卡片里 isArchived=true，同时在索引目录的
    archived-sessions.idx 里记下卡片 sessionId。恢复或搬走卡片后要同步清掉，
    否则 CCD 仍把它算在归档区。旧版 CCD 没有这个文件，直接跳过。
    """
    if not sid:
        return
    for d in _live_index_dirs():
        p = os.path.join(d, "archived-sessions.idx")
        try:
            with open(p, encoding="utf-8") as fh:
                idx = json.load(fh)
        except (OSError, ValueError):
            continue
        lst = idx.get("archived") if isinstance(idx, dict) else None
        if not isinstance(lst, list) or sid not in lst:
            continue
        idx["archived"] = [x for x in lst if x != sid]
        try:
            with open(p, "w", encoding="utf-8") as fh:
                json.dump(idx, fh, ensure_ascii=False)
        except OSError:
            pass


def _mark_card_active(card_path):
    """卡片放回 CCD 后确保处于「未归档」：isArchived 置 false，并从归档清单里去名。"""
    card = _card_json(card_path)
    if card.get("isArchived"):
        card["isArchived"] = False
        try:
            with open(card_path, "w", encoding="utf-8") as fh:
                json.dump(card, fh, ensure_ascii=False)
        except OSError:
            pass
    _ccd_idx_forget(card.get("sessionId") or "")


def _put_card_back(card_src, meta, cid):
    """把收存的 card.json 放回 CCD 索引：优先原路径 cardPath，不行就找其他实时索引目录。"""
    if not os.path.isfile(card_src):
        return
    candidates = [meta.get("cardPath") or ""]
    for d0 in _live_index_dirs():
        d = os.path.join(d0, "local_" + cid + ".json")
        if d not in candidates:
            candidates.append(d)
    for dst in candidates:
        if dst and not os.path.exists(dst):
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.move(card_src, dst)
            _mark_card_active(dst)
            return
    try:
        os.remove(card_src)  # 所有候选位置都已被占用：丢弃收存的副本
    except OSError:
        pass


def _card_from_backup_index(cid):
    """条目里没存 card.json 时，从备份索引 index\\local_*.json 找该会话的卡片补回 CCD 索引。

    备份索引存的是 CCD 卡片的原样副本（字段完全一致）。找不到返回 False。
    """
    live_dirs = _live_index_dirs()
    if not live_dirs:
        return False
    live_dir = live_dirs[0]
    for hit in glob.glob(BACKUP_INDEX_GLOB):
        try:
            with open(hit, encoding="utf-8") as fh:
                card = json.load(fh)
        except (OSError, ValueError):
            continue
        if card.get("cliSessionId") != cid:
            continue
        sid = card.get("sessionId") or os.path.basename(hit)[: -len(".json")]
        if not sid.startswith("local_"):
            sid = "local_" + sid
        dst = os.path.join(live_dir, sid + ".json")
        if os.path.exists(dst):
            return True
        card["isArchived"] = False
        os.makedirs(live_dir, exist_ok=True)
        with open(dst, "w", encoding="utf-8") as fh:
            json.dump(card, fh, ensure_ascii=False)
        _ccd_idx_forget(sid)
        return True
    return False


def archive_one(proj, cid, title, last, card_path=""):
    """归档：正文 jsonl + 子代理目录 + CCD 卡片 一起移出活跃区。

    卡片必须一起收走：留在 CCD 索引里的话，点开这张卡片时 CCD 找不到记录，
    会把卡片的 cliSessionId 清掉，之后即使把记录恢复回来也显示「暂无消息」。
    """
    src_proj = os.path.join(PROJECTS, proj)
    src_jsonl = os.path.join(src_proj, cid + ".jsonl")
    src_sub = os.path.join(src_proj, cid)
    dst_root = os.path.join(ARCHIVE_ROOT, proj, cid)
    if os.path.exists(dst_root):
        return False, "归档里已有同名会话"
    os.makedirs(dst_root, exist_ok=True)
    shutil.move(src_jsonl, os.path.join(dst_root, cid + ".jsonl"))
    if os.path.isdir(src_sub):
        shutil.move(src_sub, os.path.join(dst_root, cid))
    meta = {
        "cliSessionId": cid, "projectDir": proj, "title": title,
        "last": last, "archivedAt": _now_str(),
    }
    if card_path and os.path.isfile(card_path):
        _ccd_idx_forget(_card_json(card_path).get("sessionId") or "")
        shutil.move(card_path, os.path.join(dst_root, "card.json"))
        meta["cardPath"] = card_path
    with open(os.path.join(dst_root, "meta.json"), "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=False, indent=1)
    return True, ""


def restore_one(proj, cid):
    src_root = os.path.join(ARCHIVE_ROOT, proj, cid)
    dst_proj = os.path.join(PROJECTS, proj)
    dst_jsonl = os.path.join(dst_proj, cid + ".jsonl")
    if os.path.exists(dst_jsonl):
        return False, "活跃目录里已有同一个会话，未覆盖"
    try:
        with open(os.path.join(src_root, "meta.json"), encoding="utf-8") as fh:
            meta = json.load(fh)
    except (OSError, ValueError):
        meta = {}
    os.makedirs(dst_proj, exist_ok=True)
    src_jsonl = os.path.join(src_root, cid + ".jsonl")
    if os.path.isfile(src_jsonl):
        shutil.move(src_jsonl, dst_jsonl)
    src_sub = os.path.join(src_root, cid)
    if os.path.isdir(src_sub):
        dst_sub = os.path.join(dst_proj, cid)
        if not os.path.exists(dst_sub):
            shutil.move(src_sub, dst_sub)
    card_src = os.path.join(src_root, "card.json")
    if os.path.isfile(card_src):
        _put_card_back(card_src, meta, cid)
    else:
        _card_from_backup_index(cid)
    try:
        os.remove(os.path.join(src_root, "meta.json"))
        os.rmdir(src_root)
    except OSError:
        pass
    return True, ""


def delete_to_recycle(row, card_paths):
    """把 活跃/已归档 的会话移进回收站（正文 + 子代理 + CCD 卡片 一起走）。"""
    proj, cid, state = row["project"], row["id"], row["state"]
    if state not in (STATE_LIVE, STATE_ARCHIVED):
        return False, "已经在回收站里了"
    dst = os.path.join(RECYCLE_ROOT, proj, cid)
    if os.path.exists(dst):
        return False, "回收站里已有同名会话"
    os.makedirs(dst, exist_ok=True)
    card_path = ""
    if state == STATE_LIVE:
        src_proj = os.path.join(PROJECTS, proj)
        shutil.move(os.path.join(src_proj, cid + ".jsonl"), os.path.join(dst, cid + ".jsonl"))
        sub = os.path.join(src_proj, cid)
        if os.path.isdir(sub):
            shutil.move(sub, os.path.join(dst, cid))
        card_path = card_paths.get(cid, "")
        if card_path and os.path.isfile(card_path):
            _ccd_idx_forget(_card_json(card_path).get("sessionId") or "")
            shutil.move(card_path, os.path.join(dst, "card.json"))
    else:  # STATE_ARCHIVED
        aroot = os.path.join(ARCHIVE_ROOT, proj, cid)
        try:
            with open(os.path.join(aroot, "meta.json"), encoding="utf-8") as fh:
                ameta = json.load(fh)
        except (OSError, ValueError):
            ameta = {}
        shutil.move(os.path.join(aroot, cid + ".jsonl"), os.path.join(dst, cid + ".jsonl"))
        sub = os.path.join(aroot, cid)
        if os.path.isdir(sub):
            shutil.move(sub, os.path.join(dst, cid))
        acard = os.path.join(aroot, "card.json")
        if os.path.isfile(acard):
            _ccd_idx_forget(_card_json(acard).get("sessionId") or "")
            shutil.move(acard, os.path.join(dst, "card.json"))
            card_path = ameta.get("cardPath", "")
        elif card_paths.get(cid) and os.path.isfile(card_paths[cid]):
            card_path = card_paths[cid]  # 旧版归档没带走卡片，卡片还在 CCD 索引里
            _ccd_idx_forget(_card_json(card_path).get("sessionId") or "")
            shutil.move(card_path, os.path.join(dst, "card.json"))
        try:
            os.remove(os.path.join(aroot, "meta.json"))
            os.rmdir(aroot)
        except OSError:
            pass
    meta = {
        "cliSessionId": cid, "projectDir": proj, "title": row["title"],
        "last": row["last"], "deletedAt": _now_str(),
        "cardPath": card_path, "fromState": state,
    }
    with open(os.path.join(dst, "meta.json"), "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=False, indent=1)
    return True, ""


def restore_from_recycle(proj, cid):
    """从回收站还原到活跃列表（正文 + 子代理 + CCD 卡片 一起放回）。"""
    src_root = os.path.join(RECYCLE_ROOT, proj, cid)
    dst_proj = os.path.join(PROJECTS, proj)
    dst_jsonl = os.path.join(dst_proj, cid + ".jsonl")
    if os.path.exists(dst_jsonl):
        return False, "活跃目录里已有同一个会话，未覆盖"
    try:
        with open(os.path.join(src_root, "meta.json"), encoding="utf-8") as fh:
            meta = json.load(fh)
    except (OSError, ValueError):
        meta = {}
    os.makedirs(dst_proj, exist_ok=True)
    src_jsonl = os.path.join(src_root, cid + ".jsonl")
    if os.path.isfile(src_jsonl):
        shutil.move(src_jsonl, dst_jsonl)
    src_sub = os.path.join(src_root, cid)
    if os.path.isdir(src_sub):
        dst_sub = os.path.join(dst_proj, cid)
        if not os.path.exists(dst_sub):
            shutil.move(src_sub, dst_sub)
    card_src = os.path.join(src_root, "card.json")
    if os.path.isfile(card_src):
        _put_card_back(card_src, meta, cid)
    else:
        _card_from_backup_index(cid)
    try:
        os.remove(os.path.join(src_root, "meta.json"))
        os.rmdir(src_root)
    except OSError:
        pass
    return True, ""


def purge_one(proj, cid):
    """彻底删除回收站里的一个会话（不可恢复）。"""
    root = os.path.join(RECYCLE_ROOT, proj, cid)
    if not os.path.isdir(root):
        return False, "回收站里没有这个会话"
    shutil.rmtree(root)
    try:
        os.rmdir(os.path.dirname(root))  # 项目目录空了就顺手删掉
    except OSError:
        pass
    return True, ""


# ---------- 界面层：主窗口 ----------

BAR_CELLS = 10


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("CCD 对话管理器")
        self.geometry("1260x640")
        self.minsize(1120, 480)

        self.rows = []
        self.recycle_rows = []
        self.visible = []
        self.by_id = {}
        self.checked = set()
        self.max_size = 1
        self.sort_col = "last"
        self.sort_desc = True
        self.filter_text = ""
        self._running = False
        self._stop_watch = threading.Event()
        self.recycle_win = None
        self.settings_win = None

        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Treeview", rowheight=26, font=("Microsoft YaHei UI", 10))
        style.configure("Treeview.Heading", font=("Microsoft YaHei UI", 10))
        style.configure("TButton", font=("Microsoft YaHei UI", 10))

        # ---- 唯一的顶部状态栏 ----
        # 注意：按钮要先 pack，左边较长的摘要文字才会在空间不够时被压缩，按钮不会消失
        top = ttk.Frame(self, padding=(10, 8))
        top.pack(fill="x")

        ttk.Button(top, text="应用", width=7, command=self.do_apply).pack(side="right")
        ttk.Button(top, text="删除", width=7, command=self.do_delete).pack(side="right", padx=(0, 6))
        ttk.Button(top, text="刷新", width=6, command=self.refresh).pack(side="right", padx=(0, 6))
        mb = ttk.Menubutton(top, text="全选 ▾", width=8)
        self.menu_sel = tk.Menu(mb, tearoff=0)
        self.menu_sel.add_command(label="全选活跃（待归档）", command=lambda: self._check_kind(STATE_LIVE))
        self.menu_sel.add_command(label="全选已归档（待恢复）", command=lambda: self._check_kind(STATE_ARCHIVED))
        self.menu_sel.add_separator()
        self.menu_sel.add_command(label="全选全部", command=lambda: self._check_kind("all"))
        self.menu_sel.add_command(label="全不选", command=lambda: self._check_kind("none"))
        mb["menu"] = self.menu_sel
        mb.pack(side="right", padx=(0, 6))
        self.btn_recycle = ttk.Button(top, text="回收站 (0)", width=11, command=self.open_recycle)
        self.btn_recycle.pack(side="right", padx=(0, 6))
        ttk.Button(top, text="设置", width=6, command=self.open_settings).pack(side="right", padx=(0, 6))

        self.lbl_sum = ttk.Label(top, text="", anchor="w")
        self.var_filter = tk.StringVar()
        ent = ttk.Entry(top, textvariable=self.var_filter, width=10)
        ent.pack(side="right", padx=(8, 8))
        ttk.Label(top, text="搜索").pack(side="right")
        self.lbl_sum.pack(side="left", fill="x", expand=True)
        self.var_filter.trace_add("write", lambda *a: self._on_filter())

        # ---- 主列表：只显示 活跃 + 已归档 ----
        frame = ttk.Frame(self, padding=(10, 0, 10, 10))
        frame.pack(fill="both", expand=True)
        cols = ("chk", "title", "status", "last", "size", "detail", "id")
        heads = ("勾", "标题", "状态", "最后活动", "大小", "详情", "编号")
        tree = ttk.Treeview(frame, columns=cols, show="headings", selectmode="extended")
        self.tree = tree
        for c, h in zip(cols, heads):
            tree.heading(c, text=h)
        for c in ("last", "size", "status", "detail"):
            tree.heading(c, command=lambda col=c: self._sort_by(col))
        tree.column("chk", width=36, anchor="center", stretch=False)
        tree.column("title", width=390, anchor="w")
        tree.column("status", width=165, anchor="center", stretch=False)
        tree.column("last", width=150, anchor="center", stretch=False)
        tree.column("size", width=185, anchor="w", stretch=False)
        tree.column("detail", width=250, anchor="w", stretch=False)
        tree.column("id", width=90, anchor="center", stretch=False)
        sb = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        tree.tag_configure("live", foreground="#1a1a1a")
        tree.tag_configure("archived", foreground="#8a8a8a")
        tree.tag_configure("pending", background="#fff2b3")
        tree.bind("<Button-1>", self._on_click)
        tree.bind("<space>", self._on_space)
        tree.bind("<Button-3>", self._on_right_click)

        self.refresh()

        # 后台检查 Claude 是否在运行，避免 tasklist 阻塞界面
        threading.Thread(target=self._watch_running, daemon=True).start()
        self.after(500, self._poll_running)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---- 后台检测 ----
    def _watch_running(self):
        while not self._stop_watch.is_set():
            self._running = claude_running()
            self._stop_watch.wait(3)

    def _poll_running(self):
        self._update_summary()
        self.after(500, self._poll_running)

    def _on_close(self):
        self._stop_watch.set()
        self.destroy()

    # ---- 行渲染 ----
    def _bar(self, size):
        filled = int(round(BAR_CELLS * size / self.max_size)) if self.max_size else 0
        if size > 0 and filled == 0:
            filled = 1
        return "█" * filled + "░" * (BAR_CELLS - filled)

    def _detail(self, r):
        parts = []
        st = r["state"]
        if st == STATE_ARCHIVED and r["when"]:
            parts.append("归档于 " + r["when"][5:16])
        elif st == STATE_DELETED and r["when"]:
            parts.append("删除于 " + r["when"][5:16])
        if r["has_sub"]:
            parts.append("含子代理")
        if st == STATE_DELETED:
            parts.append("卡片已收存" if r["card_saved"] else "未带卡片")
        elif st == STATE_LIVE and not r["has_card"]:
            parts.append("无 CCD 卡片（CCD 看不到）")
        elif st == STATE_LIVE and r.get("ccd_archived"):
            parts.append("卡片在，CCD 归在归档区")
        else:
            parts.append("卡片在" if r["has_card"] else "无卡片")
        return " · ".join(parts)

    def _values(self, r):
        checked = r["id"] in self.checked
        mark = "☑" if checked else "☐"
        status = STATE_TEXT[r["state"]] + (PENDING_TEXT[r["state"]] if checked else "")
        if r["state"] == STATE_LIVE and not r["has_card"]:
            # 正文还在未归档目录，但没有 CCD 卡片（CCD 里不显示）——不叫「活跃」以免自相矛盾
            status = "○ 仅正文" + (PENDING_TEXT[STATE_LIVE] if checked else "")
        elif r["state"] == STATE_LIVE and r.get("ccd_archived"):
            # 新版 CCD 自己把它归档了：正文还在 projects 里，但 CCD 列表里在归档区
            status = "◐ CCD已归档" + (PENDING_TEXT[STATE_LIVE] if checked else "")
        return (
            mark, r["title"], status, fmt_time(r["last"]),
            f"{self._bar(r['size'])} {fmt_size(r['size'])}",
            self._detail(r), r["id"][:8],
        )

    def _tags(self, r):
        tags = [r["state"]]
        if r["id"] in self.checked:
            tags.append("pending")
        return tags

    def _render_row(self, rid):
        r = self.by_id[rid]
        self.tree.item(rid, values=self._values(r), tags=self._tags(r))

    # ---- 勾选 ----
    def _on_click(self, event):
        row = self.tree.identify_row(event.y)
        col = self.tree.identify_column(event.x)
        if not row:
            return
        if col == "#1":  # 勾列
            self._toggle(row)
            return "break"

    def _on_space(self, _event):
        for row in self.tree.selection() or ():
            self._toggle(row)
        return "break"

    def _on_right_click(self, event):
        row = self.tree.identify_row(event.y)
        if not row:
            return
        if row not in self.tree.selection():
            self.tree.selection_set(row)
        sel = [self.by_id[i] for i in self.tree.selection() if i in self.by_id]
        if not sel:
            return
        menu = tk.Menu(self, tearoff=0)
        if all(r["id"] in self.checked for r in sel):
            menu.add_command(label="取消勾选所选", command=self._uncheck_selection)
        else:
            menu.add_command(label="勾选所选", command=self._check_selection)
        menu.add_separator()
        menu.add_command(label="应用到所选（归档/恢复）", command=self._apply_selection)
        menu.add_command(label="删除所选 → 回收站", command=self._delete_selection)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _toggle(self, row):
        if row in self.checked:
            self.checked.discard(row)
        else:
            self.checked.add(row)
        self._render_row(row)
        self._update_summary()

    def _check_selection(self):
        self.checked.update(self.tree.selection())
        for rid in self.tree.selection():
            self._render_row(rid)
        self._update_summary()

    def _uncheck_selection(self):
        self.checked.difference_update(self.tree.selection())
        for rid in self.tree.selection():
            self._render_row(rid)
        self._update_summary()

    def _selection_rows(self):
        return [self.by_id[i] for i in self.tree.selection() if i in self.by_id]

    def _apply_selection(self):
        self.do_apply(self._selection_rows())

    def _delete_selection(self):
        self.do_delete(self._selection_rows())

    # ---- 摘要 ----
    def _update_summary(self):
        live = [r for r in self.rows if r["state"] == STATE_LIVE]
        arch = [r for r in self.rows if r["state"] == STATE_ARCHIVED]
        live_sz = sum(r["size"] for r in live)
        arch_sz = sum(r["size"] for r in arch)
        na = sum(1 for r in live if r["id"] in self.checked)
        nr = sum(1 for r in arch if r["id"] in self.checked)
        rec = len(self.recycle_rows)
        head = ""
        if self._running:
            head = "⚠ CC 在运行，先退出再操作 ｜ "
            self.lbl_sum.config(foreground="#c00")
        else:
            self.lbl_sum.config(foreground="#1a1a1a")
        self.lbl_sum.config(text=(
            head +
            f"活跃 {len(live)} · {fmt_size(live_sz)} ｜ "
            f"已归档 {len(arch)} · {fmt_size(arch_sz)} ｜ "
            f"回收站 {rec} ｜ "
            f"已勾选 归档 {na} / 恢复 {nr}"
        ))
        self.btn_recycle.config(text=f"回收站 ({rec})")

    # ---- 刷新 / 排序 / 过滤 ----
    def refresh(self):
        self.checked.clear()
        all_rows = scan_all()
        self.rows = [r for r in all_rows if r["state"] != STATE_DELETED]
        self.recycle_rows = [r for r in all_rows if r["state"] == STATE_DELETED]
        self.by_id = {r["id"]: r for r in self.rows}
        self.max_size = max((r["size"] for r in self.rows), default=1) or 1
        self._apply_sort()
        if self.recycle_win is not None and self.recycle_win.winfo_exists():
            self.recycle_win.refresh_data()

    def _sort_by(self, col):
        """点表头排序：第一次点降序，再点一次升序，来回切换。"""
        if self.sort_col == col:
            self.sort_desc = not self.sort_desc
        else:
            self.sort_col = col
            self.sort_desc = True
        self._apply_sort()

    def _sort_key(self, r):
        if self.sort_col == "status":
            return STATE_RANK.get(r["state"], 0)
        if self.sort_col == "detail":
            return self._detail(r)
        return r[self.sort_col]

    def _matches(self, r):
        if not self.filter_text:
            return True
        q = self.filter_text.lower()
        return q in r["title"].lower() or q in r["id"].lower()

    def _apply_sort(self):
        self.rows.sort(key=self._sort_key, reverse=self.sort_desc)
        self._rebuild_tree()

    def _on_filter(self):
        self.filter_text = self.var_filter.get().strip()
        self._rebuild_tree()

    def _rebuild_tree(self):
        self.visible = [r for r in self.rows if self._matches(r)]
        self.checked &= {r["id"] for r in self.visible}
        self.tree.delete(*self.tree.get_children())
        for r in self.visible:
            self.tree.insert("", "end", iid=r["id"], values=self._values(r), tags=self._tags(r))
        arrow = " ▼降序" if self.sort_desc else " ▲升序"
        heads = {"last": "最后活动", "size": "大小", "status": "状态", "detail": "详情"}
        for c, label in heads.items():
            self.tree.heading(c, text=label + (arrow if self.sort_col == c else ""))
        self._update_summary()

    # ---- 全选菜单 ----
    def _check_kind(self, kind):
        self.checked.clear()
        if kind == "all":
            self.checked.update(r["id"] for r in self.visible)
        elif kind in STATE_TEXT:
            self.checked.update(r["id"] for r in self.visible if r["state"] == kind)
        for r in self.visible:
            self._render_row(r["id"])
        self._update_summary()

    # ---- 安全检测 ----
    def _guard_running(self):
        if claude_running():
            messagebox.showwarning(
                "请先退出 Claude 桌面端",
                "检测到 Claude 桌面端（claude.exe）还在运行。\n\n"
                "请从任务栏图标完全退出 Claude 桌面端（不是最小化），再重试。\n"
                "否则归档/恢复/删除可能失败，或把你正在用的会话弄乱。",
                parent=self,
            )
            return True
        return False

    # ---- 应用：归档 / 恢复 ----
    def do_apply(self, rows=None):
        if rows is None:
            rows = [r for r in self.rows if r["id"] in self.checked]
        to_arch = [r for r in rows if r["state"] == STATE_LIVE]
        to_res = [r for r in rows if r["state"] == STATE_ARCHIVED]
        if not (to_arch or to_res):
            messagebox.showinfo(
                "提示", "还没有勾选任何会话。\n点最左边的「勾」列或选中行按空格来勾选。", parent=self)
            return
        if self._guard_running():
            return
        lines = []
        if to_arch:
            lines.append(f"· 归档 {len(to_arch)} 个（共 {fmt_size(sum(r['size'] for r in to_arch))}，CC 卡片一起收走）")
        if to_res:
            lines.append(f"· 从归档恢复 {len(to_res)} 个（共 {fmt_size(sum(r['size'] for r in to_res))}）")
        if not messagebox.askyesno("确认应用", "将执行：\n" + "\n".join(lines) + "\n\n继续？", parent=self):
            return

        ok = fail = 0
        msgs = []
        _titles, _cards, card_paths = load_indices()

        def run(items, fn):
            nonlocal ok, fail
            for r in items:
                try:
                    good, why = fn(r)
                except OSError as e:
                    good, why = False, str(e)
                if good:
                    ok += 1
                else:
                    fail += 1
                    msgs.append(f"· {r['title'][:30]}：{why}")

        run(to_arch, lambda r: archive_one(r["project"], r["id"], r["title"], r["last"],
                                           card_paths.get(r["id"], "")))
        run(to_res, lambda r: restore_one(r["project"], r["id"]))

        self.refresh()
        text = f"完成 {ok} 项。"
        if to_arch and to_res:
            text += "归档的会从列表消失、恢复的会重新出现，需重新打开 Claude 桌面端后生效。"
        elif to_arch:
            text += "归档的对话连卡片一起收走，重新打开 Claude 桌面端后不再显示。"
        elif to_res:
            text += "恢复需重新打开 Claude 桌面端后才会出现在列表里。"
        if to_res:
            _t2, live_cards2, _p2 = load_indices()
            no_card = [r for r in to_res if r["id"] not in live_cards2]
            if no_card:
                text += (f"\n注意：恢复的 {len(no_card)} 个会话没有 CCD 卡片（CCD 列表里不会显示），"
                         "回收站/归档里没存卡片、备份索引里也没找到。")
        if fail:
            text += f"\n失败 {fail} 个：\n" + "\n".join(msgs[:10])
        messagebox.showinfo("应用结果", text, parent=self)

    # ---- 删除：移入回收站 ----
    def do_delete(self, rows=None):
        if rows is None:
            rows = [r for r in self.rows if r["id"] in self.checked]
        rows = [r for r in rows if r["state"] in (STATE_LIVE, STATE_ARCHIVED)]
        if not rows:
            messagebox.showinfo("提示", "请先勾选（或选中）要删除的会话。", parent=self)
            return
        if self._guard_running():
            return
        if not messagebox.askyesno(
            "删除 → 回收站",
            f"将把 {len(rows)} 个会话移入回收站（共 {fmt_size(sum(r['size'] for r in rows))}）。\n\n"
            "CC 卡片也会一起收走，列表里不再显示。\n"
            f"{GRACE_DAYS} 天内可在「回收站」窗口还原；\n"
            f"超过 {GRACE_DAYS} 天，每周备份脚本会自动清掉。\n\n继续？",
            parent=self,
        ):
            return
        _titles, _cards, card_paths = load_indices()
        ok = fail = 0
        msgs = []
        for r in rows:
            try:
                good, why = delete_to_recycle(r, card_paths)
            except OSError as e:
                good, why = False, str(e)
            if good:
                ok += 1
            else:
                fail += 1
                msgs.append(f"· {r['title'][:30]}：{why}")
        self.refresh()
        text = f"已移入回收站 {ok} 个，可在「回收站」窗口查看/还原。"
        if fail:
            text += f"\n失败 {fail} 个：\n" + "\n".join(msgs[:10])
        messagebox.showinfo("删除结果", text, parent=self)

    # ---- 打开回收站窗口 ----
    def open_recycle(self):
        if self.recycle_win is not None and self.recycle_win.winfo_exists():
            self.recycle_win.deiconify()
            self.recycle_win.lift()
            self.recycle_win.focus_set()
            self.recycle_win.refresh_data()
            return
        self.recycle_win = RecycleWindow(self)

    # ---- 打开设置窗口 ----
    def open_settings(self):
        if self.settings_win is not None and self.settings_win.winfo_exists():
            self.settings_win.deiconify()
            self.settings_win.lift()
            self.settings_win.focus_set()
            return
        self.settings_win = SettingsWindow(self)


# ---------- 界面层：回收站独立窗口 ----------

class RecycleWindow(tk.Toplevel):
    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.title("回收站 — 已删除的对话")
        self.geometry("1140x520")
        self.minsize(1000, 380)

        self.rows = []
        self.by_id = {}
        self.checked = set()
        self.max_size = 1

        top = ttk.Frame(self, padding=(10, 8))
        top.pack(fill="x")
        self.lbl_sum = ttk.Label(top, text="")
        self.lbl_sum.pack(side="left")
        ttk.Button(top, text="刷新", width=6, command=self.refresh_data).pack(side="right")

        frame = ttk.Frame(self, padding=(10, 0, 10, 6))
        frame.pack(fill="both", expand=True)
        cols = ("chk", "title", "when", "left", "size", "detail", "id")
        heads = ("勾", "标题", "删除时间", "剩余天数", "大小", "详情", "编号")
        tree = ttk.Treeview(frame, columns=cols, show="headings", selectmode="extended")
        self.tree = tree
        for c, h in zip(cols, heads):
            tree.heading(c, text=h)
        tree.column("chk", width=36, anchor="center", stretch=False)
        tree.column("title", width=330, anchor="w")
        tree.column("when", width=130, anchor="center", stretch=False)
        tree.column("left", width=100, anchor="center", stretch=False)
        tree.column("size", width=185, anchor="w", stretch=False)
        tree.column("detail", width=215, anchor="w", stretch=False)
        tree.column("id", width=90, anchor="center", stretch=False)
        sb = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        tree.tag_configure("deleted", foreground="#a05a1a")
        tree.tag_configure("pending", background="#fff2b3")
        tree.bind("<Button-1>", self._on_click)
        tree.bind("<space>", self._on_space)
        tree.bind("<Button-3>", self._on_right_click)

        bottom = ttk.Frame(self, padding=(10, 0, 10, 10))
        bottom.pack(fill="x")
        ttk.Button(bottom, text="全选", command=lambda: self._check_all(True)).pack(side="left")
        ttk.Button(bottom, text="全不选", command=lambda: self._check_all(False)).pack(side="left", padx=6)
        ttk.Button(bottom, text="清空回收站", command=self.do_empty).pack(side="right")
        ttk.Button(bottom, text="彻底删除所选", command=self.do_purge).pack(side="right", padx=6)
        ttk.Button(bottom, text="还原所选", command=self.do_restore).pack(side="right")

        self.refresh_data()

    # ---- 数据 ----
    def refresh_data(self):
        self.checked.clear()
        self.rows = [r for r in scan_all() if r["state"] == STATE_DELETED]
        self.rows.sort(key=lambda r: r.get("when", ""), reverse=True)  # 最近删的在上面
        self.by_id = {r["id"]: r for r in self.rows}
        self.max_size = max((r["size"] for r in self.rows), default=1) or 1
        self.tree.delete(*self.tree.get_children())
        for r in self.rows:
            self.tree.insert("", "end", iid=r["id"], values=self._values(r), tags=self._tags(r))
        self._update_summary()

    def _bar(self, size):
        filled = int(round(BAR_CELLS * size / self.max_size)) if self.max_size else 0
        if size > 0 and filled == 0:
            filled = 1
        return "█" * filled + "░" * (BAR_CELLS - filled)

    def _detail(self, r):
        parts = []
        if r["has_sub"]:
            parts.append("含子代理")
        parts.append("卡片已收存" if r["card_saved"] else "未带卡片")
        return " · ".join(parts)

    def _values(self, r):
        checked = r["id"] in self.checked
        mark = "☑" if checked else "☐"
        dl = days_left(r["when"])
        left = f"剩 {dl} 天" if dl is not None else "—"
        return (
            mark, r["title"], r["when"][5:16] if r["when"] else "—", left,
            f"{self._bar(r['size'])} {fmt_size(r['size'])}",
            self._detail(r), r["id"][:8],
        )

    def _tags(self, r):
        return ["deleted", "pending"] if r["id"] in self.checked else ["deleted"]

    def _render_row(self, rid):
        r = self.by_id[rid]
        self.tree.item(rid, values=self._values(r), tags=self._tags(r))

    def _update_summary(self):
        total = sum(r["size"] for r in self.rows)
        self.lbl_sum.config(text=(
            f"回收站 {len(self.rows)} 个 · {fmt_size(total)}　｜　"
            f"删除超过 {GRACE_DAYS} 天将自动彻底清理　｜　已勾选 {len(self.checked)} 个"
        ))

    # ---- 勾选 ----
    def _on_click(self, event):
        row = self.tree.identify_row(event.y)
        col = self.tree.identify_column(event.x)
        if not row:
            return
        if col == "#1":
            self._toggle(row)
            return "break"

    def _on_space(self, _event):
        for row in self.tree.selection() or ():
            self._toggle(row)
        return "break"

    def _on_right_click(self, event):
        row = self.tree.identify_row(event.y)
        if not row:
            return
        if row not in self.tree.selection():
            self.tree.selection_set(row)
        sel = [self.by_id[i] for i in self.tree.selection() if i in self.by_id]
        if not sel:
            return
        menu = tk.Menu(self, tearoff=0)
        if all(r["id"] in self.checked for r in sel):
            menu.add_command(label="取消勾选所选", command=lambda: self._set_selection(False))
        else:
            menu.add_command(label="勾选所选", command=lambda: self._set_selection(True))
        menu.add_separator()
        menu.add_command(label="还原所选", command=lambda: self.do_restore(sel))
        menu.add_command(label="彻底删除所选", command=lambda: self.do_purge(sel))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _set_selection(self, on):
        sel = set(self.tree.selection())
        if on:
            self.checked.update(sel)
        else:
            self.checked.difference_update(sel)
        for rid in sel:
            self._render_row(rid)
        self._update_summary()

    def _toggle(self, row):
        if row in self.checked:
            self.checked.discard(row)
        else:
            self.checked.add(row)
        self._render_row(row)
        self._update_summary()

    def _check_all(self, on):
        self.checked.clear()
        if on:
            self.checked.update(r["id"] for r in self.rows)
        for r in self.rows:
            self._render_row(r["id"])
        self._update_summary()

    def _pick(self, rows):
        return rows if rows is not None else [r for r in self.rows if r["id"] in self.checked]

    # ---- 动作 ----
    def _guard(self):
        return self.app._guard_running()

    def do_restore(self, rows=None):
        rows = self._pick(rows)
        if not rows:
            messagebox.showinfo("提示", "请先勾选（或选中）要还原的会话。", parent=self)
            return
        if self._guard():
            return
        if not messagebox.askyesno(
            "确认还原",
            f"将把 {len(rows)} 个会话还原回活跃列表"
            f"（共 {fmt_size(sum(r['size'] for r in rows))}），CC 卡片也一起放回。\n\n继续？",
            parent=self,
        ):
            return
        ok = fail = 0
        for r in rows:
            try:
                good, _ = restore_from_recycle(r["project"], r["id"])
            except OSError:
                good = False
            ok += int(good)
            fail += int(not good)
        self.app.refresh()
        text = f"已还原 {ok} 个，重新打开 Claude 桌面端后出现在列表里。"
        _t2, live_cards2, _p2 = load_indices()
        no_card = [r for r in rows if r["id"] not in live_cards2]
        if no_card:
            text += (f"\n注意：其中 {len(no_card)} 个没有 CCD 卡片（CCD 列表里不会显示），"
                     "回收站里没存卡片、备份索引里也没找到。")
        if fail:
            text += f"\n失败 {fail} 个（可能活跃目录里已有同名会话）。"
        messagebox.showinfo("结果", text, parent=self)

    def do_purge(self, rows=None):
        rows = self._pick(rows)
        if not rows:
            messagebox.showinfo("提示", "请先勾选（或选中）要彻底删除的会话。", parent=self)
            return
        if self._guard():
            return
        if not messagebox.askyesno(
            "彻底删除（不可恢复）",
            f"将彻底删除 {len(rows)} 个会话（共 {fmt_size(sum(r['size'] for r in rows))}），\n"
            "不进 _trash，无法找回。\n\n确定？",
            parent=self,
        ):
            return
        ok = fail = 0
        for r in rows:
            try:
                good, _ = purge_one(r["project"], r["id"])
            except OSError:
                good = False
            ok += int(good)
            fail += int(not good)
        self.app.refresh()
        messagebox.showinfo("结果", f"已彻底删除 {ok} 个" + (f"，失败 {fail} 个" if fail else "。"), parent=self)

    def do_empty(self):
        if not self.rows:
            messagebox.showinfo("提示", "回收站是空的。", parent=self)
            return
        if self._guard():
            return
        if not messagebox.askyesno(
            "清空回收站（不可恢复）",
            f"将彻底删除回收站里的全部 {len(self.rows)} 个会话"
            f"（共 {fmt_size(sum(r['size'] for r in self.rows))}），无法找回。\n\n确定？",
            parent=self,
        ):
            return
        ok = fail = 0
        for r in list(self.rows):
            try:
                good, _ = purge_one(r["project"], r["id"])
            except OSError:
                good = False
            ok += int(good)
            fail += int(not good)
        self.app.refresh()
        messagebox.showinfo("结果", f"回收站已清空：{ok} 个" + (f"，失败 {fail} 个" if fail else "。"), parent=self)


# ---------- 界面层：设置窗口（自动备份与保留规则） ----------

class SettingsWindow(tk.Toplevel):
    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.title("设置 — 备份与保留规则")
        self.geometry("600x500")
        self.resizable(False, False)
        self._running = False
        self._result = None

        body = ttk.Frame(self, padding=16)
        body.pack(fill="both", expand=True)

        ttk.Label(body, text="备份与保留规则", font=("Microsoft YaHei UI", 11, "bold")).pack(anchor="w")

        row1 = ttk.Frame(body)
        row1.pack(fill="x", pady=(12, 2))
        ttk.Label(row1, text="自动备份时间窗：最近").pack(side="left")
        self.var_days = tk.StringVar(value=str(DAYS))
        ttk.Entry(row1, textvariable=self.var_days, width=6).pack(side="left", padx=6)
        ttk.Label(row1, text="天内有活动的对话才备份").pack(side="left")
        ttk.Label(body, text="默认 90 天。超出时间窗的对话不再进入备份（已有备份不会删）。",
                  foreground="#666").pack(anchor="w")

        row2 = ttk.Frame(body)
        row2.pack(fill="x", pady=(12, 2))
        ttk.Label(row2, text="回收站保留：").pack(side="left")
        self.var_grace = tk.StringVar(value=str(GRACE_DAYS))
        ttk.Entry(row2, textvariable=self.var_grace, width=6).pack(side="left", padx=6)
        ttk.Label(row2, text="天后自动彻底清理").pack(side="left")
        ttk.Label(body, text="默认 30 天。同时决定回收站里「剩 N 天」的倒计时。",
                  foreground="#666").pack(anchor="w")

        ttk.Button(body, text="保存规则", command=self.save_rules).pack(anchor="w", pady=(8, 12))

        ttk.Separator(body).pack(fill="x", pady=4)

        ttk.Label(body, text="自动备份计划", font=("Microsoft YaHei UI", 11, "bold")).pack(anchor="w", pady=(8, 0))
        self.lbl_sched = ttk.Label(body, text="")
        self.lbl_sched.pack(anchor="w", pady=(8, 4))
        srow = ttk.Frame(body)
        srow.pack(fill="x")
        ttk.Label(srow, text="每周").pack(side="left")
        self.var_day = tk.StringVar()
        ttk.Combobox(srow, textvariable=self.var_day, state="readonly", width=5,
                     values=[WEEKDAYS_CN[i] for i in range(1, 8)]).pack(side="left", padx=6)
        self.var_time = tk.StringVar()
        ttk.Entry(srow, textvariable=self.var_time, width=7).pack(side="left")
        ttk.Label(srow, text="（HH:MM）").pack(side="left", padx=(4, 8))
        ttk.Button(srow, text="应用计划", command=self.save_schedule).pack(side="left")
        ttk.Label(body, text=f"计划任务名 {TASK_NAME}，修改后立即生效。",
                  foreground="#666").pack(anchor="w", pady=(4, 0))

        ttk.Separator(body).pack(fill="x", pady=12)

        brow = ttk.Frame(body)
        brow.pack(fill="x")
        self.btn_run = ttk.Button(brow, text="立即运行一次备份", command=self.run_now)
        self.btn_run.pack(side="left")
        ttk.Button(brow, text="打开备份文件夹",
                   command=lambda: os.startfile(BACKUP_ROOT)).pack(side="left", padx=8)
        self.lbl_run = ttk.Label(brow, text="", foreground="#666")
        self.lbl_run.pack(side="left", padx=6)
        ttk.Label(body, text=f"备份结果同时写入 {os.path.join(BACKUP_ROOT, 'backup.log')}。",
                  foreground="#666").pack(anchor="w", pady=(8, 0))

        self.load_schedule_display()

    def load_schedule_display(self):
        day, time_s = get_backup_schedule()
        if day is None:
            self.lbl_sched.config(
                text=f"未找到计划任务 {TASK_NAME}，或读取失败。", foreground="#c00")
            self.var_day.set("周日")
            self.var_time.set("21:47")
        else:
            self.lbl_sched.config(text=f"当前：每{WEEKDAYS_CN[day]} {time_s}", foreground="#1a1a1a")
            self.var_day.set(WEEKDAYS_CN[day])
            self.var_time.set(time_s)

    # ---- 保存天数规则 ----
    def save_rules(self):
        global DAYS, GRACE_DAYS
        try:
            days = int(self.var_days.get().strip())
            grace = int(self.var_grace.get().strip())
        except ValueError:
            messagebox.showwarning("格式不对", "天数必须是整数。", parent=self)
            return
        if not (1 <= days <= 3650):
            messagebox.showwarning("超出范围", "备份时间窗请填 1–3650 天。", parent=self)
            return
        if not (1 <= grace <= 365):
            messagebox.showwarning("超出范围", "回收站保留天数请填 1–365 天。", parent=self)
            return
        data = load_settings()
        data["backup_days"] = days
        data["grace_days"] = grace
        try:
            save_settings(data)
        except OSError as e:
            messagebox.showerror("保存失败", str(e), parent=self)
            return
        DAYS, GRACE_DAYS = days, grace
        self.app.refresh()
        messagebox.showinfo(
            "已保存",
            f"备份时间窗 {days} 天，回收站保留 {grace} 天。\n"
            "下次运行备份脚本时生效（「立即运行一次备份」会马上用新规则）。",
            parent=self,
        )

    # ---- 改计划任务 ----
    def save_schedule(self):
        time_s = self.var_time.get().strip()
        if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", time_s):
            messagebox.showwarning("时间格式不对", "请填 HH:MM，例如 21:47。", parent=self)
            return
        day = next((i for i in range(1, 8) if WEEKDAYS_CN[i] == self.var_day.get()), None)
        if day is None:
            messagebox.showwarning("请选择星期", "请从下拉框里选一个星期。", parent=self)
            return
        ok, why = set_backup_schedule(day, time_s)
        if not ok:
            messagebox.showerror("设置失败", "修改计划任务失败：\n" + (why or "未知错误"), parent=self)
            return
        self.load_schedule_display()
        messagebox.showinfo("已应用", f"自动备份计划已改为：每{WEEKDAYS_CN[day]} {time_s}。", parent=self)

    # ---- 立即备份 ----
    def run_now(self):
        if self._running:
            return
        self._running = True
        self.btn_run.config(state="disabled")
        self.lbl_run.config(text="备份中…")

        def work():
            try:
                code, out = run_backup_now()
            except OSError as e:
                code, out = -1, str(e)
            self._result = (code, out)

        threading.Thread(target=work, daemon=True).start()
        self.after(100, self._poll_backup)

    def _poll_backup(self):
        if self._result is None:
            if self.winfo_exists():
                self.after(100, self._poll_backup)
            return
        code, out = self._result
        self._result = None
        self._run_done(code, out)

    def _run_done(self, code, out):
        self._running = False
        self.btn_run.config(state="normal")
        lines = [ln for ln in (out or "").splitlines() if ln.strip()]
        tail = "\n".join(lines[-6:]) if lines else f"退出码 {code}"
        self.lbl_run.config(text="完成" if code == 0 else f"失败（退出码 {code}）")
        self.app.refresh()
        if code == 0:
            messagebox.showinfo("备份完成", tail, parent=self)
        else:
            messagebox.showerror("备份失败", tail, parent=self)


def main():
    app = App()
    app.mainloop()


if __name__ == "__main__":
    main()
