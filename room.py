#!/usr/bin/env python3
"""agent-room: 本地页面，在多个终端 agent 之间传话。

用法:
  python3 room.py add <名字> <claude|codex> [--dir 目录]   在 tmux 里启动一个 agent 并登记
  ! python3 room.py join <名字>                           在已有会话里输入，把这个会话接进来
  python3 room.py                                         启动页面服务
  python3 room.py --demo                                  用演示数据启动页面
"""
import argparse, base64, datetime, glob, gzip, hashlib, hmac, ipaddress, json, mimetypes, os, re, secrets, select, shlex, shutil, subprocess, sys, threading, time, urllib.parse, uuid, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOME = os.path.expanduser("~")
CONF = os.path.join(HOME, ".config", "agent-room")
REGISTRY = os.path.join(CONF, "agents.json")
UPLOADS = os.path.join(CONF, "uploads")     # 粘贴进页面的图片，按会话分目录
IMAGE_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}
MAX_UPLOAD = 20 * 1024 * 1024
# 消息里提到的本机文件：Markdown 链接的目标、行内代码里的路径
PATH_RES = [re.compile(r"\]\(<([^>\n]+)>\)"), re.compile(r"\]\(([^\s)<][^\s)]*)\)"), re.compile(r"`([^`\n]+)`")]
TEXT_EXT = {"md", "txt", "log", "json", "jsonl", "yml", "yaml", "toml", "ini", "csv", "tsv", "py", "sh", "js", "ts", "cs", "css", "xml", "diff", "patch"}


def upload_dir(rid):
    return os.path.join(UPLOADS, hashlib.sha1(rid.encode()).hexdigest()[:12])


def save_upload(rid, ctype, data):
    d = upload_dir(rid)
    os.makedirs(d, mode=0o700, exist_ok=True)
    path = os.path.join(d, "%s-%s.%s" % (time.strftime("%H%M%S"), secrets.token_hex(3), IMAGE_EXT[ctype]))
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return path
WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "index.html")
MAX_HOPS = 4          # agent 互相 @ 的连续自动转发上限
CLIP = 4000           # 补给 agent 的群聊旧消息，单条最多带这么多字
MAX_TEXT = 20000      # 你发的单条消息的上限，超过就拒绝，不悄悄截断
NAME_RE = re.compile(r"[\w-]{1,24}")   # 中文、字母、数字、下划线、短横线
NAME_HINT = "名字可以用中文、字母、数字、下划线、短横线，不能有空格和标点，最长 24 个字"


GROUPS = os.path.join(CONF, "groups.json")   # 群的编号和名字。聊天内容不存，启动时从各 agent 的对话记录里还原
# 送进终端的每条消息开头带这个标记：会话、会话名、消息编号、类型（u 用户说 / r 接力 / f 另一个 agent 转来）
MARK = "[agent-room %s #%d]"            # 会话（g1、g2 是群，dm 是单聊）、这个会话里的第几条消息
MARK_RE = re.compile(r"^\[agent-room (\S+) #(\d+)\][ \t]*")
# 真正要它回应的那句话之前的一行，例如 "用户远程发来：" "评测 @ 了你："；正文是这一行之后的全部
LEAD_RE = re.compile(r"(?m)^(?:\[agent-room [^\]\n]+\] )?(?:用户[^\n：]*远程发来|[^\n：]+ @ 了你)[^\n：]*：[ \t]*$")
REMOTE = "（用户不在终端前，只看最终回复）"   # 只在它第一次进这个会话时提一句
JOINED = "  ⏎  "      # 接入的会话收不了多行，换行被压成这个
QUOTE_LEN = 60
QUOTE_RE = re.compile(r"^\[引用 [^：\]\n]+：[^\]\n]*\]\n?")


def load_groups():
    try:
        with open(GROUPS) as f:
            return json.load(f)
    except Exception:
        return []


def epoch(ts):
    try:
        return datetime.datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def clock(t):
    lt = time.localtime(t)
    return time.strftime("%H:%M" if lt[:3] == time.localtime()[:3] else "%m-%d %H:%M", lt)


def mentions(text, names, skip=None):
    """找出 text 里 @ 到的名字。名字互为前缀时取最长的；英文名后面不能紧跟字母数字。"""
    names = sorted((n for n in names if n != skip), key=len, reverse=True)
    if not names:
        return []
    found = re.findall(r"@(%s)(?![A-Za-z0-9_-])" % "|".join(map(re.escape, names)), text)
    return list(dict.fromkeys(found))       # 按在文字里出现的先后，接力要用这个顺序


def sh(*args, data=None):
    r = subprocess.run(args, input=data, capture_output=True, text=True)
    return r.returncode, r.stdout


def load_registry():
    try:
        with open(REGISTRY) as f:
            return json.load(f)
    except Exception:
        return []


def save_registry(items):
    os.makedirs(CONF, exist_ok=True)
    with open(REGISTRY, "w") as f:
        json.dump(items, f, ensure_ascii=False, indent=1)


SETTINGS = os.path.join(CONF, "settings.json")      # 新建 agent 时的默认模型：{"model": {"claude": "", "codex": ""}}，空 = 跟随 CLI 自己的默认
MODEL_RE = re.compile(r"[A-Za-z0-9._:\-\[\]]{1,60}")


def load_models():
    try:
        with open(SETTINGS) as f:
            m = json.load(f).get("model", {})
    except Exception:
        m = {}
    return {k: m.get(k, "") if MODEL_RE.fullmatch(m.get(k, "") or "") else "" for k in ("claude", "codex")}


def save_model(kind, model):
    m = load_models()
    m[kind] = model
    os.makedirs(CONF, exist_ok=True)
    with open(SETTINGS, "w") as f:
        json.dump({"model": m}, f, ensure_ascii=False, indent=1)


def model_choices():
    """新建弹窗里可选的模型。不自己维护清单，官方出新模型时不用改这里：
    Claude Code 用别名，别名永远指向该系列的最新模型；Codex 读它自己定期更新的模型列表。"""
    out = {"claude": [{"id": "fable[1m]", "label": "Fable 最新版 · 100 万上下文"}, {"id": "fable", "label": "Fable 最新版"},
                      {"id": "opus", "label": "Opus 最新版"}, {"id": "sonnet", "label": "Sonnet 最新版"},
                      {"id": "haiku", "label": "Haiku 最新版"}], "codex": []}
    try:
        with open(os.path.join(HOME, ".codex", "models_cache.json")) as f:
            for m in json.load(f).get("models", []):
                if m.get("visibility") == "list" and MODEL_RE.fullmatch(m.get("slug") or ""):
                    out["codex"].append({"id": m["slug"], "label": m.get("display_name") or m["slug"]})
    except Exception:
        pass
    return out


