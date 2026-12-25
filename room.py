#!/usr/bin/env python3
"""agent-room: 本地页面，在多个终端 agent 之间传话。

用法:
  python3 room.py add <名字> <claude|codex> [--dir 目录]   在 tmux 里启动一个 agent 并登记
  python3 room.py                                         启动页面服务
  python3 room.py --demo                                  用演示数据启动页面
"""
import argparse, glob, json, os, re, secrets, subprocess, sys, threading, time, uuid, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOME = os.path.expanduser("~")
CONF = os.path.join(HOME, ".config", "agent-room")
REGISTRY = os.path.join(CONF, "agents.json")
WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "index.html")
MAX_HOPS = 4          # agent 互相 @ 的连续自动转发上限
CLIP = 4000           # 单条消息带给 agent 的最大字数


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


# ---------- 会话记录解析 ----------

def _text_of(content, kinds):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(x.get("text", "") for x in content
                         if isinstance(x, dict) and x.get("type") in kinds)
    return ""


def parse_claude(path):
    """返回 (events, finals)。events: 该 agent 视角的完整过程；finals: 每轮的最终回复。"""
    events, finals = [], []
    for line in open(path, errors="replace"):
        try:
            d = json.loads(line)
        except Exception:
            continue
        if d.get("isSidechain") or d.get("isMeta"):
            continue
        m, ts = d.get("message") or {}, d.get("timestamp", "")
        if d.get("type") == "user":
            t = _text_of(m.get("content"), ("text",)).strip()
            if t and not t.startswith("<"):
                events.append({"role": "user", "text": t, "ts": ts})
        elif d.get("type") == "assistant":
            c = m.get("content")
            for x in c if isinstance(c, list) else []:
                if x.get("type") == "tool_use":
                    arg = json.dumps(x.get("input", {}), ensure_ascii=False)
                    events.append({"role": "tool", "text": "%s %s" % (x.get("name"), arg[:160]), "ts": ts})
            t = _text_of(c, ("text",)).strip()
            if t:
                events.append({"role": "assistant", "text": t, "ts": ts})
                if m.get("stop_reason") == "end_turn":
                    finals.append(t)
    return events, finals


def parse_codex(path):
    events, finals = [], []
    for line in open(path, errors="replace"):
        try:
            d = json.loads(line)
        except Exception:
            continue
        p, ts = d.get("payload"), d.get("timestamp", "")
        if not isinstance(p, dict):
            continue
        if d.get("type") == "response_item":
            k = p.get("type")
            if k == "message" and p.get("role") == "user":
                t = _text_of(p.get("content"), ("input_text", "text")).strip()
                if t and not t.startswith("<"):
                    events.append({"role": "user", "text": t, "ts": ts})
            elif k == "message" and p.get("role") == "assistant":
                t = _text_of(p.get("content"), ("output_text", "text")).strip()
                if t:
                    events.append({"role": "assistant", "text": t, "ts": ts})
            elif k in ("function_call", "custom_tool_call"):
                arg = str(p.get("arguments") or p.get("input") or "")
                events.append({"role": "tool", "text": "%s %s" % (p.get("name"), arg[:160]), "ts": ts})
        elif d.get("type") == "event_msg" and p.get("type") == "task_complete":
            t = (p.get("last_agent_message") or "").strip()
            if t:
                finals.append(t)
    return events, finals


# ---------- 后端：真实 tmux ----------

class TmuxBackend:
    def __init__(self):
        self.cache = {}       # path -> (mtime, size, events, finals)
        self.codex_path = {}  # name -> path

    def agents(self):
        code, out = sh("tmux", "list-sessions", "-F", "#{session_name}")
        alive = set(out.split()) if code == 0 else set()
        return [dict(a, alive=a["tmux"] in alive) for a in load_registry()]

    def _transcript(self, a):
        if a["kind"] == "claude":
            enc = re.sub(r"[^A-Za-z0-9]", "-", a["cwd"])
            p = os.path.join(HOME, ".claude", "projects", enc, a["session_id"] + ".jsonl")
            return p if os.path.exists(p) else None
        p = self.codex_path.get(a["name"])
        if p:
            return p
        for f in sorted(glob.glob(os.path.join(HOME, ".codex", "sessions", "*", "*", "*", "rollout-*.jsonl")), reverse=True):
            if os.path.getmtime(f) < a["started"] - 5:
                break
            try:
                meta = json.loads(open(f).readline()).get("payload", {})
            except Exception:
                continue
            if meta.get("cwd") == a["cwd"] and os.path.getctime(f) >= a["started"] - 5:
                self.codex_path[a["name"]] = f
                return f
        return None

    def read(self, a):
        p = self._transcript(a)
        if not p:
            return [], []
        st = os.stat(p)
        c = self.cache.get(p)
        if not c or c[0] != st.st_mtime or c[1] != st.st_size:
            ev, fin = (parse_claude if a["kind"] == "claude" else parse_codex)(p)
            c = self.cache[p] = (st.st_mtime, st.st_size, ev, fin)
        return c[2], c[3]

    def status(self, a):
        if not a["alive"]:
            return "offline"
        _, pane = sh("tmux", "capture-pane", "-p", "-t", a["tmux"])
        tail = "\n".join(pane.strip().splitlines()[-15:])
        if re.search(r"^\s*[❯>›]?\s*1\.\s+(Yes|是)", tail, re.M):
            return "needs_you"
        if re.search(r"esc to interrupt", tail, re.I):
            return "busy"
        return "idle"

    def send(self, a, text):
        buf = "room-" + a["name"]
        sh("tmux", "load-buffer", "-b", buf, "-", data=text)
        code, _ = sh("tmux", "paste-buffer", "-p", "-d", "-b", buf, "-t", a["tmux"])
        time.sleep(0.4)
        sh("tmux", "send-keys", "-t", a["tmux"], "Enter")
        return code == 0


