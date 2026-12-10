"""PeakTome 极简本地统一控制台：零依赖 SSE 事件中心 + 白名单配置 + 状态/维护接口 + 内嵌前端。

仅绑定 127.0.0.1，绝不把 .env 原样吐给前端；敏感字段只写不回显明文。
"""
from __future__ import annotations

import json
import os
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


class ConsoleHub:
    """内存环形缓冲 + 订阅者单向分发（线程安全，仅 SSE 用）。"""

    def __init__(self, max_events: int = 200) -> None:
        self._events: deque[dict[str, Any]] = deque(maxlen=max_events)
        self._subscribers: set[queue.Queue[dict[str, Any]]] = set()
        self._lock = threading.Lock()

    def publish(self, event: dict[str, Any]) -> None:
        with self._lock:
            self._events.append(event)
            stale: list[queue.Queue[dict[str, Any]]] = []
            for sub in self._subscribers:
                try:
                    sub.put_nowait(event)
                except queue.Full:
                    stale.append(sub)
            for sub in stale:
                self._subscribers.discard(sub)

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._events)

    def subscribe(self) -> "queue.Queue[dict[str, Any]]":
        sub: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=512)
        with self._lock:
            self._subscribers.add(sub)
        return sub

    def unsubscribe(self, sub: "queue.Queue[dict[str, Any]]") -> None:
        with self._lock:
            self._subscribers.discard(sub)


# ---- 白名单配置 ----

@dataclass(frozen=True)
class ConfigField:
    key: str
    hot: bool          # True = 下一条任务立即生效（config_loader 重读）；False = 需重启 watch
    secret: bool = False
    csv: bool = False


CONFIG_FIELDS: tuple[ConfigField, ...] = (
    ConfigField("LLM_API_KEY", hot=True, secret=True),
    ConfigField("LLM_BASE_URL", hot=True),
    ConfigField("LLM_MODEL", hot=True),
    ConfigField("ASR_ENGINE", hot=True),
    ConfigField("ASR_FALLBACK_ENGINES", hot=True, csv=True),
    ConfigField("CLIPBOARD_IGNORE_PLATFORMS", hot=True, csv=True),
    ConfigField("OBSIDIAN_VAULT_DIR", hot=False),
    ConfigField("TIKTOK_DOWNLOAD_DIR", hot=False),
    ConfigField("YTDLP_COOKIES_FROM_BROWSER", hot=False),
    ConfigField("YTDLP_COOKIEFILE", hot=False),
    ConfigField("YTDLP_NO_CHECK_CERTIFICATE", hot=False),
)

_CONFIG_FIELD_BY_KEY = {f.key: f for f in CONFIG_FIELDS}


def mask_api_key(value: str) -> str:
    """打码：保留前 3 字符（sk-）与末 4 字符，如 sk-****1234。"""
    v = (value or "").strip()
    if not v:
        return ""
    if len(v) <= 8:
        return "*" * len(v)
    return v[:3] + "****" + v[-4:]


def _now_epoch() -> int:
    return int(time.time())


def update_env_file(env_path: Path, updates: dict[str, str]) -> set[str]:
    """把白名单字段写回 .env（保留其他行与注释），原子替换，返回已写入的键。"""
    lines: list[str] = []
    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines()
    applied: set[str] = set()
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            out.append(line)
            continue
        key = line.split("=", 1)[0].strip()
        if key in updates:
            out.append(f"{key}={updates[key]}")
            applied.add(key)
            continue
        out.append(line)
    for key, val in updates.items():
        if key not in applied:
            out.append(f"{key}={val}")
            applied.add(key)
    tmp = env_path.with_name(env_path.name + ".tmp")
    tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
    os.replace(tmp, env_path)
    return applied