# ---- 账号 ----
# 默认账号就是 CLI 原来的登录，什么都不改。额外的账号各有一个目录，CLI 启动时用环境变量指过去：
# 里面只有登录信息是它自己的，配置、技能、对话记录都是指回原目录的链接，所以换账号不换上下文。
ACCOUNTS = os.path.join(CONF, "accounts.json")      # [{id, kind, name}]。id 为空的那条只记你给默认账号起的名字
ACC_DIR = os.path.join(CONF, "accounts")
ACC_HOME = {"claude": os.path.join(HOME, ".claude"), "codex": os.path.join(HOME, ".codex")}
ACC_ENV = {"claude": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME"}
# 只共用这些。没列出来的（登录信息、组织下发的策略、缓存、后台进程的状态）每个账号各一份
ACC_SHARE = {
    "claude": ["CLAUDE.md", "settings.json", "settings.local.json", "keybindings.json", "projects", "skills", "plugins", "agents",
               "commands", "rules", "hooks", "output-styles", "plans", "history.jsonl", "file-history", "todos", "sessions",
               "shell-snapshots", "paste-cache", "session-env"],
    "codex": ["config.toml", "AGENTS.md", "sessions", "archived_sessions", "session_index.jsonl", "history.jsonl", "skills", "rules",
              "prompts", "memories", "plugins", "models_cache.json"],
}
# Claude Code 把账号信息和一些状态放在同一个文件里，这个文件没法共用。新建账号时只把这些和账号无关的抄过去
CLAUDE_JSON_KEEP = ["projects", "mcpServers", "hasCompletedOnboarding", "lastOnboardingVersion", "theme", "installMethod",
                    "autoUpdates", "autoUpdatesProtectedForNative", "optionAsMetaKeyInstalled", "deepLinkTerminal"]
ACC_NAME_RE = re.compile(r"[\w-]{1,24}")
ACC_NAME_HINT = "账号名可以用中文、字母、数字、下划线、短横线，最长 24 个字"


def load_accounts():
    try:
        with open(ACCOUNTS) as f:
            return [a for a in json.load(f) if a.get("kind") in ACC_HOME and re.fullmatch(r"[0-9a-f]{6}", a.get("id") or "")]
    except Exception:
        return []


def default_names():
    """你给默认账号起的名字：{类型: 名字}。没起过就没有。"""
    try:
        with open(ACCOUNTS) as f:
            return {a["kind"]: a["name"] for a in json.load(f) if a.get("id") == "" and a.get("kind") in ACC_HOME and a.get("name")}
    except Exception:
        return {}


def save_accounts(items, defaults=None):
    defaults = default_names() if defaults is None else defaults
    os.makedirs(CONF, exist_ok=True)
    with open(ACCOUNTS, "w") as f:
        json.dump(items + [{"id": "", "kind": k, "name": n} for k, n in defaults.items() if n], f, ensure_ascii=False, indent=1)


def acc_label(kind, aid, name, team=""):
    """页面上怎么称呼这个账号：你起的名字优先，没起就用查到的团队信息。"""
    return name or team or ("默认账号" if not aid else "未命名账号")


def acc_dir(kind, aid):
    return os.path.join(ACC_DIR, "%s-%s" % (kind, aid))


def acc_sync(kind, aid):
    """建好这个账号的目录，把该共用的东西链接过去。每次启动 CLI 前都跑一遍，原目录里后来才有的东西也能补上。"""
    d, home = acc_dir(kind, aid), ACC_HOME[kind]
    os.makedirs(d, mode=0o700, exist_ok=True)
    names = list(ACC_SHARE[kind])
    if kind == "codex" and os.path.isdir(home):
        names += [n for n in os.listdir(home) if n.endswith(".sqlite")]      # 会话索引。-wal、-shm 跟着真实文件走，不用链接
    for n in names:
        src, dst = os.path.join(home, n), os.path.join(d, n)
        if os.path.lexists(src) and not os.path.lexists(dst):
            os.symlink(src, dst)
    cj = os.path.join(d, ".claude.json")
    if kind == "claude" and not os.path.exists(cj):
        try:
            with open(os.path.join(HOME, ".claude.json")) as f:
                old = json.load(f)
        except Exception:
            old = {}
        with open(os.open(cj, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump({k: old[k] for k in CLAUDE_JSON_KEEP if k in old}, f)
    return d


def acc_env(kind, aid):
    """这个账号要带的环境变量。默认账号、已经删掉的账号返回空，也就是用 CLI 原来的登录。"""
    if not aid or not any(x["id"] == aid and x["kind"] == kind for x in load_accounts()):
        return {}
    return {ACC_ENV[kind]: acc_sync(kind, aid)}


def acc_prefix(kind, aid):
    return "".join("%s=%s " % (k, shlex.quote(v)) for k, v in acc_env(kind, aid).items())


def acc_status(kind, aid):
    """这个账号现在登录了没有、是哪个邮箱、哪个团队。要起一次 CLI，一两秒。"""
    env = dict(os.environ, **acc_env(kind, aid))
    out = {"logged": False, "email": "", "team": ""}        # team：同一个邮箱在不同团队下各是一个账号，靠它分辨
    try:
        if kind == "claude":
            r = subprocess.run(["claude", "auth", "status"], env=env, capture_output=True, text=True, timeout=20)
            d = json.loads(r.stdout)
            out = {"logged": bool(d.get("loggedIn")), "email": d.get("email") or "",
                   "team": " · ".join(x for x in (d.get("orgName"), d.get("subscriptionType")) if x)}
        else:
            r = subprocess.run(["codex", "login", "status"], env=env, capture_output=True, text=True, timeout=20)
            out["logged"] = r.returncode == 0 and "Logged in" in (r.stdout + r.stderr)
            if out["logged"]:        # 邮箱在登录凭证里那段公开信息中，只取这一项
                with open(os.path.join(env.get("CODEX_HOME") or ACC_HOME["codex"], "auth.json")) as f:
                    part = json.load(f)["tokens"]["id_token"].split(".")[1]
                claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
                out["email"] = claims.get("email") or ""
                au = claims.get("https://api.openai.com/auth") or {}      # 拿不到团队名，用套餐类型加团队编号的末尾来分辨
                out["team"] = " · ".join(x for x in (au.get("chatgpt_plan_type"), (au.get("chatgpt_account_id") or "")[-6:]) if x)
    except Exception:
        pass
    return out


MONTHS = {m: i + 1 for i, m in enumerate("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split())}


def _reset_ts(text):
    """把 Claude Code 写的重置时间（"Dec 31 at 2:30pm"、"Jan 5, 2027 at 8am"，本机时区）换成时间戳。认不出返回 None。"""
    m = re.search(r"([A-Z][a-z]{2}) (\d{1,2})(?:, (\d{4}))? at (\d{1,2})(?::(\d{2}))?\s*(am|pm)", text)
    if not m or m.group(1) not in MONTHS:
        return None
    now = time.localtime()
    hour = int(m.group(4)) % 12 + (12 if m.group(6) == "pm" else 0)
    year = int(m.group(3)) if m.group(3) else now.tm_year
    ts = time.mktime((year, MONTHS[m.group(1)], int(m.group(2)), hour, int(m.group(5) or 0), 0, 0, 0, -1))
    if not m.group(3) and ts < time.time() - 86400:      # 没写年份又已经过去了：说的是明年
        ts = time.mktime((year + 1, MONTHS[m.group(1)], int(m.group(2)), hour, int(m.group(5) or 0), 0, 0, 0, -1))
    return int(ts)


def acc_usage(kind, aid):
    """这个账号的额度用了多少：[{label, used（百分比）, reset（重置的时间戳）, extra（补充，比如金额）}]。问的是 CLI 自己，要几秒；问不到返回空。"""
    env, out = dict(os.environ, **acc_env(kind, aid)), []
    try:
        if kind == "claude":
            # 输出是给人看的几行字，例如 "Current week (all models): 20% used · day 3 of 7 · resets Jan 5 at 8am (Asia/Shanghai)"
            r = subprocess.run(["claude", "-p", "/usage", "--no-session-persistence"], env=env, cwd=CONF, capture_output=True, text=True, timeout=60)
            names = {"Current session": "5 小时", "Current week (all models)": "本周"}
            for m in re.finditer(r"^(Current [^:\n]+): (\d+)% used(.*)$", r.stdout, re.M):
                label = names.get(m.group(1)) or re.sub(r"^Current week \((.+)\)$", r"本周 \1", m.group(1))
                out.append({"label": label, "used": int(m.group(2)), "reset": _reset_ts(m.group(3)), "extra": ""})
        else:
            p = subprocess.Popen(["codex", "app-server"], env=env, cwd=CONF, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            try:
                def ask(i, method, params=None):
                    p.stdin.write(json.dumps({"id": i, "method": method, "params": params or {}}) + "\n")
                    p.stdin.flush()
                    end = time.time() + 30
                    while time.time() < end:
                        if not select.select([p.stdout], [], [], 0.5)[0]:
                            continue
                        line = p.stdout.readline()
                        if not line:
                            break
                        try:
                            msg = json.loads(line)
                        except Exception:
                            continue
                        if msg.get("id") == i:
                            return msg.get("result") or {}
                    return {}
                ask(1, "initialize", {"clientInfo": {"name": "agent-room", "version": "1"}})
                p.stdin.write(json.dumps({"method": "initialized"}) + "\n")
                rl = ask(2, "account/rateLimits/read").get("rateLimits") or {}
            finally:
                p.kill()
            for w in (rl.get("primary"), rl.get("secondary")):
                if w and w.get("usedPercent") is not None:
                    mins = w.get("windowDurationMins") or 0
                    label = "本周" if mins == 10080 else "%d 小时" % (mins // 60) if mins and mins % 60 == 0 and mins < 1440 else "%d 天" % (mins // 1440) if mins else "额度"
                    out.append({"label": label, "used": int(round(w["usedPercent"])), "reset": w.get("resetsAt"), "extra": ""})
            il, cr = rl.get("individualLimit"), rl.get("credits") or {}
            if il and il.get("remainingPercent") is not None:
                money = "$%.0f / $%.0f" % (float(il["used"]), float(il["limit"])) if il.get("unit") == "usd" and il.get("used") and il.get("limit") else ""
                out.append({"label": "个人上限", "used": 100 - int(il["remainingPercent"]), "reset": il.get("resetsAt"), "extra": money})
            elif cr.get("hasCredits") and cr.get("balance") and not out:
                out.append({"label": "余额", "used": None, "reset": None, "extra": "%.0f" % float(cr["balance"])})
    except Exception:
        pass
    return out


def model_flag(kind, model):
    if not model:
        return ""
    return (" --model %s" if kind == "claude" else " -m %s") % shlex.quote(model)


REMOTE_CONF = os.path.join(CONF, "remote.json")    # 手机等其他设备访问：是否开启、访问口令、已登录的设备
LOGIN_PAGE = """<!DOCTYPE html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>agent-room</title><style>
body{margin:0;min-height:100dvh;display:grid;place-items:center;background:#fcfbf9;color:#33312d;font:16px/1.6 -apple-system,"PingFang SC",sans-serif}
form{width:min(86vw,320px)}h1{font:500 24px/1.3 "New York",ui-serif,"Songti SC",serif;margin:0 0 4px}p{color:#9a958b;font-size:13px;margin:0 0 18px}
input{width:100%;box-sizing:border-box;border:1px solid #ebe7df;border-radius:10px;padding:12px;font:inherit;letter-spacing:.12em;text-transform:uppercase;background:#fff}
button{width:100%;margin-top:12px;border:0;border-radius:10px;padding:12px;font:inherit;background:#3a3834;color:#fff}
#e{color:#d9706b;font-size:13px;min-height:20px;margin-top:8px}
@media(prefers-color-scheme:dark){body{background:#1b1a1c;color:#dddbd6}input{background:#232225;border-color:#2f2e32;color:inherit}button{background:#dddbd6;color:#1b1a1c}}
</style><form id="f"><h1>agent-room</h1><p>输入访问口令。在电脑上运行 agent-room remote 可以查看。</p>
<input id="c" autocomplete="off" autocapitalize="characters" autofocus placeholder="访问口令"><button>进入</button><div id="e"></div></form>
<script>document.getElementById("f").onsubmit=async e=>{e.preventDefault();
const r=await fetch("/login",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({code:document.getElementById("c").value})});
const j=await r.json();if(j.ok)location.reload();else document.getElementById("e").textContent=j.error||"口令不对"}</script></html>"""


def load_remote():
    try:
        with open(REMOTE_CONF) as f:
            c = json.load(f)
    except Exception:
        c = {}
    c.setdefault("enabled", False)
    c.setdefault("code", "")
    c.setdefault("sessions", {})
    return c


def save_remote(c):
    os.makedirs(CONF, exist_ok=True)
    fd = os.open(REMOTE_CONF, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(c, f, indent=1)


def lan_ip():
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))        # 不会真的发包，只是让系统选出默认网卡
        return s.getsockname()[0]
    except Exception:
        return "这台电脑的内网地址"
    finally:
        s.close()


def load_token():
    """页面调用接口用的令牌。存盘，服务重启后已打开的页面仍然可用。"""
    path = os.path.join(CONF, "token")
    try:
        tok = open(path).read().strip()
        if re.fullmatch(r"[0-9a-f]{32}", tok):
            return tok
    except Exception:
        pass
    os.makedirs(CONF, exist_ok=True)
    tok = secrets.token_hex(16)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(tok)
    return tok


# ---------- 会话记录解析 ----------

def _text_of(content, kinds):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(x.get("text", "") for x in content
                         if isinstance(x, dict) and x.get("type") in kinds)
    return ""


# 每条最终回复是由什么引出来的（来源）：
#   "g1" 这样的群编号 / "dm"：页面发过去的消息，或者那条消息启动的后台任务跑完后接着干出来的
#   ""：有人直接在它的终端里打字问的
#   None：追不到（定时任务之类）
NOTE_RE = re.compile(r"<task-notification>.*?<tool-use-id>([\w-]+)</tool-use-id>", re.S)


def scan_claude(line, finals, stream, ctx):
    """读 Claude Code 会话记录的一行。finals: 每轮的最终回复；stream: 按先后排列的 ("user", 文字, 时间) 和 ("final", 文字, 时间, 来源)。
    ctx 记着当前这一轮的来源，以及每条工具调用是在哪个来源的轮次里发起的：后台任务跑完的通知带着工具调用的编号，顺着它就知道该回哪。"""
    if b'"type":"user"' not in line and b'"end_turn"' not in line and b'"tool_use"' not in line:      # 先粗筛，记录文件可能很大
        return
    try:
        d = json.loads(line)
    except Exception:
        return
    if d.get("isSidechain") or d.get("isMeta"):
        return
    m, ts = d.get("message") or {}, d.get("timestamp", "")
    if d.get("type") == "user":
        t = _text_of(m.get("content"), ("text",))
        # 行数多的输入会被当成"粘贴内容"包一层标签，拆掉
        t = re.sub(r'<pasted_content id="[^"]*">\n?(.*?)\n?</pasted_content[^>]*>', r"\1", t, flags=re.S).strip()
        if not t:
            return             # 工具的返回结果，不是新的一轮
        if not t.startswith("<"):
            mk = MARK_RE.match(t)
            ctx["room"] = mk.group(1) if mk else ""
            stream.append(("user", t, ts))
        else:
            note = NOTE_RE.search(t)
            ctx["room"] = ctx["tools"].get(note.group(1)) if note else None
    elif d.get("type") == "assistant":
        content = m.get("content")
        if ctx["room"] is not None and isinstance(content, list):
            for x in content:
                if isinstance(x, dict) and x.get("type") == "tool_use" and x.get("id"):
                    ctx["tools"][x["id"]] = ctx["room"]
        if m.get("stop_reason") == "end_turn":
            t = _text_of(content, ("text",)).strip()
            if t:
                finals.append(t)
                stream.append(("final", t, ts, ctx["room"]))


def scan_codex(line, finals, stream, ctx):
    if b'"task_complete"' not in line and b'"role":"user"' not in line:
        return
    try:
        d = json.loads(line)
    except Exception:
        return
    p, ts = d.get("payload"), d.get("timestamp", "")
    if not isinstance(p, dict):
        return
    if d.get("type") == "response_item" and p.get("type") == "message" and p.get("role") == "user":
        t = _text_of(p.get("content"), ("input_text", "text")).strip()
        if t and not t.startswith("<"):
            mk = MARK_RE.match(t)
            ctx["room"] = mk.group(1) if mk else ""
            stream.append(("user", t, ts))
    elif d.get("type") == "event_msg" and p.get("type") == "task_complete":
        t = (p.get("last_agent_message") or "").strip()
        if t:
            finals.append(t)
            stream.append(("final", t, ts, ctx["room"]))


# ---------- 系统终端的标签页（接入的已有会话用） ----------

TAB_SCRIPT = """on run argv
  set target to item 1 of argv
  set act to item 2 of argv
  tell application "Terminal"
    repeat with w in windows
      try
        repeat with i from 1 to count of tabs of w
          set t to tab i of w
          if tty of t is target then
            if act is "send" then
              do script (item 3 of argv) in t
              return "ok"
            else if act is "enter" then
              do script (character id 13) in t
              return "ok"
            else if act is "read" then
              return contents of tab i of w
            else if act is "focus" then
              set selected of t to true
              set frontmost of w to true
              activate
              return "ok"
            end if
          end if
        end repeat
      end try
    end repeat
  end tell
  return "__none__"
end run"""


def tab(tty, act, text=""):
    code, out = sh("osascript", "-e", TAB_SCRIPT, tty, act, text)
    return None if code != 0 or out.strip() == "__none__" else out


def tty_alive(a):
    _, out = sh("ps", "-t", a["tty"].replace("/dev/", ""), "-o", "command=")
    return a["kind"] in out


# ---------- 后端：真实 tmux ----------

class TmuxBackend:
    def __init__(self):
        self.screens = {}     # agent -> 终端屏幕末尾的文字
        self.cache = {}       # path -> {off 读到哪了, ino, finals, stream}
        self.plock = threading.Lock()
        self.codex_path = {}  # name -> path
        self.login_tty = {}   # 登录用的后台会话 -> 为它开的终端窗口

    def agents(self):
        code, out = sh("tmux", "list-sessions", "-F", "#{session_name}")
        alive = set(out.split()) if code == 0 else set()
        return [dict(a, alive=tty_alive(a) if a.get("tty") else a["tmux"] in alive) for a in load_registry()]

    def _transcript(self, a):
        if a.get("tty"):
            return a["transcript"] if os.path.exists(a.get("transcript") or "") else None
        if a["kind"] == "claude":
            if os.path.exists(a.get("transcript") or ""):       # 从接入转过来的会话，记录文件位置是现成的
                return a["transcript"]
            enc = re.sub(r"[^A-Za-z0-9]", "-", a["cwd"])
            p = os.path.join(HOME, ".claude", "projects", enc, a["session_id"] + ".jsonl")
            return p if os.path.exists(p) else None
        p = self.codex_path.get(a["name"]) or a.get("transcript")
        if p and os.path.exists(p):
            return p
        # Codex 不让指定会话 id：取启动之后、同目录下最早出现的那份记录。
        # 同一会话后面还会派生出别的记录文件（比如自动审批），所以不能取最新的。
        # 用创建时间：别的会话一直在写的旧记录，变更时间也是新的。已经被别的 agent 认领的也不要。
        born = lambda f: getattr(os.stat(f), "st_birthtime", None) or os.path.getctime(f)
        taken = {x.get("transcript") for x in load_registry() if x["name"] != a["name"]}
        files = [f for f in glob.glob(os.path.join(HOME, ".codex", "sessions", "*", "*", "*", "rollout-*.jsonl"))
                 if f not in taken and born(f) >= a["started"] - 5]
        for f in sorted(files, key=born):
            try:
                meta = json.loads(open(f).readline()).get("payload", {})
            except Exception:
                continue
            if meta.get("cwd") == a["cwd"] and not meta.get("parent_thread_id"):
                self.codex_path[a["name"]] = f
                reg = load_registry()
                for x in reg:
                    if x["name"] == a["name"]:
                        x["transcript"] = f
                save_registry(reg)
                return f
        return None

    def read(self, a):
        p = self._transcript(a)
        if not p:
            return [], []
        return [], self._parsed(a, p)["finals"]

    def _parsed(self, a, p):
        """只读文件里新增的部分。记录文件可以有几个 GB，而且 agent 干活时一直在追加。"""
        with self.plock:
            st = os.stat(p)
            c = self.cache.get(p)
            if not c or st.st_size < c["off"] or st.st_ino != c["ino"]:
                c = self.cache[p] = {"off": 0, "ino": st.st_ino, "finals": [], "stream": [], "ctx": {"room": None, "tools": {}}}
            if st.st_size > c["off"]:
                scan = scan_claude if a["kind"] == "claude" else scan_codex
                with open(p, "rb") as f:
                    f.seek(c["off"])
                    for line in f:
                        if not line.endswith(b"\n"):      # 最后一行还没写完，下次再读
                            break
                        c["off"] += len(line)
                        scan(line, c["finals"], c["stream"], c["ctx"])
            return c

    def stream(self, a):
        p = self._transcript(a)
        return list(self._parsed(a, p)["stream"]) if p else []

    def sources(self, a):
        """和 read 给的最终回复一一对应：每条回复的来源，见 NOTE_RE 上面的说明。"""
        p = self._transcript(a)
        return [x[3] for x in self._parsed(a, p)["stream"] if x[0] == "final"] if p else []

    def status(self, a):
        if not a["alive"]:
            return "offline"
        if a.get("tty"):
            pane = tab(a["tty"], "read") or ""
        else:
            _, pane = sh("tmux", "capture-pane", "-p", "-t", a["tmux"])
        if not pane.strip():        # 这一次没读到屏幕：沿用上一次的判断，别当成空闲
            return self.last_status.get(a["name"], "idle")
        st = self._judge(a, pane)
        self.last_status[a["name"]] = st
        return st

    last_status = {}

    def _judge(self, a, pane):
        tail = "\n".join(pane.strip().splitlines()[-15:])
        # 留一份屏幕末尾，它在等你选的时候页面要原样显示出来
        self.screens[a["name"]] = "\n".join(l.rstrip() for l in pane.rstrip().splitlines() if l.strip())[-1800:]
        # Codex 的选择题先收起来排着，要按 Shift+← 才展开成可选的列表。展开不等于作答，替用户展开
        if "⇧← to answer" in tail:
            if not a.get("tty"):
                sh("tmux", "send-keys", "-t", a["tmux"], "S-Left")
            return "needs_you"
        # 光标停在编号选项上（权限确认、1/2/3 选择题），或在问是否信任目录
        if re.search(r"^\s*[❯›>]\s*\d+\.\s", tail, re.M) or "Trust this folder" in tail:
            return "needs_you"
        # Codex 的命令确认框
        if "Press enter to confirm" in tail or "Would you like to run" in tail:
            return "needs_you"
        if re.search(r"esc to interrupt", tail, re.I):
            return "busy"
        # Claude Code 干活时有一行转圈的字（✳ Warping…）。窗口窄、底栏内容多时 esc to interrupt 会被挤掉，靠这行兜底
        if a["kind"] == "claude" and re.search(r"^[✻✳✢✶✽·*∗] \S+…( |$)", tail, re.M):
            return "busy"
        return "idle"

    def add(self, name, kind, cwd, model="", account=""):
        return add_agent(name, kind, cwd, model, account)

    def stop(self, a):
        """只结束它的 CLI，登记留着。换账号时用。"""
        sh("tmux", "kill-session", "-t", "=" + a["tmux"])
        for _ in range(20):
            if sh("tmux", "has-session", "-t", "=" + a["tmux"])[0] != 0:
                return
            time.sleep(0.1)

    def login(self, kind, aid):
        """开一个终端窗口跑登录。授权要你自己在浏览器里点。"""
        tm = "room-login-%s-%s" % (kind, aid)
        sh("tmux", "kill-session", "-t", "=" + tm)
        cmd = acc_prefix(kind, aid) + ("claude auth login" if kind == "claude" else "codex login")
        # 登录成功就直接结束，窗口跟着关；没成功才停下来，让你看到报错
        cmd += " && exit 0; echo; echo '登录没成功，上面是原因。按回车关掉这个窗口，然后在 agent-room 的账号页再点一次登录。'; read _"
        if sh("tmux", "new-session", "-d", "-s", tm, "-x", "120", "-y", "30", cmd)[0] != 0:
            return "登录窗口没起来"
        script = 'tell application "Terminal"\nactivate\nset t to do script "tmux attach -t %s; exit"\ndelay 0.5\nreturn tty of t\nend tell' % tm
        code, out = sh("osascript", "-e", script)
        if code != 0:
            return "打不开终端窗口。在终端里运行：tmux attach -t " + tm
        self.login_tty[tm] = out.strip()
        return None

    def login_wait(self, kind, aid):
        """等登录窗口里的命令结束（最多 15 分钟），然后把那个终端窗口关掉。"""
        tm = "room-login-%s-%s" % (kind, aid)
        tty = self.login_tty.get(tm, "")
        for _ in range(900):
            if sh("tmux", "has-session", "-t", "=" + tm)[0] != 0:
                break
            time.sleep(1)
        else:
            return
        time.sleep(1)        # 等窗口里的 shell 也退出，关的时候才不会弹"要终止进程吗"
        if self.login_tty.get(tm) == tty and re.fullmatch(r"/dev/ttys\d+", tty):
            self.login_tty.pop(tm, None)
            sh("osascript", "-e", """on run argv
tell application "Terminal"
  repeat with w in windows
    try
      if (count of tabs of w) is 1 and tty of tab 1 of w is (item 1 of argv) and not busy of tab 1 of w then
        close w saving no
        return
      end if
    end try
  end repeat
end tell
end run""", tty)

    def logout(self, kind, aid):
        if not acc_env(kind, aid):      # 没有自己的目录就是默认账号：绝不能把它登出
            return
        env = dict(os.environ, **acc_env(kind, aid))
        sh("tmux", "kill-session", "-t", "=room-login-%s-%s" % (kind, aid))
        try:
            subprocess.run(["claude", "auth", "logout"] if kind == "claude" else ["codex", "logout"], env=env, capture_output=True, timeout=20)
        except Exception:
            pass

    KEYS = {"up": "Up", "down": "Down", "enter": "Enter", "esc": "Escape"}

    def can_key(self, a):
        return not a.get("tty")      # 接入的会话每次送字都会多带一个换行，送不了干净的单个按键

    def key(self, a, key):
        """往它的终端送一个按键。只用于它在等你选择的时候。"""
        if not self.can_key(a) or key not in self.KEYS:
            return False
        return sh("tmux", "send-keys", "-t", a["tmux"], self.KEYS[key])[0] == 0

    def close(self, a):
        """结束它的 CLI 并从列表移除。会话记录还在磁盘上。接入的会话只移除，不结束。"""
        if not a.get("tty"):
            sh("tmux", "kill-session", "-t", "=" + a["tmux"])
        save_registry([x for x in load_registry() if x["name"] != a["name"]])

    def restart(self, a):
        """CLI 退出后，带着原来的会话重新启动。"""
        if a["alive"]:
            return None
        if a.get("tty"):
            return "它是接入的会话，页面没法重启。在终端里重新打开后再 join 一次"
        if a["kind"] == "claude":
            cmd = ("claude --resume %s -n %s" if self._transcript(a) else "claude --session-id %s -n %s") % (a["session_id"], shlex.quote(a["name"]))
        else:
            p = self._transcript(a)
            m = re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$", p or "")
            cmd = "codex resume %s" % m.group(1) if m else "codex"
        cmd = acc_prefix(a["kind"], a.get("account", "")) + cmd + model_flag(a["kind"], a.get("model", ""))
        code, _ = sh("tmux", "new-session", "-d", "-s", a["tmux"], "-x", "200", "-y", "50", "-c", a["cwd"], cmd)
        time.sleep(2)
        if code != 0 or sh("tmux", "has-session", "-t", "=" + a["tmux"])[0] != 0:
            return "重新启动失败：它启动后立刻退出了"
        return None

    def open_terminal(self, a):
        """已有终端窗口连着它就跳过去，没有才新开一个。"""
        if not a["alive"]:
            return False
        if a.get("tty"):
            return tab(a["tty"], "focus") is not None
        _, out = sh("tmux", "list-clients", "-t", "=" + a["tmux"], "-F", "#{client_tty}")
        for tty in out.split():
            if not re.fullmatch(r"/dev/ttys\d+", tty):
                continue
            focus = """tell application "Terminal"
  repeat with w in windows
    try
      repeat with t in tabs of w
        if tty of t is "%s" then
          set selected of t to true
          set frontmost of w to true
          activate
          return "ok"
        end if
      end repeat
    end try
  end repeat
end tell
return "none"
""" % tty
            if sh("osascript", "-e", focus)[1].strip() == "ok":
                return True
        script = 'tell application "Terminal"\nactivate\ndo script "tmux attach -t %s"\nend tell' % a["tmux"]
        return sh("osascript", "-e", script)[0] == 0

    def send(self, a, text):
        if a.get("tty"):
            # 这个接口遇到换行就会提交，所以压成一行
            flat = re.sub(r"\s*\n+\s*", JOINED, text.strip())
            if tab(a["tty"], "send", flat) is None:
                return False
            # 这个接口自带的换行不会提交，要单独送回车。长消息要打一会儿字才进完，
            # 回车送早了会被当成正文的一部分，所以等屏幕上出现消息结尾再送，没提交成功就重试
            tail = re.sub(r"\s+", "", flat)[-12:]
            squash = lambda: re.sub(r"\s+", "", tab(a["tty"], "read") or "")
            for _ in range(40):
                time.sleep(0.5)
                if tail in squash()[-400:]:
                    break
            for _ in range(4):
                if self.status(dict(a, alive=True)) == "needs_you":     # 它弹了选择题，这时回车会选中第一项
                    break
                tab(a["tty"], "enter")
                time.sleep(1.5)
                if tail not in squash()[-80:]:      # 消息已经不在屏幕最末尾，说明提交出去了
                    return True
            return "typed"      # 字打进去了，但没看到它被提交
        buf = a["tmux"] + "-buf"
        # 结尾补一个空格：消息以 @名字 结尾时 CLI 会弹出选人/选文件的列表，这时回车是选中列表项而不是提交
        sh("tmux", "load-buffer", "-b", buf, "-", data=text.rstrip() + " ")
        code, _ = sh("tmux", "paste-buffer", "-p", "-d", "-b", buf, "-t", a["tmux"])
        if code != 0:
            return False
        tail = re.sub(r"\s+", "", text)[-12:]

        def typed():        # 消息还留在输入框里：输入框是屏幕最下面两条横线之间的部分
            _, pane = sh("tmux", "capture-pane", "-p", "-t", a["tmux"])
            lines = pane.split("\n")
            bars = [i for i, l in enumerate(lines) if l.count("─") >= 20]
            return len(bars) >= 2 and tail in re.sub(r"\s+", "", "".join(lines[bars[-2] + 1:bars[-1]]))
        for _ in range(3):
            time.sleep(0.4)
            sh("tmux", "send-keys", "-t", a["tmux"], "Enter")
            time.sleep(1.2)
            if a["kind"] != "claude" or not typed():
                return True
        return "typed"      # 字打进去了，但没看到它被提交


# ---------- 后端：演示数据 ----------

DEMO_MD = """**结论：这一批方向对，石桥和三栋村屋通过。** 村落整体还不能算完成。

## 逐项结果

| 位置 | 改动 | 结论 |
|---|---|---|
| 5.25 km | 石桥铺装、木栏质感 | 通过 |
| 5.79 km | 修船棚、系泊木船 | 通过，船偏新 |
| 7.76 km | 淹水农田的水面 | **未通过**，边缘有白线 |

## 还要改的

1. 新旧建筑混在一起，色号差得多
   - 新屋偏暖，旧屋偏灰
   - 建议统一到 `#8a7f6e` 附近
2. 房子之间太空，缺少*荒废庭院*

### 复查方法

```
Build/MistRoad.app -reviewShots 50 -reviewFrom 5200 -reviewUntil 5900
```

> 截图入口只能拍正前方，侧面的结论是估的。

详见 [对照页](https://example.com/compare)，~~上一版的结论作废~~。"""


class DemoBackend:
    def __init__(self):
        self.data = {
            "game": {"kind": "codex", "cwd": "~/myprojects/LakeStudy", "events": [
                {"role": "user", "text": "给游戏加一个评测截图入口 -reviewShots", "ts": ""},
                {"role": "tool", "text": "apply_patch Assets/Walk.cs", "ts": ""},
                {"role": "tool", "text": "shell Unity -batchmode -executeMethod PassBuild.Build", "ts": ""},
                {"role": "assistant", "text": "已加好 -reviewShots，构建产物在 Build/LakeStudy.app。", "ts": ""}],
                "finals": ["已加好 -reviewShots，构建产物在 Build/LakeStudy.app。"]},
            "review": {"kind": "claude", "cwd": "~/myprojects", "events": [
                {"role": "user", "text": "沿公路评测一遍画面", "ts": ""},
                {"role": "tool", "text": "Bash open -g Build/LakeStudy.app --args -lakeProof", "ts": ""},
                {"role": "assistant", "text": "全程走完。主要问题：灾情表现不足、画风不统一、穿帮偏多。", "ts": ""}],
                "finals": ["全程走完。主要问题：灾情表现不足、画风不统一、穿帮偏多。"]},
        }
        self.busy = {}

    def agents(self):
        return [{"name": n, "kind": d["kind"], "cwd": d["cwd"], "tmux": "room-" + n, "alive": True}
                for n, d in self.data.items()]

    def add(self, name, kind, cwd, model="", account=""):
        if name in self.data:
            return "已有同名 agent"
        self.data[name] = {"kind": kind, "cwd": cwd, "events": [], "finals": []}
        return None

    def open_terminal(self, a):
        return False

    def close(self, a):
        self.data.pop(a["name"], None)

    def restart(self, a):
        return None

    def read(self, a):
        d = self.data[a["name"]]
        return d["events"], d["finals"]

    def stream(self, a):
        return []

    def sources(self, a):
        return list(self.data[a["name"]].get("srcs", []))

    screens = {}

    def can_key(self, a):
        return False

    def key(self, a, key):
        return False

    def status(self, a):
        return "busy" if self.busy.get(a["name"]) else "idle"

    def send(self, a, text):
        d, n = self.data[a["name"]], a["name"]
        d["events"].append({"role": "user", "text": text, "ts": ""})
        self.busy[n] = True
        other = ([x for x in self.data if x != n] or [n])[0]

        def later():
            time.sleep(2.5)
            ask = text.split("：\n")[-1].strip()
            if "排版" in ask:
                reply = DEMO_MD
            elif "问" in ask and ("@" + n) in ask and "@" not in ask.replace("@" + n, ""):
                reply = "（演示）这个我需要 @%s 确认一下截图点位。" % other
            else:
                reply = "（演示回复）收到，我是 %s。已看到房间里的新内容，针对「%s」的处理结果在这里。" % (n, ask[:40])
            d["events"].append({"role": "tool", "text": "Read 相关文件…", "ts": ""})
            d["events"].append({"role": "assistant", "text": reply, "ts": ""})
            d["finals"].append(reply)
            self.busy[n] = False
        threading.Thread(target=later, daemon=True).start()
        return True


# ---------- 会话（群聊 / 单聊） ----------

class Hub:
    def __init__(self, backend):
        self.b = backend
        self.lock = threading.RLock()
        self.rooms = {}       # id -> room
        self.done = {}        # agent -> 它的最终回复已经处理到第几条
        self.last_room = {}   # agent -> 它上一次从页面收到消息的会话
        self.last_group = {}  # agent -> 它上一次收到消息的群
        self.new_acc = ""     # 刚新增的账号的编号
        self.usage_cache = {}  # (类型, 账号) -> (查的时间, [{label, used, reset, extra}])
        self.usage_busy = set()
        self.acc_cache = {}   # (类型, 账号) -> (查的时间, {logged, email, team})
        self.gone = set()     # 删掉的群的编号：重启后不再从对话记录里还原，编号也不再用
        self.waiting = {}     # agent -> {queue 每次发送所在的会话, base 已同步到第几条最终回复, got 收到几条, last 最近一条的时间}
        self.status = {}
        self.boot = secrets.token_hex(4)     # 每次启动不同，页面靠它知道服务重启过
        self.fkey = secrets.token_hex(8)     # 文件链接里带的钥匙，每次启动不同
        self.fcache = (None, set(), [])
        self.ready = isinstance(backend, DemoBackend)

    def _room(self, rid, kind, title):
        self.rooms[rid] = {"id": rid, "kind": kind, "title": title, "msgs": [], "cursor": {}, "got": {},
                           "pending": [], "hops": 0, "relays": [], "seq": 1,
                           "allow": False}     # allow：这个群里 agent 互相 @ 时自动转发，不用你点同意
        return self.rooms[rid]

    def _save_groups(self):
        if isinstance(self.b, DemoBackend):
            return
        os.makedirs(CONF, exist_ok=True)
        with open(GROUPS, "w") as f:
            json.dump([{"id": r["id"], "title": r["title"], "allow": r["allow"]} for r in self.rooms.values() if r["kind"] == "group"]
                      + [{"id": g, "gone": True} for g in sorted(self.gone)], f, ensure_ascii=False, indent=1)

    def new_group(self, title):
        with self.lock:
            n = 1 + max([int(x[1:]) for x in list(self.rooms) + list(self.gone) if re.fullmatch(r"g\d+", x)] or [0])
            title = re.sub(r"[|\[\]\n]", " ", title).strip() or "群聊 %d" % n
            rid = self._room("g%d" % n, "group", title)["id"]
            self._save_groups()
            return rid

    def del_group(self, rid):
        """删掉一个群。agent、它们的单聊、各自终端里的对话记录都不动。"""
        with self.lock:
            room = self.rooms.get(rid)
            if not room or room["kind"] != "group":
                return "没有这个群"
            del self.rooms[rid]
            self.gone.add(rid)
            shutil.rmtree(upload_dir(rid), ignore_errors=True)
            for n, w in list(self.waiting.items()):      # 还在等的回复不用再往这个群里放
                w["queue"] = [x for x in w["queue"] if x != rid]
                if not w["queue"]:
                    del self.waiting[n]
            self._save_groups()
            return None

    def restore(self):
        """启动时从各 agent 自己的对话记录里，把单聊和群聊还原出来。页面不另存历史。"""
        agents = self.b.agents()
        streams = {a["name"]: self.b.stream(a) for a in agents}     # 大文件第一次读要几秒，不占着锁
        with self.lock:
            for g in load_groups():
                if g.get("gone"):
                    self.gone.add(g["id"])
                elif g["id"] not in self.rooms:
                    self._room(g["id"], "group", g["title"])["allow"] = bool(g.get("allow"))
            names = [a["name"] for a in agents]
            found = {}     # 会话 -> {title, users: {编号: 消息}, replies: [消息], seen: {agent: 它最后一次收发的时间}}
            for a in agents:
                n, cur, open_rid, own = a["name"], None, None, False
                mark = lastg = None      # 它上一次从页面收到消息的会话、上一次收到消息的群
                for role, text, ts, *src in streams[n]:
                    t = epoch(ts)
                    if role == "user":
                        text = text.replace(JOINED, "\n")
                        m = MARK_RE.match(text)
                        if not m:              # 不是页面发的（终端里直接说的、后台任务跑完的通知）：这句不显示，回复去哪见 _home；接入页面之前的不算
                            home = mark if mark and not mark.startswith("dm:") else "dm:" + n
                            cur, own, open_rid = (home if t >= a.get("started", 0) else None), True, None
                            if cur:
                                found.setdefault(cur, {"title": "", "users": {}, "replies": [], "seen": {}})
                            continue
                        own = False
                        cur = open_rid = mark = "dm:" + n if m.group(1) == "dm" else m.group(1)
                        if m.group(1) != "dm":
                            lastg = cur
                        f = found.setdefault(cur, {"title": "", "users": {}, "replies": [], "seen": {}})
                        f["seen"][n] = t
                        heads = list(LEAD_RE.finditer(text))
                        if heads and " @ 了你" in heads[-1].group(0):
                            continue           # 另一个 agent 转来的，那句话在对方自己的记录里
                        body = text[heads[-1].end():].strip() if heads else text[m.end():].strip()
                        k = int(m.group(2))
                        old = f["users"].get(k)
                        if not old or t < old["t"]:
                            f["users"][k] = {"n": k, "from": "user", "text": body, "t": t}
                    else:                      # 一条最终回复。归到哪个会话，和 _own 是同一套规则
                        src = src[0] if src else None
                        if src == "dm":
                            to = "dm:" + n
                        elif src == "":
                            to = "dm:" + n if t >= a.get("started", 0) else None
                        elif src:
                            to = src
                        else:
                            to = cur
                            if to and own and to.startswith("dm:") and lastg and mentions(text, names, skip=n):
                                to = lastg       # 明摆着是说给别的 agent 听的，单聊里只有你，所以进群
                        if not to:
                            continue
                        found.setdefault(to, {"title": "", "users": {}, "replies": [], "seen": {}})["replies"].append({"from": n, "text": text, "t": t})
                        if not own and cur:
                            found[cur]["seen"][n] = t
                        open_rid = None
                self.last_room[n], self.last_group[n] = mark, lastg
                if open_rid and a["alive"] and self.b.status(a) in ("busy", "needs_you"):     # 重启时它还在回这条，或停在确认框上
                    self.waiting[n] = {"queue": [open_rid], "base": len(self.b.read(a)[1]), "got": 0, "last": time.time()}
            for rid, f in found.items():
                if rid in self.gone:
                    continue
                if rid.startswith("dm:"):
                    if rid[3:] not in names:
                        continue
                    room = self._dm(rid[3:])
                else:
                    room = self.rooms.get(rid) or self._room(rid, "group", f["title"] or rid)
                room["seq"] = max(list(f["users"]) + [0]) + 1
                last_to = []
                for m in sorted(list(f["users"].values()) + f["replies"], key=lambda x: x["t"]):
                    to = []
                    if room["kind"] == "group" and m["from"] == "user":
                        to = last_to = mentions(m["text"], names) or last_to     # 没 @ 的那条发给当时最后回复的 agent
                    elif room["kind"] == "group" and m["from"] in names:
                        last_to = [m["from"]]
                    if "n" not in m:
                        m["n"], room["seq"] = room["seq"], room["seq"] + 1
                    room["msgs"].append(dict(m, id=len(room["msgs"]), to=to, ts=clock(m["t"])))
                for n, t in f["seen"].items():
                    room["cursor"][n] = sum(1 for m in room["msgs"] if m["t"] <= t + 1)
            self._save_groups()

    def file_ok(self, path):
        """页面要打开本机文件 path：只放行消息里提到过的文件，以及它们所在文件夹里的东西。放行返回真实路径。"""
        with self.lock:
            stamp = tuple((rid, len(r["msgs"])) for rid, r in self.rooms.items())
            if self.fcache[0] != stamp:
                files, dirs = set(), set()
                for r in self.rooms.values():
                    for m in r["msgs"]:
                        for rx in PATH_RES:
                            for c in rx.findall(m["text"]):
                                c = re.sub(r"(:\d+)+$|#.*$", "", c.strip())
                                if c.startswith("~/"):
                                    c = HOME + c[1:]
                                if not c.startswith("/") or len(c) > 1000:
                                    continue
                                f = os.path.realpath(c)
                                if not os.path.isfile(f):
                                    continue
                                files.add(f)
                                d = os.path.dirname(f)
                                # 文件夹整个放行要够深：家目录下至少两层（~/Desktop/xx），别的地方至少三层
                                rel = os.path.relpath(d, HOME)
                                deep = len(rel.split(os.sep)) >= 2 if not rel.startswith("..") else d.count(os.sep) >= 3
                                if deep:
                                    dirs.add(d + os.sep)
                self.fcache = (stamp, files, sorted(dirs))
            _, files, dirs = self.fcache
        real = os.path.realpath(path)
        if any(x.startswith(".") for x in real.split(os.sep)) or not os.path.isfile(real):     # 隐藏目录里是配置和密钥，一律不给
            return None
        return real if real in files or any(real.startswith(d) for d in dirs) else None

    def _dm(self, name):
        return self.rooms.get("dm:" + name) or self._room("dm:" + name, "dm", name)

    def _post(self, room, frm, to, text):
        m = {"id": len(room["msgs"]), "n": room["seq"], "from": frm, "to": to, "text": text,
             "t": time.time(), "ts": time.strftime("%H:%M")}
        room["seq"] += 1
        room["msgs"].append(m)
        return m

    def _home(self, n, reply, names):
        """它自己起头的一条回复，追不到是什么引出来的（见 _own），该进哪个会话。只能推断：
        它上一次是在群里被叫到的，就进那个群（多半是群里的活后来才干完）；
        上一次是单聊，但这条明摆着 @ 了别的 agent，单聊里只有你，所以进它最近待过的群；
        其余进单聊。"""
        last = self.rooms.get(self.last_room.get(n) or "")
        if last and last["kind"] == "group":
            return last
        g = self.rooms.get(self.last_group.get(n) or "")
        if g and mentions(reply, names, skip=n):
            return g
        return self._dm(n)

    def _publish(self, n, room, reply, names):
        """把 n 的一条回复放进会话。在群里 @ 了别的 agent 就转过去，或者挂起等你同意。"""
        ats = mentions(reply, names, skip=n) if room["kind"] == "group" else []
        mid = self._post(room, n, ats, reply)["id"]
        if room["kind"] != "group":
            return
        room["cursor"][n] = len(room["msgs"])
        queued = {x for r in room["relays"] for x in r["order"][r["i"]:]}
        for t in ats:
            if t in queued:         # 它本来就排在接力后面，马上会轮到，不用再转一次
                continue
            auto = room["allow"] and room["hops"] < MAX_HOPS and self._forward(room, n, t, reply, mid)
            if auto:
                room["hops"] += 1
            else:
                room["pending"].append({"id": secrets.token_hex(4), "from": n, "to": t, "text": reply, "mid": mid})

    def _own(self, a, finals=None):
        """没有会话在等它时，它给出的最终回复（后台任务跑完后接着干出来的、定时任务触发的、直接在终端里问出来的）。"""
        n = a["name"]
        if finals is None:
            _, finals = self.b.read(a)
        done = self.done.get(n)
        if done is None or done > len(finals):      # 第一次见到它，或记录文件换了：已有的不补
            done = len(finals)
        self.done[n] = len(finals)       # 先记下：转给别的 agent 时会再进到这里
        if len(finals) <= done:
            return
        names, srcs = [x["name"] for x in self.b.agents()], self.b.sources(a)
        for i in range(done, len(finals)):
            src = srcs[i] if i < len(srcs) else None
            if src in ("", "dm"):                  # 你在它终端里直接问的，或单聊里的事：只对你说
                room = self._dm(n)
            elif src and src in self.rooms:        # 追得到是哪个群的事引出来的
                room = self.rooms[src]
            else:
                room = self._home(n, finals[i], names)
            self._publish(n, room, finals[i], names)

    def _deliver(self, room, agent, lead, text, mid, kind="u"):
        """把 agent 在这个会话里没看过的内容 + 这次的话，送进它的终端。开头带标记，重启后靠它还原聊天记录。
        lead 是一句很短的来源说明，比如 "用户远程发来"；text 是正文。"""
        name = agent["name"]
        if name not in room["cursor"]:
            lead += REMOTE
        got = room["got"].setdefault(name, set())
        got.add(mid)
        seen = room["cursor"].get(name, 0)
        news = [m for m in room["msgs"][seen:] if m["from"] not in (name, "system") and m["id"] not in got]
        if room["kind"] == "group" and name not in room["cursor"]:
            self._post(room, "system", [], "%s 加入了群聊" % name)
        mark = MARK % ("dm" if room["kind"] == "dm" else room["id"], room["msgs"][mid]["n"])
        if news:
            parts = [mark + " 群里你没看过的："]
            for m in news:
                who = "用户" if m["from"] == "user" else m["from"]
                tgt = (" → " + "、".join(m["to"])) if m["to"] else ""
                parts.append("%s%s：%s" % (who, tgt, m["text"][:CLIP]))
            parts += [lead + "：", text]
        else:
            parts = [mark + " " + lead + "：", text]
        _, finals = self.b.read(agent)
        room["cursor"][name] = len(room["msgs"])
        w = self.waiting.get(name)
        if w:               # 它还没回完又来一条（可以来自别的会话）：照送，由 CLI 自己决定排队还是合并
            w["queue"].append(room["id"])
        else:
            self._own(agent, finals)     # 之前自己起头的回复先归位（它转给别的 agent 时，对方可能又转回来，所以下面再看一次）
            if name in self.waiting:
                self.waiting[name]["queue"].append(room["id"])
            else:
                self.waiting[name] = {"queue": [room["id"]], "base": len(finals), "got": 0, "last": time.time()}
        self.last_room[name] = room["id"]
        if room["kind"] == "group":
            self.last_group[name] = room["id"]

        def push(text="\n".join(parts)):      # 送进终端要一两秒，放到后台，页面不用等
            try:
                res = self.b.send(agent, text)
            except Exception as e:
                print("send error:", e, file=sys.stderr)
                res = False
            with self.lock:
                w = self.waiting.get(name)
                if res:
                    if w:
                        w["last"] = time.time()
                    if res == "typed":
                        self._post(room, "system", [], "消息已经打进 %s 的输入框，但没有确认提交成功。去它的终端看一眼，需要的话按一下回车" % name)
                    return
                if w:       # 只撤掉这一条的等待，它手上别的消息照常等
                    if room["id"] in w["queue"]:
                        w["queue"].remove(room["id"])
                    if not w["queue"]:
                        del self.waiting[name]
                self._post(room, "system", [], "消息没有送达 %s 的终端，请重发" % name)
        threading.Thread(target=push, daemon=True).start()
        return True

    def _quote(self, room, qid):
        """引用一条消息：只带是谁说的和开头一小段。对方的记录里有原文，靠这一小段就能对上，不用整条再发一遍。"""
        if not isinstance(qid, int) or not 0 <= qid < len(room["msgs"]) or room["msgs"][qid]["from"] == "system":
            return ""
        q = room["msgs"][qid]
        body = QUOTE_RE.sub("", q["text"])                  # 被引用的消息自己带的引用不再套一层
        body = re.sub(r"\[图片 [^\]]+\]", "（图片）", body)
        body = " ".join(body.split()).replace("@", "＠").replace("[", "［").replace("]", "］")   # 引用不算 @
        if len(body) > QUOTE_LEN:
            body = body[:QUOTE_LEN] + "…"
        return "[引用 %s：%s]\n" % ("用户" if q["from"] == "user" else q["from"], body)

    @staticmethod
    def _last_to(room, agents):
        """群里没 @ 人时发给谁：最后回复的那个 agent；你刚 @ 了人、对方还没回，就还是发给 @ 的人。"""
        for m in reversed(room["msgs"]):
            if m["from"] == "user" and m["to"]:
                return [n for n in m["to"] if n in agents]
            if m["from"] not in ("user", "system"):
                return [m["from"]] if m["from"] in agents else []
        return []

    def user_send(self, rid, text, quote=None):
        with self.lock:
            agents = {a["name"]: a for a in self.b.agents()}
            if rid.startswith("dm:") and rid[3:] in agents:
                room, to = self._dm(rid[3:]), [rid[3:]]
            elif rid in self.rooms:
                room = self.rooms[rid]
                to = mentions(text, agents) or self._last_to(room, agents)
                if not to:
                    return "请用 @名字 指定要对话的 agent"
            else:
                return "会话不存在"
            dead = [n for n in to if not agents[n]["alive"]]
            if dead:
                return "agent 不在线：" + "、".join(dead)
            # 终端停在选择或确认上时，送进去的回车会被当成"选第一项"，所以必须拦住
            if self.b.status(agents[to[0]]) == "needs_you":
                return to[0] + " 在等你选择，先用对话里的按钮处理，或取消后再发消息"
            if len(text) > MAX_TEXT:
                return "消息太长（%d 字），上限 %d 字。长内容建议存成文件，把路径发给它" % (len(text), MAX_TEXT)
            room["hops"] = 0
            text = self._quote(room, quote) + text
            mid = self._post(room, "user", to if room["kind"] == "group" else [], text)["id"]
            if len(to) == 1:
                where = "在群聊「%s」" % room["title"] if room["kind"] == "group" else ""
                self._deliver(room, agents[to[0]], "用户%s远程发来" % where, text, mid)
                return None
            # 一条消息 @ 了多个：按出现顺序接力，前一个回复了才送给下一个
            relay = {"id": secrets.token_hex(4), "mid": mid, "text": text, "order": to, "i": 0, "wait": None}
            room["relays"].append(relay)
            self._advance(room, relay, agents)
            return None

    def _advance(self, room, relay, agents):
        """接力走一步：把消息送给下一个。它在等你确认就先不送，下一轮再试。"""
        name = relay["order"][relay["i"]]
        a = agents.get(name)
        if not a or not a["alive"]:
            room["relays"].remove(relay)
            self._post(room, "system", [], "接力中断：%s 不在线" % name)
            return
        if self.b.status(a) == "needs_you":
            return
        order, i = relay["order"], relay["i"]
        note = "依次 @ 了 %s，%s" % ("、".join(order), "轮到你了" if i else "你先来")
        self._deliver(room, a, "用户在群聊「%s」远程发来（%s）" % (room["title"], note), relay["text"], relay["mid"], "r")
        relay["wait"], relay["i"] = name, i + 1

    def _relay_done(self, name, agents):
        """name 回复完了：它身后排着的接力往下走，或者结束。"""
        for room in self.rooms.values():
            for relay in list(room["relays"]):
                if relay["wait"] != name:
                    continue
                relay["wait"] = None
                if relay["i"] >= len(relay["order"]):
                    room["relays"].remove(relay)

    def cancel_relay(self, rid, pid):
        with self.lock:
            room = self.rooms.get(rid)
            for relay in list(room["relays"]) if room else []:
                if relay["id"] == pid:
                    room["relays"].remove(relay)
                    self._post(room, "system", [], "已取消：不再转给 " + "、".join(relay["order"][relay["i"]:]))
            return None

    def _forward(self, room, frm, to, text, mid):
        agents = {a["name"]: a for a in self.b.agents()}
        # 对方还在忙也照送，由它的 CLI 自己排队，和用户连发消息一个处理
        if to not in agents or not agents[to]["alive"]:
            return False
        if self.b.status(agents[to]) == "needs_you":
            return False
        return self._deliver(room, agents[to], "%s 在群聊「%s」 @ 了你" % (frm, room["title"]), text, mid, "f")

    def close_agent(self, name):
        with self.lock:
            a = next((x for x in self.b.agents() if x["name"] == name), None)
            if not a:
                return "没有这个 agent"
            self.b.close(a)
            self.waiting.pop(name, None)
            self.done.pop(name, None)
            self.last_room.pop(name, None)
            self.last_group.pop(name, None)
            self.rooms.pop("dm:" + name, None)
            shutil.rmtree(upload_dir("dm:" + name), ignore_errors=True)
            for r in self.rooms.values():
                r["pending"] = [p for p in r["pending"] if name not in (p["from"], p["to"])]
                if name in r["cursor"]:
                    del r["cursor"][name]
                    self._post(r, "system", [], "%s 已停止，退出了群聊" % name)
            return None

    def restart_agent(self, name):
        with self.lock:
            a = next((x for x in self.b.agents() if x["name"] == name), None)
            if not a:
                return "没有这个 agent"
            self.waiting.pop(name, None)
            return self.b.restart(a)

    # ---- 账号 ----
    def _team(self, kind, aid):
        """上次查到的团队信息。只读缓存，没查过就是空。"""
        c = self.acc_cache.get((kind, aid))
        return c[1]["team"] if c else ""

    def _usage(self, kind, aid, force=False):
        """上次查到的额度。超过 10 分钟（或点了刷新）就在后台重查一次，这次先给旧的。"""
        k = (kind, aid)
        t, items = self.usage_cache.get(k, (0, []))
        if (force or time.time() - t > 600) and k not in self.usage_busy:
            self.usage_busy.add(k)

            def work():
                try:
                    got = acc_usage(kind, aid)
                    if got or not items:
                        self.usage_cache[k] = (time.time(), got)
                    else:
                        self.usage_cache[k] = (time.time() - 540, items)      # 这次没问到：留着旧的，一分钟后再试
                finally:
                    self.usage_busy.discard(k)
            threading.Thread(target=work, daemon=True).start()
        return {"usage": items, "usage_at": clock(t) if t else "", "usage_busy": k in self.usage_busy}

    def usage_tick(self):
        """正在被 agent 用着的账号，定期查一次额度，agent 顶栏上的数字才不会太旧。"""
        if isinstance(self.b, DemoBackend):
            return
        ids = {(x["kind"], x["id"]) for x in load_accounts()}
        for a in load_registry():
            aid = a.get("account", "") if (a["kind"], a.get("account", "")) in ids else ""
            self._usage(a["kind"], aid)

    def accounts(self, fresh=False, usage=False):
        """每种 CLI 的账号：默认账号在最前。登录状态要起 CLI 才知道，所以缓存一分钟。"""
        if isinstance(self.b, DemoBackend):
            return {"claude": [], "codex": []}
        extra, reg = load_accounts(), load_registry()
        out = {}
        for kind in ("claude", "codex"):
            out[kind] = []
            ids = {x["id"] for x in extra if x["kind"] == kind}
            for a in [{"id": "", "name": default_names().get(kind, "")}] + [x for x in extra if x["kind"] == kind]:
                k = (kind, a["id"])
                if fresh or k not in self.acc_cache or time.time() - self.acc_cache[k][0] > 60:
                    self.acc_cache[k] = (time.time(), acc_status(kind, a["id"]))
                used = [x["name"] for x in reg if x["kind"] == kind and (x.get("account", "") if x.get("account", "") in ids else "") == a["id"]]
                st = self.acc_cache[k][1]
                use = self._usage(kind, a["id"], usage) if st["logged"] else {"usage": [], "usage_at": "", "usage_busy": False}
                out[kind].append(dict(id=a["id"], name=a["name"], label=acc_label(kind, a["id"], a["name"], st["team"]), used=used, **st, **use))
        return out

    def account_add(self, kind, name):
        if isinstance(self.b, DemoBackend):
            return "演示模式里不能加账号"
        if kind not in ACC_HOME:
            return "类型只能是 claude 或 codex"
        if name and not ACC_NAME_RE.fullmatch(name):
            return ACC_NAME_HINT
        with self.lock:
            accs = load_accounts()
            if name and (any(a["kind"] == kind and a["name"] == name for a in accs) or default_names().get(kind) == name):
                return "已有同名账号"
            aid = secrets.token_hex(3)
            save_accounts(accs + [{"id": aid, "kind": kind, "name": name}])
            acc_sync(kind, aid)
            self.new_acc = aid
        return None

    def account_rename(self, kind, aid, name):
        """给账号起名字，默认账号也可以。名字留空 = 用查到的团队信息来称呼。"""
        if kind not in ACC_HOME:
            return "类型只能是 claude 或 codex"
        if name and not ACC_NAME_RE.fullmatch(name):
            return ACC_NAME_HINT
        with self.lock:
            accs, defs = load_accounts(), default_names()
            names = {a["id"]: a["name"] for a in accs if a["kind"] == kind}
            names[""] = defs.get(kind, "")
            if aid not in names:
                return "没有这个账号"
            if name and any(n == name for i, n in names.items() if i != aid):
                return "已有同名账号"
            if aid:
                for a in accs:
                    if a["id"] == aid and a["kind"] == kind:
                        a["name"] = name
            else:
                defs[kind] = name
            save_accounts(accs, defs)
        return None

    def account_login(self, kind, aid):
        if isinstance(self.b, DemoBackend):
            return "演示模式里不能登录"
        if kind not in ACC_HOME or (aid and not any(a["id"] == aid and a["kind"] == kind for a in load_accounts())):
            return "没有这个账号"
        self.acc_cache.pop((kind, aid), None)      # aid 为空是默认账号：登录的就是 CLI 原来的那份
        err = self.b.login(kind, aid)
        if not err:
            def after():
                self.b.login_wait(kind, aid)
                self.acc_cache.pop((kind, aid), None)
            threading.Thread(target=after, daemon=True).start()
        return err

    def account_del(self, kind, aid):
        if isinstance(self.b, DemoBackend):
            return "演示模式里没有账号"
        with self.lock:
            accs = load_accounts()
            if not any(a["id"] == aid and a["kind"] == kind for a in accs):
                return "没有这个账号"
            using = [a["name"] for a in load_registry() if a["kind"] == kind and a.get("account") == aid]
            if using:
                return "还有 agent 在用这个账号：%s。先把它们切到别的账号" % "、".join(using)
            self.b.logout(kind, aid)
            d = acc_dir(kind, aid)
            for n in os.listdir(d) if os.path.isdir(d) else []:      # 链接只删链接本身，原目录里的东西不动
                p = os.path.join(d, n)
                if os.path.islink(p) or not os.path.isdir(p):
                    os.unlink(p)
                else:
                    shutil.rmtree(p, ignore_errors=True)
            if os.path.isdir(d):
                os.rmdir(d)
            save_accounts([a for a in accs if not (a["id"] == aid and a["kind"] == kind)])
            self.acc_cache.pop((kind, aid), None)
        return None

    def account_switch(self, name, aid):
        """让一个 agent 换账号：停掉它的 CLI，用另一个账号接着同一个会话启动。"""
        if isinstance(self.b, DemoBackend):
            return "演示模式里没有账号"
        with self.lock:
            a = next((x for x in self.b.agents() if x["name"] == name), None)
            if not a:
                return "没有这个 agent"
            if a.get("tty"):
                return "它是接入的会话，页面管不了它的终端。先用 agent-room move 把它转到后台终端"
            if aid and not any(x["id"] == aid and x["kind"] == a["kind"] for x in load_accounts()):
                return "没有这个账号"
            if a.get("account", "") == aid:
                return "它已经在用这个账号"
            if a["alive"] and (name in self.waiting or self.b.status(a) in ("busy", "needs_you")):
                return "它还在干活或在等你确认，等它停下来再换"
            st = acc_status(a["kind"], aid)
            self.acc_cache[(a["kind"], aid)] = (time.time(), st)
            if not st["logged"]:
                return "这个账号还没登录，先在「账号」里登录"
            old, fresh = a.get("account", ""), a["kind"] == "codex" and not self.b._transcript(a)

            def put(acc):
                reg = load_registry()
                for x in reg:
                    if x["name"] == name:
                        x["account"] = acc
                        if fresh:
                            x["started"] = time.time()      # 它还没说过话，没有可接的会话：新开的那份记录从现在起认
                save_registry(reg)

            self.b.stop(a)
            put(aid)
            err = self.b.restart(dict(a, alive=False, account=aid))
            if err:
                put(old)
                back = self.b.restart(dict(a, alive=False, account=old))
                return "换账号没成功（%s）。%s" % (err, "已经用原来的账号重新启动" if not back else "原来的账号也没启动起来，点「重新启动」再试")
        return None

    def press(self, name, key):
        with self.lock:
            a = next((x for x in self.b.agents() if x["name"] == name), None)
            if not a or not a["alive"]:
                return "它不在线"
            if self.b.status(a) != "needs_you":
                return "它现在没有在等你选择"
            if not self.b.key(a, key):
                return "这个 agent 不支持在页面上操作，去它的终端处理"
            time.sleep(0.25)
            self.status[name] = self.b.status(a)      # 马上重读一次屏幕，页面好看到结果
            return None

    def set_allow(self, rid, allow):
        with self.lock:
            room = self.rooms.get(rid)
            if not room or room["kind"] != "group":
                return "群聊不存在"
            room["allow"], room["hops"] = allow, 0
            self._save_groups()
            return None

    def decide(self, rid, pid, ok):
        with self.lock:
            room = self.rooms.get(rid)
            for p in list(room["pending"]) if room else []:
                if p["id"] != pid:
                    continue
                if not ok:
                    room["pending"].remove(p)
                elif self._forward(room, p["from"], p["to"], p["text"], p["mid"]):
                    room["pending"].remove(p)
                    room["hops"] = 0        # 你点了同意，自动转发的次数重新算
                else:
                    return "%s 在终端里等你选择，或不在线" % p["to"]
            return None

    def tick(self):
        with self.lock:
            agents = self.b.agents()
            names = [a["name"] for a in agents]
            for a in agents:
                n = a["name"]
                self.status[n] = self.b.status(a)
                if n not in self.waiting:
                    self._own(a)
                    continue
                if not a["alive"]:
                    for rid in dict.fromkeys(self.waiting.pop(n)["queue"]):
                        if rid in self.rooms:
                            self._post(self.rooms[rid], "system", [], "%s 的终端已退出，这条消息没有回复" % n)
                    for room in self.rooms.values():
                        for relay in [r for r in room["relays"] if r["wait"] == n]:
                            room["relays"].remove(relay)
                            if relay["i"] < len(relay["order"]):
                                self._post(room, "system", [], "接力中断：%s 退出了，后面的没有继续" % n)
                    continue
                w = self.waiting[n]

                def publish(rid, reply):
                    if rid in self.rooms:
                        self._publish(n, self.rooms[rid], reply, names)

                _, finals = self.b.read(a)
                # 等待期间它给出的每条最终回复，同步到所有还在等它的会话。
                # 分不清哪条回复对应哪条消息（CLI 可能排队、合并、乱序），所以不猜，都给。
                for reply in finals[w["base"]:]:
                    w["base"] += 1
                    w["got"] += 1
                    w["last"] = time.time()
                    for rid in dict.fromkeys(w["queue"]):
                        publish(rid, reply)
                self.done[n] = w["base"]
                # 回复数够了就结束；合并成一轮时回复会少于发送数，它空闲并安静一会儿后也结束
                quiet = self.status[n] == "idle" and time.time() - w["last"] > 8
                if w["got"] >= len(w["queue"]) or (w["got"] >= 1 and quiet):
                    del self.waiting[n]
                    self._relay_done(n, {x["name"]: x for x in agents})
                elif self.status[n] != "idle":
                    w["idle"] = None
                elif w["got"] == 0 and not w.get("stalled"):
                    # 连续空闲满一分钟还没有回复：提示一次，但继续等。屏幕判断可能看错（比如它停在确认框上），
                    # 所以不放弃这一轮，它之后回复了照样同步过来
                    w["idle"] = w.get("idle") or time.time()
                    if time.time() - max(w["idle"], w["last"]) <= 60:
                        continue
                    w["stalled"] = True
                    for rid in dict.fromkeys(w["queue"]):
                        if rid in self.rooms:
                            self._post(self.rooms[rid], "system", [], "%s 停下来一分钟了还没有回复，可能被取消或在等你确认；它之后回复了仍会同步到这里" % n)
                    for room in self.rooms.values():
                        for relay in [r for r in room["relays"] if r["wait"] == n]:
                            room["relays"].remove(relay)
                            if relay["i"] < len(relay["order"]):
                                self._post(room, "system", [], "接力中断：%s 没有回复，后面的没有继续" % n)
            amap = {x["name"]: x for x in agents}
            for room in self.rooms.values():
                for relay in list(room["relays"]):
                    if relay["wait"] is None and relay["i"] < len(relay["order"]):
                        self._advance(room, relay, amap)

    def state(self, have=None):
        """have: 页面手上已有的 {boot, n: {会话: 条数}}。条数没变的会话不再传消息内容，页面沿用自己手上的。"""
        with self.lock:
            had = have["n"] if isinstance(have, dict) and have.get("boot") == self.boot and isinstance(have.get("n"), dict) else {}

            def msgs(r):
                return {"same": True} if r["msgs"] and had.get(r["id"]) == len(r["msgs"]) else {"msgs": r["msgs"][-300:]}
            agents = self.b.agents()
            for a in agents:
                self._dm(a["name"])
            live = {a["name"] for a in agents}

            def st(a):
                n = a["name"]
                if not a["alive"]:
                    return "offline"
                s, w = self.status.get(n, "idle"), self.waiting.get(n)
                # 已经回过、终端也停了两秒：多半是几条合并成一轮回完了，不再显示进行中（后台照旧多等一会儿）
                if w and s == "idle" and not (w["got"] >= 1 and time.time() - w["last"] > 2):
                    return "busy"
                return s
            return {
                "agents": [{"name": a["name"], "kind": a["kind"], "cwd": a["cwd"], "tmux": a.get("tmux", ""), "model": a.get("model", ""), "account": a.get("account", ""), "status": st(a), "joined": bool(a.get("tty")),
                            "screen": self.b.screens.get(a["name"], "") if st(a) == "needs_you" else "",
                            "keys": self.b.can_key(a),
                            "ins": (self.waiting.get(a["name"]) or {}).get("queue", [])} for a in agents],
                "rooms": [{"id": r["id"], "kind": r["kind"], "title": r["title"], **msgs(r),
                           "pending": r["pending"], "members": list(r["cursor"]), "allow": r["allow"],
                           "relays": [{"id": x["id"], "wait": x["wait"], "next": x["order"][x["i"]:]}
                                      for x in r["relays"] if x["i"] < len(x["order"])]}
                          for r in self.rooms.values() if r["kind"] == "group" or r["id"][3:] in live],
                "models": model_choices(), "model_default": load_models(), "ui": int(os.path.getmtime(WEB)),
                "max_hops": MAX_HOPS, "accounts": {k: [{"id": x["id"], "name": acc_label(k, x["id"], x["name"], self._team(k, x["id"]))} for x in load_accounts() if x["kind"] == k] for k in ACC_HOME},
                "acc_default": {k: acc_label(k, "", default_names().get(k, ""), self._team(k, "")) for k in ACC_HOME},
                "acc_used": {k + ":" + i: max([x["used"] for x in v[1] if x["used"] is not None] or [None]) for (k, i), v in self.usage_cache.items()}, "boot": self.boot, "fkey": self.fkey, "ready": self.ready, "cmd": "agent-room" if shutil.which("agent-room") else "python3 " + os.path.abspath(__file__), "demo": isinstance(self.b, DemoBackend),
                "home": os.path.join(HOME, "myprojects") if os.path.isdir(os.path.join(HOME, "myprojects")) else HOME,
            }


# ---------- HTTP ----------

def serve(room, port, token, open_browser):
    remote, fails = load_remote(), {}      # fails: 设备地址 -> (输错次数, 锁到什么时候)
    if isinstance(room.b, DemoBackend):
        remote["enabled"] = False

    def note(*a):       # 登录相关的事记到日志里，出了"进不去"的问题才有据可查
        print(time.strftime("%m-%d %H:%M:%S"), *a, file=sys.stderr, flush=True)

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, obj, code=200):
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            if len(body) > 2000 and "gzip" in self.headers.get("Accept-Encoding", ""):
                body = gzip.compress(body, 5)
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _local(self):
            return (self.client_address[0] in ("127.0.0.1", "::1")
                    and self.headers.get("Host", "") in ("127.0.0.1:%d" % port, "localhost:%d" % port))

        def _who(self):
            """local：本机浏览器。remote：已用口令登录的其他设备。login：内网设备但还没登录。None：拒绝。"""
            if self._local():
                return "local"
            ip = self.client_address[0]
            try:
                addr = ipaddress.ip_address(ip)
                inner = addr.is_private or addr in ipaddress.ip_network("100.64.0.0/10")
            except ValueError:
                inner = False
            if not remote["enabled"] or not inner or addr.is_loopback:
                if self.path == "/":
                    note("拒绝访问", ip, "不是内网地址" if remote["enabled"] else "其他设备访问未开启")
                return None
            m = re.search(r"(?:^|;\s*)ar=([0-9a-f]{32})", self.headers.get("Cookie", ""))
            if m and m.group(1) in remote["sessions"]:
                return "remote"
            if self.path == "/":
                note("要求输入口令", ip, "带了过期或未知的登录凭据" if m else "没有登录凭据")
            return "login"

        def _login(self):
            ip, now = self.client_address[0], time.time()
            count, until = fails.get(ip, (0, 0))
            if now < until:
                note("登录被锁", ip)
                return self._json({"error": "试错太多次，%d 分钟后再试" % ((until - now) // 60 + 1)}, 429)
            n = int(self.headers.get("Content-Length") or 0)
            try:
                code = str(json.loads(self.rfile.read(min(n, 1000)) or b"{}").get("code", ""))
            except Exception:
                code = ""
            norm = lambda x: re.sub(r"[^A-Z0-9]", "", x.upper())
            if not remote["code"] or not hmac.compare_digest(norm(code), norm(remote["code"])):
                count += 1
                fails[ip] = (0, now + 600) if count >= 5 else (count, 0)
                note("口令错误", ip, "第 %d 次" % count)
                return self._json({"error": "口令不对"}, 403)
            fails.pop(ip, None)
            sid = secrets.token_hex(16)
            remote["sessions"][sid] = {"ip": ip, "at": int(now)}
            save_remote(remote)
            note("登录成功", ip)
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Set-Cookie", "ar=%s; Max-Age=2592000; Path=/; HttpOnly; SameSite=Lax" % sid)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _file(self, who):
            def fail(code, msg):
                body = ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
                        "<body style='font:14px -apple-system,sans-serif;padding:40px;color:#555'>" + msg).encode()
                self.send_response(code)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            # 钥匙放在地址里：网页引用的同目录图片会自动带上它
            m = re.match(r"/file/([0-9a-f]{16})(/[^?#]*)", self.path)
            if who is None or not m or not hmac.compare_digest(m.group(1), room.fkey):
                return fail(403, "打不开：链接已失效。回到 agent-room 页面重新点一次。")
            p = urllib.parse.unquote(m.group(2))
            real = room.file_ok(HOME + p[2:] if p.startswith("/~/") else p)
            if not real:
                return fail(404, "打不开：文件不存在，或者不在 agent 消息提到过的文件夹里。")
            ext = os.path.splitext(real)[1][1:].lower()
            ctype = "text/plain" if ext in TEXT_EXT else mimetypes.guess_type(real)[0] or "application/octet-stream"
            self.send_response(200)
            self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith("text/") else ""))
            self.send_header("Content-Length", str(os.path.getsize(real)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if ext in ("html", "htm", "svg", "xhtml"):      # 网页里的脚本可以跑，但碰不到 agent-room 自己的页面和接口
                self.send_header("Content-Security-Policy", "sandbox allow-scripts allow-popups allow-modals allow-downloads allow-forms")
            self.end_headers()
            try:
                with open(real, "rb") as f:
                    shutil.copyfileobj(f, self.wfile)
            except OSError:
                pass

        def do_GET(self):
            who = self._who()
            if self.path.startswith("/file/"):
                return self._file(who)
            if who == "login" and self.path == "/":
                html = LOGIN_PAGE.encode()
                self.send_response(200)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                return self.wfile.write(html)
            if who not in ("local", "remote"):
                return self._json({"error": "forbidden"}, 403)
            if self.path == "/":
                html = open(WEB, encoding="utf-8").read().replace("__TOKEN__", token).encode()
                self.send_response(200)
                self.send_header("Cache-Control", "no-store")     # 页面常改，别让浏览器用旧的
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
            elif self.path.split("?")[0] == "/api/state":
                try:
                    have = json.loads(urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("have", ["null"])[0])
                except Exception:
                    have = None
                self._json(dict(room.state(have), remote=who == "remote"))
            elif self.path.split("?")[0] == "/api/accounts":
                q = self.path.partition("?")[2]
                self._json(room.accounts("fresh" in q, "usage" in q))
            elif self.path.startswith("/upload/"):     # 页面里点开看粘贴过的图片
                m = re.fullmatch(r"/upload/([0-9a-f]{12})/([0-9a-f-]+\.(png|jpg|gif|webp))", self.path)
                f = os.path.join(UPLOADS, m.group(1), m.group(2)) if m else ""
                if not m or not os.path.isfile(f):
                    return self._json({"error": "not found"}, 404)
                data = open(f, "rb").read()
                self.send_response(200)
                self.send_header("Content-Type", {v: k for k, v in IMAGE_EXT.items()}[m.group(3)])
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self._json({"error": "not found"}, 404)

        def do_POST(self):
            who = self._who()
            if who in ("login", "remote") and self.path == "/login":
                return self._login()
            if who is None:
                note("拒绝访问", self.client_address[0], self.path)
            if who not in ("local", "remote") or self.headers.get("X-Room-Token") != token:
                return self._json({"error": "forbidden"}, 403)
            n = int(self.headers.get("Content-Length") or 0)
            if self.path.startswith("/api/upload"):
                rid = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("room", [""])[0]
                ctype = self.headers.get("Content-Type", "")
                if ctype not in IMAGE_EXT:
                    return self._json({"error": "只支持 PNG、JPG、GIF、WebP 图片"}, 400)
                if not 0 < n <= MAX_UPLOAD:
                    return self._json({"error": "图片不能超过 20 MB"}, 400)
                with room.lock:
                    known = rid in room.rooms
                if not known:
                    return self._json({"error": "会话不存在"}, 400)
                return self._json({"ok": True, "path": save_upload(rid, ctype, self.rfile.read(n))})
            try:
                d = json.loads(self.rfile.read(n) or b"{}")
            except Exception:
                return self._json({"error": "bad json"}, 400)
            if self.path == "/api/unupload":      # 在输入框里把图片删了：文件也删掉
                f = os.path.realpath(str(d.get("path", "")))
                if os.path.dirname(os.path.dirname(f)) == os.path.realpath(UPLOADS) and os.path.isfile(f):
                    os.remove(f)
                return self._json({"ok": True})
            if self.path == "/api/send":
                err = room.user_send(str(d.get("room", "")), str(d.get("text", "")).strip(), d.get("quote"))
                self._json({"error": err} if err else {"ok": True}, 400 if err else 200)
            elif self.path == "/api/add":
                name, kind, model = str(d.get("name", "")).strip(), d.get("kind"), str(d.get("model") or "").strip()
                account = str(d.get("account") or "")
                cwd = os.path.abspath(os.path.expanduser(str(d.get("cwd") or "~").strip()))
                if not NAME_RE.fullmatch(name):
                    err = NAME_HINT
                elif kind not in ("claude", "codex"):
                    err = "类型只能是 claude 或 codex"
                elif not os.path.isdir(cwd):
                    err = "目录不存在：" + cwd
                elif model and not MODEL_RE.fullmatch(model):
                    err = "模型名只能用字母、数字和 . _ - : [ ]"
                elif account and not any(x["id"] == account and x["kind"] == kind for x in load_accounts()):
                    err = "没有这个账号"
                else:
                    with room.lock:
                        err = room.b.add(name, kind, cwd, model, account)
                    if not err and d.get("as_default"):
                        save_model(kind, model)
                self._json({"error": err} if err else {"ok": True}, 400 if err else 200)
            elif self.path == "/api/open":
                a = next((x for x in room.b.agents() if x["name"] == d.get("name")), None)
                ok = bool(a) and room.b.open_terminal(a)
                self._json({"ok": True} if ok else {"error": "它的终端已退出，先重新启动" if a and not a["alive"] else "打不开终端"}, 200 if ok else 400)
            elif self.path in ("/api/close", "/api/restart"):
                fn = room.close_agent if self.path == "/api/close" else room.restart_agent
                err = fn(str(d.get("name", "")))
                self._json({"error": err} if err else {"ok": True}, 400 if err else 200)
            elif self.path == "/api/allow":
                err = room.set_allow(str(d.get("room", "")), bool(d.get("allow")))
                self._json({"error": err} if err else {"ok": True}, 400 if err else 200)
            elif self.path == "/api/decide":
                err = room.decide(str(d.get("room")), str(d.get("id")), bool(d.get("ok")))
                self._json({"error": err} if err else {"ok": True}, 400 if err else 200)
            elif self.path == "/api/key":
                err = room.press(str(d.get("name", "")), str(d.get("key", "")))
                self._json({"error": err} if err else {"ok": True}, 400 if err else 200)
            elif self.path == "/api/relay_cancel":
                room.cancel_relay(str(d.get("room")), str(d.get("id")))
                self._json({"ok": True})
            elif self.path == "/api/group_del":
                err = room.del_group(str(d.get("room")))
                self._json({"error": err} if err else {"ok": True}, 400 if err else 200)
            elif self.path.startswith("/api/account_"):
                kind, aid = str(d.get("kind", "")), str(d.get("id", ""))
                if self.path == "/api/account_add":        # 新增后直接打开登录窗口。远程设备开不了，只新增
                    err = room.account_add(kind, str(d.get("name", "")).strip())
                    if not err and who != "remote":
                        err = room.account_login(kind, room.new_acc)
                        if err:
                            err = "账号已新增，但登录窗口没打开：" + err
                elif self.path == "/api/account_rename":
                    err = room.account_rename(kind, aid, str(d.get("name", "")).strip())
                elif self.path == "/api/account_login":
                    err = "登录要在电脑前操作：它会在电脑上打开终端和浏览器" if who == "remote" else room.account_login(kind, aid)
                elif self.path == "/api/account_del":
                    err = room.account_del(kind, aid)
                elif self.path == "/api/account_switch":
                    err = room.account_switch(str(d.get("name", "")), str(d.get("account", "")))
                else:
                    err = "not found"
                self._json({"error": err} if err else {"ok": True}, 400 if err else 200)
            elif self.path == "/api/group":
                self._json({"ok": True, "id": room.new_group(str(d.get("title", "")).strip()[:30])})
            else:
                self._json({"error": "not found"}, 404)

    def loop():
        try:
            room.restore()      # 页面先能打开，聊天记录随后出现
        except Exception as e:
            print("restore error:", e, file=sys.stderr)
        room.ready = True
        n = 0
        while True:
            try:
                room.tick()
                if n % 60 == 5:
                    room.usage_tick()
            except Exception as e:
                print("tick error:", e, file=sys.stderr)
            n += 1
            time.sleep(1)

    threading.Thread(target=loop, daemon=True).start()
    url = "http://127.0.0.1:%d/" % port
    print("agent-room 已启动：" + url)
    if open_browser:
        webbrowser.open(url)
    ThreadingHTTPServer(("0.0.0.0" if remote["enabled"] else "127.0.0.1", port), H).serve_forever()


def add_agent(name, kind, cwd, model="", account=""):
    """在 tmux 里启动一个 agent 并登记。成功返回 None，失败返回原因。"""
    # 后台会话用内部编号命名，名字只用于显示和 @
    tm, sid = "room-" + secrets.token_hex(4), str(uuid.uuid4())
    if any(a["name"] == name for a in load_registry()):
        return "已有同名 agent"
    cmd = acc_prefix(kind, account) + ("claude --session-id %s -n %s" % (sid, shlex.quote(name)) if kind == "claude" else "codex") + model_flag(kind, model)
    code, _ = sh("tmux", "new-session", "-d", "-s", tm, "-x", "200", "-y", "50", "-c", cwd, cmd)
    if code != 0:
        return "tmux 会话创建失败"
    reg = [a for a in load_registry() if a["name"] != name]
    reg.append({"name": name, "kind": kind, "tmux": tm, "cwd": cwd, "session_id": sid, "started": time.time(), "model": model, "account": account})
    save_registry(reg)
    return None


def cmd_add(name, kind, cwd, model=None):
    if not NAME_RE.fullmatch(name):
        sys.exit(NAME_HINT)
    model = load_models()[kind] if model is None else model
    if model and not MODEL_RE.fullmatch(model):
        sys.exit("模型名只能用字母、数字和 . _ - : [ ]")
    cwd = os.path.abspath(os.path.expanduser(cwd))
    err = add_agent(name, kind, cwd, model)
    if err:
        sys.exit(err)
    tm = next(a["tmux"] for a in load_registry() if a["name"] == name)
    print("已启动 %s（%s）。进入它的终端：tmux attach -t %s" % (name, kind, tm))


def cmd_join(name, kind, want_tty=None):
    """在一个正在跑的 Claude Code / Codex 会话里执行（! python3 room.py join 名字），把它接进来。"""
    if not NAME_RE.fullmatch(name):
        sys.exit(NAME_HINT)
    tty, pid = None, os.getpid()
    for _ in range(12):                      # 顺着父进程往上找终端和 CLI 类型
        _, out = sh("ps", "-o", "ppid=,tty=,command=", "-p", str(pid))
        parts = out.split(None, 2)
        if len(parts) < 3:
            break
        ppid, t, cmd = parts
        if t.startswith("ttys") and not tty:
            tty = "/dev/" + t
        exe = os.path.basename(cmd.split()[0])
        if not kind and exe in ("claude", "codex"):
            kind = exe
        if not kind and "codex" in cmd:
            kind = "codex"
        if not kind and "claude" in cmd:
            kind = "claude"
        pid = int(ppid)
        if pid <= 1:
            break
    if not kind:
        sys.exit("认不出是 Claude Code 还是 Codex，请加 --kind claude 或 --kind codex")
    resume_id = None
    if want_tty:
        tty = "/dev/" + want_tty.replace("/dev/", "")
    if not tty or want_tty:
        # Codex 的命令由后台服务进程执行，顺着父进程找不到终端，改成按进程列表找它的界面进程
        taken = {a.get("tty") for a in load_registry()}
        found = []
        _, out = sh("ps", "-axo", "pid=,tty=,command=")
        for line in out.splitlines():
            parts = line.split(None, 2)
            if len(parts) < 3 or not parts[1].startswith("ttys"):
                continue
            argv = parts[2].split()
            if os.path.basename(argv[0]) != kind or "app-server" in argv:
                continue
            _, w = sh("lsof", "-a", "-d", "cwd", "-Fn", "-p", parts[0])
            pcwd = next((x[1:] for x in w.splitlines() if x.startswith("n")), "")
            found.append({"tty": "/dev/" + parts[1], "cwd": pcwd, "argv": argv})
        if want_tty:
            found = [f for f in found if f["tty"] == tty]
        else:
            found = [f for f in found if f["tty"] not in taken]
            same = [f for f in found if f["cwd"] == os.getcwd()]
            found = same or found
        if len(found) > 1:
            lines = ["  --tty %s    目录 %s    %s" % (f["tty"][5:], f["cwd"], " ".join(f["argv"])[:60]) for f in found]
            sys.exit("找到多个 %s 会话，分不清是哪一个。请在命令后面加上对应的 --tty：\n%s" % (kind, "\n".join(lines)))
        if not found:
            sys.exit("找不到所在的终端。请在系统自带终端里运行的会话中执行")
        tty = found[0]["tty"]
        m = re.search(r"\bresume ([0-9a-f]{8}-[0-9a-f-]{27})", " ".join(found[0]["argv"]))
        resume_id = m.group(1) if m else None
    if tab(tty, "read") is None:
        sys.exit("这个会话不在系统自带的终端里（或终端没有授权脚本控制），暂不支持")
    cwd = os.getcwd()
    if kind == "claude":
        sid = os.environ.get("CLAUDE_SESSION_ID") or os.environ.get("CLAUDE_CODE_SESSION_ID")
        files = glob.glob(os.path.join(HOME, ".claude", "projects", "*", (sid or "*") + ".jsonl"))
    else:
        every = glob.glob(os.path.join(HOME, ".codex", "sessions", "*", "*", "*", "rollout-*.jsonl"))
        files = [f for f in every if resume_id and f.endswith(resume_id + ".jsonl")]
        if not files:
            files = [f for f in every if time.time() - os.path.getmtime(f) < 3600]
            files = [f for f in files if not json.loads(open(f).readline()).get("payload", {}).get("parent_thread_id")]
    if not files:
        sys.exit("找不到这个会话的记录文件")
    transcript = max(files, key=os.path.getmtime)   # 刚执行了这条命令，当前会话的记录是最新的
    reg = [a for a in load_registry() if a["name"] != name and a.get("tty") != tty]
    reg.append({"name": name, "kind": kind, "tty": tty, "cwd": cwd, "transcript": transcript, "started": time.time()})
    save_registry(reg)
    print("已接入 agent-room：%s（%s，%s）。之后可以在页面里 @%s。" % (name, kind, tty, name))


def cmd_move(name):
    """把接入的会话转成后台终端里的会话：对话接着原来的，页面上可以直接按键选择。要先退出原来终端里的 CLI。"""
    reg = load_registry()
    a = next((x for x in reg if x["name"] == name), None)
    if not a:
        sys.exit("没有叫 %s 的 agent" % name)
    if not a.get("tty"):
        sys.exit("%s 已经在后台终端里了，不用转" % name)
    if not os.path.exists(a.get("transcript") or ""):
        sys.exit("找不到 %s 的会话记录，没法接着原来的对话" % name)
    if tty_alive(a):
        sys.exit("先退出 %s 终端里的 %s（等它手上的活干完，输入 /quit 或按两次 Ctrl+C），再运行一次这条命令。\n"
                 "同一个会话不能同时开两份。" % (name, "Claude Code" if a["kind"] == "claude" else "Codex"))
    new = {k: v for k, v in a.items() if k != "tty"}
    new["tmux"] = "room-" + secrets.token_hex(4)
    if a["kind"] == "claude":
        new["session_id"] = os.path.basename(a["transcript"])[:-len(".jsonl")]
        # 恢复 Claude Code 的会话要回到它最初启动的目录
        with open(a["transcript"], encoding="utf-8", errors="replace") as f:
            for _, line in zip(range(200), f):
                m = re.search(r'"cwd":"((?:[^"\\]|\\.)*)"', line)
                if m:
                    new["cwd"] = json.loads('"%s"' % m.group(1))
                    break
    err = TmuxBackend().restart(dict(new, alive=False))
    if err:
        sys.exit("没转成功：%s。登记没有改动，可以在原来的终端里重新打开它" % err)
    save_registry([new if x["name"] == name else x for x in reg])
    print("已把 %s 转到后台终端，对话接着原来的。页面上点「打开它的终端」可以看到它。" % name)


def cmd_remote(action):
    """开关手机等其他设备的访问。只接受内网地址，并且要输入口令。"""
    c = load_remote()
    if action == "on":
        if not c["code"]:
            raw = "".join(secrets.choice("ABCDEFGHJKMNPQRSTUVWXYZ23456789") for _ in range(8))
            c["code"] = raw[:4] + "-" + raw[4:]
        c["enabled"] = True
        save_remote(c)
    elif action == "off":
        c["enabled"], c["sessions"] = False, {}
        save_remote(c)
    elif action == "reset":
        c["code"], c["sessions"] = "", {}
        save_remote(c)
        return cmd_remote("on") if c["enabled"] else print("口令已清除。")
    if c["enabled"]:
        print("其他设备访问：已开启\n地址：http://%s:7788/\n口令：%s\n已登录的设备：%d 台" % (lan_ip(), c["code"], len(c["sessions"])))
    else:
        print("其他设备访问：已关闭")
    if action in ("on", "off"):
        print("需要重启服务才生效。")


def main():
    ap = argparse.ArgumentParser(description="在多个终端 agent 之间传话的本地页面")
    ap.add_argument("--port", type=int, default=7788)
    ap.add_argument("--demo", action="store_true", help="使用演示数据")
    ap.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    sub = ap.add_subparsers(dest="cmd")
    a = sub.add_parser("add", help="在 tmux 里启动一个 agent 并登记")
    a.add_argument("name")
    a.add_argument("kind", choices=["claude", "codex"])
    a.add_argument("--dir", default=".")
    a.add_argument("--model", help="不写就用页面上设的默认模型；写空串 \"\" 表示跟随 CLI 自己的默认")
    j = sub.add_parser("join", help="在已有会话里执行，把这个会话接进来")
    j.add_argument("name")
    j.add_argument("--kind", choices=["claude", "codex"])
    j.add_argument("--tty", help="有多个同类会话时，指定是哪个终端，例如 ttys003")
    mv = sub.add_parser("move", help="把接入的会话转到后台终端，页面上就能直接按键选择")
    mv.add_argument("name")
    r = sub.add_parser("remote", help="开关手机等其他设备的访问")
    r.add_argument("action", nargs="?", default="status", choices=["on", "off", "status", "reset"])
    args = ap.parse_args()
    if args.cmd == "remote":
        return cmd_remote(args.action)
    if args.cmd == "move":
        return cmd_move(args.name)
    if args.cmd == "add":
        return cmd_add(args.name, args.kind, args.dir, args.model)
    if args.cmd == "join":
        return cmd_join(args.name, args.kind, args.tty)
    for f in glob.glob(os.path.join(UPLOADS, "*", "*")):      # 聊天记录重启后还在，图片不能跟着清；只清一周前的
        if time.time() - os.path.getmtime(f) > 7 * 86400:
            os.remove(f)
    room = Hub(DemoBackend() if args.demo else TmuxBackend())
    serve(room, args.port, load_token(), not args.no_open)


if __name__ == "__main__":
    main()