# ---------- 后端：演示数据 ----------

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

    def read(self, a):
        d = self.data[a["name"]]
        return d["events"], d["finals"]

    def status(self, a):
        return "busy" if self.busy.get(a["name"]) else "idle"

    def send(self, a, text):
        d, n = self.data[a["name"]], a["name"]
        d["events"].append({"role": "user", "text": text, "ts": ""})
        self.busy[n] = True
        other = [x for x in self.data if x != n][0]

        def later():
            time.sleep(2.5)
            ask = text.split("】")[-1].strip()
            if "问" in ask and "@" not in ask.replace("@" + n, ""):
                reply = "（演示）这个我需要 @%s 确认一下截图点位。" % other
            else:
                reply = "（演示回复）收到，我是 %s。已看到房间里的新内容，针对「%s」的处理结果在这里。" % (n, ask[:40])
            d["events"].append({"role": "tool", "text": "Read 相关文件…", "ts": ""})
            d["events"].append({"role": "assistant", "text": reply, "ts": ""})
            d["finals"].append(reply)
            self.busy[n] = False
        threading.Thread(target=later, daemon=True).start()
        return True


# ---------- 房间 ----------

class Room:
    def __init__(self, backend):
        self.b = backend
        self.lock = threading.RLock()
        self.msgs = []        # {id, from, to[], text, ts}
        self.cursor = {}      # agent -> 已看过的房间消息条数
        self.waiting = {}     # agent -> 发送时它已有的最终回复条数
        self.pending = []     # {id, from, to, text} 等用户批准的 agent 互 @
        self.allow = False
        self.hops = 0
        self.status = {}
        self.got = {}         # agent -> 已作为正文送给它的房间消息 id

    def _post(self, frm, to, text):
        m = {"id": len(self.msgs), "from": frm, "to": to, "text": text, "ts": time.strftime("%H:%M")}
        self.msgs.append(m)
        return m

    def _deliver(self, agent, lead, mid):
        """把 agent 没看过的房间内容 + 这次的话（房间消息 mid），送进它的终端。"""
        name = agent["name"]
        got = self.got.setdefault(name, set())
        got.add(mid)
        seen = self.cursor.get(name, 0)
        news = [m for m in self.msgs[seen:] if m["from"] not in (name, "system") and m["id"] not in got]
        if name not in self.cursor:
            self._post("system", [], "%s 加入了群聊" % name)
        parts = []
        if news:
            parts.append("【房间里你还没看过的内容，仅供参考】")
            for m in news:
                who = "用户" if m["from"] == "user" else m["from"]
                tgt = (" → " + "、".join(m["to"])) if m["to"] else ""
                parts.append("%s%s：%s" % (who, tgt, m["text"][:CLIP]))
            parts.append("")
        parts.append(lead)
        _, finals = self.b.read(agent)
        ok = self.b.send(agent, "\n".join(parts))
        self.cursor[name] = len(self.msgs)
        if ok:
            self.waiting[name] = len(finals)
        return ok

    def user_send(self, text):
        with self.lock:
            agents = {a["name"]: a for a in self.b.agents()}
            to = [n for n in agents if re.search(r"@%s(?![\w-])" % re.escape(n), text)]
            if not to:
                return "请用 @名字 指定要对话的 agent"
            dead = [n for n in to if not agents[n]["alive"]]
            if dead:
                return "agent 不在线：" + "、".join(dead)
            self.hops = 0
            mid = self._post("user", to, text)["id"]
            for n in to:
                self._deliver(agents[n], "【用户对你说】\n" + text[:CLIP], mid)
            return None

    def forward(self, frm, to, text, mid):
        agents = {a["name"]: a for a in self.b.agents()}
        if to in agents and agents[to]["alive"]:
            self._deliver(agents[to], "【%s 在房间里 @ 了你，请直接回复】\n%s" % (frm, text[:CLIP]), mid)

    def decide(self, pid, ok):
        with self.lock:
            for p in list(self.pending):
                if p["id"] == pid:
                    self.pending.remove(p)
                    if ok:
                        self.hops += 1
                        self.forward(p["from"], p["to"], p["text"], p["mid"])

    def tick(self):
        with self.lock:
            agents = self.b.agents()
            names = [a["name"] for a in agents]
            for a in agents:
                n = a["name"]
                self.status[n] = self.b.status(a)
                if n not in self.waiting:
                    continue
                _, finals = self.b.read(a)
                if len(finals) <= self.waiting[n]:
                    continue
                reply = finals[-1]
                del self.waiting[n]
                mentions = [x for x in names if x != n and re.search(r"@%s(?![\w-])" % re.escape(x), reply)]
                mid = self._post(n, mentions, reply)["id"]
                self.cursor[n] = len(self.msgs)
                for t in mentions:
                    if self.allow and self.hops < MAX_HOPS:
                        self.hops += 1
                        self.forward(n, t, reply, mid)
                    else:
                        self.pending.append({"id": secrets.token_hex(4), "from": n, "to": t, "text": reply, "mid": mid})

    def state(self):
        with self.lock:
            agents = self.b.agents()
            views = {}
            for a in agents:
                ev, _ = self.b.read(a)
                views[a["name"]] = [dict(e, text=e["text"][:6000]) for e in ev[-200:]]
            return {
                "agents": [{"name": a["name"], "kind": a["kind"], "cwd": a["cwd"], "tmux": a["tmux"],
                            "status": "waiting" if a["name"] in self.waiting and self.status.get(a["name"]) == "idle"
                            else self.status.get(a["name"], "idle")} for a in agents],
                "room": self.msgs[-300:], "pending": self.pending, "allow": self.allow,
                "hops": self.hops, "max_hops": MAX_HOPS, "views": views, "joined": list(self.cursor),
            }


