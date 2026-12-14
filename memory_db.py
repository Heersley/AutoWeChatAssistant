"""SQLite 联系人画像与聊天记录存储（contacts.db）及可选的 profiles.json 同步。

- 聊天记录保存在本机 contacts.db（不提交 Git）；
- 人物/群聊画像同时镜像到本机 profiles.json（默认在 .gitignore 中以防隐私泄露）；
- 若个人部署在私有 Git 仓库，可按需取消忽略 profiles.json 并在 config.json 中设置
  profileSyncSeconds > 0 以启用跨机器静默同步。
"""

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


defaultDbPath = Path(__file__).with_name("contacts.db")
defaultProfilesJsonPath = Path(__file__).with_name("profiles.json")


@dataclass
class ContactProfile:
    conversation: str
    relation: str = ""
    style: str = ""
    notes: str = ""
    updatedAt: str = ""

    def hasContent(self):
        return bool(self.relation or self.style or self.notes)


def _jsonDigest(rawBytes):
    return hashlib.sha256(rawBytes.replace(b"\r\n", b"\n")).hexdigest()


class MemoryDB:
    def __init__(self, path=None, jsonPath=None):
        self.path = Path(path) if path else defaultDbPath
        if jsonPath is False:
            self.jsonPath = None
        elif jsonPath is not None:
            self.jsonPath = Path(jsonPath)
        else:
            self.jsonPath = self.path.with_name("profiles.json")
        self._initSchema()
        if self.jsonPath and self.jsonPath.exists():
            try:
                digest = _jsonDigest(self.jsonPath.read_bytes())
            except OSError:
                digest = ""
            lastDigest = self._getMeta("last_local_profiles_sha256")
            if not digest or digest != lastDigest:
                self.importFromJsonFile(self.jsonPath)
                if digest:
                    self._setMeta("last_local_profiles_sha256", digest)

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            with conn:
                yield conn
        finally:
            conn.close()

    def _initSchema(self):
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS profiles (
                    conversation TEXT PRIMARY KEY,
                    relation     TEXT NOT NULL DEFAULT '',
                    style        TEXT NOT NULL DEFAULT '',
                    notes        TEXT NOT NULL DEFAULT '',
                    updated_at   TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation TEXT NOT NULL,
                    role         TEXT NOT NULL,
                    content      TEXT NOT NULL,
                    created_at   TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_messages_conv_id
                    ON messages (conversation, id);
                CREATE TABLE IF NOT EXISTS sync_meta (
                    key   TEXT PRIMARY KEY,
                    value TEXT NOT NULL DEFAULT ''
                );
                """
            )

    def _getMeta(self, key):
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM sync_meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else ""

    def _setMeta(self, key, value):
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO sync_meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value or "")),
            )

    def _profileCount(self):
        with self._connect() as conn:
            return conn.execute("SELECT COUNT(*) FROM profiles").fetchone()[0]

    # ---------- 人物/群聊画像 ----------

    def getProfile(self, conversation):
        with self._connect() as conn:
            row = conn.execute(
                "SELECT conversation, relation, style, notes, updated_at FROM profiles WHERE conversation = ?",
                (conversation,),
            ).fetchone()
        if not row:
            return None
        return ContactProfile(row["conversation"], row["relation"], row["style"], row["notes"], row["updated_at"])

    def listProfiles(self):
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT p.conversation, p.relation, p.style, p.notes, p.updated_at,
                       (SELECT COUNT(*) FROM messages m WHERE m.conversation = p.conversation) AS msg_count
                FROM profiles p
                ORDER BY p.updated_at DESC, p.conversation ASC
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def listKnownConversations(self):
        """返回数据库中出现过的全部会话名（画像表 + 聊天记录表）。"""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT conversation FROM profiles
                UNION
                SELECT DISTINCT conversation FROM messages
                ORDER BY conversation ASC
                """
            ).fetchall()
        return [row["conversation"] for row in rows]

    def upsertProfile(self, conversation, relation="", style="", notes="", mirror=True):
        name = (conversation or "").strip()
        if not name:
            raise ValueError("会话名称不能为空。")
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO profiles (conversation, relation, style, notes, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(conversation) DO UPDATE SET
                    relation = excluded.relation,
                    style = excluded.style,
                    notes = excluded.notes,
                    updated_at = excluded.updated_at
                """,
                (name, (relation or "").strip(), (style or "").strip(), (notes or "").strip(), now),
            )
        if mirror:
            self.exportToJsonFile()

    def deleteProfile(self, conversation, mirror=True):
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM profiles WHERE conversation = ?", (conversation,))
            deleted = cur.rowcount > 0
        if deleted and mirror:
            self.exportToJsonFile()
        return deleted

    def ensureSeedProfiles(self, names):
        """仅在画像表为空且尚无 profiles.json 时，写入空模板方便用户在管理页面直接编辑。"""
        if self.jsonPath and self.jsonPath.exists():
            return
        with self._connect() as conn:
            existing = conn.execute("SELECT COUNT(*) FROM profiles").fetchone()[0]
            if existing > 0:
                return
            now = time.strftime("%Y-%m-%d %H:%M:%S")
            inserted = False
            for name in names:
                cleaned = (name or "").strip()
                if cleaned:
                    conn.execute(
                        "INSERT OR IGNORE INTO profiles (conversation, relation, style, notes, updated_at) VALUES (?, '', '', '', ?)",
                        (cleaned, now),
                    )
                    inserted = True
        if inserted:
            self.exportToJsonFile()

    def exportProfilesDict(self):
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT conversation, relation, style, notes, updated_at FROM profiles ORDER BY conversation ASC"
            ).fetchall()
        result = {}
        for row in rows:
            result[row["conversation"]] = {
                "relation": row["relation"],
                "style": row["style"],
                "notes": row["notes"],
                "updated_at": row["updated_at"],
            }
        return result

    def exportToJsonFile(self, target=None):
        dest = Path(target) if target else self.jsonPath
        if not dest:
            return
        data = self.exportProfilesDict()
        text = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        raw = text.encode("utf-8")
        tmp = dest.with_suffix(dest.suffix + ".tmp")
        tmp.write_bytes(raw)
        os.replace(tmp, dest)
        if self.jsonPath and dest.resolve() == self.jsonPath.resolve():
            self._setMeta("last_local_profiles_sha256", _jsonDigest(raw))

    def importFromDict(self, mapping, replaceAll=False, mirror=False):
        """将 {会话名: {relation, style, notes, updated_at}} 同步写入 SQLite。"""
        if not isinstance(mapping, dict):
            raise ValueError("profiles 数据必须是 JSON 对象。")
        normalized = {}
        for rawName, info in mapping.items():
            name = str(rawName or "").strip()
            if not name or not isinstance(info, dict):
                continue
            normalized[name] = (
                str(info.get("relation", "") or "").strip(),
                str(info.get("style", "") or "").strip(),
                str(info.get("notes", "") or "").strip(),
                str(info.get("updated_at", "") or "").strip(),
            )
        with self._connect() as conn:
            if replaceAll:
                existing = {r["conversation"] for r in conn.execute("SELECT conversation FROM profiles").fetchall()}
                for stale in existing - set(normalized):
                    conn.execute("DELETE FROM profiles WHERE conversation = ?", (stale,))
            for name, (rel, sty, nts, upd) in normalized.items():
                if not replaceAll:
                    row = conn.execute(
                        "SELECT relation, style, notes, updated_at FROM profiles WHERE conversation = ?",
                        (name,),
                    ).fetchone()
                    if row:
                        dbHas = bool(row["relation"] or row["style"] or row["notes"])
                        inHas = bool(rel or sty or nts)
                        if dbHas and not inHas and row["updated_at"] > upd:
                            continue
                        if row["updated_at"] > upd and dbHas:
                            continue
                conn.execute(
                    """
                    INSERT INTO profiles (conversation, relation, style, notes, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(conversation) DO UPDATE SET
                        relation = excluded.relation,
                        style = excluded.style,
                        notes = excluded.notes,
                        updated_at = excluded.updated_at
                    """,
                    (name, rel, sty, nts, upd),
                )
        if mirror:
            self.exportToJsonFile()
        return len(normalized)

    def importFromJsonFile(self, source=None, replaceAll=False):
        src = Path(source) if source else self.jsonPath
        if not src or not src.exists():
            return 0
        try:
            data = json.loads(src.read_text(encoding="utf-8-sig"))
        except Exception:
            return 0
        if not isinstance(data, dict):
            return 0
        return self.importFromDict(data, replaceAll=replaceAll, mirror=False)

    def formatProfilePrompt(self, conversation):
        """生成注入 system prompt 的人物画像片段；若该对象未配置画像则返回空字符串。"""
        profile = self.getProfile(conversation)
        if not profile or not profile.hasContent():
            return ""
        lines = [f"\n\n# 当前对话对象档案（会话：{profile.conversation}）"]
        if profile.relation:
            lines.append(f"- 与主人关系：{profile.relation}")
        if profile.style:
            lines.append(f"- 专属回复风格与分寸：{profile.style}")
        if profile.notes:
            lines.append(f"- 备注与注意事项：{profile.notes}")
        lines.append("请优先严格按照上述档案调整称呼、语气、玩梗/毒舌尺度和分寸。")
        return "\n".join(lines)

    # ---------- 持久化聊天记录 ----------

    def appendMessage(self, conversation, role, content):
        text = (content or "").strip()
        if not conversation or not text:
            return
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO messages (conversation, role, content, created_at) VALUES (?, ?, ?, ?)",
                (conversation, role, text, now),
            )

    def appendTurn(self, conversation, userContent, assistantContent):
        """在单个事务中成对写入用户消息与助手回复，避免半轮孤立记录。"""
        userText = (userContent or "").strip()
        replyText = (assistantContent or "").strip()
        if not conversation or not userText or not replyText:
            return
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO messages (conversation, role, content, created_at) VALUES (?, ?, ?, ?)",
                (conversation, "user", userText, now),
            )
            conn.execute(
                "INSERT INTO messages (conversation, role, content, created_at) VALUES (?, ?, ?, ?)",
                (conversation, "assistant", replyText, now),
            )

    def recentMessages(self, conversation, limit=30):
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT role, content, created_at FROM (
                    SELECT id, role, content, created_at
                    FROM messages
                    WHERE conversation = ?
                    ORDER BY id DESC
                    LIMIT ?
                ) ORDER BY id ASC
                """,
                (conversation, int(limit)),
            ).fetchall()
        return [{"role": row["role"], "content": row["content"], "created_at": row["created_at"]} for row in rows]

    def clearHistory(self, conversation):
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM messages WHERE conversation = ?", (conversation,))
            return cur.rowcount

    def latestAssistantMessages(self):
        """返回每个会话中助手（assistant）最近一条成功发出的回复 {conversation: content}。"""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT m.conversation, m.content
                FROM messages m
                INNER JOIN (
                    SELECT conversation, MAX(id) AS max_id
                    FROM messages
                    WHERE role = 'assistant'
                    GROUP BY conversation
                ) latest ON m.id = latest.max_id
                """
            ).fetchall()
        return {row["conversation"]: row["content"] for row in rows}


# ---------- Git 静默同步（供本机推送 & 服务器后台拉取） ----------


def runGit(args, repoDir, timeout=20, allowInteractive=False):
    env = os.environ.copy()
    if not allowInteractive:
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GCM_INTERACTIVE"] = "never"
    kwargs = {
        "cwd": str(repoDir),
        "capture_output": True,
        "stdin": subprocess.DEVNULL,
        "timeout": timeout,
        "env": env,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(["git", *args], **kwargs)


def pushProfilesToGit(db, repoDir=None, branch=None):
    """把 profiles.json 单独提交并推送到私有 Git 仓库（不影响其他未提交文件）。"""
    repo = Path(repoDir) if repoDir else Path(__file__).resolve().parent
    if not (repo / ".git").exists():
        return False, "当前目录不是 Git 仓库，无法推送。"
    if not shutil.which("git"):
        return False, "本机未找到 git 命令。"

    try:
        ignoreRes = runGit(["check-ignore", "--no-index", "-q", "profiles.json"], repo, timeout=10, allowInteractive=False)
        if ignoreRes.returncode == 0:
            return (
                False,
                "profiles.json 当前在 .gitignore 中（默认防止联系人隐私被推送到公开仓库）。"
                "若确认使用私有仓库同步，请先从 .gitignore 中移除 profiles.json。",
            )

        db.exportToJsonFile(repo / "profiles.json")

        targetBranch = (branch or "").strip()
        if not targetBranch:
            branchRes = runGit(["rev-parse", "--abbrev-ref", "HEAD"], repo, timeout=10, allowInteractive=False)
            detected = branchRes.stdout.decode("utf-8", errors="ignore").strip() if branchRes.returncode == 0 else ""
            targetBranch = detected if detected and detected != "HEAD" else "main"

        addRes = runGit(["add", "profiles.json"], repo, timeout=10, allowInteractive=True)
        if addRes.returncode != 0:
            err = addRes.stderr.decode("utf-8", errors="replace").strip()
            return False, f"git add 失败：{err}"

        diffRes = runGit(["diff", "--cached", "--quiet", "--", "profiles.json"], repo, timeout=10, allowInteractive=True)
        committed = False
        if diffRes.returncode != 0:
            commitRes = runGit(
                ["commit", "-m", "Update contact profiles", "--", "profiles.json"],
                repo,
                timeout=15,
                allowInteractive=True,
            )
            if commitRes.returncode != 0:
                err = (commitRes.stderr or commitRes.stdout).decode("utf-8", errors="replace").strip()
                return False, f"git commit 失败：{err}"
            committed = True

        # 检查是否领先远程（即使本次无新改动，也可能上次未推送）
        aheadRes = runGit(["rev-list", "--count", f"origin/{targetBranch}..HEAD"], repo, timeout=10, allowInteractive=True)
        ahead = int(aheadRes.stdout.decode("ascii", errors="ignore").strip() or "0") if aheadRes.returncode == 0 else 1
        if not committed and ahead == 0:
            return True, "云端人物档案已是最新，无需重复推送。"

        pushRes = runGit(["push", "origin", targetBranch], repo, timeout=30, allowInteractive=True)
        if pushRes.returncode != 0:
            # 远程有新提交时先 rebase 再推一次
            pullRes = runGit(
                ["pull", "--rebase", "--autostash", "origin", targetBranch],
                repo,
                timeout=30,
                allowInteractive=True,
            )
            if pullRes.returncode == 0:
                pushRes = runGit(["push", "origin", targetBranch], repo, timeout=30, allowInteractive=True)
        if pushRes.returncode != 0:
            err = (pushRes.stderr or pushRes.stdout).decode("utf-8", errors="replace").strip()
            return False, f"git push 失败：{err}"
        return True, f"已推送到远程仓库（origin/{targetBranch}）。"
    except subprocess.TimeoutExpired:
        return False, "推送远程仓库超时，请检查网络后重试。"
    except Exception as error:
        return False, f"推送失败：{error}"


def startRemoteProfileSync(db, repoDir=None, intervalSeconds=0, logger=None, branch="main"):
    """后台守护线程：可选定期静默 fetch 远程分支的 profiles.json 并热更新到 SQLite。

    默认关闭（intervalSeconds <= 0）；仅建议在私有仓库部署时启用。
    """
    repo = Path(repoDir) if repoDir else Path(__file__).resolve().parent
    if intervalSeconds <= 0 or not (repo / ".git").exists() or not shutil.which("git"):
        return None
    targetBranch = (branch or "main").strip() or "main"

    def _digest(rawBytes):
        return hashlib.sha256(rawBytes.replace(b"\r\n", b"\n")).hexdigest()

    stopEvent = threading.Event()
    localJson = repo / "profiles.json"
    initialDigest = _digest(localJson.read_bytes()) if localJson.exists() else None

    def syncOnce(state):
        try:
            fetchRes = runGit(["fetch", "origin", targetBranch, "--quiet"], repo, timeout=25, allowInteractive=False)
            if fetchRes.returncode != 0:
                state["fails"] += 1
                if state["fails"] == 3 and logger:
                    logger("远程人物档案自动同步连续失败（网络抖动），将在后台继续重试。")
                return
            state["fails"] = 0
            showRes = runGit(["show", f"origin/{targetBranch}:profiles.json"], repo, timeout=10, allowInteractive=False)
            if showRes.returncode != 0 or not showRes.stdout:
                return
            digest = _digest(showRes.stdout)
            if digest == state["digest"]:
                return
            data = json.loads(showRes.stdout.decode("utf-8-sig"))
            if not isinstance(data, dict):
                return
            count = db.importFromDict(data, replaceAll=True, mirror=False)
            state["digest"] = digest
            if logger:
                logger(f"已从远程仓库自动同步最新人物档案（共 {count} 条），立即生效。")
        except Exception:
            state["fails"] += 1
            if state["fails"] == 3 and logger:
                logger("远程人物档案自动同步连续超时，将在后台继续重试。")

    def worker():
        state = {"digest": initialDigest, "fails": 0}
        if stopEvent.wait(2.0):
            return
        while not stopEvent.is_set():
            syncOnce(state)
            if stopEvent.wait(float(intervalSeconds)):
                break

    thread = threading.Thread(target=worker, name="ProfileGitSync", daemon=True)
    thread.start()
    return stopEvent
