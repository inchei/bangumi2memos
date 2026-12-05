#!/usr/bin/env python3
# Copyright (C) 2026 bangumi2memos contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""bangumi2memos - 将 Bangumi 用户「看过/玩过/读过/听过」且带短评的收藏导入 Memos。

纯文字 memo，正文含条目名、完成态文案、短评与 Bangumi 链接（可配置转为 NeoDB 链接）。
按 memo uid（bgm-{subject_id}）幂等，重复运行不产生重复 memo；
默认增量同步（状态文件记录最新 updated_at，提前停止处理更旧条目），--full 强制全量。

两种写入方式：
  1. API 模式（--api，memos 运行中）：调用 Memos API v2（/api），用 --password 登录
     或直接用 --token（Access Token / PAT）；请求体带 createTime 保留 Bangumi 时间
  2. 直写数据库（--db）：直接插入 memo 表，保留时间

NeoDB 转换（--neodb）：
  调用 {neodb_base}/api/catalog/fetch?url=https://bgm.tv/subject/{id}
  参考 https://neodb.social/api/openapi.json 的 catalog_apis_fetch_item：
  302 已抓取、202 抓取中（等待 15 秒后重试一次，部分站点需 ~90 秒）、429 限流；
  首次 202 后重试一次仍未完成则退回 Bangumi 原链接，下次同步将再次尝试。

仅用 Python 标准库（urllib / tomllib / sqlite3），无需安装任何依赖；
Python 的 ssl 走系统 OpenSSL 根库、DNS 走 libc getaddrinfo，Termux 等环境开箱即用。

用法示例：
  python3 bangumi2memos.py --bangumi-username sai --api http://localhost:5230 --password '***'
  python3 bangumi2memos.py --config config.toml --dry-run
  python3 bangumi2memos.py --bangumi-username sai --api http://localhost:5230 --password '***' --neodb