# ---------- HTTP ----------

def serve(room, port, token, open_browser):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, obj, code=200):
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _local(self):
            return self.headers.get("Host", "") in ("127.0.0.1:%d" % port, "localhost:%d" % port)

        def do_GET(self):
            if not self._local():
                return self._json({"error": "forbidden"}, 403)
            if self.path == "/":
                html = open(WEB, encoding="utf-8").read().replace("__TOKEN__", token).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
            elif self.path == "/api/state":
                self._json(room.state())
            else:
                self._json({"error": "not found"}, 404)

        def do_POST(self):
            if not self._local() or self.headers.get("X-Room-Token") != token:
                return self._json({"error": "forbidden"}, 403)
            n = int(self.headers.get("Content-Length") or 0)
            try:
                d = json.loads(self.rfile.read(n) or b"{}")
            except Exception:
                return self._json({"error": "bad json"}, 400)
            if self.path == "/api/send":
                err = room.user_send(str(d.get("text", "")).strip())
                self._json({"error": err} if err else {"ok": True}, 400 if err else 200)
            elif self.path == "/api/allow":
                room.allow = bool(d.get("allow"))
                self._json({"ok": True})
            elif self.path == "/api/decide":
                room.decide(str(d.get("id")), bool(d.get("ok")))
                self._json({"ok": True})
            else:
                self._json({"error": "not found"}, 404)

    def loop():
        while True:
            try:
                room.tick()
            except Exception as e:
                print("tick error:", e, file=sys.stderr)
            time.sleep(1)

    threading.Thread(target=loop, daemon=True).start()
    url = "http://127.0.0.1:%d/" % port
    print("agent-room 已启动：" + url)
    if open_browser:
        webbrowser.open(url)
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()


def cmd_add(name, kind, cwd):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,24}", name):
        sys.exit("名字只能用字母、数字、下划线、短横线")
    cwd = os.path.abspath(os.path.expanduser(cwd))
    reg = [a for a in load_registry() if a["name"] != name]
    tm, sid = "room-" + name, str(uuid.uuid4())
    cmd = "claude --session-id %s -n %s" % (sid, name) if kind == "claude" else "codex"
    code, _ = sh("tmux", "new-session", "-d", "-s", tm, "-x", "200", "-y", "50", "-c", cwd, cmd)
    if code != 0:
        sys.exit("tmux 会话 %s 创建失败（可能已存在）" % tm)
    reg.append({"name": name, "kind": kind, "tmux": tm, "cwd": cwd, "session_id": sid, "started": time.time()})
    save_registry(reg)
    print("已启动 %s（%s）。进入它的终端：tmux attach -t %s" % (name, kind, tm))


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
    args = ap.parse_args()
    if args.cmd == "add":
        return cmd_add(args.name, args.kind, args.dir)
    room = Room(DemoBackend() if args.demo else TmuxBackend())
    serve(room, args.port, secrets.token_hex(16), not args.no_open)


if __name__ == "__main__":
    main()