def query_items_by_status(db_path: Path, status: str, limit: int = 200) -> list[dict[str, Any]]:
    """按状态筛选 items（completed / failed / processing），返回精简列表，不读笔记正文。"""
    import sqlite3

    if not db_path.exists():
        return []
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        if status == "completed":
            where = "asr_status='done' AND note_status='done'"
        elif status == "failed":
            where = "asr_status='failed' OR note_status='failed'"
        else:
            where = "NOT (asr_status='done' AND note_status='done') AND asr_status!='failed' AND note_status!='failed'"
        rows = conn.execute(
            f"SELECT platform, platform_id, title, note_path, updated_at, asr_status, note_status "
            f"FROM items WHERE {where} ORDER BY updated_at DESC LIMIT {int(limit)}"
        ).fetchall()
        result: list[dict[str, Any]] = []
        for r in rows:
            if r["asr_status"] == "failed" or r["note_status"] == "failed":
                s = "failed"
            elif r["asr_status"] == "done" and r["note_status"] == "done":
                s = "completed"
            else:
                s = "processing"
            result.append({
                "platform": r["platform"],
                "platform_id": r["platform_id"],
                "title": r["title"],
                "note_path": r["note_path"],
                "status": s,
                "updated_at": r["updated_at"],
            })
        return result
    finally:
        conn.close()


class ConsoleBackend:
    """控制台后端：汇聚配置读写、条目列表、维护动作与重试逻辑。所有动作只读/只写白名单。"""

    def __init__(
        self,
        *,
        hub: ConsoleHub,
        get_cfg: Callable[[], Any],
        env_path: Path,
        list_items: Callable[[str], list[dict[str, Any]]],
        run_doctor_action: Callable[[], dict[str, Any]],
        run_backup_action: Callable[[], dict[str, Any]],
        trigger_sync_douyin: Callable[[], dict[str, Any]],
        retry_task: Callable[[str, str], bool],
        get_queue_status: Callable[[], dict[str, Any]],
    ) -> None:
        self.hub = hub
        self._get_cfg = get_cfg
        self._env_path = env_path
        self._list_items = list_items
        self._run_doctor_action = run_doctor_action
        self._run_backup_action = run_backup_action
        self._trigger_sync_douyin = trigger_sync_douyin
        self._retry_task = retry_task
        self._get_queue_status = get_queue_status
        self._doctor_cache: dict[str, Any] | None = None
        self._checked_at: int | None = None

    def get_config(self) -> dict[str, Any]:
        cfg = self._get_cfg()
        raw = {
            "LLM_API_KEY": getattr(cfg, "llm_api_key", "") or "",
            "LLM_BASE_URL": getattr(cfg, "llm_base_url", "") or "",
            "LLM_MODEL": getattr(cfg, "llm_model", "") or "",
            "ASR_ENGINE": getattr(cfg, "asr_engine", "") or "",
            "ASR_FALLBACK_ENGINES": ",".join(getattr(cfg, "asr_fallback_engines", ()) or ()),
            "CLIPBOARD_IGNORE_PLATFORMS": ",".join(getattr(cfg, "clipboard_ignore_platforms", ()) or ()),
            "OBSIDIAN_VAULT_DIR": str(getattr(cfg, "vault_dir", "") or ""),
            "TIKTOK_DOWNLOAD_DIR": os.environ.get("TIKTOK_DOWNLOAD_DIR", "") or "",
            "YTDLP_COOKIES_FROM_BROWSER": getattr(cfg, "ytdlp_cookies_from_browser", "") or "",
            "YTDLP_COOKIEFILE": getattr(cfg, "ytdlp_cookiefile", "") or "",
            "YTDLP_NO_CHECK_CERTIFICATE": "true" if getattr(cfg, "ytdlp_no_check_certificate", False) else "false",
        }
        fields: list[dict[str, Any]] = []
        for f in CONFIG_FIELDS:
            val = raw.get(f.key, "")
            shown = mask_api_key(val) if f.secret else val
            fields.append(
                {
                    "key": f.key,
                    "value": shown,
                    "masked": f.secret,
                    "hot": f.hot,
                    "csv": f.csv,
                }
            )
        return {"fields": fields}

    def set_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        cleaned: dict[str, str] = {}
        rejected: list[str] = []
        for f in CONFIG_FIELDS:
            if f.key not in updates:
                continue
            val = updates[f.key]
            if not isinstance(val, str):
                rejected.append(f.key)
                continue
            val = val.strip()
            if f.secret and (not val or mask_api_key(val) == val or val.startswith("sk-****")):
                # 打码值或留空 → 保留原值，不回写
                continue
            if f.csv:
                val = ",".join(x.strip() for x in val.split(",") if x.strip())
            cleaned[f.key] = val
        if not cleaned:
            return {"saved": False, "applied": [], "rejected": rejected, "note": "无有效变更"}
        applied = sorted(update_env_file(self._env_path, cleaned))
        hot_keys = [k for k in applied if _CONFIG_FIELD_BY_KEY[k].hot]
        restart_keys = [k for k in applied if not _CONFIG_FIELD_BY_KEY[k].hot]
        return {
            "saved": True,
            "applied": applied,
            "rejected": rejected,
            "hot": hot_keys,
            "restart": restart_keys,
        }

    def list_items(self, status: str) -> list[dict[str, Any]]:
        return self._list_items(status)

    def run_doctor(self) -> dict[str, Any]:
        result = self._run_doctor_action()
        self._doctor_cache = result
        self._checked_at = _now_epoch()
        self.hub.publish({"type": "doctor", "doctor": result, "checked_at": self._checked_at})
        return result

    def run_backup(self) -> dict[str, Any]:
        return self._run_backup_action()

    def sync_douyin(self) -> dict[str, Any]:
        return self._trigger_sync_douyin()

    def retry(self, platform: str, platform_id: str) -> bool:
        return self._retry_task(platform, platform_id)

    def status(self) -> dict[str, Any]:
        # 只读缓存：绝不在此同步执行全套 doctor（结果走 run_doctor 的缓存）
        queue = self._get_queue_status()
        if self._doctor_cache is None:
            doctor = {"overall_status": "unchecked", "checked_at": None}
            health = "unknown"
        else:
            doctor = {**self._doctor_cache, "checked_at": self._checked_at}
            overall = doctor.get("overall_status", "UNKNOWN")
            health = "ok" if overall == "PASS" else ("fail" if overall == "FAIL" else "degraded")
        return {"doctor": doctor, "queue": queue, "health": health}


