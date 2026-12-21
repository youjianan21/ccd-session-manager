# ccd-session-manager

Claude Code / Claude 桌面端（CCD）会话的自动备份、归档、恢复与回收站管理工具（Windows）。

## 为什么需要它

Claude Code 默认只保留 30 天以内的会话记录（`cleanupPeriodDays` 未设置时）。过期后，Claude 桌面端 recents 里的对话卡片还在，但点开会显示「暂无消息」——对话正文已经被删掉了。

本工具做两件事：

1. **自动备份**（`cc_backup.py` + Windows 计划任务）：把最近 N 天有活动的会话正文（原始 jsonl + 可读 Markdown）和 memory 记忆文件增量复制到备份目录。
2. **图形界面管理**（`session_manager.py`，「CCD 对话管理器」）：把对话归档 / 恢复 / 删除到备份目录，带回收站、备份规则和计划任务设置。

## 文件说明

| 文件 | 作用 |
|---|---|
| `session_manager.py` | 图形界面「CCD 对话管理器」：活跃/已归档列表、归档/恢复、删除到回收站、回收站窗口、设置窗口 |
| `cc_backup.py` | 自动备份脚本：raw jsonl + Markdown + 索引 + memory，清理过期回收站 |
| `restore_sessions.py` | 把备份中缺失的会话恢复回 CCD（只补缺失，不覆盖现有） |
| `start_manager.cmd` | 启动图形界面（双击） |
| `run_backup.cmd` | 手动执行一次备份（计划任务也调用它） |
| `restore_sessions.cmd` | 恢复缺失会话（运行前须完全退出 Claude 桌面端） |

## 环境要求

- Windows 10 / 11
- Python 3.10+（需要自带 tkinter，python.org 安装包默认包含）
- 已安装并使用过的 Claude 桌面端（CCD，Windows 版）

## 安装与配置

1. 把本仓库下载 / 克隆到任意目录。
2. **备份目录**：默认 `~/ccd-backup`（即 `C:\Users\<你>\ccd-backup`）。想放到别处（例如 D 盘），设置环境变量 `CCD_BACKUP_ROOT`：

   ```bat
   setx CCD_BACKUP_ROOT "D:\cc-backup"
   ```

   三个脚本都读取这个变量；设置后需要重新打开终端 / 重新启动图形界面才生效。
3. `run_backup.cmd`、`restore_sessions.cmd`、`start_manager.cmd` 默认调用 PATH 里的 `python` / `pythonw`。如果 Python 不在 PATH，把 cmd 里的 `python` / `pythonw` 改成完整路径（如 `C:\Python312\python.exe`）。
4. 注册每周自动备份（PowerShell，路径按实际改写）：

   ```powershell
   $dir = "D:\ccd-session-manager"
   $a = New-ScheduledTaskAction -Execute "$dir\run_backup.cmd"
   $t = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Sunday -At 21:47
   Register-ScheduledTask -TaskName "CC_Session_Backup" -Action $a -Trigger $t -Force
   ```

   计划任务的名字必须是 `CC_Session_Backup`，图形界面的「设置」里改时间和「立即运行一次备份」靠这个名字找到它。

## 使用

- **打开管理器**：双击 `start_manager.cmd`。
  - 主列表是活跃 + 已归档的对话，勾选后点「应用」归档 / 恢复，右键可直接操作。
  - 顶部「删除」把对话移入回收站；「回收站」窗口可还原或彻底删除。
  - 「设置」可改备份时间窗、回收站保留天数、计划任务时间、立即运行一次备份。
- **手动备份**：双击 `run_backup.cmd`。
- **恢复缺失会话**：完全退出 Claude 桌面端后双击 `restore_sessions.cmd`。
- **归档 / 恢复 / 删除前必须完全退出 Claude 桌面端**（界面会检测并拦下）。

## 备份目录结构

```
<备份目录>\
├─ raw\         原始会话记录 <cliSessionId>.jsonl（完整，可恢复回 CCD）
├─ md\          可读版 <标题>_<id前8位>.md（剔除工具返回的图片/base64）
├─ index\       会话索引 local_<sessionId>.json
├─ memory\      <项目目录名>\*.md —— memory 记忆文件
├─ archive\     手动归档的会话（正文 + 子代理 + card.json），不过期
├─ recycle\     回收站（正文 + 子代理 + card.json），超过 grace_days 后清入 _trash
├─ _trash\      改名残留的旧 md、过期回收站条目，可随时删除
├─ settings.json  规则（可选）：backup_days=备份时间窗、grace_days=回收站保留天数
├─ backup.log   每次备份的记录
├─ last_run.txt 上次备份的统计
└─ deleted_tracking.json  已删除会话的观察名单
```

## 工作原理与安全规则

- **两份存储**：对话正文在 `~/.claude/projects/<编码后的工作目录>/<cliSessionId>.jsonl`；CCD 的卡片在 `%LOCALAPPDATA%\Claude-3p\claude-code-sessions\**\local_<sessionId>.json`，靠 `cliSessionId` 字段关联正文。
- **归档 / 恢复 / 删除都连卡片一起搬**（在条目里存成 `card.json`）。只搬正文不搬卡片的话，CCD 打开归档后的卡片会发现正文不存在、报 "no longer exists, starting fresh" 并把卡片关联清掉，对话永久显示「暂无消息」。
- **恢复只补缺失**：只恢复「卡片还在但正文丢了」的会话，绝不覆盖现有正文（现有记录可能比备份新）；用户主动删除的会话不会被复活。
- **删除宽限期**：在 CCD 里删掉的对话，备份副本保留 `grace_days` 天（默认 30），期满由备份脚本清入 `_trash`。
- **备份规则**：最近 `backup_days` 天（默认 90）有活动的会话才备份；已备份且没变化的不重复拷。
- 脚本不联网，所有数据只留在本机。

## 注意事项与限制

- CCD 内部存储结构（`Claude-3p` 目录、`local_*.json` 字段）属于未公开实现，可能随版本变化；升级后若失效，优先检查这些路径假设。
- 仅支持 Windows（依赖 `tasklist`、PowerShell 计划任务、`os.startfile`）。
- 页面提到的「回收站」是备份目录里的 `recycle\`，不是 Windows 回收站。
