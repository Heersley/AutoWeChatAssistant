"""联系人画像数据库管理（支持本机网页编辑，可选私有 Git 仓库同步）。

用法：
    python manage_db.py                     # 启动本地网页管理界面（http://127.0.0.1:8765）
    python manage_db.py ui --port 8765      # 指定端口启动网页管理界面
    python manage_db.py push                # 可选：将 profiles.json 推送到私有 Git 仓库
    python manage_db.py list                # 查看所有人物画像
    python manage_db.py set 名称 --relation 关系 --style 风格 --notes 备注
    python manage_db.py del 名称            # 删除画像
    python manage_db.py history 名称 -n 20  # 查看聊天记录
"""

import argparse
import json
import sys
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from memory_db import MemoryDB, pushProfilesToGit


HTML_PAGE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AutoWeChat 人物档案管理</title>
<style>
  :root { --bg: #f6f7fb; --card: #fff; --line: #e5e7eb; --text: #1f2937; --muted: #6b7280; --accent: #07c160; --danger: #ef4444; }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: "Microsoft YaHei", "PingFang SC", sans-serif; background: var(--bg); color: var(--text); }
  header { background: #fff; border-bottom: 1px solid var(--line); padding: 14px 24px; display: flex; justify-content: space-between; align-items: center; }
  header h1 { margin: 0; font-size: 18px; }
  header span { font-size: 13px; color: var(--muted); }
  main { max-width: 1080px; margin: 20px auto; padding: 0 16px; display: grid; grid-template-columns: 380px 1fr; gap: 18px; }
  @media (max-width: 820px) { main { grid-template-columns: 1fr; } }
  .card { background: var(--card); border: 1px solid var(--line); border-radius: 10px; padding: 16px; }
  h2 { margin: 0 0 12px; font-size: 15px; }
  label { display: block; font-size: 13px; color: var(--muted); margin: 10px 0 4px; }
  input, textarea { width: 100%; padding: 8px 10px; border: 1px solid var(--line); border-radius: 6px; font: inherit; font-size: 14px; }
  textarea { resize: vertical; min-height: 68px; }
  .presets { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
  .chip { border: 1px solid var(--line); background: #f9fafb; border-radius: 999px; padding: 3px 10px; font-size: 12px; cursor: pointer; }
  .chip:hover { border-color: var(--accent); color: var(--accent); }
  .actions { display: flex; gap: 8px; margin-top: 14px; }
  button { border: 0; border-radius: 6px; padding: 8px 14px; font: inherit; font-size: 14px; cursor: pointer; }
  .btn-primary { background: var(--accent); color: #fff; }
  .btn-sync { background: #2563eb; color: #fff; font-weight: 500; }
  .btn-sync:disabled { opacity: .6; cursor: wait; }
  .btn-ghost { background: #f3f4f6; color: var(--text); }
  .btn-danger { background: #fee2e2; color: var(--danger); }
  .header-right { display: flex; align-items: center; gap: 12px; }
  .list { display: flex; flex-direction: column; gap: 10px; }
  .item { border: 1px solid var(--line); border-radius: 8px; padding: 12px; cursor: pointer; transition: border-color .15s; }
  .item:hover { border-color: var(--accent); }
  .item-top { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
  .item-name { font-weight: 600; font-size: 15px; }
  .badge { font-size: 12px; background: #ecfdf5; color: #059669; padding: 2px 8px; border-radius: 999px; }
  .badge-empty { background: #f3f4f6; color: var(--muted); }
  .meta { font-size: 13px; color: var(--muted); margin-top: 6px; line-height: 1.5; white-space: pre-wrap; }
  .toast { position: fixed; right: 20px; bottom: 20px; background: #111827; color: #fff; padding: 10px 16px; border-radius: 8px; font-size: 13px; opacity: 0; transition: opacity .2s; pointer-events: none; }
  .toast.show { opacity: 1; }
  .history-box { margin-top: 14px; border-top: 1px solid var(--line); padding-top: 12px; max-height: 280px; overflow-y: auto; font-size: 13px; }
  .msg { padding: 6px 8px; border-radius: 6px; margin-bottom: 6px; background: #f9fafb; }
  .msg.assistant { background: #ecfdf5; }
  .msg small { color: var(--muted); margin-right: 6px; }
</style>
</head>
<body>
<header>
  <h1>AutoWeChat 人物档案管理</h1>
  <div class="header-right">
    <span id="syncHint">保存后本地立即生效；如使用私有仓库可手动同步</span>
    <button class="btn-sync" id="syncBtn" onclick="syncToServer()">同步到私有仓库（Git Push）</button>
  </div>
</header>
<main>
  <section class="card">
    <h2>新增 / 编辑人物或群聊</h2>
    <label>微信会话显示名（精确匹配好友备注或群名）</label>
    <input id="conv" placeholder="例如：示例群聊 / 示例好友">

    <label>与主人的关系</label>
    <input id="relation" placeholder="例如：铁哥们群 / 室友 / 家人 / 老师 / 对象">
    <div class="presets">
      <span class="chip" onclick="applyPreset('铁哥们/损友', '随便开玩笑、适度毒舌互怼、接梗自然', '熟人不用太客气')">铁哥们</span>
      <span class="chip" onclick="applyPreset('普通同学/同事', '礼貌友好、简短靠谱，不开过火玩笑', '保持礼貌分寸')">同学同事</span>
      <span class="chip" onclick="applyPreset('家人/长辈', '乖巧礼貌、嘴甜暖心、绝不毒舌吐槽', '绝不开玩笑顶嘴')">家人长辈</span>
      <span class="chip" onclick="applyPreset('老师/领导', '正式礼貌、简洁尊重、绝不卖萌或毒舌', '正事直接转告主人稍后回复')">老师领导</span>
      <span class="chip" onclick="applyPreset('亲密朋友/对象', '温柔体贴、活泼撒娇一点，多关心情绪', '语气软一点，别毒舌')">亲密温柔</span>
    </div>

    <label>专属回复风格与分寸</label>
    <textarea id="style" placeholder="例如：可以放开玩梗互怼，别太客气；或：语气乖巧礼貌，绝对不能毒舌"></textarea>

    <label>补充备注 / 称呼 / 禁忌</label>
    <textarea id="notes" placeholder="例如：称呼对方“哥”；喜欢聊游戏和球赛；不要提考试或工作压力"></textarea>

    <div class="actions">
      <button class="btn-primary" onclick="saveProfile()">保存画像</button>
      <button class="btn-ghost" onclick="clearForm()">清空表单</button>
      <button class="btn-danger" onclick="deleteProfile()">删除</button>
    </div>

    <div class="history-box" id="historyBox" style="display:none;">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
        <strong>最近持久化聊天记录</strong>
        <button class="btn-ghost" style="padding:3px 8px;font-size:12px;" onclick="clearHistory()">清空该会话记忆</button>
      </div>
      <div id="historyList"></div>
    </div>
  </section>

  <section class="card">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;">
      <h2 style="margin:0;">已登记的会话（点击卡片编辑）</h2>
      <button class="btn-ghost" style="padding:5px 10px;font-size:13px;" onclick="loadAll()">刷新</button>
    </div>
    <div class="list" id="profileList"></div>
  </section>
</main>
<div class="toast" id="toast"></div>
<script>
function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.classList.add('show');
  setTimeout(() => el.classList.remove('show'), 2200);
}
function applyPreset(rel, style, notes) {
  document.getElementById('relation').value = rel;
  document.getElementById('style').value = style;
  if (!document.getElementById('notes').value.trim()) document.getElementById('notes').value = notes;
}
function clearForm() {
  ['conv', 'relation', 'style', 'notes'].forEach(id => document.getElementById(id).value = '');
  document.getElementById('historyBox').style.display = 'none';
}
async function loadAll() {
  const res = await fetch('/api/profiles');
  const data = await res.json();
  const box = document.getElementById('profileList');
  box.innerHTML = '';
  if (!data.profiles.length) {
    box.innerHTML = '<div class="meta">暂无记录，在左侧填写微信会话显示名并保存即可。</div>';
    return;
  }
  for (const p of data.profiles) {
    const div = document.createElement('div');
    div.className = 'item';
    div.onclick = () => selectProfile(p);
    const configured = p.relation || p.style || p.notes;
    div.innerHTML = `
      <div class="item-top">
        <span class="item-name"></span>
        <span class="badge ${configured ? '' : 'badge-empty'}">${configured ? (p.relation || '已配置') : '未填描述'} · 记忆 ${p.msg_count || 0} 条</span>
      </div>
      <div class="meta"></div>`;
    div.querySelector('.item-name').textContent = p.conversation;
    const parts = [];
    if (p.style) parts.push('风格：' + p.style);
    if (p.notes) parts.push('备注：' + p.notes);
    div.querySelector('.meta').textContent = parts.length ? parts.join('\\n') : '点击补充对此人/群的描述，让助手按对象调整回复风格';
    box.appendChild(div);
  }
}
async function selectProfile(p) {
  document.getElementById('conv').value = p.conversation || '';
  document.getElementById('relation').value = p.relation || '';
  document.getElementById('style').value = p.style || '';
  document.getElementById('notes').value = p.notes || '';
  await loadHistory(p.conversation);
}
async function loadHistory(conv) {
  const box = document.getElementById('historyBox');
  const list = document.getElementById('historyList');
  if (!conv) { box.style.display = 'none'; return; }
  const res = await fetch('/api/history?conversation=' + encodeURIComponent(conv));
  const data = await res.json();
  box.style.display = 'block';
  list.innerHTML = '';
  if (!data.messages.length) {
    list.innerHTML = '<div class="meta">该会话暂无持久化聊天记录。</div>';
    return;
  }
  for (const m of data.messages) {
    const row = document.createElement('div');
    row.className = 'msg ' + m.role;
    const who = m.role === 'assistant' ? '助手' : '对方';
    row.innerHTML = `<small>${m.created_at || ''} [${who}]</small><span></span>`;
    row.querySelector('span').textContent = m.content;
    list.appendChild(row);
  }
}
async function saveProfile() {
  const payload = {
    conversation: document.getElementById('conv').value.trim(),
    relation: document.getElementById('relation').value.trim(),
    style: document.getElementById('style').value.trim(),
    notes: document.getElementById('notes').value.trim(),
  };
  if (!payload.conversation) { toast('请填写微信会话显示名'); return; }
  const res = await fetch('/api/profiles', {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)
  });
  const data = await res.json();
  if (!res.ok) { toast(data.error || '保存失败'); return; }
  toast('已保存「' + payload.conversation + '」到本地');
  document.getElementById('syncHint').textContent = '已保存到本地（私有仓库可按需推送同步）';
  await loadAll();
  await loadHistory(payload.conversation);
}
async function deleteProfile() {
  const conv = document.getElementById('conv').value.trim();
  if (!conv) { toast('请先选择要删除的会话'); return; }
  const res = await fetch('/api/profiles?conversation=' + encodeURIComponent(conv), { method: 'DELETE' });
  if (res.ok) {
    toast('已删除「' + conv + '」画像');
    document.getElementById('syncHint').textContent = '本地已更新（私有仓库可按需推送同步）';
    clearForm();
    await loadAll();
  }
}
async function syncToServer() {
  const btn = document.getElementById('syncBtn');
  const hint = document.getElementById('syncHint');
  btn.disabled = true;
  btn.textContent = '正在推送到 Git 仓库...';
  try {
    const res = await fetch('/api/sync-push', { method: 'POST' });
    const data = await res.json();
    if (res.ok && data.ok) {
      toast(data.message || '已推送到远程仓库');
      hint.textContent = '已同步到远程仓库';
    } else {
      toast(data.error || data.message || '推送失败');
      hint.textContent = data.error || '推送失败，请检查仓库配置或网络';
    }
  } catch (err) {
    toast('请求失败：' + err);
  } finally {
    btn.disabled = false;
    btn.textContent = '同步到私有仓库（Git Push）';
  }
}
async function clearHistory() {
  const conv = document.getElementById('conv').value.trim();
  if (!conv) return;
  const res = await fetch('/api/history?conversation=' + encodeURIComponent(conv), { method: 'DELETE' });
  if (res.ok) { toast('已清空「' + conv + '」聊天记忆'); await loadHistory(conv); await loadAll(); }
}
loadAll();
</script>
</body>
</html>
"""


def seedFromConfig(db):
    configPath = Path(__file__).with_name("config.json")
    if not configPath.exists():
        return
    try:
        cfg = json.loads(configPath.read_text(encoding="utf-8-sig"))
    except Exception:
        return
    seeds = list(cfg.get("groupChats", [])) + list(cfg.get("privateChats", []))
    db.ensureSeedProfiles(seeds)


def makeHandler(db):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _sendJson(self, status, payload):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/":
                body = HTML_PAGE.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path == "/api/profiles":
                profiles = db.listProfiles()
                known = {p["conversation"] for p in profiles}
                for conv in db.listKnownConversations():
                    if conv not in known:
                        msgs = db.recentMessages(conv, limit=1000)
                        profiles.append({
                            "conversation": conv, "relation": "", "style": "", "notes": "",
                            "updated_at": "", "msg_count": len(msgs),
                        })
                self._sendJson(200, {"profiles": profiles})
                return
            if parsed.path == "/api/history":
                qs = urllib.parse.parse_qs(parsed.query)
                conv = (qs.get("conversation") or [""])[0].strip()
                msgs = db.recentMessages(conv, limit=50) if conv else []
                self._sendJson(200, {"messages": msgs})
                return
            self._sendJson(404, {"error": "not found"})

        def do_POST(self):
            path = urllib.parse.urlparse(self.path).path
            if path == "/api/sync-push":
                ok, message = pushProfilesToGit(db)
                self._sendJson(200 if ok else 500, {"ok": ok, "message": message, "error": "" if ok else message})
                return
            if path != "/api/profiles":
                self._sendJson(404, {"error": "not found"})
                return
            length = int(self.headers.get("Content-Length", "0") or "0")
            try:
                data = json.loads(self.rfile.read(length).decode("utf-8"))
                db.upsertProfile(
                    data.get("conversation", ""),
                    data.get("relation", ""),
                    data.get("style", ""),
                    data.get("notes", ""),
                )
            except Exception as error:
                self._sendJson(400, {"error": str(error)})
                return
            self._sendJson(200, {"ok": True})

        def do_DELETE(self):
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            conv = (qs.get("conversation") or [""])[0].strip()
            if parsed.path == "/api/profiles":
                db.deleteProfile(conv)
                self._sendJson(200, {"ok": True})
                return
            if parsed.path == "/api/history":
                db.clearHistory(conv)
                self._sendJson(200, {"ok": True})
                return
            self._sendJson(404, {"error": "not found"})

    return Handler


def runUi(db, port, noBrowser=False):
    server = ThreadingHTTPServer(("127.0.0.1", port), makeHandler(db))
    url = f"http://127.0.0.1:{port}/"
    print(f"人物档案管理页面已启动：{url}（按 Ctrl+C 关闭）", flush=True)
    if not noBrowser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已关闭管理页面。")
    finally:
        server.server_close()


def main():
    parser = argparse.ArgumentParser(description="AutoWeChat 人物档案数据库管理（contacts.db）")
    sub = parser.add_subparsers(dest="command")

    ui = sub.add_parser("ui", help="打开本地网页可视化管理界面")
    ui.add_argument("--port", type=int, default=8765)
    ui.add_argument("--no-browser", action="store_true")

    sub.add_parser("push", help="可选：将 profiles.json 提交并推送到私有 Git 仓库")

    sub.add_parser("list", help="列出所有人物画像")

    setter = sub.add_parser("set", help="新增或更新人物画像")
    setter.add_argument("conversation", help="精确微信会话显示名")
    setter.add_argument("--relation", default="", help="与主人关系")
    setter.add_argument("--style", default="", help="专属回复风格")
    setter.add_argument("--notes", default="", help="备注与禁忌")

    deleter = sub.add_parser("del", help="删除人物画像")
    deleter.add_argument("conversation")

    hist = sub.add_parser("history", help="查看持久化聊天记录")
    hist.add_argument("conversation")
    hist.add_argument("-n", type=int, default=20)

    args = parser.parse_args()
    db = MemoryDB()
    seedFromConfig(db)

    if args.command in (None, "ui"):
        port = getattr(args, "port", 8765)
        noBrowser = getattr(args, "no_browser", False)
        runUi(db, port, noBrowser=noBrowser)
        return 0
    if args.command == "push":
        ok, message = pushProfilesToGit(db)
        print(message)
        return 0 if ok else 1
    if args.command == "list":
        profiles = db.listProfiles()
        if not profiles:
            print("暂无人物画像。")
            return 0
        for p in profiles:
            print(f"- {p['conversation']} | 关系: {p['relation'] or '-'} | 风格: {p['style'] or '-'} | 备注: {p['notes'] or '-'} | 记忆: {p['msg_count']} 条")
        return 0
    if args.command == "set":
        db.upsertProfile(args.conversation, args.relation, args.style, args.notes)
        print(f"已保存「{args.conversation}」的人物画像。")
        return 0
    if args.command == "del":
        ok = db.deleteProfile(args.conversation)
        print(f"已删除「{args.conversation}」。" if ok else f"未找到「{args.conversation}」。")
        return 0
    if args.command == "history":
        rows = db.recentMessages(args.conversation, limit=args.n)
        if not rows:
            print(f"「{args.conversation}」暂无记录。")
            return 0
        for row in rows:
            who = "助手" if row["role"] == "assistant" else "对方"
            print(f"[{row['created_at']}] {who}: {row['content']}")
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