INDEX_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>PeakTome 控制台</title>
<style>
  body{font-family:system-ui,sans-serif;max-width:940px;margin:0 auto;padding:16px;background:#111;color:#eee}
  h1{font-size:20px}.card{background:#1a1a1a;border:1px solid #333;border-radius:8px;padding:14px;margin-bottom:14px}
  h3{margin:0 0 10px;font-size:15px}input,button,select{background:#222;color:#eee;border:1px solid #444;border-radius:6px;padding:8px 10px}
  button{cursor:pointer}button:hover{background:#333}.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
  .log{background:#0a0a0a;font-family:ui-monospace,monospace;font-size:12px;height:260px;overflow-y:auto;padding:8px;border-radius:6px;white-space:pre-wrap}
  .dot{display:inline-block;width:10px;height:10px;border-radius:50%;background:#555}.dot.ok{background:#3c3}.dot.warn{background:#ca0}.dot.fail{background:#c33}
  .task{border:1px solid #333;border-radius:6px;padding:8px;margin-bottom:8px}.muted{color:#888;font-size:12px}
  label{display:block;margin:8px 0 2px;font-size:13px;color:#aaa}table{width:100%;border-collapse:collapse;font-size:13px}
  td,th{text-align:left;padding:6px 8px;border-bottom:1px solid #333}.tag{display:inline-block;padding:2px 6px;border-radius:4px;font-size:12px}
  .tag.processing{background:#334}.tag.failed{background:#433}.tag.completed{background:#243}
  .cfg-field input{width:100%;box-sizing:border-box}.hint{color:#777;font-size:12px}
</style>
</head>
<body>
<h1>PeakTome 控制台</h1>

<div class="card">
  <div class="row">
    <input id="url" placeholder="粘贴视频链接（抖音 / YouTube / Bilibili）…" style="flex:1">
    <button id="submit">投递</button>
  </div>
  <div class="muted" style="margin-top:6px">桌面控制台 · 手机端刷到的视频可直接把链接粘贴到这里投递，或通过浏览器插件一键收取</div>
  <div class="row" style="margin-top:8px;cursor:pointer" id="health-row" title="点击重新体检"><span class="dot" id="health-dot"></span> <span id="health-text" class="muted">连接中…</span></div>
</div>

<div class="card">
  <h3>实时队列与日志</h3>
  <div id="tasks"></div>
  <div class="log" id="log"></div>
</div>

<div class="card">
  <h3>配置中心</h3>
  <div id="config"></div>
  <button id="save-config">保存配置</button>
  <div class="muted" id="config-msg"></div>
</div>

<div class="card">
  <h3>状态与维护</h3>
  <div class="row" style="margin-bottom:8px">
    <button data-status="processing">处理中</button>
    <button data-status="failed">失败</button>
    <button data-status="completed">已完成</button>
    <span style="flex:1"></span>
    <button id="doctor">运行体检</button>
    <button id="backup">一键备份</button>
    <button id="sync">同步抖音本地目录</button>
  </div>
  <table><thead><tr><th>标题</th><th>平台</th><th>状态</th><th>更新时间</th><th></th></tr></thead><tbody id="items"></tbody></table>
</div>

<script>
const $ = (s) => document.querySelector(s);
const log = $('#log');
function logLine(t) { const d = document.createElement('div'); d.textContent = t; log.appendChild(d); log.scrollTop = log.scrollHeight; }

function statusTag(s) {
  const map = {processing:'处理中', failed:'失败', completed:'已完成', pending:'排队中'};
  return '<span class="tag ' + s + '">' + (map[s] || s) + '</span>';
}

// SSE 连接（自动重连）
function connectSSE() {
  const es = new EventSource('/api/events');
  es.onmessage = (e) => {
    let ev; try { ev = JSON.parse(e.data); } catch (_) { return; }
    if (ev.type === 'snapshot') { $('#log').textContent = ''; (ev.events || []).forEach(x => logLine(x.ts + ' ' + x.msg)); }
    else if (ev.type === 'log') { logLine(ev.ts + ' ' + ev.msg); }
    else if (ev.type === 'status') { renderTasks(ev.tasks || []); }
    else if (ev.type === 'doctor') { renderHealth({doctor: Object.assign({}, ev.doctor, {checked_at: ev.checked_at})}); }
  };
  es.onerror = () => { es.close(); setTimeout(connectSSE, 2000); };
}
connectSSE();

function renderTasks(tasks) {
  const box = $('#tasks');
  box.innerHTML = tasks.map(t => {
    const retry = t.status === 'failed' ? '<button data-retry="' + t.platform + ':' + t.platform_id + '" style="margin-left:8px">一键重试</button>' : '';
    return '<div class="task">' + statusTag(t.status) + ' <b>' + (t.title || t.url || t.platform_id) + '</b> ' + retry + '<div class="muted">' + t.msg + '</div></div>';
  }).join('');
  box.querySelectorAll('[data-retry]').forEach(b => b.onclick = () => {
    const [p, id] = b.dataset.retry.split(':');
    fetch('/api/tasks/' + id + '/retry?platform=' + p, {method:'POST'}).then(r => r.json()).then(j => logLine('[重试] ' + JSON.stringify(j)));
  });
}

// 投递
$('#submit').onclick = async () => {
  const url = $('#url').value.trim();
  if (!url) return;
  const r = await fetch('/api/ingest', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({url})});
  const j = await r.json();
  logLine('[投递] ' + JSON.stringify(j));
  $('#url').value = '';
};

// 健康灯
function ago(ts) {
  if (!ts) return '未体检';
  const s = Math.floor(Date.now()/1000 - ts);
  if (s < 60) return s + ' 秒前';
  if (s < 3600) return Math.floor(s/60) + ' 分钟前';
  return Math.floor(s/3600) + ' 小时前';
}
function renderHealth(j) {
  const d = $('#health-dot'); const t = $('#health-text');
  const doc = j.doctor || {};
  const st = doc.overall_status;
  if (!st || st === 'unchecked') { d.className = 'dot'; t.textContent = '未体检，点击检查'; return; }
  d.className = 'dot ' + (st === 'PASS' ? 'ok' : st === 'FAIL' ? 'fail' : 'warn');
  t.textContent = 'doctor: ' + st + ' · 上次体检：' + ago(doc.checked_at);
}
async function refreshStatus() {
  try { renderHealth(await (await fetch('/api/status')).json()); } catch (_) {}
}
refreshStatus(); setInterval(refreshStatus, 10000);
$('#health-row').onclick = async () => {
  $('#health-text').textContent = '体检中…';
  try { await fetch('/api/actions/doctor', {method:'POST'}); } catch (_) {}
  await refreshStatus();
};

// 配置
async function loadConfig() {
  const j = await (await fetch('/api/config')).json();
  const box = $('#config');
  box.innerHTML = j.fields.map(f => {
    const hint = f.masked ? '<div class="hint">以 sk- 开头，保存后仅显示打码值；留空或打码值表示不修改</div>'
      : (f.hot ? '<div class="hint">热加载：下一条任务立即生效</div>' : '<div class="hint">结构性配置：保存后需重启 peaktome watch</div>');
    return '<label>' + f.key + '</label><div class="cfg-field"><input data-key="' + f.key + '" value="' + f.value.replace(/"/g, '&quot;') + '"></div>' + hint;
  }).join('');
}
loadConfig();
$('#save-config').onclick = async () => {
  const body = {};
  document.querySelectorAll('#config input').forEach(i => body[i.dataset.key] = i.value);
  const j = await (await fetch('/api/config', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)})).json();
  const msg = j.saved
    ? '已保存: ' + j.applied.join(', ') + (j.hot && j.hot.length ? '（下一条任务立即生效）' : '') + (j.restart && j.restart.length ? '（' + j.restart.join(', ') + ' 需重启 watch）' : '')
    : '未变更或无效';
  $('#config-msg').textContent = msg;
  loadConfig();
};

// 状态列表
let currentStatus = 'processing';
async function loadItems() {
  const j = await (await fetch('/api/items?status=' + currentStatus)).json();
  const body = $('#items');
  body.innerHTML = (j.items || []).map(it => {
    const open = it.note_path ? '<a href="obsidian://open?path=' + encodeURIComponent(it.note_path) + '">在 Obsidian 中打开</a>' : '';
    return '<tr><td>' + it.title + '</td><td>' + it.platform + '</td><td>' + statusTag(it.status) + '</td><td>' + it.updated_at + '</td><td>' + open + '</td></tr>';
  }).join('') || '<tr><td colspan="5" class="muted">暂无数据</td></tr>';
}
loadItems();
document.querySelectorAll('[data-status]').forEach(b => b.onclick = () => { currentStatus = b.dataset.status; loadItems(); });

// 维护动作
async function act(path) {
  const j = await (await fetch(path, {method:'POST'})).json();
  logLine('[动作] ' + path + ' -> ' + JSON.stringify(j));
  if (path === '/api/actions/doctor') { await refreshStatus(); }
}
$('#doctor').onclick = () => act('/api/actions/doctor');
$('#backup').onclick = () => act('/api/actions/backup');
$('#sync').onclick = () => act('/api/actions/sync-douyin');
</script>
</body>
</html>
"""
