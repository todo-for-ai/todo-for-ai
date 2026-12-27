#!/usr/bin/env python3
"""Personal Agent · 跨端一致性 E2E（只在 127.0.0.1 上跑）

为什么需要这个脚本：网页（todo-for-ai-webpage）、CLI（Nova）、MCP
（todo-for-ai-mcp）三端共用同一套 ``/agents/personal/*`` 契约，但此前没有任何
自动化验证「同一个会话在不同端接着说话，消息仍连续」。手工点一遍网页只能证明
前端没坏，证明不了契约对不同客户端是一致的。

覆盖链路（全部走真实 HTTP，不 mock）：

1. provision    GET  /agents/personal（首次自动建 personal agent，幂等）
2. chat         POST /agents/personal/chat —— 建立会话，拿 conversation_id
3. cross-client 用同一个 conversation_id 再发一轮（模拟「网页说完、CLI 接话」），
                再 GET /conversations/<id>/messages 断言 4 条有序、role 交替
4. attachment   POST /agents/personal/attachments 上传 .txt，把
                ``attachment_ref`` 塞回 chat 的 attachments；断言被引用进上下文
5. reminder     POST/GET/cancel /agents/personal/reminders 全链路
6. insights     GET  /agents/personal/insights（用量与效果面板的数据源）
7. error-path   POST /agents/personal/chat 空 text → 400；越界 conversation_id → 4xx

用法：
    python3 scripts/e2e_personal_agent.py                 # 全量（需要可用模型）
    python3 scripts/e2e_personal_agent.py --skip-llm      # 跳过所有需要模型的段
    python3 scripts/e2e_personal_agent.py --dry-run       # 只探测服务在线，不写数据
    python3 scripts/e2e_personal_agent.py --token-file /tmp/t4ai_jwt.txt

退出码：0 = 全过（SKIP 不算失败）；1 = 有 FAIL。

安全：base URL 强制 loopback；token 从 guest 登录或文件读取，任何输出都只打印
长度/前缀，绝不打印正文。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta

DEFAULT_BASE = "http://127.0.0.1:50110/todo-for-ai/api/v1"
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")

PASS = []  # (name, detail)
FAIL = []  # (name, detail)
SKIP = []  # (name, reason)


def ok(name: str, detail: str = "") -> None:
    PASS.append((name, detail))
    print(f"  PASS  {name}" + (f" — {detail}" if detail else ""))


def fail(name: str, detail: str) -> None:
    FAIL.append((name, detail))
    print(f"  FAIL  {name} — {detail}")


def skip(name: str, reason: str) -> None:
    SKIP.append((name, reason))
    print(f"  SKIP  {name} — {reason}")


class Http:
    """极简 REST 客户端：自定义 opener 以便不跟随 302（guest 登录用）。"""

    def __init__(self, base: str, token: str = "") -> None:
        self.base = base.rstrip("/")
        self.token = token
        self._no_redirect = urllib.request.build_opener(_NoRedirect)

    # -- 基础 ---------------------------------------------------------
    def _request(self, method, path, *, body=None, headers=None, raw=False,
                 follow=False):
        url = self.base + path
        data = None
        hdrs = {"Accept": "application/json"}
        if body is not None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            hdrs.setdefault("Content-Type", "application/json")
        if self.token:
            hdrs["Authorization"] = f"Bearer {self.token}"
        hdrs.update(headers or {})
        req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
        opener = urllib.request.build_opener() if follow else self._no_redirect
        try:
            resp = opener.open(req, timeout=180)
            code, payload, resp_headers = resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            code, payload, resp_headers = exc.code, exc.read(), dict(exc.headers)
        if raw:
            return code, payload, resp_headers
        try:
            parsed = json.loads(payload) if payload else None
        except json.JSONDecodeError:
            parsed = {"_raw": payload[:400].decode("utf-8", "replace")}
        return code, parsed, resp_headers

    def get(self, path, **kw):
        return self._request("GET", path, **kw)

    def post(self, path, body=None, **kw):
        return self._request("POST", path, body=body, **kw)

    def put(self, path, body=None, **kw):
        return self._request("PUT", path, body=body, **kw)

    def delete(self, path, **kw):
        return self._request("DELETE", path, **kw)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: D401 — 明确不跟随
        return None


def data_of(code: int, parsed) -> dict:
    """Unified ApiResponse 的 data 段（兼容裸对象）。"""
    if isinstance(parsed, dict) and isinstance(parsed.get("data"), dict):
        return parsed["data"]
    return parsed if isinstance(parsed, dict) else {}


def check(cond: bool, name: str, detail_ok: str, detail_bad: str) -> bool:
    if cond:
        ok(name, detail_ok)
    else:
        fail(name, detail_bad)
    return cond


# ── 登录取 token（不会打印正文） ────────────────────────────────────
def guest_login(base: str) -> str:
    """走 302 的 Location 取 access_token；token 只以长度形式出现在输出里。"""
    opener = urllib.request.build_opener(_NoRedirect)
    url = base + "/auth/login/guest?return_to=/todo-for-ai/pages/dashboard"
    try:
        resp = opener.open(url, timeout=30)
        location = resp.headers.get("Location", "")
        code = resp.status
    except urllib.error.HTTPError as exc:
        code, location = exc.code, exc.headers.get("Location", "")
    token = urllib.parse.parse_qs(
        urllib.parse.urlparse(location).query).get("access_token", [""])[0]
    print(f"  guest login → HTTP {code}, token {'len=' + str(len(token)) if token else 'MISSING'}")
    return token


# ── 各段 ────────────────────────────────────────────────────────────
def seg_provision(h: Http) -> bool:
    code, parsed, _ = h.get("/agents/personal")
    d = data_of(code, parsed)
    if not check(code == 200, "provision GET /agents/personal → 200",
                 f"identity id={d.get('id')} created={d.get('created')}",
                 f"HTTP {code} body={str(parsed)[:200]}"):
        return False
    has_settings = isinstance(d.get("settings"), dict) or "persona" in d
    return check(has_settings, "provision 返回画像字段（settings/persona）",
                 "含 settings/persona", f"缺字段，keys={sorted(d)[:12]}")


def chat_turn(h: Http, text: str, conversation_id=None, attachments=None, *,
              label: str) -> dict:
    body = {"text": text, "with_tools": False}
    if conversation_id:
        body["conversation_id"] = conversation_id
    if attachments:
        body["attachments"] = attachments
    code, parsed, _ = h.post("/agents/personal/chat", body)
    d = data_of(code, parsed)
    if code != 200:
        fail(f"chat[{label}] POST /agents/personal/chat → 200",
             f"HTTP {code} body={str(parsed)[:300]}")
        return {}
    conv = d.get("conversation") or {}
    um, am = d.get("user_message") or {}, d.get("assistant_message") or {}
    ok(f"chat[{label}] → 200",
       f"conversation #{conv.get('id')} · user #{um.get('id')} · "
       f"assistant #{am.get('id')} status={am.get('status')} "
       f"content={str(am.get('content') or '')[:40]!r}")
    return d


def seg_cross_client(h: Http, skip_llm: bool) -> dict:
    """模拟两端：网页说一句 → CLI 用同一 conversation_id 接一句 → 核对 4 条。"""
    if skip_llm:
        skip("cross-client 两轮发言", "--skip-llm：该段必须真实调用模型")
        return {}
    first = chat_turn(h, "E2E 网页端：用一句话说明你能做什么。", label="web")
    conv_id = (first.get("conversation") or {}).get("id")
    if not conv_id:
        return {}
    second = chat_turn(h, "E2E CLI 端：接着刚才的话题，说出你的名字。",
                       conversation_id=conv_id, label="cli")
    if (second.get("conversation") or {}).get("id") != conv_id:
        fail("cross-client 同一 conversation_id",
             f"second={second.get('conversation')}")
        return first

    code, parsed, _ = h.get(f"/agents/personal/conversations/{conv_id}/messages?limit=20")
    d = data_of(code, parsed)
    items = d.get("items") or []
    ids = [m.get("id") for m in items]
    roles = [m.get("role") for m in items]
    sequential = ids == sorted(ids) and len(ids) == len(set(ids))
    alternating = roles == ["user", "assistant"] * (len(roles) // 2)
    check(len(items) >= 4 and sequential and alternating,
          "cross-client 会话含 4 条消息且顺序正确",
          f"conversation #{conv_id} 共 {len(items)} 条：{ids} roles={roles}",
          f"conversation #{conv_id} 条数/顺序/role 异常：ids={ids} roles={roles}")
    return {"conversation_id": conv_id, "message_ids": ids}


def seg_attachment(h: Http, skip_llm: bool) -> None:
    marker = f"E2E-{uuid.uuid4().hex[:8]}"
    content = f"{marker} 这是跨端一致性 E2E 脚本上传的附件正文。\n".encode()
    boundary = "----e2e" + uuid.uuid4().hex
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="e2e-note.txt"\r\n'
        "Content-Type: text/plain\r\n\r\n"
    ).encode() + content + f"\r\n--{boundary}--\r\n".encode()
    code, parsed, _ = h.post("/agents/personal/attachments", body,
                             headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    d = data_of(code, parsed)
    ref = d.get("attachment_ref") or {}
    if not check(code in (200, 201) and ref.get("id"),
                 "attachment 上传 → 201 且返回 attachment_ref",
                 f"id={ref.get('id')} type={ref.get('type')} kind={ref.get('kind')} size={ref.get('size')}",
                 f"HTTP {code} body={str(parsed)[:250]}"):
        return
    code2, parsed2, _ = h.get("/agents/personal/attachments")
    d2 = data_of(code2, parsed2)
    ids = [i.get("id") for i in (d2.get("items") or [])]
    ok("attachment 列表可见刚上传的文件", f"total={d2.get('total')} 含 id {ref.get('id')}: "
       f"{ref.get('id') in ids}") if ref.get("id") in ids else fail(
        "attachment 列表可见刚上传的文件", f"total={d2.get('total')} ids={ids[:8]}")

    if skip_llm:
        skip("attachment 被引用进 chat 上下文", "--skip-llm：需要模型才能证明正文进了上下文")
    else:
        reply = chat_turn(h, "我上传的这份文件里，凭证编号（E2E- 开头那串）是什么？只回答编号。",
                          attachments=[{"type": "file_ref", "id": ref["id"]}],
                          label="attach")
        answer = str((reply.get("assistant_message") or {}).get("content") or "")
        status = (reply.get("assistant_message") or {}).get("status")
        check(marker in answer, "attachment 正文进入模型上下文（回答含文件内唯一标记）",
              f"assistant 复述标记 {marker}", f"status={status} answer={answer[:160]!r}")

    code3, _, _ = h.delete(f"/agents/personal/attachments/{ref['id']}")
    ok("attachment 删除（清理本次上传）", f"HTTP {code3}") if code3 in (200, 204) \
        else fail("attachment 删除（清理本次上传）", f"HTTP {code3}")


def seg_reminder(h: Http) -> None:
    fire_at = (datetime.now() + timedelta(hours=2)).strftime("%Y-%m-%d %H:%M")
    code, parsed, _ = h.post("/agents/personal/reminders",
                             {"content": "E2E 跨端一致性提醒（可安全取消）",
                              "fire_at": fire_at, "repeat": "none"})
    d = data_of(code, parsed)
    rid = d.get("id")
    if not check(code in (200, 201) and rid,
                 "reminder 创建 → 返回 id 与 fire_at_local",
                 f"id={rid} fire_at_local={d.get('fire_at_local')} status={d.get('status')}",
                 f"HTTP {code} body={str(parsed)[:250]}"):
        return
    code2, parsed2, _ = h.get("/agents/personal/reminders")
    d2 = data_of(code2, parsed2)
    hit = [r for r in (d2.get("items") or []) if r.get("id") == rid]
    check(bool(hit), "reminder 列表含新建项", f"total={d2.get('total')} 命中 {hit[:1]}",
          f"total={d2.get('total')} 未找到 id={rid}")
    code3, parsed3, _ = h.post(f"/agents/personal/reminders/{rid}/cancel")
    d3 = data_of(code3, parsed3)
    check(code3 == 200 and (d3.get("status") == "cancelled"),
          "reminder 取消 → status=cancelled",
          f"id={rid} status={d3.get('status')}", f"HTTP {code3} body={str(parsed3)[:200]}")


def seg_insights(h: Http) -> None:
    code, parsed, _ = h.get("/agents/personal/insights")
    d = data_of(code, parsed)
    required = ("window_days", "conversations", "messages", "tokens", "tools",
                "reminders", "latency_ms", "activity")
    missing = [k for k in required if k not in d]
    check(code == 200 and not missing,
          "insights 返回完整字段集",
          f"window_days={d.get('window_days')} conversations.total="
          f"{(d.get('conversations') or {}).get('total')} messages.total="
          f"{(d.get('messages') or {}).get('total')} reminders={d.get('reminders')}",
          f"HTTP {code} missing={missing}")


def seg_error_paths(h: Http) -> None:
    code, parsed, _ = h.post("/agents/personal/chat", {"text": "   "})
    check(code == 400, "chat 空 text → 400", "HTTP 400 text is required",
          f"HTTP {code} body={str(parsed)[:200]}")
    code2, parsed2, _ = h.post("/agents/personal/chat",
                               {"text": "越界会话", "conversation_id": 987654321,
                                "with_tools": False})
    check(400 <= code2 < 500, "chat 越界 conversation_id → 4xx",
          f"HTTP {code2} {str(data_of(code2, parsed2).get('message') or parsed2)[:120]}",
          f"HTTP {code2}（期望 4xx，越界会话不该被当成新会话）")


# ── 入口 ────────────────────────────────────────────────────────────
def ensure_loopback(base: str) -> None:
    host = urllib.parse.urlparse(base).hostname or ""
    if host not in LOOPBACK_HOSTS:
        print(f"拒绝执行：base URL host={host!r} 不是 loopback（本脚本只打 127.0.0.1）",
              file=sys.stderr)
        sys.exit(2)


def main() -> int:
    ap = argparse.ArgumentParser(description="Personal Agent 跨端一致性 E2E")
    ap.add_argument("--base-url", default=DEFAULT_BASE,
                    help="只允许 loopback（默认 127.0.0.1:50110）")
    ap.add_argument("--token-file", help="预先取好的 JWT 文件；缺省走 guest 登录")
    ap.add_argument("--skip-llm", action="store_true", help="跳过需要真实模型的段")
    ap.add_argument("--dry-run", action="store_true", help="只探测服务在线，不写数据")
    args = ap.parse_args()

    ensure_loopback(args.base_url)
    print(f"base = {args.base_url}")
    started = time.time()

    # 服务在线探测：无 token 打 chat/status，401 就说明路由活着（不需要建用户）
    probe = Http(args.base_url)
    code, _, _ = probe.get("/agents/personal/chat/status")
    print(f"  probe GET /agents/personal/chat/status（无 token）→ HTTP {code}")
    if code != 401:
        fail("probe 服务在线（未鉴权应 401）", f"HTTP {code}，服务未按预期响应")
        print_summary(started)
        return 1
    if args.dry_run:
        ok("dry-run 服务在线", "401 = 路由与鉴权链正常；--dry-run 未写任何数据")
        print_summary(started)
        return 0

    token = ""
    if args.token_file:
        with open(args.token_file, "r", encoding="utf-8") as fh:
            token = fh.read().strip()
        print(f"  token from file → len={len(token)}")
    else:
        token = guest_login(args.base_url)
    if not token:
        fail("获取 token", "guest 登录未返回 access_token")
        print_summary(started)
        return 1
    h = Http(args.base_url, token)

    print("\n[1] provision")
    seg_provision(h)
    print("\n[2][3] chat + 跨端续聊")
    conv = seg_cross_client(h, args.skip_llm)
    print("\n[4] attachment")
    seg_attachment(h, args.skip_llm)
    print("\n[5] reminder")
    seg_reminder(h)
    print("\n[6] insights")
    seg_insights(h)
    print("\n[7] error-path")
    seg_error_paths(h)

    if conv.get("conversation_id"):
        print(f"\n留痕：conversation #{conv['conversation_id']} 的消息 id = {conv['message_ids']}"
              "（可在网页/CLI 打开同一会话复核）")
    print_summary(started)
    return 0 if not FAIL else 1


def print_summary(started: float) -> None:
    total = len(PASS) + len(FAIL) + len(SKIP)
    print(f"\n{'=' * 62}")
    print(f"结果：PASS {len(PASS)} / FAIL {len(FAIL)} / SKIP {len(SKIP)}（共 {total} 项）"
          f"，耗时 {time.time() - started:.1f}s")
    for name, detail in FAIL:
        print(f"  ✗ {name} — {detail}")
    for name, reason in SKIP:
        print(f"  ⏭ {name} — {reason}")
    print("判定：" + ("通过" if not FAIL else "失败（见上方 FAIL）"))
    print("=" * 62)


if __name__ == "__main__":
    sys.exit(main())