"""

import argparse
import datetime
import http.client
import json
import os
import socket
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    import tomllib
except ImportError:
    sys.stderr.write("需要 Python >= 3.11（内置 tomllib）\n")
    raise

def default_ua():
    return "bangumi2memos (https://github.com/inchei/bangumi2memos)"


DEFAULT_BANGUMI_BASE = "https://api.bgm.tv"
DEFAULT_CONFIG_PATH = "config.toml"
DEFAULT_DB = "memos.db"
DEFAULT_USER = "admin"
DEFAULT_VISIBILITY = "private"
DEFAULT_STATE = "state.json"
DEFAULT_TIMEOUT = 30
DEFAULT_LIMIT = 100
DEFAULT_LINK_BASE = "https://bgm.tv"
DEFAULT_NEODB_BASE = "https://neodb.social"

VIS_PRIVATE = "PRIVATE"
VIS_PROTECTED = "PROTECTED"
VIS_PUBLIC = "PUBLIC"


def die(msg):
    print(msg, file=sys.stderr)
    sys.exit(1)


def truncate(s, n):
    if len(s) <= n:
        return s
    return s[:n] + "…"


DEFAULTS = {
    "bangumi_username": "",
    "bangumi_base": DEFAULT_BANGUMI_BASE,
    "bangumi_ip": "",
    "user_agent": "",
    "link_base": DEFAULT_LINK_BASE,
    "neodb": False,
    "neodb_base": DEFAULT_NEODB_BASE,
    "api": "",
    "token": "",
    "password": "",
    "db": DEFAULT_DB,
    "user": DEFAULT_USER,
    "visibility": DEFAULT_VISIBILITY,
    "tag": "",
    "tag_in_content": True,
    "subject_types": [],
    "dry_run": False,
    "full": False,
    "verbose": False,
    "delete": False,
    "state": DEFAULT_STATE,
    "timeout": DEFAULT_TIMEOUT,
    "limit": DEFAULT_LIMIT,
}


def find_config_path(args):
    for i, a in enumerate(args):
        if a in ("-config", "--config") and i + 1 < len(args):
            return args[i + 1]
        if a.startswith("-config="):
            return a[len("-config="):]
    return DEFAULT_CONFIG_PATH


def load_config(path):
    cfg = dict(DEFAULTS)
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        return cfg
    except OSError as e:
        die("读取配置文件 {} 失败：{}".format(path, e))
    except tomllib.TOMLDecodeError as e:
        die("解析配置文件 {} 失败：{}".format(path, e))
    if not isinstance(data, dict):
        die("解析配置文件 {} 失败：内容不是 TOML 表".format(path))
    for key, value in data.items():
        if key in cfg:
            cfg[key] = value
    return cfg


def parse_subject_types(s):
    out = []
    for part in s.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(int(part))
        except ValueError:
            raise argparse.ArgumentTypeError("无效的条目类型 {!r}".format(part))
    return out


def build_parser(cfg):
    p = argparse.ArgumentParser(
        prog="bangumi2memos",
        description="把 Bangumi 用户「看过/玩过/读过/听过」且带短评的收藏导入 Memos。",
        epilog="配置文件键名 = 选项名去掉 --（- 可写作 _），如 bangumi_username。",
    )
    p.add_argument("--config", default=DEFAULT_CONFIG_PATH, help="配置文件路径（默认 config.toml，不存在则跳过）")
    p.add_argument("--bangumi-username", dest="bangumi_username", default=cfg["bangumi_username"], help="Bangumi 用户名或 UID")
    p.add_argument("--bangumi-base", dest="bangumi_base", default=cfg["bangumi_base"], help="Bangumi API 地址")
    p.add_argument("--bangumi-ip", dest="bangumi_ip", default=cfg["bangumi_ip"], help="Bangumi 直连 IP（绕过 DNS，TLS 域名不变；DNS 异常环境使用）")
    p.add_argument("--link-base", dest="link_base", default=cfg["link_base"], help="memo 正文的条目链接域名（如 https://fxbgm.tv）")
    p.add_argument("--neodb", dest="neodb", action=argparse.BooleanOptionalAction, default=cfg["neodb"], help="将 Bangumi 链接转换为 NeoDB 链接显示（调用 NeoDB 的 /api/catalog/fetch）")
    p.add_argument("--neodb-base", dest="neodb_base", default=cfg["neodb_base"], help="NeoDB 实例地址（默认 https://neodb.social，需配合 --neodb 使用）")
    p.add_argument("--user-agent", dest="user_agent", default=cfg["user_agent"], help="请求 Bangumi 使用的 User-Agent")
    p.add_argument("--api", default=cfg["api"], help="Memos API 地址（设置则用 API 模式）")
    p.add_argument("--token", default=cfg["token"], help="直接使用的 Bearer token（Access Token / PAT）")
    p.add_argument("--password", default=cfg["password"], help="Memos 密码（用于登录换取短期 token）")
    p.add_argument("--db", default=cfg["db"], help="Memos sqlite 数据库路径（直写模式）")
    p.add_argument("--user", default=cfg["user"], help="Memos 用户名（直写模式必填；API 模式用于登录/过滤）")
    p.add_argument("--visibility", default=cfg["visibility"], help="memo 可见性：private/protected/public")
    p.add_argument("--tag", default=cfg["tag"], help="附加标签（API 模式写入正文 #tag；直写库同时写入 payload.tags）")
    p.add_argument("--tag-in-content", dest="tag_in_content", action=argparse.BooleanOptionalAction, default=cfg["tag_in_content"], help="是否将标签以 #tag 追加到正文（默认是；关闭后 API 模式不写标签，直写库仍写 payload.tags）")
    p.add_argument("--subject-types", dest="subject_types", type=parse_subject_types, default=cfg["subject_types"],
                   help="要导入的条目类型，逗号分隔：1书籍/2动画/3音乐/4游戏/6三次元（空=全部）")
    p.add_argument("--dry-run", dest="dry_run", action="store_true", default=cfg["dry_run"], help="只预览不写入")
    p.add_argument("--full", action="store_true", default=cfg["full"], help="忽略状态文件，全量扫描")
    p.add_argument("--verbose", action="store_true", default=cfg["verbose"], help="逐条输出创建的 memo")
    p.add_argument("--delete", action="store_true", default=cfg["delete"], help="卸载已导入的 Bangumi memos（删除 uid 以 bgm- 开头的 memo）")
    p.add_argument("--state", default=cfg["state"], help="增量状态文件路径")
    p.add_argument("--timeout", type=int, default=cfg["timeout"], help="HTTP 超时秒数")
    p.add_argument("--limit", type=int, default=cfg["limit"], help="Bangumi 分页大小（上限 100）")
    return p


def status_label(subject_type):
    return {1: "读过", 3: "听过", 4: "玩过"}.get(subject_type, "看过")


def subject_name(c):
    s = c.get("subject", {})
    name_cn = (s.get("name_cn") or "").strip()
    return name_cn if name_cn else (s.get("name") or "")


def build_content(c, link_base, neodb_url=None):
    s = c.get("subject", {})
    link = neodb_url if neodb_url else "{0}/subject/{1}".format(link_base.rstrip("/"), s.get("id"))
    return "{0}《{1}》：{2}\n\n{3}\n".format(
        status_label(s.get("type", 0)), subject_name(c), c.get("comment", ""),
        link)


def fetch_neodb_url(subject_id, neodb_base, timeout, ua, verbose=False):
    """调用 NeoDB /api/catalog/fetch 将 bgm 链接转换为 NeoDB 链接。

    参考 neodb 文档 /api/catalog/fetch：
      302 已有条目（返回 {url: /api/...}，urllib 跟随后为 200 的条目 JSON）
      202 正在抓取，需等待 15 秒以上后重试；部分站点需 ~90 秒
      429 频繁请求；404/422 不支持或无条目
    首次 202 后等待 15 秒重试一次，若仍未完成则退回原链接（NeoDB 后台仍在抓取，
    下次同步即可命中）；429 采用指数退避，最多等待 120 秒。
    """
    bgm_url = "https://bgm.tv/subject/{0}".format(subject_id)
    fetch_url = "{0}/api/catalog/fetch?url={1}".format(
        neodb_base.rstrip("/"), urllib.parse.quote(bgm_url, safe=""))
    headers = {"Accept": "application/json", "User-Agent": ua}
    deadline = 120
    start = time.monotonic()
    attempt = 0
    while True:
        elapsed = time.monotonic() - start
        if elapsed >= deadline:
            if verbose:
                print("  NeoDB 转换超时（{}）：{} 仍未完成，退回 Bangumi 链接".format(subject_id, bgm_url))
            return None
        try:
            code, body = http_req(fetch_url, headers=headers, timeout=timeout)
        except RuntimeError as e:
            if verbose:
                print("  NeoDB 请求失败（{}）：{}，退回 Bangumi 链接".format(subject_id, e))
            return None
        # 200: 已跟随重定向拿到条目 JSON
        if code == 200:
            try:
                data = json.loads(body.decode("utf-8"))
            except ValueError:
                return None
            # 条目 JSON 含 url/id
            web_path = data.get("url") or ""
            if web_path.startswith("/"):
                return neodb_base.rstrip("/") + web_path
            item_id = data.get("id") or ""
            if item_id.startswith("http"):
                return item_id
            # 兜底：若未跟随重定向但状态仍为 200 且为 RedirectedResult
            api_path = data.get("url") or ""
            if api_path.startswith("/api/"):
                return neodb_base.rstrip("/") + api_path[4:]
            return None
        if code == 302:
            try:
                data = json.loads(body.decode("utf-8"))
            except ValueError:
                return None
            api_path = data.get("url") or ""
            if api_path.startswith("/api/"):
                return neodb_base.rstrip("/") + api_path[4:]
            if api_path.startswith("/"):
                return neodb_base.rstrip("/") + api_path
            if api_path.startswith("http"):
                return api_path
            return None
        if code == 202:
            if attempt >= 1:
                if verbose:
                    print("  NeoDB 仍在抓取 {}，本次先保留 Bangumi 链接（后台抓取中，下次同步将重试）".format(bgm_url))
                return None
            if verbose:
                print("  NeoDB 正在抓取 {}，15 秒后重试…".format(bgm_url))
            remain = deadline - (time.monotonic() - start)
            wait = 15
            if remain <= 0:
                return None
            time.sleep(min(wait, remain))
            attempt += 1
            continue
        if code == 429:
            if attempt >= 1:
                if verbose:
                    print("  NeoDB 限流（429）{}，本次先保留 Bangumi 链接，下次同步将重试".format(bgm_url))
                return None
            if verbose:
                print("  NeoDB 请求频繁（429），15 秒后重试 {}…".format(bgm_url))
            remain = deadline - (time.monotonic() - start)
            if remain <= 0:
                return None
            wait = 15
            time.sleep(min(wait, remain))
            attempt += 1
            continue
        if code in (404, 422):
            if verbose:
                print("  NeoDB 暂无条目 {}（HTTP {}），保留 Bangumi 链接".format(bgm_url, code))
            return None
        # 其它错误（含 403 Cloudflare 拦截等）视为失败，退回原链接
        if verbose:
            try:
                msg = json.loads(body.decode("utf-8")).get("message") or truncate(body.decode("utf-8", "replace"), 120)
            except ValueError:
                msg = truncate(body.decode("utf-8", "replace"), 120)
            print("  NeoDB 转换失败 {}：HTTP {} {}，保留 Bangumi 链接".format(bgm_url, code, msg))
        return None


def parse_bangumi_time(s):
    s = s.strip()
    for layout in ("%Y-%m-%dT%H:%M:%S%z", None):
        try:
            t = datetime.datetime.strptime(s, layout) if layout else datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
            return int(t.timestamp())
        except ValueError:
            continue
    raise ValueError("无法解析时间 {!r}".format(s))


def visibility_value(s):
    return {"protected": VIS_PROTECTED, "public": VIS_PUBLIC}.get(s, VIS_PRIVATE)


def load_state(path):
    if not path:
        return {"last_updated_ts": 0}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or "last_updated_ts" not in data:
            return {"last_updated_ts": 0}
        return {"last_updated_ts": int(data.get("last_updated_ts", 0))}
    except FileNotFoundError:
        return {"last_updated_ts": 0}
    except (OSError, ValueError) as e:
        die("解析状态文件 {} 失败：{}".format(path, e))


def save_state(path, state):
    if not path:
        return
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def fmt_ts(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(ts))


def http_req(url, *, method="GET", data=None, headers=None, timeout=DEFAULT_TIMEOUT, opener=None):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    opener = opener or urllib.request.build_opener()
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except urllib.error.URLError as e:
        raise RuntimeError("请求 {} 失败：{}".format(url, e.reason))


class _IPHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args, ip_override=None, **kwargs):
        self._ip_override = ip_override
        super().__init__(*args, **kwargs)

    def connect(self):
        tunnel_host = getattr(self, "_tunnel_host", None)
        sock = socket.create_connection((self._ip_override, self.port), self.timeout, self.source_address)
        self.sock = sock
        if tunnel_host:
            self._tunnel()
        server_hostname = tunnel_host if tunnel_host else self.host
        self.sock = self._context.wrap_socket(self.sock, server_hostname=server_hostname)


class _IPHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, ip_override, host, context=None, check_hostname=None):
        self._ip_override = ip_override
        self._target_host = host
        super().__init__(context=context, check_hostname=check_hostname)

    def https_open(self, req):
        if urllib.parse.urlsplit(req.full_url).hostname == self._target_host:
            return self.do_open(_IPHTTPSConnection, req,
                                ip_override=self._ip_override, context=self._context)
        return self.do_open(http.client.HTTPSConnection, req, context=self._context)


def build_opener(base, ip_override, timeout):
    if ip_override:
        host = urllib.parse.urlsplit(base).hostname
        if host:
            return urllib.request.build_opener(_IPHTTPSHandler(ip_override, host))
    return urllib.request.build_opener()


def fetch_collections(base, username, ua, ip_override, limit, subject_types, timeout):
    if limit < 1 or limit > 100:
        limit = DEFAULT_LIMIT
    opener = build_opener(base, ip_override, timeout)
    types = subject_types if subject_types else [0]
    all_items = []
    for st in types:
        offset = 0
        while True:
            u = "{0}/v0/users/{1}/collections?type=2&limit={2}&offset={3}".format(
                base.rstrip("/"), urllib.parse.quote(username, safe=""), limit, offset)
            if st != 0:
                u += "&subject_type=" + str(st)
            code, body = http_req(u, headers={"User-Agent": ua, "Accept": "application/json"}, timeout=timeout, opener=opener)
            if code != 200:
                raise RuntimeError("bangumi API 返回 HTTP {0}：{1}".format(code, truncate(body.decode("utf-8", "replace"), 200)))
            try:
                page = json.loads(body.decode("utf-8"))
            except ValueError as e:
                raise RuntimeError("解析 Bangumi 响应失败：{}".format(e))
            data = page.get("data") or []
            all_items.extend(data)
            if len(data) < limit:
                break
            offset += limit
    return all_items


class APIWriter:
    def __init__(self, base, token, user):
        self.base = base.rstrip("/")
        self.token = token
        self.user = user
        self.timeout = DEFAULT_TIMEOUT

    def _request(self, method, path, query=None, payload=None):
        url = self.base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = None
        headers = {"Authorization": "Bearer " + self.token}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        return http_req(url, method=method, data=data, headers=headers, timeout=self.timeout)

    def set_timeout(self, timeout):
        self.timeout = timeout

    def close(self):
        pass

    def _creator_filter(self):
        user = (self.user or "").strip()
        if not user:
            return None
        if not user.startswith("users/"):
            user = "users/" + user
        return "creator == {0}".format(json.dumps(user))

    def list_existing_uids(self):
        uids = set()
        page_token = ""
        while True:
            query = {"pageSize": "1000"}
            creator_filter = self._creator_filter()
            if creator_filter:
                query["filter"] = creator_filter
            if page_token:
                query["pageToken"] = page_token
            code, body = self._request("GET", "/api/memos", query)
            if code != 200:
                raise RuntimeError("memos 列表请求失败（HTTP {0}）：{1}".format(code, truncate(body.decode("utf-8", "replace"), 200)))
            out = json.loads(body.decode("utf-8"))
            for m in out.get("memos") or []:
                name = m.get("name") or ""
                if name.startswith("memos/"):
                    uids.add(name[len("memos/"):])
            page_token = out.get("nextPageToken") or ""
            if not page_token:
                break
        return uids

    def list_existing_contents(self):
        contents = {}
        page_token = ""
        while True:
            query = {"pageSize": "1000"}
            creator_filter = self._creator_filter()
            if creator_filter:
                query["filter"] = creator_filter
            if page_token:
                query["pageToken"] = page_token
            code, body = self._request("GET", "/api/memos", query)
            if code != 200:
                raise RuntimeError("memos 列表请求失败（HTTP {0}）：{1}".format(code, truncate(body.decode("utf-8", "replace"), 200)))
            out = json.loads(body.decode("utf-8"))
            for m in out.get("memos") or []:
                name = m.get("name") or ""
                if name.startswith("memos/"):
                    contents[name[len("memos/"):]] = m.get("content") or ""
            page_token = out.get("nextPageToken") or ""
            if not page_token:
                break
        return contents

    def list_bangumi_owned(self):
        return sorted(u for u in self.list_existing_uids() if u.startswith("bgm-"))

    def update(self, uid, content, visibility, tag, tag_in_content=True):
        if tag and tag_in_content:
            content += "\n#" + tag
        payload = {"name": "memos/" + uid, "content": content, "visibility": visibility}
        code, body = self._request(
            "PATCH", "/api/memos/" + urllib.parse.quote(uid, safe=""),
            {"updateMask": "content,visibility"}, payload)
        if code in (200, 204):
            return True
        raise RuntimeError("更新 memo 失败：HTTP {0}：{1}".format(code, truncate(body.decode("utf-8", "replace"), 200)))

    def create(self, uid, content, visibility, create_time, ts, tag, tag_in_content=True):
        if tag and tag_in_content:
            content += "\n#" + tag
        payload = {"content": content, "visibility": visibility}
        if create_time:
            payload["createTime"] = create_time
        code, body = self._request("POST", "/api/memos", {"memoId": uid}, payload)
        if code == 200:
            return True
        api_code = None
        try:
            api_code = json.loads(body.decode("utf-8")).get("code")
        except ValueError:
            pass
        if api_code == 6:
            return False
        raise RuntimeError("创建 memo 失败：HTTP {0}：{1}".format(code, truncate(body.decode("utf-8", "replace"), 200)))

    def delete(self, uid):
        code, body = self._request("DELETE", "/api/memos/" + urllib.parse.quote(uid, safe=""))
        if code in (200, 404):
            return
        raise RuntimeError("删除 memo 失败：HTTP {0}：{1}".format(code, truncate(body.decode("utf-8", "replace"), 200)))


def sign_in(base, username, password, timeout):
    url = base.rstrip("/") + "/api/auth/signin"
    payload = json.dumps({"password_credentials": {"username": username, "password": password}}).encode("utf-8")
    code, body = http_req(url, method="POST", data=payload,
                          headers={"Content-Type": "application/json"}, timeout=timeout)
    if code != 200:
        raise RuntimeError("memos 登录失败（HTTP {0}）：{1}".format(code, truncate(body.decode("utf-8", "replace"), 200)))
    try:
        out = json.loads(body.decode("utf-8"))
    except ValueError as e:
        raise RuntimeError("解析 memos 登录响应失败：{}".format(e))
    token = out.get("accessToken") or out.get("token") or ""
    user = (out.get("user") or {}).get("name", "")
    if not token:
        raise RuntimeError("memos 登录未返回 access token")
    writer = APIWriter(base, token, user)
    writer.set_timeout(timeout)
    return writer


class DBWriter:
    def __init__(self, path, username):
        self.conn = sqlite3.connect(path)
        self.conn.execute("PRAGMA busy_timeout = 3000")
        try:
            row = self.conn.execute("SELECT id FROM user WHERE username = ?", (username,)).fetchone()
        except sqlite3.Error as e:
            self.conn.close()
            raise RuntimeError("查询 memos 用户失败：{}".format(e))
        if row is None:
            self.conn.close()
            raise RuntimeError("memos 数据库中没有用户 {!r}，请检查 user 配置".format(username))
        self.user_id = row[0]

    def list_existing_uids(self):
        rows = self.conn.execute("SELECT uid FROM memo").fetchall()
        return set(r[0] for r in rows if r[0])

    def list_existing_contents(self):
        rows = self.conn.execute("SELECT uid, content FROM memo").fetchall()
        return {r[0]: r[1] or "" for r in rows if r[0]}

    def list_bangumi_owned(self):
        rows = self.conn.execute(
            "SELECT uid FROM memo WHERE creator_id = ? AND uid LIKE 'bgm-%' ORDER BY uid",
            (self.user_id,)).fetchall()
        return [r[0] for r in rows]

    def update(self, uid, content, visibility, tag, tag_in_content=True):
        if tag and tag_in_content:
            content += "\n#" + tag
        payload = {}
        if tag:
            payload["tags"] = [tag]
        now = int(time.time())
        cur = self.conn.execute(
            "UPDATE memo SET content = ?, visibility = ?, payload = ?, updated_ts = ? WHERE uid = ? AND creator_id = ?",
            (content, visibility, json.dumps(payload), now, uid, self.user_id))
        self.conn.commit()
        return cur.rowcount > 0

    def create(self, uid, content, visibility, create_time, ts, tag, tag_in_content=True):
        exists = self.conn.execute("SELECT COUNT(1) FROM memo WHERE uid = ?", (uid,)).fetchone()[0]
        if exists > 0:
            return False
        if tag and tag_in_content:
            content += "\n#" + tag
        payload = {}
        if tag:
            payload["tags"] = [tag]
        self.conn.execute(
            "INSERT INTO memo (uid, creator_id, created_ts, updated_ts, row_status, content, visibility, pinned, payload)"
            " VALUES (?, ?, ?, ?, 'NORMAL', ?, ?, 0, ?)",
            (uid, self.user_id, ts, ts, content, visibility, json.dumps(payload)))
        self.conn.commit()
        return True

    def delete(self, uid):
        self.conn.execute("DELETE FROM memo WHERE uid = ? AND creator_id = ?", (uid, self.user_id))
        self.conn.commit()

    def close(self):
        self.conn.close()


def open_writer(cfg, timeout):
    if cfg["api"]:
        if cfg["token"]:
            writer = APIWriter(cfg["api"].rstrip("/"), cfg["token"], cfg["user"])
        elif cfg["password"] and cfg["user"]:
            writer = sign_in(cfg["api"], cfg["user"], cfg["password"], timeout)
        else:
            raise RuntimeError("API 模式需要 --token，或 --user 与 --password")
        if cfg.get("tag") and not cfg.get("tag_in_content", True):
            print("提示：Memos API 的标签从正文提取，API 模式下 --no-tag-in-content 不会写入标签")
        writer.set_timeout(timeout)
        if cfg.get("neodb"):
            existing = writer.list_existing_contents()
        else:
            existing = writer.list_existing_uids()
        return writer, existing
    writer = DBWriter(cfg["db"], cfg["user"])
    try:
        if cfg.get("neodb"):
            existing = writer.list_existing_contents()
        else:
            existing = writer.list_existing_uids()
    except Exception:
        writer.close()
        raise
    return writer, existing


def sync(cfg):
    if not (cfg.get("bangumi_username") or "").strip():
        die("缺少 bangumi-username，请通过命令行参数或配置文件指定")
    if not cfg.get("bangumi_base"):
        cfg["bangumi_base"] = DEFAULT_BANGUMI_BASE
    if not cfg.get("user_agent"):
        cfg["user_agent"] = default_ua()
    if cfg.get("limit", 0) < 1 or cfg.get("limit", 0) > 100:
        cfg["limit"] = DEFAULT_LIMIT
    timeout = cfg.get("timeout") or DEFAULT_TIMEOUT
    api_mode = bool(cfg.get("api"))
    if not api_mode and not cfg.get("db"):
        cfg["db"] = DEFAULT_DB
    link_base = cfg.get("link_base") or DEFAULT_LINK_BASE

    print("正在从 Bangumi 拉取用户 {!r} 的收藏…".format(cfg["bangumi_username"]))
    try:
        collections = fetch_collections(
            cfg["bangumi_base"], cfg["bangumi_username"], cfg["user_agent"],
            cfg.get("bangumi_ip", ""), cfg["limit"], cfg.get("subject_types") or [],
            timeout)
    except Exception as e:
        die(str(e))

    state = load_state(cfg.get("state") or "")
    # 窄修复：--neodb 需全量比对已存在 memo 的链接，否则增量 break 会漏掉旧条目的 202 重试
    neodb_mode = bool(cfg.get("neodb"))
    incremental = (not cfg.get("full")) and state["last_updated_ts"] > 0 and not neodb_mode
    if incremental:
        print("增量模式：跳过 updated_at <= {} 的旧条目（--full 强制全量）".format(fmt_ts(state["last_updated_ts"])))
    elif neodb_mode and not cfg.get("full") and state["last_updated_ts"] > 0:
        print("全量模式：--neodb 已启用，对已存在 memo 进行链接补齐（忽略增量水印）")
    else:
        print("全量模式：首次运行或无有效状态，扫描全部收藏")

    writer = None
    existing = set()
    if not cfg.get("dry_run"):
        writer, existing = open_writer(cfg, timeout)
        close_after = True
    else:
        close_after = False

    created = skipped = updated = total = 0
    max_ts = 0
    success_max_ts = state["last_updated_ts"]
    has_error = False
    neodb_cache = {}
    try:
        for c in collections:
            total += 1
            try:
                ts = parse_bangumi_time(c.get("updated_at") or "")
            except ValueError as e:
                print("  跳过 {}：时间解析失败（{}）".format(subject_name(c), e))
                continue
            if ts > max_ts:
                max_ts = ts
            if incremental and ts <= state["last_updated_ts"]:
                break
            if not (c.get("comment") or "").strip():
                if ts > success_max_ts:
                    success_max_ts = ts
                continue
            sid = (c.get("subject") or {}).get("id", 0)
            if not sid or sid <= 0:
                print("  跳过条目 id 无效的收藏（name={}）".format(subject_name(c)))
                if ts > success_max_ts:
                    success_max_ts = ts
                continue
            uid = "bgm-{}".format(sid)
            neodb_url = None
            if cfg.get("neodb"):
                neodb_base = cfg.get("neodb_base") or DEFAULT_NEODB_BASE
                # 已是 neodb 链接则跳过请求，避免对已转换的 memo 重复 fetch
                skip_neodb_fetch = False
                if uid in existing and isinstance(existing, dict):
                    old_for_check = existing.get(uid) or ""
                    nb_host = urllib.parse.urlsplit(neodb_base).hostname or ""
                    if nb_host and nb_host in old_for_check:
                        skip_neodb_fetch = True
                    elif "neodb" in old_for_check.lower():
                        skip_neodb_fetch = True
                if skip_neodb_fetch:
                    neodb_url = None
                    # 缓存 None 避免同 sid 重复判断
                    neodb_cache[sid] = None
                elif sid in neodb_cache:
                    neodb_url = neodb_cache[sid]
                else:
                    ua = cfg.get("user_agent") or default_ua()
                    neodb_url = fetch_neodb_url(sid, neodb_base, timeout, ua, verbose=cfg.get("verbose"))
                    neodb_cache[sid] = neodb_url
                    if neodb_url and cfg.get("verbose"):
                        print("  NeoDB 转换 {} -> {}".format(
                            "https://bgm.tv/subject/{}".format(sid), neodb_url))
            content = build_content(c, link_base, neodb_url)
            if cfg.get("dry_run"):
                if cfg.get("tag") and cfg.get("tag_in_content"):
                    content += "\n#" + cfg.get("tag")
                print("  [dry-run] {}\n{}\n".format(uid, content))
                created += 1
                if ts > success_max_ts:
                    success_max_ts = ts
                continue
            if uid in existing:
                # 窄修复：--neodb 下若已存在 memo 仍为 bgm 链接且本次已抓到 neodb 链接，则原地更新
                if cfg.get("neodb") and neodb_url and isinstance(existing, dict):
                    old_content = existing.get(uid) or ""
                    tag = cfg.get("tag") or ""
                    tag_in_content = cfg.get("tag_in_content", True)
                    expected = content + ("\n#" + tag if tag and tag_in_content else "")
                    if old_content != expected and neodb_url not in old_content:
                        # 仅当旧内容含 bgm 链接而新内容为 neodb 时才更新，避免覆写用户手动编辑
                        if "bgm.tv" in old_content or "/subject/{}".format(sid) in old_content:
                            try:
                                writer.update(uid, content, visibility_value(cfg.get("visibility")), tag, tag_in_content)
                            except Exception as e:
                                print("  更新 {} 失败：{}".format(uid, e))
                                has_error = True
                                if ts > success_max_ts:
                                    success_max_ts = ts
                                continue
                            if cfg.get("verbose"):
                                print("  已更新 {}：{}《{}》 bgm -> neodb".format(uid, status_label((c.get("subject") or {}).get("type", 0)), subject_name(c)))
                            updated += 1
                            if ts > success_max_ts:
                                success_max_ts = ts
                            continue
                skipped += 1
                if ts > success_max_ts:
                    success_max_ts = ts
                continue
            try:
                ok = writer.create(uid, content, visibility_value(cfg.get("visibility")),
                                   c.get("updated_at") or "", ts, cfg.get("tag") or "",
                                   cfg.get("tag_in_content", True))
            except Exception as e:
                print("  创建 {} 失败：{}".format(uid, e))
                has_error = True
                continue
            if ok:
                if cfg.get("verbose"):
                    print("  已创建 {}：{}《{}》".format(uid, status_label((c.get("subject") or {}).get("type", 0)), subject_name(c)))
                created += 1
            else:
                skipped += 1
            if ts > success_max_ts:
                success_max_ts = ts
    finally:
        if close_after:
            writer.close()

    if not cfg.get("dry_run") and not has_error and success_max_ts > state["last_updated_ts"]:
        state["last_updated_ts"] = success_max_ts
        try:
            save_state(cfg.get("state") or "", state)
        except OSError as e:
            die("保存状态文件失败：{}".format(e))
    elif has_error:
        print("本次同步存在 memos 写入失败，未更新增量状态文件（下次将重试）")

    action = "dry-run 待创建" if cfg.get("dry_run") else "创建"
    if updated:
        print("\n完成：扫描 {} 条收藏，{} {} 条，更新 {} 条，跳过 {} 条".format(total, action, created, updated, skipped))
    else:
        print("\n完成：扫描 {} 条收藏，{} {} 条，跳过 {} 条".format(total, action, created, skipped))
    return 0


def uninstall(cfg):
    if not cfg.get("api") and not cfg.get("db"):
        cfg["db"] = DEFAULT_DB
    timeout = cfg.get("timeout") or DEFAULT_TIMEOUT
    writer, _ = open_writer(cfg, timeout)
    try:
        uids = writer.list_bangumi_owned()
        if not uids:
            print("未找到已导入的 Bangumi memo（uid 以 bgm- 开头）")
        elif cfg.get("dry_run"):
            for uid in uids:
                print("  [dry-run] 将删除 {}".format(uid))
            print("\n完成：dry-run 待删除 {} 条".format(len(uids)))
        else:
            deleted = 0
            for uid in uids:
                try:
                    writer.delete(uid)
                except Exception as e:
                    print("  删除 {} 失败：{}".format(uid, e))
                    continue
                if cfg.get("verbose"):
                    print("  已删除 {}".format(uid))
                deleted += 1
            print("\n完成：删除 {} 条 Bangumi memo，失败 {} 条".format(deleted, len(uids) - deleted))
    finally:
        writer.close()

    if not cfg.get("dry_run"):
        try:
            os.remove(cfg.get("state") or "")
            print("已重置增量状态文件 {}（下次同步为全量）".format(cfg.get("state")))
        except OSError:
            pass
    return 0


def main(argv):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
        sys.stderr.reconfigure(line_buffering=True)
    config_path = find_config_path(argv)
    cfg = load_config(config_path)
    args = build_parser(cfg).parse_args(argv)
    cfg.update({k: v for k, v in vars(args).items() if k in cfg})
    if cfg.get("delete"):
        return uninstall(cfg)
    return sync(cfg)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))