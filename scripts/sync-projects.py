#!/usr/bin/env python3
"""oagentkit org 大盘（Project #1「oagentkit Issue 大盘」）统一同步。

Projects v2 不会自动跟进 org 的 issue/PR，本脚本补齐：

  #1 oagentkit Issue 大盘 — org 全仓 issue + PR → 板
                           Status = Todo / In Progress / Done
                           Kind   = 按标题信号打分（Bug/Enhancement/Refactor/Docs/Chore）
                           Module = 所属仓（真相源 = matrix-tools/modules.json）

用法：
  python3 scripts/sync-projects.py --apply                 # 全量同步
  python3 scripts/sync-projects.py                          # dry-run
  python3 scripts/sync-projects.py --link URL --state open   # 单条即时入板
  python3 scripts/sync-projects.py --refresh-module llm     # tag 推送后刷新单仓

环境：
  GH_TOKEN   需 project(读写) + read:org + repo
  ORG        默认 oagentkit
  PROJECT    看板号，默认 1

失败语义（不许静默通过）：
  · token 无 project 权限 / 看板读不到 / 某仓读不到 / 结果疑似被截断
    → 一律非零退出，workflow 红掉，并打印具体原因与涉及的仓。
  · 同步后做「逐条 URL 审计」：发现的每条 issue/PR 都必须在板上，
    缺一条就非零退出（防「N/M 仓被跳过、报告仍显示通过」那类门禁静默失效）。
  · 审计走的是 org API 读到的 URL 集合 ↔ 板上条目的 URL 集合，
    不复用 Kind/Module 推导逻辑——推导错了只是标签不准，不影响覆盖判定。
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ORG = os.environ.get("ORG", "oagentkit")
PROJECT = int(os.environ.get("PROJECT", "1"))
MANIFEST_REPO = os.environ.get("MANIFEST_REPO", f"{ORG}/matrix-tools")
MANIFEST_PATH = os.environ.get("MANIFEST_PATH", "modules.json")
PAGE_LIMIT = int(os.environ.get("PAGE_LIMIT", "200"))

# 单选字段的选项配色轮转
COLOR_CYCLE = ["GRAY", "BLUE", "GREEN", "YELLOW", "ORANGE", "RED", "PINK", "PURPLE"]

# 钉死的视图配置（对齐 oekit 模式）：{视图名: {"filter": ..., "columns": [...]}}
#
# 为什么要有这层：视图的**过滤器**与**可见列**是公开 GraphQL 写得下去的
# （updateProjectV2View 的 filter / configuration{visibleFieldIds}）⇒ 可以脚本自愈，
# UI 上被人手改乱了会被下一轮同步改回来。
#
# 但**分组**（表格视图的 Group by / 看板视图的 Column by）写不了：
# UpdateProjectV2ViewInput 里没有 groupBy 字段 ⇒ 分组只能靠 UI 落盘，
# 脚本这边只能**声明期望值**（见 PINNED_GROUPS），漂移时告警。
PINNED_VIEWS: dict[str, dict] = {
    "总览": {"filter": "", "columns": ["Title", "Status", "Kind", "Module", "Created"]},
    "开启": {"filter": "status:Todo", "columns": ["Title", "Kind", "Module", "Created"]},
    "关闭": {"filter": "status:Done", "columns": ["Title", "Kind", "Module", "Closed"]},
    "看板": {"filter": "", "columns": ["Title", "Status", "Kind", "Module"]},
    "按模块": {"filter": "", "columns": ["Title", "Module", "Status", "Created"]},
    "按类型": {"filter": "", "columns": ["Title", "Kind", "Module", "Created"]},
}

# 分组的期望值（Group by / Column by）——**只声明、只告警**，写不了。
PINNED_GROUPS: dict[str, str] = {
    "看板": "Kind",
    "按模块": "Module",
    "按类型": "Kind",
}


class SyncError(RuntimeError):
    """硬失败：必须让 workflow 红掉，不能静默跳过。"""


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def gql(query: str, **variables: str) -> dict:
    args = ["api", "graphql", "-f", f"query={query}"]
    for k, v in variables.items():
        # Int! project number needs typed JSON; everything else stays string
        if k == "number" and str(v).isdigit():
            args += ["-F", f"{k}={v}"]
        else:
            args += ["-f", f"{k}={v}"]
    out = _run_gh(args, what="gh api graphql")
    try:
        data = json.loads(out)
    except json.JSONDecodeError as e:
        raise SyncError(f"gh api graphql 返回非 JSON：{out[:200]}（{e}）")
    if "errors" in data:
        msgs = "; ".join(str(e.get("message", e)) for e in data["errors"])
        raise SyncError(f"GraphQL 报错：{msgs}")
    return data["data"]


def _is_transient(detail: str) -> bool:
    """判断 gh 的失败输出是不是**瞬时**错误（可重试）。

    实测（2026-10-20）：批量 GraphQL mutation 偶发 `gh: HTTP 502`，
    一次 502 就让整轮同步失败——但同步是**每小时**跑的，瞬时错误不该造成
    一次完整的空转（看板该更新的没更新，且下一次要等一小时）。

    只对**服务端/限流类**错误重试：5xx、429、超时、连接被重置。
    认证失败、权限不足、GraphQL 语义错误（errors 数组）一律**不重试**——
    那些重试多少次都一样，只会浪费时间并把真因埋掉。
    """
    d = (detail or "").lower()
    markers = (
        "http 500", "http 502", "http 503", "http 504", "http 429",
        "bad gateway", "service unavailable", "gateway timeout",
        "timeout", "timed out", "connection reset", "connection refused",
        "unexpected eof", "temporary failure", "rate limit",
    )
    return any(m in d for m in markers)


def _run_gh_with_retry(args: list[str], *, retries: int = 3) -> subprocess.CompletedProcess:
    """跑 gh，瞬时错误按 2s/6s 退避重试；返回**最后一次**的 CompletedProcess。

    不抛错：由调用方按各自既有错误文案（「读取失败：」/「失败：」）判定并抛
    SyncError。**所有** gh 调用（`_run_gh` / `gh_json` / `gh_list_all` /
    `gh_text` 以及内联的 GraphQL 调用）都必须走这里——实测 2026-12-18
    19:05Z「大盘同步」run 50367428177：4 个仓的 issue 列表回 HTTP 503，
    而 `gh_list_all` 当时直接裸 `subprocess.run` ⇒ 一次都没重试 ⇒ 整轮红。
    """
    last = ""
    p: subprocess.CompletedProcess | None = None
    for attempt in range(retries):
        p = subprocess.run(["gh", *args], text=True, capture_output=True)
        if p.returncode == 0:
            return p
        last = (p.stderr or p.stdout).strip()
        if attempt == retries - 1 or not _is_transient(last):
            break
        wait = 2 * (3 ** attempt)
        print(f"  · 瞬时错误（{last[:100]}），{wait}s 后重试（{attempt + 1}/{retries - 1}）")
        time.sleep(wait)
    assert p is not None
    return p


def _run_gh(args: list[str], *, what: str, retries: int = 3) -> str:
    """跑 gh，遇到瞬时错误按 2s/6s 退避重试；返回 stdout。

    非瞬时错误立刻抛 SyncError——**不吞错**：门禁要能指到真正的原因。
    """
    p = _run_gh_with_retry(args, retries=retries)
    if p.returncode != 0:
        last = (p.stderr or p.stdout).strip()
        raise SyncError(f"{what} 失败：{last[:500]}")
    return p.stdout


def gql_batch(mutations: list[str], *, chunk: int = 20) -> list[dict]:
    """把多个 mutation 用别名合成一次 GraphQL 调用，减少请求数与二级限流风险。

    返回与 mutations 等长的结果列表；某个别名失败时该位为 None，
    由调用方逐个重试（重试仍失败则抛 SyncError，不吞错）。
    """
    results: list[dict | None] = []
    for start in range(0, len(mutations), chunk):
        group = mutations[start : start + chunk]
        parts = [f"  m{i}: {m}" for i, m in enumerate(group)]
        query = "mutation {\n" + "\n".join(parts) + "\n}"
        out = _run_gh(
            ["api", "graphql", "-f", f"query={query}"],
            what="批量 GraphQL",
        )
        try:
            data = json.loads(out)
        except json.JSONDecodeError as e:
            raise SyncError(f"批量 GraphQL 返回非 JSON：{out[:200]}（{e}）")
        payload = data.get("data") or {}
        for i in range(len(group)):
            results.append(payload.get(f"m{i}"))
    return results


def gh_json(argv: list[str], *, what: str = "") -> object:
    p = _run_gh_with_retry(argv)
    if p.returncode != 0:
        detail = (p.stderr or p.stdout).strip()
        raise SyncError(f"{what or ' '.join(argv[:3])} 读取失败：{detail[:400]}")
    out = p.stdout.strip()
    if not out:
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError as e:
        raise SyncError(f"{what or ' '.join(argv[:3])} 返回非 JSON：{out[:200]}（{e}）")


def gh_list_all(path: str, *, what: str, jq_expr: str) -> list[dict]:
    """REST 分页取**全量**列表（gh api --paginate），返回 JSON 数组。

    为什么不用 `gh issue/pr list --limit N`：那个是**客户端截断**——到 N 就停，
    剩下的真被丢掉（2026-12-07 实测：oagentkit/matrix-tools 共 201 张 PR，
    --limit 200 恰好少 1 张 ⇒ 看板同步自检判红「疑似被截断」，
    而那一批被丢的全是**旧** PR —— 看板条目其实早就在板上，
    所以「同步没生效」是假象，真正坏掉的是「每天红一次」的自检）。

    旧实现的截断判据是「返回条数 == 上限」——**不知道真实总数**⇒ 既说不清
    少了几条，又会在某个仓再涨几条时长期红（这次就是 matrix-tools 涨到 201 张）。

    ⇒ 改成 REST --paginate（跟 Link 头翻到最后一页）⇒ 取到的就是全量，
    截断在构造上不再可能；读不到 / 翻页中途失败仍由 gh 的非零退出码
    ⇒ SyncError ⇒ workflow 红掉（失败语义不变）。
    ⇒ 原来的「条数 == 上限 ⇒ 判红」这条判据随之删除：**它判的是构造上
    不再存在的状态**，留着就是一条永远会误报的假判据。

    jq_expr 是**逐页**应用的（gh 的 --paginate 语义）⇒ 用 .[] 选出条目，
    一行一个 JSON ⇒ 这里按行解析。
    """
    argv = ["api", "--paginate", path, "--jq", jq_expr]
    p = _run_gh_with_retry(argv)
    if p.returncode != 0:
        detail = (p.stderr or p.stdout).strip()
        raise SyncError(f"{what} 读取失败：{detail[:400]}")
    out: list[dict] = []
    for line in p.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError as e:
            raise SyncError(f"{what} 返回非 JSON：{line[:200]}（{e}）")
    return out


def gh_text(argv: list[str], *, what: str = "") -> str:
    """跑 gh 并返回**原始文本**（不做 JSON 解析）。

    实测（2026-10-20）：`gh api .../contents/<path> --jq .content` 输出的是
    **裸 base64 文本**，不是 JSON。走 gh_json 会 json.loads(base64) 抛
    JSONDecodeError，被上层 `except SyncError: continue` 吞掉，最终报
    「模块清单读不到」——而这个错误完全指不到真正的原因（是解析方式错，
    不是清单不在）。

    更阴的是：本地跑时 `root/matrix-tools/modules.json` 存在，**永远走本地分支**，
    这条 API 路径只有 CI 才执行得到 → 「本地全绿、CI 必红」。
    所以取文件内容这类**非 JSON 输出**必须走 gh_text。
    """
    p = _run_gh_with_retry(argv)
    if p.returncode != 0:
        detail = (p.stderr or p.stdout).strip()
        raise SyncError(f"{what or ' '.join(argv[:3])} 读取失败：{detail[:400]}")
    return p.stdout.strip()


def esc(s: str) -> str:
    """GraphQL 字符串字面量转义。"""
    return s.replace("\\", "\\\\").replace('"', '\\"')


def parse_github_url(url: str) -> tuple[str, int, str]:
    """→ (repo full name, number, kind) kind in {issues,pulls}"""
    m = re.match(r"https://github\.com/([^/]+/[^/]+)/(issues|pull)/(\d+)", url)
    if not m:
        raise SyncError(f"无法解析 URL：{url}")
    kind = "issues" if m.group(2) == "issues" else "pulls"  # REST path
    return m.group(1), int(m.group(3)), kind


# ---------------------------------------------------------------------------
# 模块清单（真相源 = matrix-tools/modules.json）
# ---------------------------------------------------------------------------


def _read_manifest_text() -> tuple[str, str]:
    """返回 (modules.json 文本, 来源说明)。本地有就用本地，否则走 API。"""
    root = Path(__file__).resolve().parents[2]  # <org-root>/.github/scripts/..
    for cand in (
        root / "matrix-tools" / MANIFEST_PATH,
        root / "matrix-tools" / "scripts" / MANIFEST_PATH,
    ):
        if cand.exists():
            return cand.read_text(encoding="utf-8"), f"local {cand}"

    for path in (MANIFEST_PATH, f"scripts/{MANIFEST_PATH}"):
        try:
            # 走 gh_text 而非 gh_json：--jq .content 输出的是裸 base64，不是 JSON
            raw = gh_text(
                ["api", f"repos/{MANIFEST_REPO}/contents/{path}", "--jq", ".content"],
                what=f"模块清单 {MANIFEST_REPO}/{path}",
            )
        except SyncError:
            continue
        if not raw:
            continue
        text = base64.b64decode(str(raw)).decode("utf-8", "replace")
        return text, f"api {MANIFEST_REPO}/{path}"
    raise SyncError(
        f"模块清单读不到：{MANIFEST_REPO}/{MANIFEST_PATH}（本地也没有）。"
        "看板的 Module 列真相源必须是 modules.json，不允许手写清单。"
    )


def load_manifest() -> tuple[list[str], list[str], str]:
    """→ (模块仓, 基建仓, 来源说明)。modules.json 的 modules/infraRepos 是清单真相源。"""
    text, src = _read_manifest_text()
    try:
        d = json.loads(text)
    except json.JSONDecodeError as e:
        raise SyncError(f"模块清单不是合法 JSON（{src}）：{e}")
    mods = [m["repo"] for m in d.get("modules", []) if isinstance(m, dict) and m.get("repo")]
    infra = [r["repo"] for r in d.get("infraRepos", []) if isinstance(r, dict) and r.get("repo")]
    if not mods and not infra:
        raise SyncError(f"模块清单为空（{src}）：modules/infraRepos 都没有 repo 字段")
    return mods, infra, src


# ---------------------------------------------------------------------------
# project primitives
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 看板读：可信度判据 + 重读（issue .github#22）
# ---------------------------------------------------------------------------
#
# 为什么需要：
#
# GitHub 的 GraphQL `projectV2.items` **会间歇性返回被截断的结果**——实测（2026-10-22）
# 同一个看板连读 6 次得到 479 / 100 / 400 / 400 / 200 / 100 项，而 `totalCount`
# **每次都是 479**；另一次读连 `totalCount` 本身都是 0。截断时 `hasNextPage`
# 会**提前变 false** ⇒ 光看 `hasNextPage` 察觉不到。
#
# ⇒ **读到空 / 读到少 ≠ 板上真的空 / 真的少**。
#
# 这个区别在这里是致命的，因为 `load_project()` 的读结果会被**两个**地方用：
#   ① 初始读（算 `by_url`，决定「哪些要入板、哪些要改字段」）；
#   ② 同步后的审计（算「板上缺哪些」）。
# 读被截断时：
#   ① 把**已经在板上的条目当成不存在** ⇒ 脚本去重复入板 ⇒ `add_url` 失败
#      ⇒ 同步链在**入板阶段**就炸（实测 2026-10-22 13:56Z 那次红就死在入板阶段，
#      不是死在审计）；
#   ② 把「没读到」当成「板上没有」⇒ 报「缺 N 条」——**假红**，
#      而真正的失败信号被淹没在里面。
#
# 所以：**读不全就重读；重读仍不全 ⇒ 显式报「取数失败」并中止**，
# 绝不把「读不可信」当成「事实如此」继续跑（判不了 ≠ 没问题）。
BOARD_READ_ATTEMPTS = 3
BOARD_READ_BACKOFF = 1.5
# 单页请求的重试：截断是**每请求**的（同一个 cursor 连打 10 次，8 次正常、
# 2 次退化成「0 条 + hasNextPage=false + totalCount=0」）⇒ 重试**同一个请求**
# 就能救回来，不必把整轮读推倒重来。
BOARD_PAGE_ATTEMPTS = 4
BOARD_PAGE_BACKOFF = 0.4


def _expected_total(total_counts: list[int | None]) -> int | None:
    """这一轮读到的**可信总数** → 首个非零的 totalCount（一个都没有则 None）。

    为什么取「首个非零」而不是「第一页那份」：
    - issue .github#22 建议 3：翻页途中某页读空时，它的 `totalCount=0`
      会覆盖真实总数 ⇒ 总数只认第一页那份。取「首个非零」同样挡住这种情况；
    - 实测还存在**第一页自己读空**（items 与 totalCount 同时为 0）⇒
      只认第一页会在这种读上永久失败。取「首个非零」能恢复。
    """
    for t in total_counts:
        if isinstance(t, int) and t > 0:
            return t
    return None


BOARD_ITEMS_QUERY = """
query($org: String!, $number: Int!, $cursor: String) {
  organization(login: $org) {
    projectV2(number: $number) {
      id
      title
      fields(first: 50) {
        nodes {
          ... on ProjectV2Field { id name }
          ... on ProjectV2SingleSelectField {
            id name
            options { id name color description }
          }
        }
      }
      items(first: 100, after: $cursor) {
        totalCount
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          type
          content {
            ... on Issue { number url state title
                           repository { nameWithOwner } }
            ... on PullRequest { number url state title
                                 repository { nameWithOwner } }
            ... on DraftIssue { title body }
          }
          fieldValues(first: 50) {
            nodes {
              ... on ProjectV2ItemFieldSingleSelectValue {
                name
                field {
                  ... on ProjectV2Field { id name }
                  ... on ProjectV2SingleSelectField { id name }
                }
              }
              ... on ProjectV2ItemFieldTextValue {
                text
                field {
                  ... on ProjectV2Field { id name }
                  ... on ProjectV2SingleSelectField { id name }
                }
              }
              ... on ProjectV2ItemFieldNumberValue {
                number
                field {
                  ... on ProjectV2Field { id name }
                  ... on ProjectV2SingleSelectField { id name }
                }
              }
            }
          }
        }
      }
    }
  }
}
"""


def _fetch_page(vars_: dict, *, collected: int = 0,
                known_total: int | None = None) -> dict:
    """取**一页**看板；对**退化页**重试同一个请求。

    「退化页」= `nodes` 为空 **且** `totalCount` 读不到非零值
    ——服务端在这一请求上把整页返回成了空（实测同一个 cursor 连打 10 次，
    8 次正常、2 次退化成「0 条 + hasNextPage=false + totalCount=0」）。

    ⚠️ 为什么必须**逐页**重试而不是「整轮读重推」：截断是**每请求**发生的，
    同一个请求重打一次就能拿到完整页；把整轮读推倒重来会把前面几页也白读，
    且在慢网络下更慢（实测 CI 里整轮重试 4 次全灭）。

    重试仍不成功 ⇒ 原样返回最后一次的响应，由外层 `_board_read_verdict()`
    判它不可信（**不**在这里下结论）。
    """
    last_proj = None
    for attempt in range(1, BOARD_PAGE_ATTEMPTS + 1):
        data = gql(BOARD_ITEMS_QUERY, **vars_)
        proj = data["organization"].get("projectV2")
        if proj is None:
            raise SyncError(
                f"看板读不到：org {ORG} 下不存在 Project #{vars_.get('number')}"
                "（或 token 无 project 读权限）。"
            )
        last_proj = proj
        page = proj["items"]
        nodes = page.get("nodes") or []
        tc = page.get("totalCount")
        total_seen = tc if (isinstance(tc, int) and tc > 0) else known_total
        info = page.get("pageInfo") or {}
        # 退化页：既没有条目、又读不到非零的 totalCount
        degenerate = not nodes and total_seen is None
        # 短页：有条目、但 hasNextPage=false 且**总数对不上**
        #（服务端提前收尾：实测会在翻页途中把一页返回成空并置 hasNextPage=false）
        short = (
            not info.get("hasNextPage")
            and total_seen is not None
            and collected + len(nodes) < total_seen
        )
        if not degenerate and not short:
            return proj                      # 这一页可信 ⇒ 用它
        if attempt < BOARD_PAGE_ATTEMPTS:
            wait = BOARD_PAGE_BACKOFF * attempt
            why = "读空（退化页）" if degenerate else "提前收尾（短页）"
            print(f"  · 看板这一页{why}，{wait}s 后重打同一个请求"
                  f"（{attempt}/{BOARD_PAGE_ATTEMPTS}）")
            time.sleep(wait)
    return last_proj


def _load_project_once(number: int) -> dict:
    """读**一轮**看板 → 原始读数。

    **只取数，不判可信度**——判定在 `_board_read_verdict()`。
    取数与判定分开，是为了「读到了」和「读全了」不混为一谈。
    """
    fields: dict[str, dict] = {}
    items: list[dict] = []
    page_counts: list[int] = []         # 每一页读到的 node 数
    total_counts: list[int | None] = []  # 每一页读到的 totalCount（原样保留 0）
    pid = None
    title = None
    cursor: str | None = None
    while True:
        vars_ = {"org": ORG, "number": str(number)}
        if cursor:
            vars_["cursor"] = cursor
        proj = _fetch_page(vars_, collected=len(items),
                           known_total=_expected_total(total_counts))
        pid = proj["id"]
        title = proj.get("title")
        for f in proj["fields"]["nodes"]:
            fields[f["name"]] = f
        page = proj["items"]
        page_counts.append(len(page.get("nodes") or []))
        tc = page.get("totalCount")
        total_counts.append(tc if isinstance(tc, int) else None)
        for n in page.get("nodes") or []:
            content = n.get("content") or {}
            fv = _parse_fv((n.get("fieldValues") or {}).get("nodes"))
            items.append(
                {
                    "id": n["id"],
                    "type": n.get("type"),
                    "url": content.get("url"),
                    "title": content.get("title"),
                    "state": content.get("state"),
                    "repo": (content.get("repository") or {}).get("nameWithOwner"),
                    "number": content.get("number"),
                    "fv": fv,
                }
            )
        info = page.get("pageInfo") or {}
        if not info.get("hasNextPage"):
            break
        cursor = info.get("endCursor")
        if not cursor:
            break
    return {
        "id": pid,
        "number": number,
        "title": title,
        "fields": fields,
        "items": items,
        "page_counts": page_counts,
        "total_counts": total_counts,
        "total_count": _expected_total(total_counts),
    }


def _board_read_verdict(proj: dict) -> tuple[bool, str]:
    """这一轮看板读**可信不可信** → (可信, 理由)。

    三条都要满足：
    1. `totalCount` 至少读到一次**非零**值——读到 0 ⇒ 这次读不可信
       （实测存在 items 与 totalCount **同时为 0** 的读：那种读里
       `0 == 0` 会「通过」任何等值校验 ⇒ 绝不能当成读全了）；
    2. 所有**非零**的 `totalCount` 必须**相等**——不等 ⇒ 服务端返回不自洽；
    3. 读到的条数必须**等于** `totalCount`——少了就是被截断。
    """
    totals = [t for t in (proj.get("total_counts") or []) if isinstance(t, int) and t > 0]
    if not totals:
        return False, (
            "totalCount 一次都没读到非零值"
            "（实测存在 items 与 totalCount 同时为 0 的读——那是读空，不是板上是空的）"
        )
    expected = totals[0]
    if any(t != expected for t in totals):
        return False, f"各页读到的 totalCount 不一致：{totals}（服务端返回不自洽）"
    got = len(proj.get("items") or [])
    if got != expected:
        return False, (
            f"读到的条数 {got} ≠ totalCount {expected}"
            f"（读被截断；逐页读到 {proj.get('page_counts')}）"
        )
    return True, f"读到 {got} 项，与 totalCount 一致"


# ---------------------------------------------------------------------------
# 板上成员的**逐条核实**（issue .github#24）
# ---------------------------------------------------------------------------
#
# 为什么需要：
#
# `organization.projectV2.items` 这个连接返回的是**看板条目列表的快照**，
# 而这个快照**不保证包含最近入板的条目**——实测（2026-10-23）同一个看板
# 连读 6 次，每次读到的都是同一个「较旧的连续前缀」，缺口正好是
# 「快照时刻之后入板的那批」：
#
#   · 板面 `items` 连接读到 495~498 项，`totalCount` 也是 495~498（**自洽**）
#     ⇒ 现有的 `_board_read_verdict()`（只看条数与 totalCount 是否自洽）
#     **判它可信** ⇒ 这就是 issue 里说的「自洽的旧快照，看不出异常」；
#   · 但逐条反查（`Issue.projectItems` / `PullRequest.projectItems`，
#     以及 `node(id:)`）证明那些条目**确实在板上**（连 Status/Kind/Module
#     都读得到）；
#   · 换 `first`（100/50/25/10）读出来的集合**完全相同** ⇒ 不是翻页漏项，
#     是服务端返回的集合本身就少。
#
# ⇒ **「列表读里没有」不能推出「板上没有」**。
#
# 修法：**存在性判定不取自列表读**，改走**逐条核实**——
# 对「采集到但列表读里没有」的每一条，去问「这条内容在板上有几条 item」
# （内容侧索引是**按内容**组织的，不受项目条目列表快照的影响）。
# 问得到 ⇒ 板上确实有（按板上算，不重复入板）；问不到 ⇒ 真的缺。
#
# ⚠️ 这条路径是**读**，不是写：不存在「为了核实而入板」的副作用。


def _board_membership_batched(specs: list[tuple[str, str, int, bool]],
                               project_id: str) -> dict[str, list[str]]:
    """逐条核实「这条内容在不在看板上」→ {url: [板上 item id, ...]}。

    specs: [(owner, repo, number, is_issue)]
    只回**在目标看板上**的 item id；查不到的内容不出现在结果里。

    ⚠️ 按 project **id**（`PVT_…`，全局唯一）匹配，**不按 number**：
    `projectItems` 会回该内容在**所有**看板上的条目，而 project number 只在
    owner 内唯一 ⇒ 别的 org 的「#1 看板」会被误认成目标看板。
    """
    out: dict[str, list[str]] = {}
    chunk = 20
    for start in range(0, len(specs), chunk):
        group = specs[start:start + chunk]
        parts = []
        for i, (owner, name, num, is_issue) in enumerate(group):
            field = "issue" if is_issue else "pullRequest"
            parts.append(
                f'  r{i}: repository(owner: "{owner}", name: "{name}") {{ '
                f'{field}(number: {num}) {{ projectItems(first: 50) {{ '
                f'nodes {{ id project {{ id }} }} }} }} }}'
            )
        query = "query {\n" + "\n".join(parts) + "\n}"
        p = _run_gh_with_retry(
            ["api", "graphql", "-f", f"query={query}"],
        )
        if p.returncode != 0:
            raise SyncError(
                f"逐条核实板上成员失败：{(p.stderr or p.stdout).strip()[:300]}"
            )
        try:
            data = json.loads(p.stdout)
        except json.JSONDecodeError as e:
            raise SyncError(f"逐条核实返回非 JSON：{p.stdout[:200]}（{e}）")
        if "errors" in data:
            msgs = "; ".join(str(e.get("message", e)) for e in data["errors"])
            raise SyncError(f"逐条核实 GraphQL 报错：{msgs}")
        payload = data.get("data") or {}
        for i, (owner, name, num, is_issue) in enumerate(group):
            # ⚠️ alias 写在 repository 上时，**repository 的字段直接挂在 alias 下**
            # （`r0: repository(...) { issue(...) }` ⇒ `data.r0.issue`），
            # 不是 `data.r0.repository.issue`——写错一层就恒为空（静默失效）。
            node = payload.get(f"r{i}") or {}
            content = node.get("issue" if is_issue else "pullRequest") or {}
            ids = [
                n["id"]
                for n in (content.get("projectItems") or {}).get("nodes") or []
                if (n.get("project") or {}).get("id") == project_id
            ]
            if ids:
                url = f"https://github.com/{owner}/{name}/{'issues' if is_issue else 'pull'}/{num}"
                out[url] = ids
    return out


def _parse_fv(field_value_nodes: list[dict] | None) -> dict:
    """`fieldValues.nodes` → {字段名: 值}（列表读与逐条核实共用同一套解析）。"""
    fv: dict = {}
    for x in field_value_nodes or []:
        fname = (x.get("field") or {}).get("name")
        if not fname:
            continue
        if "text" in x and x.get("text") is not None:
            fv[fname] = x.get("text")
        elif "number" in x and x.get("number") is not None:
            fv[fname] = x.get("number")
        else:
            fv[fname] = x.get("name")
    return fv


# `ProjectV2Item.fieldValues` 的字段值片段（列表读与按 item id 读共用）。
# ⚠️ GraphQL 的花括号必须**逐层配平**——多写一个 `}` 整条查询就语法错误，
# 而错误信息只说「Expected one of SCHEMA...」，完全指不到「多了一个括号」。
# ⇒ 这里用模板拼装，并由 `selftest_board_read()` 的括号配平断言守住。
_ITEM_FIELD_VALUES_FRAGMENT = (
    "... on ProjectV2ItemFieldSingleSelectValue { name field { "
    "... on ProjectV2Field { id name } ... on ProjectV2SingleSelectField { id name } } } "
    "... on ProjectV2ItemFieldTextValue { text field { "
    "... on ProjectV2Field { id name } ... on ProjectV2SingleSelectField { id name } } } "
    "... on ProjectV2ItemFieldNumberValue { number field { "
    "... on ProjectV2Field { id name } ... on ProjectV2SingleSelectField { id name } } } "
)


def _graphql_braces_balanced(query: str) -> bool:
    """查询文本的花括号是否配平（自测用：语法错误最难查的就是这个）。"""
    depth = 0
    for ch in query:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def fetch_item_fields(item_ids: list[str], *, chunk: int = 20) -> dict[str, dict]:
    """按 item id 读板面字段值 → {item_id: {字段名: 值}}。

    为什么需要它：列表读漏掉的条目**确实在板上**（issue .github#24），
    要判断它们的 Status/Kind/Module 是否需要改，只能按 item id 读——
    列表读拿不到它们（那正是它漏掉的东西）。
    """
    out: dict[str, dict] = {}
    for start in range(0, len(item_ids), chunk):
        group = item_ids[start:start + chunk]
        parts = [
            f'  r{i}: node(id: "{iid}") {{ ... on ProjectV2Item {{ id '
            f"fieldValues(first: 50) {{ nodes {{ {_ITEM_FIELD_VALUES_FRAGMENT}}} }} }} }}"
            for i, iid in enumerate(group)
        ]
        query = "query {\n" + "\n".join(parts) + "\n}"
        p = _run_gh_with_retry(
            ["api", "graphql", "-f", f"query={query}"],
        )
        if p.returncode != 0:
            raise SyncError(
                f"按 item id 读字段值失败：{(p.stderr or p.stdout).strip()[:300]}"
            )
        try:
            data = json.loads(p.stdout)
        except json.JSONDecodeError as e:
            raise SyncError(f"按 item id 读字段值返回非 JSON：{p.stdout[:200]}（{e}）")
        if "errors" in data:
            msgs = "; ".join(str(e.get("message", e)) for e in data["errors"])
            raise SyncError(f"按 item id 读字段值 GraphQL 报错：{msgs}")
        payload = data.get("data") or {}
        for i, iid in enumerate(group):
            node = payload.get(f"r{i}") or {}
            if not node.get("id"):
                continue
            out[node["id"]] = _parse_fv(
                (node.get("fieldValues") or {}).get("nodes")
            )
    return out


def _current_project_id(number: int | None = None) -> str:
    """目标看板的 node id（`PVT_…`）。

    存在性核实按 **id** 匹配而不是按 number：project number 只在 owner 内唯一，
    别的 org 的「#1 看板」会被误认成目标看板（实测 org 的看板 id 是
    `PVT_kwDOFIGPU84Bnxh_`）。
    """
    n = PROJECT if number is None else number
    data = gql(
        "query($org: String!, $number: Int!) { organization(login: $org) "
        "{ projectV2(number: $number) { id } } }",
        org=ORG, number=str(n),
    )
    proj = (data.get("organization") or {}).get("projectV2") or {}
    pid = proj.get("id")
    if not pid:
        raise SyncError(f"看板读不到：org {ORG} 下不存在 Project #{n}")
    return pid


def resolve_board_membership(items: list[dict], project_id: str) -> dict[str, list[str]]:
    """核实这些条目**是不是已经在板上** → {url: [item id, ...]}。

    这是**存在性判据的唯一真相源**（issue .github#24）：
    列表读是快照、可能漏掉近期入板的条目 ⇒ 不能用它判「在不在板上」。

    只对「列表读里没有」的那些条目调用（列表读里有的已经证实存在了），
    所以这里的调用量是「缺口数」而不是「全量」——实测缺口 14~17 条。

    `project_id` = 目标看板的 node id（`PVT_…`），按它匹配而不是按 number。
    """
    specs: list[tuple[str, str, int, bool]] = []
    for it in items:
        m = re.match(
            r"https://github\.com/([^/]+)/([^/]+)/(issues|pull)/(\d+)", it["url"]
        )
        if not m:
            raise SyncError(f"无法解析 URL：{it['url']}")
        owner, name, kind, num = m.group(1), m.group(2), m.group(3), int(m.group(4))
        specs.append((owner, name, num, kind == "issues"))
    return _board_membership_batched(specs, project_id)



def _audit_split(missing: list[str], added_urls: list[str]) -> tuple[list[str], list[str]]:
    """审计判定 → (真的缺, 刚入板但看板索引还没同步的)。

    「刚入板」的那部分**不算缺**：mutation 返回了 item id ⇒ 条目确实在板上，
    只是看板的 items 连接是最终一致的、读里还看不到（见上面「审计」一节）。
    分开列出来是为了**显式记账**——不是静默放过。
    """
    just_added = set(added_urls)
    pending = sorted(set(missing) & just_added)
    return [u for u in missing if u not in just_added], pending


def reconcile_membership(
    collected_urls: list[str],
    list_read_urls: set[str],
    candidates: list[str],
    added_urls: set[str] | None = None,
    project_id: str | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """把「采集到的」与「板上的」对账 → (真的缺, 读侧陈旧, 刚入板)。

    **这是存在性判定的唯一口径**（issue .github#24）：
    「列表读里没有」**不能**推出「板上没有」——`projectV2.items` 返回的是
    快照，会漏掉近期入板的条目（实测：列表读 495~498 项且 `totalCount` 与之
    自洽 ⇒ 旧判据看不出异常，但逐条反查证明那些条目确实在板上）。

    三种「板上」各走各的证据：
      ① `list_read_urls`  —— 列表读看到了（最常见）；
      ② `candidates` 逐条核实（内容侧索引）确认在板上 ⇒ **读侧陈旧**；
      ③ `added_urls`      —— 本次 mutation 返回了 item id ⇒ 刚入板、索引未同步。

    ⚠️ 三者都没有 ⇒ **真的缺**（红）。任何一条证据缺失都**不**能判缺。

    `candidates` = 「采集到但列表读里没有」的 url。核实走
    `resolve_board_membership()`（模块级全局 ⇒ 可被自测替换，见反证样本）。
    """
    added_urls = added_urls or set()
    candidates = list(candidates)
    membership = (
        resolve_board_membership(
            [{"url": u} for u in candidates],
            project_id if project_id is not None else _current_project_id(),
        )
        if candidates else {}
    )
    missing: list[str] = []
    stale_read: list[str] = []
    pending: list[str] = []
    for u in collected_urls:
        if u in list_read_urls:
            continue
        if u in membership:
            stale_read.append(u)
        elif u in added_urls:
            pending.append(u)
        else:
            missing.append(u)
    return missing, stale_read, pending


def load_project(number: int, *, attempts: int = BOARD_READ_ATTEMPTS) -> dict:
    """读看板 —— **读不全就重读；重读仍不全 ⇒ 显式报「取数失败」**。

    读的结果**只有可信时才交出去**：
    不可信的读绝不会被当成「板上就是空的 / 板上没有这些」——
    那会让审计报出「缺 N 条」的**假红**，也会让入板阶段去重复入板
    （把已经在板上的条目当成不存在）。

    取数失败时抛 SyncError，**中止**本次同步——「不许静默通过」这条纪律
    在这里指的是「不许把读不到当成事实」，而不是「读不到也要往下跑」。
    """
    reasons: list[str] = []
    for attempt in range(1, attempts + 1):
        proj = _load_project_once(number)
        ok, why = _board_read_verdict(proj)
        if ok:
            return proj
        reasons.append(f"第 {attempt}/{attempts} 轮：{why}")
        if attempt < attempts:
            wait = BOARD_READ_BACKOFF * attempt
            print(f"  · 第 {attempt}/{attempts} 轮读不可信（{why}），{wait}s 后重读")
            time.sleep(wait)
    raise SyncError(
        "看板取数失败（读到空 / 读到少 ≠ 板上真的空 / 真的少）：\n    "
        + "\n    ".join(reasons)
        + "\n  这是**取数问题**，不是「板上有而没读到」——本次**中止**，"
          "不同步、不审计（否则会把读空当成板上没有，报出假红）。"
    )


def set_field(pid: str, item_id: str, field_id: str, *, option_id: str | None = None, text: str | None = None) -> None:
    if option_id is not None:
        value = f'{{ singleSelectOptionId: "{option_id}" }}'
    elif text is not None:
        value = f'{{ text: "{esc(text)}" }}'
    else:
        raise ValueError("no value")
    gql(
        f"""
        mutation {{
          updateProjectV2ItemFieldValue(input: {{
            projectId: "{pid}", itemId: "{item_id}", fieldId: "{field_id}",
            value: {value}
          }}) {{ projectV2Item {{ id }} }}
        }}
        """
    )


def add_url(pid: str, url: str) -> str:
    repo, num, kind = parse_github_url(url)
    node = _run_gh_with_retry(
        ["api", f"repos/{repo}/{kind}/{num}", "--jq", ".node_id"],
    )
    if node.returncode != 0:
        raise SyncError(f"取不到条目 node_id：{url}（{(node.stderr or node.stdout).strip()[:200]}）")
    data = gql(
        f"""
        mutation {{
          addProjectV2ItemById(input: {{ projectId: "{pid}", contentId: "{node.stdout.strip()}" }}) {{
            item {{ id }}
          }}
        }}
        """
    )
    return data["addProjectV2ItemById"]["item"]["id"]


def resolve_node_ids(urls: list[str], *, chunk: int = 20) -> list[str | None]:
    """批量取 issue/PR 的 node_id（GraphQL 别名批查，避免逐条 REST）。"""
    out: list[str | None] = []
    specs: list[tuple[str, str, int, str]] = []
    for url in urls:
        repo, num, kind = parse_github_url(url)
        owner, name = repo.split("/", 1)
        field = "issue" if kind == "issues" else "pullRequest"
        specs.append((owner, name, num, field))
    for start in range(0, len(specs), chunk):
        group = specs[start : start + chunk]
        parts = [
            f'  r{i}: repository(owner: "{o}", name: "{n}") {{ {f}(number: {num}) {{ id }} }}'
            for i, (o, n, num, f) in enumerate(group)
        ]
        query = "query {\n" + "\n".join(parts) + "\n}"
        p = _run_gh_with_retry(
            ["api", "graphql", "-f", f"query={query}"],
        )
        if p.returncode != 0:
            raise SyncError(f"批量取 node_id 失败：{(p.stderr or p.stdout).strip()[:400]}")
        try:
            data = json.loads(p.stdout)
        except json.JSONDecodeError as e:
            raise SyncError(f"批量取 node_id 返回非 JSON：{p.stdout[:200]}（{e}）")
        if "errors" in data:
            msgs = "; ".join(str(e.get("message", e)) for e in data["errors"])
            raise SyncError(f"批量取 node_id GraphQL 报错：{msgs}")
        payload = data.get("data") or {}
        for i, (_o, _n, _num, f) in enumerate(group):
            # ⚠️ id 在 alias 下的 issue/pullRequest 里（`r0: repository { issue { id } }`
            # → data.r0 = {"issue": {"id": ...}}），**不在 alias 直属**。
            # 旧写法 `(payload.get(f"r{i}") or {}).get("id")` 恒为 None
            # ⇒ 批量入板整批静默空转（只靠逐条 add_url 兜底，批量形同虚设）。
            node = ((payload.get(f"r{i}") or {}).get(f) or {}).get("id")
            out.append(node)
    return out


def add_urls_batched(pid: str, urls: list[str]) -> list[str | None]:
    """批量入板。返回与 urls 等长的 item_id 列表（失败的位为 None）。"""
    nodes = resolve_node_ids(urls)
    muts = []
    for url, node in zip(urls, nodes):
        if not node:
            muts.append(None)  # 占位，下面跳过
            continue
        muts.append(
            f'addProjectV2ItemById(input: {{ projectId: "{pid}", contentId: "{node}" }}) {{ item {{ id }} }}'
        )
    live = [(i, m) for i, m in enumerate(muts) if m]
    res = gql_batch([m for _, m in live]) if live else []
    out: list[str | None] = [None] * len(urls)
    for (i, _), r in zip(live, res):
        out[i] = ((r or {}).get("addProjectV2ItemById") or {}).get("item", {}).get("id")
    return out


def set_fields_batched(pid: str, triples: list[tuple[str, str, str]]) -> list[bool]:
    """批量写单选字段。triples = [(item_id, field_id, option_id)]。返回逐条成功与否。"""
    muts = [
        f'updateProjectV2ItemFieldValue(input: {{ projectId: "{pid}", itemId: "{iid}", '
        f'fieldId: "{fid}", value: {{ singleSelectOptionId: "{oid}" }} }}) {{ projectV2Item {{ id }} }}'
        for iid, fid, oid in triples
    ]
    if not muts:
        return []
    res = gql_batch(muts, chunk=25)
    return [bool((r or {}).get("updateProjectV2ItemFieldValue")) for r in res]


def opt_map(field: dict | None) -> dict[str, str]:
    if not field:
        return {}
    return {o["name"]: o["id"] for o in field.get("options", [])}


# ---------------------------------------------------------------------------
# 看板字段自愈（Kind / Module 单选）
# ---------------------------------------------------------------------------


def _opt_literal(name: str, color: str, desc: str, oid: str | None = None) -> str:
    oid_part = f'id: "{oid}", ' if oid else ""
    return f'{{ {oid_part}name: "{esc(name)}", color: {color}, description: "{esc(desc)}" }}'


def ensure_select_field(proj: dict, name: str, wanted: list[tuple[str, str, str]], apply: bool) -> dict | None:
    """确保单选字段存在且含 wanted 选项；返回字段定义（dry-run 下可能为 None）。"""
    f = proj["fields"].get(name)
    if f is None:
        if not apply:
            print(f"  [dry-run] 将新建单选字段 {name}（{len(wanted)} 个选项）")
            return None
        opts = ", ".join(_opt_literal(n, c, d) for n, c, d in wanted)
        data = gql(
            f"""
            mutation {{
              createProjectV2Field(input: {{
                projectId: "{proj['id']}",
                name: "{esc(name)}",
                dataType: SINGLE_SELECT,
                singleSelectOptions: [{opts}]
              }}) {{
                projectV2Field {{
                  ... on ProjectV2SingleSelectField {{ id name options {{ id name color description }} }}
                }}
              }}
            }}
            """
        )
        fld = data["createProjectV2Field"]["projectV2Field"]
        proj["fields"][name] = fld
        print(f"  + 新建字段 {name}（{len(fld.get('options', []))} 个选项）")
        return fld

    have = {o["name"] for o in f.get("options", [])}
    missing = [w for w in wanted if w[0] not in have]
    if not missing:
        return f
    if not apply:
        print(f"  [dry-run] 将为字段 {name} 补选项：{[m[0] for m in missing]}")
        return f
    existing = f.get("options", [])
    opts = ", ".join(
        _opt_literal(o["name"], o.get("color", "GRAY"), o.get("description", ""), o["id"])
        for o in existing
    )
    opts += ", " + ", ".join(_opt_literal(n, c, d) for n, c, d in missing)
    data = gql(
        f"""
        mutation {{
          updateProjectV2Field(input: {{
            fieldId: "{f['id']}",
            singleSelectOptions: [{opts}]
          }}) {{
            projectV2Field {{
              ... on ProjectV2SingleSelectField {{ id name options {{ id name color description }} }}
            }}
          }}
        }}
        """
    )
    fld = data["updateProjectV2Field"]["projectV2Field"]
    proj["fields"][name] = fld
    print(f"  + 字段 {name} 补选项：{[m[0] for m in missing]}")
    return fld


# ---------------------------------------------------------------------------
# Kind 推导（标题信号打分）
# ---------------------------------------------------------------------------

# (pattern, kind, weight) —— 打分制，避免单关键词误伤
KIND_SIGNALS: list[tuple[re.Pattern[str], str, int]] = [
    # ---- Bug：已经坏了 / 不一致 / 漏判 ----
    (re.compile(r"fix\(|\[fix\]|\[bug\]", re.I), "Bug", 5),
    (
        re.compile(
            r"漏判|漏收|漏掉|漏检|漏了|未覆盖|不可达|崩溃|panic|越权|泄露|泄漏"
            r"|绕过|不一致|分歧|误判|误报|错误|陈旧|落后|失效|为空|不生效|差约",
            re.I,
        ),
        "Bug",
        3,
    ),
    # ---- Chore：矩阵卫生 / 依赖地板 / CI 配置 ----
    (
        re.compile(
            r"依赖地板|地板漂移|dep.?floor|\[matrix\]|矩阵卫生|CHANGELOG"
            r"|\[ci\]|GOPRIVATE|CI 配置",
            re.I,
        ),
        "Chore",
        4,
    ),
    # ---- Docs ----
    (
        re.compile(
            r"\[(docs?|文档|readme|llms|godoc)([/\]])|文档|llms\.txt|README"
            r"|CONTRIBUTING|godoc|未说明|注释",
            re.I,
        ),
        "Docs",
        4,
    ),
    # ---- Enhancement：缺能力 / 要新入口 ----
    (
        re.compile(
            r"\[(feature|feat)([/\]])|缺|需要|支持|提供|建议|增强|扩展|写死"
            r"|不可配|不可扩展|不可组合|无法复用|评估",
            re.I,
        ),
        "Enhancement",
        3,
    ),
    # ---- Refactor ----
    (re.compile(r"\[refactor\]|重构|拆分|拆出|归位|下线|收编|迁至", re.I), "Refactor", 3),
]


def infer_kind(title: str) -> str:
    """按信号打分归类；同分按 Bug > Enhancement > Refactor > Docs > Chore。"""
    scores = {"Bug": 0, "Enhancement": 0, "Refactor": 0, "Docs": 0, "Chore": 0}
    for pat, kind, weight in KIND_SIGNALS:
        if pat.search(title or ""):
            scores[kind] += weight
    if max(scores.values()) <= 0:
        return "Enhancement"
    for k in ("Bug", "Enhancement", "Refactor", "Docs", "Chore"):
        if scores[k] == max(scores.values()):
            return k
    return "Enhancement"


def infer_module(repo: str, title: str) -> str:
    """从 issue 所在仓推 Module；仓缺失时看标题前缀，再退回 meta。"""
    name = (repo or "").rstrip("/").split("/")[-1]
    if name:
        return name
    m = re.match(r"\[([^\]/]+)", title or "")
    if m:
        return m.group(1).strip()
    return "meta"


# ---------------------------------------------------------------------------
# 采集：逐仓读 issue / PR
# ---------------------------------------------------------------------------


def list_org_repos() -> list[str]:
    # 分页取全量（见 gh_list_all 的说明）：`gh repo list --limit 200` 同样是
    # 客户端截断，org 仓涨过 200 个时同样会「漏采」⇒ 同一个坑不踩两次。
    raw = gh_list_all(
        f"orgs/{ORG}/repos?per_page=100",
        what=f"org {ORG} 仓列表",
        jq_expr='.[] | {name, isArchived, hasIssuesEnabled}',
    )
    if not raw:
        raise SyncError(f"org {ORG} 仓列表为空")
    live = [r["name"] for r in raw if not r.get("isArchived")]
    skipped = len(raw) - len(live)
    if skipped:
        print(f"  跳过 {skipped} 个已归档仓")
    return live


def gather_org_items(repos: list[str]) -> tuple[list[dict], list[str]]:
    """逐仓读 issue + PR。返回 (条目, 失败清单)。

    失败不吞：任何一仓读不到都记进失败清单，最后统一非零退出。
    """
    items: list[dict] = []
    failures: list[str] = []
    for repo in repos:
        try:
            # 分页取全量（见 gh_list_all 的说明）：REST 的 /issues 会把 PR 也算进来
            # ⇒ 用 select(has("pull_request")|not) 排除，保持与 `gh issue list`
            # 同一口径（否则一条 PR 会被当 issue 采信两次）。
            issues = gh_list_all(
                f"repos/{ORG}/{repo}/issues?state=all&per_page=100",
                what=f"{repo} 的 issue 列表",
                jq_expr='.[] | select(has("pull_request")|not) '
                        '| {number, title, state, url: .html_url}',
            )
        except SyncError as e:
            failures.append(str(e))
            continue
        for i in issues:
            items.append(
                {
                    "url": i["url"],
                    "repo": repo,
                    "number": i["number"],
                    "title": i["title"],
                    "state": i["state"],
                    "kind": "issue",
                }
            )

        try:
            prs = gh_list_all(
                f"repos/{ORG}/{repo}/pulls?state=all&per_page=100",
                what=f"{repo} 的 PR 列表",
                jq_expr='.[] | {number, title, state, url: .html_url}',
            )
        except SyncError as e:
            failures.append(str(e))
            continue
        for p in prs:
            items.append(
                {
                    "url": p["url"],
                    "repo": repo,
                    "number": p["number"],
                    "title": p["title"],
                    "state": p["state"],
                    "kind": "pr",
                }
            )
    return items, failures


# ---------------------------------------------------------------------------
# 同步
# ---------------------------------------------------------------------------


def want_status(item: dict) -> str:
    """issue: open→Todo, closed→Done；PR: open→In Progress, merged/closed→Done。"""
    st = (item["state"] or "").upper()
    if item["kind"] == "pr":
        return "In Progress" if st == "OPEN" else "Done"
    return "Todo" if st == "OPEN" else "Done"


def want_module(item: dict) -> str:
    return infer_module(item["repo"], item["title"])


def sync_board(apply: bool) -> int:
    print(f"\n=== org 大盘同步（Project #{PROJECT}）===")
    mods, infra, msrc = load_manifest()
    known = mods + infra
    print(f"  模块清单来源：{msrc}")
    print(f"  模块仓 {len(mods)} + 基建仓 {len(infra)} = {len(known)} 个")

    repos = list_org_repos()
    unknown = [r for r in repos if r not in known]
    if unknown:
        print(f"  ! 清单外的仓（按 meta 归类）：{unknown}")
    items, failures = gather_org_items(repos)
    n_issue = sum(1 for i in items if i["kind"] == "issue")
    n_pr = sum(1 for i in items if i["kind"] == "pr")
    print(f"  采集：{len(repos)} 仓 → issue {n_issue} + PR {n_pr} = {len(items)} 条")

    proj = load_project(PROJECT)
    print(f"  看板：{proj.get('title')}（现有 {len(proj['items'])} 项）")

    status_opts = opt_map(proj["fields"].get("Status"))
    for need in ("Todo", "Done", "In Progress"):
        if need not in status_opts:
            raise SyncError(f"看板缺少 Status 选项 {need}（现有：{sorted(status_opts)}）")
    status_id = proj["fields"]["Status"]["id"]

    kind_wanted = [
        ("Bug", "RED", "已坏的实现/漏判/不一致"),
        ("Enhancement", "BLUE", "缺能力/需扩展/新入口"),
        ("Refactor", "PURPLE", "结构重排/拆分/归位"),
        ("Docs", "GREEN", "文档/llms.txt/README"),
        ("Chore", "YELLOW", "矩阵卫生/依赖地板/CI 配置"),
    ]
    kind_field = ensure_select_field(proj, "Kind", kind_wanted, apply)
    kind_opts = opt_map(kind_field) if kind_field else {}
    kind_id = kind_field["id"] if kind_field else None

    module_wanted = [
        (r, COLOR_CYCLE[i % len(COLOR_CYCLE)], f"{r} 仓")
        for i, r in enumerate(known + ["meta"])
    ]
    module_field = ensure_select_field(proj, "Module", module_wanted, apply)
    module_opts = opt_map(module_field) if module_field else {}
    module_id = module_field["id"] if module_field else None

    # ---- 存在性判定：**不取自列表读**（issue .github#24）----
    #
    # 列表读（`projectV2.items`）是**快照**，会漏掉近期入板的条目，而且
    # 漏得「很自洽」（`totalCount` 与读到的条数相等 ⇒ 旧判据看不出异常）。
    # ⇒ 对「采集到、列表读里没有」的条目**逐条核实**它在不在板上：
    #   在板上 ⇒ 不重复入板（并按 item id 读回字段值，字段照样对齐）；
    #   不在   ⇒ 才是真的缺，走入板。
    list_read_urls = {i["url"] for i in proj["items"] if i["url"]}
    not_in_list = [it for it in items if it["url"] not in list_read_urls]
    membership = (
        resolve_board_membership(not_in_list, proj["id"]) if not_in_list else {}
    )
    if membership:
        print(
            f"  列表读缺 {len(not_in_list)} 条，逐条核实后 {len(membership)} 条"
            f"**确实在板上**（读侧陈旧，非缺失）"
        )

    by_url = {i["url"]: i for i in proj["items"] if i["url"]}
    # 读侧陈旧的条目：按 item id 读回字段值，才能判断字段要不要对齐
    stale_ids = [ids[0] for ids in membership.values() if ids]
    stale_fv = fetch_item_fields(stale_ids) if stale_ids else {}
    for url, ids in membership.items():
        if not ids:
            continue
        by_url[url] = {
            "id": ids[0],
            "type": "ISSUE",
            "url": url,
            "title": next((i["title"] for i in items if i["url"] == url), ""),
            "state": next((i["state"] for i in items if i["url"] == url), ""),
            "repo": next((i["repo"] for i in items if i["url"] == url), ""),
            "number": next((i["number"] for i in items if i["url"] == url), 0),
            "fv": stale_fv.get(ids[0], {}),
        }

    adds: list[dict] = []
    syncs: list[dict] = []
    for it in items:
        st = want_status(it)
        kd = infer_kind(it["title"])
        md = want_module(it)
        if it["url"] not in by_url:
            adds.append({**it, "want_status": st, "want_kind": kd, "want_mod": md})
            continue
        item = by_url[it["url"]]
        cur_status = item["fv"].get("Status")
        cur_kind = item["fv"].get("Kind")
        cur_mod = item["fv"].get("Module")
        if cur_status != st or (kd and cur_kind != kd) or (md and cur_mod != md):
            syncs.append(
                {
                    "id": item["id"],
                    "url": it["url"],
                    "title": it["title"],
                    "status": st,
                    "kind": kd,
                    "mod": md,
                    "cur_status": cur_status,
                    "cur_kind": cur_kind,
                    "cur_mod": cur_mod,
                }
            )

    for a in adds:
        print(f"  + {a['url']}  {a['want_status']}/{a['want_kind']}/{a['want_mod']}")
    for s in syncs:
        bits = [f"status:{s['cur_status']}→{s['status']}"]
        if s["kind"] and s["kind"] != s["cur_kind"]:
            bits.append(f"kind:{s['cur_kind']}→{s['kind']}")
        if s["mod"] and s["mod"] != s["cur_mod"]:
            bits.append(f"mod:{s['cur_mod']}→{s['mod']}")
        print(f"  ~ {s['url']}  {'/'.join(bits)}")

    if not apply:
        print("  (dry-run，未落盘)")
        return 0

    # ---- 落盘：入板与字段写都走批量（GraphQL 别名批查），单条失败退化为逐个重试 ----
    pending: list[tuple[str, str, str | None, str | None]] = []
    added_urls: list[str] = []          # 本次**入板成功**的条目（审计时用）
    if adds:
        iids = add_urls_batched(proj["id"], [a["url"] for a in adds])
        for a, iid in zip(adds, iids):
            if not iid:
                try:
                    iid = add_url(proj["id"], a["url"])
                except SyncError:
                    # 并发下可能已被另一次同步加进去，回看板确认而不是直接失败
                    cur = load_project(PROJECT)
                    hit = next((i for i in cur["items"] if i["url"] == a["url"]), None)
                    if not hit:
                        raise
                    iid = hit["id"]
            added_urls.append(a["url"])
            pending.append((iid, a["want_status"], a["want_kind"], a["want_mod"]))
    for s in syncs:
        pending.append((s["id"], s["status"], s["kind"], s["mod"]))

    triples: list[tuple[str, str, str]] = []
    for iid, status, kind, mod in pending:
        if status in status_opts:
            triples.append((iid, status_id, status_opts[status]))
        if kind and kind_id and kind in kind_opts:
            triples.append((iid, kind_id, kind_opts[kind]))
        if mod and module_id:
            if mod in module_opts:
                triples.append((iid, module_id, module_opts[mod]))
            elif "meta" in module_opts:
                triples.append((iid, module_id, module_opts["meta"]))
    oks = set_fields_batched(proj["id"], triples)
    failed = [t for t, good in zip(triples, oks) if not good]
    for iid, fid, oid in failed:
        # 批量里失败的逐个重试；再失败就抛 SyncError，不吞错
        set_field(proj["id"], iid, fid, option_id=oid)

    # ---- 同步后审计：每条采集到的条目都必须在板上 ----
    #
    # 这里有**三条**「读不到 ≠ 没有」，都必须处理：
    # ① 看板的 items 连接**间歇性**返回被截断/空的结果
    #    ⇒ `load_project()` 已做「校验 + 重读」，仍不可信就报取数失败；
    # ② 看板的 items 连接是**最终一致**的 ⇒ **刚入板**的条目在读里可能还看不到
    #    （实测：入板后 GraphQL 读里查不到，`totalCount` 也还是旧值）——
    #    这一条由**入板结果**裁决：mutation 返回了 item id ⇒ 条目确实在板上；
    # ③ 看板的 items 连接返回的是**快照**，会**漏掉近期入板的条目**，
    #    而且漏得很自洽（`totalCount` 与读到的条数相等 ⇒ ①的判据看不出异常）
    #    —— 这是 issue .github#24 的根因。⇒ 这一条由**逐条核实**裁决。
    #
    # ⇒ 顺序：先读一次；「读里没有」就**再读一次**排除①；仍没有的，
    #   再排除②（本次刚入板的）与③（逐条核实在板上的）；剩下的才是**真的缺**。
    after = load_project(PROJECT)
    board_urls = {x["url"] for x in after["items"] if x["url"]}
    missing = [i["url"] for i in items if i["url"] not in board_urls]
    if missing:
        # 再读一次：排除「读被截断」
        time.sleep(BOARD_READ_BACKOFF)
        after = load_project(PROJECT)
        board_urls = {x["url"] for x in after["items"] if x["url"]}
        missing = [i["url"] for i in items if i["url"] not in board_urls]

    # 排除③：逐条核实「读里没有」的那些到底在不在板上
    missing, stale_read, pending_idx = reconcile_membership(
        [i["url"] for i in items],
        board_urls,
        missing,
        set(added_urls),
        after["id"],
    )
    print(
        f"  审计：板上 {len(after['items'])} 项"
        f"（totalCount {after.get('total_count')}，已对账）"
        f" / 采集 {len(items)} 条 → 缺 {len(missing)} 条"
        + (f"（另 {len(pending_idx)} 条本次刚入板，看板索引尚未同步，以入板结果为准）"
           if pending_idx else "")
        + (f"；{len(stale_read)} 条列表读看不到但逐条核实**确实在板上**"
           f"（读侧陈旧，非缺失）" if stale_read else "")
    )

    problems: list[str] = []
    if missing:
        problems.append("以下条目同步后仍不在板上：\n    " + "\n    ".join(missing[:50]))
    if failures:
        problems.append("以下仓读取失败（可能漏采）：\n    " + "\n    ".join(failures))
    if problems:
        raise SyncError("大盘同步未达预期：\n  - " + "\n  - ".join(problems))

    print(
        f"  OK：新增 {len(adds)} / 更新 {len(syncs)} / 板项 {len(after['items'])}"
        f"（issue {n_issue} + PR {n_pr}）"
    )
    return 0


# ---------------------------------------------------------------------------
# 即时入板（issue/PR 事件触发，单条快速路径）
# ---------------------------------------------------------------------------


def link_item(url: str, state: str) -> None:
    """把一条 issue/PR 立刻挂进大盘并写字段。state: open|closed|merged。"""
    repo, num, kind = parse_github_url(url)
    rest_kind = "issues" if kind == "issues" else "pulls"
    meta = gh_json(["api", f"repos/{repo}/{rest_kind}/{num}"], what=f"条目 {url}")
    title = (meta or {}).get("title") or ""
    real_state = (meta or {}).get("state") or state
    if kind == "pulls" and (meta or {}).get("merged"):
        real_state = "merged"

    proj = load_project(PROJECT)
    status_opts = opt_map(proj["fields"].get("Status"))
    status_id = proj["fields"]["Status"]["id"]
    kind_field = proj["fields"].get("Kind")
    module_field = proj["fields"].get("Module")
    kind_opts = opt_map(kind_field)
    module_opts = opt_map(module_field)

    item = next((i for i in proj["items"] if i["url"] == url), None)
    if not item:
        print(f"  + add {url}")
        iid = add_url(proj["id"], url)
    else:
        iid = item["id"]
        print(f"  = already on board {url}")

    st = (real_state or "").upper()
    if kind == "pulls":
        want = "In Progress" if st == "OPEN" else "Done"
    else:
        want = "Todo" if st == "OPEN" else "Done"
    want_kind = infer_kind(title)
    want_mod = infer_module(repo, title)

    if want in status_opts:
        set_field(proj["id"], iid, status_id, option_id=status_opts[want])
    if kind_field and want_kind in kind_opts:
        set_field(proj["id"], iid, kind_field["id"], option_id=kind_opts[want_kind])
    if module_field:
        if want_mod in module_opts:
            set_field(proj["id"], iid, module_field["id"], option_id=module_opts[want_mod])
        elif "meta" in module_opts:
            set_field(proj["id"], iid, module_field["id"], option_id=module_opts["meta"])
    print(f"  ✓ {kind}  status={want} kind={want_kind} mod={want_mod}  {title[:50]}")


# ---------------------------------------------------------------------------
# 单仓刷新（tag 推送后）
# ---------------------------------------------------------------------------


def latest_tag(repo: str) -> str:
    """该仓最新根 tag（版本真相只认 git tag，不看生成产物）。"""
    raw = gh_json(
        ["api", f"repos/{ORG}/{repo}/tags?per_page=100", "--jq", "[.[].name]"],
        what=f"{repo} 的 tag 列表",
    ) or []
    root = [t for t in raw if re.fullmatch(r"v\d+\.\d+\.\d+", t)]
    if not root:
        return ""
    key = lambda v: tuple(int(x) for x in v.lstrip("v").split("."))  # noqa: E731
    root.sort(key=key, reverse=True)
    return root[0]


def refresh_module(mod: str) -> None:
    """事件驱动的单仓刷新：重算该仓 issue/PR 的板面字段 + 打印最新 tag。

    oagentkit 目前只有 Project #1（Issue 大盘），没有版本大盘——
    这里显式声明「不产生版本行」，而不是静默跳过。
    """
    print(f"\n=== refresh {mod} ===")
    mods, infra, msrc = load_manifest()
    known = mods + infra
    if mod not in known:
        print(f"  警告：{mod} 不在模块清单（{msrc}）里，仍按其自身仓名归类")

    proj = load_project(PROJECT)
    status_opts = opt_map(proj["fields"].get("Status"))
    status_id = proj["fields"]["Status"]["id"]
    kind_field = proj["fields"].get("Kind")
    module_field = proj["fields"].get("Module")
    kind_opts = opt_map(kind_field)
    module_opts = opt_map(module_field)

    try:
        issues = gh_json(
            ["issue", "list", "-R", f"{ORG}/{mod}", "--state", "all",
             "--limit", str(PAGE_LIMIT), "--json", "number,title,state,url"],
            what=f"{mod} 的 issue 列表",
        ) or []
        prs = gh_json(
            ["pr", "list", "-R", f"{ORG}/{mod}", "--state", "all",
             "--limit", str(PAGE_LIMIT), "--json", "number,title,state,url"],
            what=f"{mod} 的 PR 列表",
        ) or []
    except SyncError as e:
        raise SyncError(f"刷新 {mod} 失败：{e}")

    for it in issues:
        it.update({"kind": "issue", "repo": mod})
    for it in prs:
        it.update({"kind": "pr", "repo": mod})

    by_url = {i["url"]: i for i in proj["items"] if i["url"]}
    for it in issues + prs:
        st = (it["state"] or "").upper()
        want = ("In Progress" if st == "OPEN" else "Done") if it["kind"] == "pr" else (
            "Todo" if st == "OPEN" else "Done"
        )
        want_kind = infer_kind(it["title"])
        want_mod = infer_module(mod, it["title"])
        item = by_url.get(it["url"])
        if not item:
            iid = add_url(proj["id"], it["url"])
            print(f"  + {it['url']}")
        else:
            iid = item["id"]
        if want in status_opts:
            set_field(proj["id"], iid, status_id, option_id=status_opts[want])
        if kind_field and want_kind in kind_opts:
            set_field(proj["id"], iid, kind_field["id"], option_id=kind_opts[want_kind])
        if module_field:
            if want_mod in module_opts:
                set_field(proj["id"], iid, module_field["id"], option_id=module_opts[want_mod])
            elif "meta" in module_opts:
                set_field(proj["id"], iid, module_field["id"], option_id=module_opts["meta"])

    tag = latest_tag(mod)
    print(f"  ✓ {mod}: issue {len(issues)} + PR {len(prs)} 条已对齐")
    print(f"  ✓ 最新 tag：{tag or '（无 vX.Y.Z 根 tag）'}")
    print(f"  · 版本大盘未配置（org 只有 Project #{PROJECT}），本仓不产生版本行——显式声明，非静默跳过")


# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 看板读的离线自测（issue .github#22）
# ---------------------------------------------------------------------------
#
# 为什么用**假 gh**而不是「等线上真的读空」：
# 线上读空是**间歇性**的（实测 6 次读里 4 次被截断），等它出现要碰运气，
# 而且它出现时 workflow 已经红了 —— 那样验证不了「脚本在该报取数失败的时候
# 确实报取数失败」。假 gh 能**确定性地**复刻每一种读坏掉的形态。
#
# 复刻的四种形态（都是实测见过的）：
#   ① 正常读：条数与 totalCount 一致；
#   ② 首次读空、第二次正常 ⇒ 应当**重读后采信**；
#   ③ 持续读空 ⇒ 应当报「取数失败」，**不是**「缺 N 条」；
#   ④ 截断读（条数 < totalCount）⇒ 同样报「取数失败」；
#   ⑤ 条数与 totalCount **同时为 0** ⇒ `0 == 0` 会「通过」任何等值校验
#      ⇒ 绝不能当成读全了（这一条是最容易被漏掉的那条）。
# 外加**反证样本**：把可信度判据短路成「永远可信」⇒ 上面 ③④⑤ 必须不再报错
# ⇒ 证明这些用例对「判据失效」有鉴别力，而不是「跑通即绿」的摆设。

FAKE_GH_SOURCE = r'''#!/usr/bin/env python3
"""假 gh：按**计划**依次返回 GraphQL 响应（复刻服务端间歇性读空 / 截断）。

计划文件是一个 JSON 数组：第 k 次调用返回第 k 项（超出则用最后一项）。
"""
import json
import os
import sys

plan = json.loads(open(os.environ["FAKE_GH_PLAN"], encoding="utf-8").read())
counter = os.environ["FAKE_GH_COUNTER"]
try:
    seen = int(open(counter, encoding="utf-8").read())
except Exception:
    seen = 0
with open(counter, "w", encoding="utf-8") as fh:
    fh.write(str(seen + 1))
sys.stdout.write(json.dumps(plan[min(seen, len(plan) - 1)]))
'''


def _fake_board_response(nodes: int, total: int, *,
                         has_next: bool = False, end_cursor: str | None = None) -> dict:
    """造一份 **GraphQL 看板读**的响应（形状与真实 API 一致）。

    真实响应里 `totalCount` 是看板总条数，`nodes` 是**这一页**读到的条目。
    实测服务端会返回**比 totalCount 少**的 nodes（被截断），这里能复刻那种形态。
    """
    items = []
    for i in range(nodes):
        num = 1000 + i
        items.append({
            "id": f"PVTI_{num}",
            "type": "ISSUE",
            "content": {
                "number": num,
                "url": f"https://github.com/oagentkit/llm/issues/{num}",
                "state": "CLOSED",
                "title": f"样本 issue {num}",
                "repository": {"nameWithOwner": "oagentkit/llm"},
            },
            "fieldValues": {"nodes": [
                {"name": "Done", "field": {"id": "F_status", "name": "Status"}},
            ]},
        })
    return {"data": {"organization": {"projectV2": {
        "id": "PVT_fake",
        "title": "oagentkit Issue 大盘",
        "fields": {"nodes": [
            {"id": "F_status", "name": "Status", "options": [
                {"id": "O_todo", "name": "Todo", "color": "GRAY", "description": ""},
                {"id": "O_done", "name": "Done", "color": "GREEN", "description": ""},
                {"id": "O_wip", "name": "In Progress", "color": "BLUE", "description": ""},
            ]},
        ]},
        "items": {
            "totalCount": total,
            "pageInfo": {"hasNextPage": has_next, "endCursor": end_cursor},
            "nodes": items,
        },
    }}}}


def _fake_degenerate_page() -> dict:
    """造一份**退化页**响应：0 条 + totalCount=0 + hasNextPage=false。

    这就是实测里服务端偶发返回的那种页（同一个 cursor 连打 10 次，2 次退化成这样）。
    """
    return {"data": {"organization": {"projectV2": {
        "id": "PVT_fake",
        "title": "oagentkit Issue 大盘",
        "fields": {"nodes": [
            {"id": "F_status", "name": "Status", "options": [
                {"id": "O_todo", "name": "Todo", "color": "GRAY", "description": ""},
                {"id": "O_done", "name": "Done", "color": "GREEN", "description": ""},
                {"id": "O_wip", "name": "In Progress", "color": "BLUE", "description": ""},
            ]},
        ]},
        "items": {
            "totalCount": 0,
            "pageInfo": {"hasNextPage": False, "endCursor": None},
            "nodes": [],
        },
    }}}}


@contextlib.contextmanager
def _fake_gh(plan: list[dict]):
    """把 PATH 前置一个假 gh，让它按 plan 返回 GraphQL 响应。"""
    with tempfile.TemporaryDirectory(prefix="fake-gh-") as tmp:
        d = Path(tmp)
        script = d / "gh"
        script.write_text(FAKE_GH_SOURCE, encoding="utf-8")
        script.chmod(0o755)
        plan_file = d / "plan.json"
        plan_file.write_text(json.dumps(plan), encoding="utf-8")
        counter = d / "counter"
        counter.write_text("0", encoding="utf-8")
        saved = {k: os.environ.get(k) for k in ("PATH", "FAKE_GH_PLAN", "FAKE_GH_COUNTER")}
        os.environ["PATH"] = f"{d}{os.pathsep}{saved['PATH'] or ''}"
        os.environ["FAKE_GH_PLAN"] = str(plan_file)
        os.environ["FAKE_GH_COUNTER"] = str(counter)
        try:
            yield
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def selftest_board_read() -> int:
    """看板读的取数失败自测（离线；issue .github#22）。"""
    print("=== selftest：看板读的取数失败（issue .github#22）===")
    fails: list[str] = []

    def check(name: str, got, want) -> None:
        if got != want:
            fails.append(f"{name}: 期望 {want!r}，实得 {got!r}")

    def expect_ok(name: str, plan: list[dict]):
        """跑一次 load_project，期望它**成功**；失败要记成断言失败，
        而不是让异常把整个自测带崩（崩在异常上 = 用例没跑到断言）。"""
        try:
            with _fake_gh(plan):
                return load_project(1)
        except SyncError as e:
            fails.append(f"{name}: 期望成功返回，实得 SyncError：{str(e)[:160]}")
            return None

    def expect_sync_error(name: str, plan: list[dict]) -> str:
        """跑一次 load_project，期望它抛 SyncError；返回错误信息。"""
        try:
            with _fake_gh(plan):
                load_project(1)
        except SyncError as e:
            return str(e)
        fails.append(f"{name}: 期望抛 SyncError，实际没抛")
        return ""

    saved_backoff = globals()["BOARD_READ_BACKOFF"]
    globals()["BOARD_READ_BACKOFF"] = 0.0
    try:
        # ---- 1) 正常读：条数与 totalCount 一致 ⇒ 采信
        proj = expect_ok("正常读", [_fake_board_response(3, 3)])
        if proj is not None:
            check("正常读采信（条数）", len(proj["items"]), 3)
            check("正常读记录 totalCount", proj.get("total_count"), 3)

        # ---- 2) 首次读空、第二次正常 ⇒ 重读后采信（不是「板上就是空的」）
        proj = expect_ok("读空后重读",
                         [_fake_board_response(0, 3), _fake_board_response(3, 3)])
        if proj is not None:
            check("读空后重读采信（条数）", len(proj["items"]), 3)

        # ---- 3) 持续读空 ⇒ 报「取数失败」，**不是**「缺 N 条」
        msg = expect_sync_error("持续读空", [_fake_board_response(0, 3)])
        check("持续读空报取数失败", "取数失败" in msg, True)
        check("持续读空不报『→ 缺 N 条』", "→ 缺" in msg, False)

        # ---- 4) 截断读（条数 < totalCount）⇒ 同样报「取数失败」
        msg = expect_sync_error("截断读", [_fake_board_response(1, 3)])
        check("截断读报取数失败", "取数失败" in msg, True)
        check("截断读不报『→ 缺 N 条』", "→ 缺" in msg, False)

        # ---- 5) 条数与 totalCount 同时为 0 ⇒ 0 == 0 **不算读全了**
        msg = expect_sync_error("条数与总数同时为 0", [_fake_board_response(0, 0)])
        check("0==0 报取数失败", "取数失败" in msg, True)
        check("0==0 不报『→ 缺 N 条』", "→ 缺" in msg, False)

        # ---- 6) 各页 totalCount 不自洽 ⇒ 报「取数失败」
        msg = expect_sync_error(
            "各页 totalCount 不一致",
            [_fake_board_response(3, 3, has_next=True, end_cursor="cur1"),
             _fake_board_response(3, 5, has_next=False)],
        )
        check("各页 totalCount 不一致报取数失败", "取数失败" in msg, True)
        check("报出的是「不自洽」这个原因", "totalCount 不一致" in msg, True)

        # ---- 6a) 逐页重试：首���是**退化页** ⇒ 重打同一个请求就能救回来
        #           （实测截断是**每请求**的：同一 cursor 连打 10 次，8 次正常）
        proj = expect_ok("退化页重打",
                         [_fake_degenerate_page(), _fake_board_response(3, 3)])
        if proj is not None:
            check("退化页重打后采信（条数）", len(proj["items"]), 3)
            check("退化页重打后采信（totalCount）", proj.get("total_count"), 3)

        # ---- 6a-2) 逐页重试：**短页**（有条目但提前收尾）⇒ 重打同一个请求
        short_plan = [
            _fake_board_response(2, 4, has_next=True, end_cursor="cur1"),
            _fake_board_response(1, 0, has_next=False),        # 短页：1+2=3 < 4
            _fake_board_response(2, 4, has_next=False),        # 重打：2+2=4 ✓
        ]
        proj = expect_ok("短页重打", short_plan)
        if proj is not None:
            check("短页重打后采信（条数）", len(proj["items"]), 4)

        # ---- 6a-3) 每页都退化 ⇒ 仍然报「取数失败」（不把读空当板上是空的）
        msg = expect_sync_error("每页都退化", [_fake_degenerate_page()])
        check("每页都退化报取数失败", "取数失败" in msg, True)
        check("每页都退化不报『→ 缺 N 条』", "→ 缺" in msg, False)

        # ---- 6b) 审计判定：刚入板的条目**不算缺**（看板索引还没同步），
        #           真的缺的必须留在「缺」里
        missing, pending_idx = _audit_split(
            ["https://github.com/oagentkit/llm/issues/1",
             "https://github.com/oagentkit/llm/issues/2"],
            ["https://github.com/oagentkit/llm/issues/2"],
        )
        check("刚入板的不算缺", missing, ["https://github.com/oagentkit/llm/issues/1"])
        check("刚入板的单独记账", pending_idx, ["https://github.com/oagentkit/llm/issues/2"])

        # ---- 6b-2) 存在性判定：**列表读缺 ≠ 板上缺**（issue .github#24）
        #
        # 这是本轮修的根因：`projectV2.items` 返回的是快照，会漏掉近期入板的
        # 条目，而且漏得**自洽**（totalCount 与条数相等 ⇒ 旧判据看不出异常）。
        # ⇒ 逐条核实（在板上 ⇒ 读侧陈旧，不是缺失）必须能把它们救回来。
        U1 = "https://github.com/oagentkit/llm/issues/1"
        U2 = "https://github.com/oagentkit/llm/issues/2"
        U3 = "https://github.com/oagentkit/llm/issues/3"

        def fake_resolver(on_board: dict[str, list[str]]):
            """假的逐条核实：只回 on_board 里那些（其余查不到 ⇒ 真的缺）。"""
            return lambda items, project_id: {
                it["url"]: on_board[it["url"]]
                for it in items
                if it["url"] in on_board
            }

        orig_resolve = globals()["resolve_board_membership"]
        try:
            globals()["resolve_board_membership"] = fake_resolver({U2: ["PVTI_u2"]})
            miss, stale, pend = reconcile_membership(
                [U1, U2, U3],
                list_read_urls={U1},       # 列表读只看到 U1
                candidates=[U2, U3],       # U2/U3 列表读里没有
                added_urls={U3},           # U3 本次刚入板
                project_id="PVT_fake",
            )
            check("读侧陈旧的条目不算缺", miss, [])
            check("读侧陈旧的单独记账", stale, [U2])
            check("刚入板的单独记账（对账口径）", pend, [U3])

            # 三条证据都没有 ⇒ 真的缺（不能被「读不到」掩盖）
            miss2, stale2, pend2 = reconcile_membership(
                [U1], list_read_urls=set(), candidates=[U1],
                added_urls=set(), project_id="PVT_fake",
            )
            check("无任何证据才算真缺", miss2, [U1])
            check("真缺不算读侧陈旧", stale2, [])
            check("真缺不算刚入板", pend2, [])

            # ---- 6b-3) **反证样本**：把「逐条核实」短路成「永远空」⇒
            #           读侧陈旧的条目必须被判成**缺**（否则用例没有鉴别力）
            #
            # 这一条是「用例本身能不能发现判据失效」的证明：若判据被短路，
            # U2 会从「读侧陈旧」掉进「缺」⇒ 说明 6b-2 的绿是真绿，不是摆设。
            globals()["resolve_board_membership"] = lambda items, project_id: {}
            miss3, stale3, pend3 = reconcile_membership(
                [U1, U2, U3],
                list_read_urls={U1},
                candidates=[U2, U3],
                added_urls={U3},
                project_id="PVT_fake",
            )
            check(
                "反证：核实短路后 U2 变成缺（用例有鉴别力）",
                miss3, [U2],
            )
            check("反证：核实短路后 U2 不再是读侧陈旧", stale3, [])
        finally:
            globals()["resolve_board_membership"] = orig_resolve

        # ---- 6c) resolve_node_ids：id 在 alias 下的 issue/pullRequest 里
        #           （旧写法恒为 None ⇒ 批量入板整批静默空转）
        with _fake_gh([{"data": {"r0": {"issue": {"id": "I_fake"}}}}]):
            got = resolve_node_ids(["https://github.com/oagentkit/llm/issues/1"])
        check("resolve_node_ids 取到嵌套的 id", got, ["I_fake"])
        with _fake_gh([{"data": {"r0": {"pullRequest": {"id": "PR_fake"}}}}]):
            got = resolve_node_ids(["https://github.com/oagentkit/llm/pull/1"])
        check("resolve_node_ids 取到 PR 的 id", got, ["PR_fake"])

        # ---- 6d) **生成的 GraphQL 花括号必须配平**（issue .github#24 的修法里踩到）
        #
        # GraphQL 多写一个 `}` 的报错是「Expected one of SCHEMA, SCALAR, TYPE...」，
        # 指向不了「多了一个括号」⇒ 用断言把这类错挡在自测里，别留到运行时。
        check(
            "字段值片段自身配平",
            _graphql_braces_balanced(_ITEM_FIELD_VALUES_FRAGMENT),
            True,
        )
        check(
            "配平检查能识别多写的右括号",
            _graphql_braces_balanced("a { b { c } } }"),
            False,
        )
        check(
            "配平检查能识别少写的右括号",
            _graphql_braces_balanced("a { b { c } "),
            False,
        )
        # 实际生成的查询：抓起来逐条验形状
        captured: list[str] = []
        orig_run = subprocess.run

        def _capture(args, **kw):
            captured.append(args[-1].split("query=", 1)[-1])
            p = orig_run(["true"], text=True, capture_output=True)
            p.stdout = json.dumps({"data": {}})
            return p

        try:
            subprocess.run = _capture
            try:
                fetch_item_fields(["PVTI_a", "PVTI_b"])
            except SyncError:
                pass
            try:
                _board_membership_batched(
                    [("oagentkit", "llm", 1, True), ("oagentkit", "llm", 2, False)], 1
                )
            except SyncError:
                pass
        finally:
            subprocess.run = orig_run
        check("抓到了字段值查询", len(captured) >= 2, True)
        for i, q in enumerate(captured):
            check(f"第 {i + 1} 条查询花括号配平", _graphql_braces_balanced(q), True)

        # ---- 7) 反证样本：把可信度判据短路成「永远可信」⇒ ③④⑤ 必须不再报错
        #         （否则这些用例对「判据失效」没有鉴别力）
        orig_verdict = globals()["_board_read_verdict"]
        try:
            globals()["_board_read_verdict"] = lambda proj: (True, "短路：永远可信")
            for label, plan in (
                ("③持续读空", [_fake_board_response(0, 3)]),
                ("④截断读", [_fake_board_response(1, 3)]),
                ("⑤0==0", [_fake_board_response(0, 0)]),
            ):
                try:
                    with _fake_gh(plan):
                        load_project(1)
                except SyncError:
                    fails.append(
                        f"反证：判据短路后「{label}」仍报错 ⇒ 用例对判据失效没有鉴别力"
                    )
        finally:
            globals()["_board_read_verdict"] = orig_verdict
    finally:
        globals()["BOARD_READ_BACKOFF"] = saved_backoff

    if fails:
        print("❌ 看板读自测失败：")
        for f in fails:
            print(f"   - {f}")
        return 1
    print("✅ 看板读自测通过"
          "（正常读采信 / 读空后重读 / 持续读空报取数失败 / 截断读被拒 / "
          "0==0 不算读全 / 各页总数不自洽被拒 / 反证样本有鉴别力）")
    return 0


def selftest_gh_retry() -> int:
    """gh 读取路径的瞬时故障重试自测（离线，不联网、不需要 token）。

    2026-12-18 19:05Z 实测（oagentkit/.github 大盘同步 run 50367428177）：
    4 个仓的 issue 列表回 HTTP 503，而 `gh_list_all` 当时直接裸
    `subprocess.run` ⇒ 一次都没重试 ⇒ 整轮红。
    判据：用 PATH 前置的假 gh 证明 ① 503 会重试（调用 2 次、拿到结果）；
    ② 404 不重试（调用 1 次、抛 SyncError）。
    """
    import os
    import shutil
    import tempfile

    print("=== selftest：gh 读取路径的瞬时重试 ===")
    fails: list[str] = []

    def run_probe(stderr_msg: str, fail_times: int) -> tuple[list[dict] | None, str, int, list[float]]:
        tmp = tempfile.mkdtemp(prefix="fake-gh-retry-")
        try:
            counter = Path(tmp) / "calls"
            body = f"""#!/bin/sh
n=0
if [ -f "{counter}" ]; then n=$(cat "{counter}"); fi
n=$((n+1))
echo "$n" > "{counter}"
if [ "$n" -le {fail_times} ]; then
  echo '{stderr_msg}' >&2
  exit 1
fi
echo '{{"number":1,"title":"x","state":"OPEN","html_url":"https://github.com/oagentkit/x/issues/1"}}'
"""
            fake = Path(tmp) / "gh"
            fake.write_text(body, encoding="utf-8")
            fake.chmod(0o755)
            old_path = os.environ.get("PATH", "")
            os.environ["PATH"] = f"{tmp}{os.pathsep}{old_path}"
            waits: list[float] = []
            real_sleep = time.sleep
            raised = ""
            out = None
            try:
                time.sleep = lambda sec: waits.append(sec)
                try:
                    out = gh_list_all(
                        "repos/oagentkit/x/issues?state=all&per_page=100",
                        what="probe 的 issue 列表",
                        jq_expr=".[]",
                    )
                except SyncError as exc:
                    raised = str(exc)
            finally:
                time.sleep = real_sleep
                os.environ["PATH"] = old_path
            calls = int(counter.read_text().strip()) if counter.exists() else 0
            return out, raised, calls, waits
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    # ① 503 ⇒ 重试一次后成功（调用 2 次、解析出 1 条）
    out, raised, calls, waits = run_probe(
        "gh: No server is currently available to service your request. (HTTP 503)", 1
    )
    if raised:
        fails.append(f"503 重试探针：期望成功，实得 SyncError：{raised[:160]}")
    if calls != 2:
        fails.append(f"503 重试探针：gh 被调用 {calls} 次，期望 2 次（1 次 = 没重试）")
    if not out or len(out) != 1:
        fails.append(f"503 重试探针：解析结果 {out!r}，期望 1 条")
    if not waits or min(waits) < 2:
        fails.append(f"503 重试探针：等待 {waits!r} 秒，期望 ≥2s 退避")

    # ② 404 ⇒ 不重试（调用 1 次、抛 SyncError）
    _out2, raised2, calls2, _waits2 = run_probe(
        "gh: Not Found (HTTP 404)", 9
    )
    if calls2 != 1:
        fails.append(f"404 反向探针：gh 被调用 {calls2} 次，期望 1 次（真错不该重试）")
    if "读取失败" not in raised2:
        fails.append(f"404 反向探针：期望 `读取失败` SyncError，实得 {raised2[:120]!r}")

    if fails:
        print("❌ gh 重试自测失败：")
        for f in fails:
            print(f"   - {f}")
        return 1
    print("✅ gh 重试自测通过（503 重试后成功 / 404 不重试 / 退避生效）")
    return 0


def selftest() -> int:
    """自测：强制走 **API 路径** 取模块清单，并验证它是可解析的 JSON。

    为什么必须单独自测：`_read_manifest_text()` 在本地有 modules.json 时走本地分支，
    API 分支**只有 CI 才执行得到**。实测（2026-10-20）就栽在这里——API 分支用
    `gh_json` 解析 `--jq .content` 的裸 base64 输出，本地永远绿，CI 必红，
    且报错是「模块清单读不到」，完全指不到真正原因。

    所以：凡是「本地有文件就短路、只有 CI 才走到」的分支，都要有自测覆盖，
    否则它会一直悄悄烂着。CI 里必须跑本自测。
    """
    print("=== selftest：模块清单 API 路径 ===")
    # 1) API 取内容（base64 原文）
    raw = gh_text(
        ["api", f"repos/{MANIFEST_REPO}/contents/{MANIFEST_PATH}", "--jq", ".content"],
        what=f"模块清单 {MANIFEST_REPO}/{MANIFEST_PATH}",
    )
    if not raw:
        print("❌ API 返回空内容")
        return 1
    # 2) base64 解码后必须是合法 JSON
    try:
        text = base64.b64decode(raw).decode("utf-8")
    except Exception as e:  # noqa: BLE001
        print(f"❌ base64 解码失败：{e}")
        return 1
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        print(f"❌ 解码后不是合法 JSON：{e}")
        return 1
    mods = data.get("modules")
    infra = data.get("infraRepos")
    if not isinstance(mods, list) or not mods:
        print("❌ modules 缺失或为空")
        return 1
    if not isinstance(infra, list) or not infra:
        print("❌ infraRepos 缺失或为空")
        return 1
    n_mod = sum(1 for m in mods if isinstance(m, dict) and m.get("repo"))
    print(f"✅ API 路径可用：modules {n_mod} 个 + infraRepos {len(infra)} 个")

    # ---- 看板读的取数失败自测（离线，不依赖网络）----
    return selftest_board_read()


def sync_pinned_view_configs(apply: bool) -> None:
    """把 PINNED_VIEWS 声明的视图过滤器与可见列写回板（脚本自愈）。

    分组不在这里：Group by / Column by **写不了**（见 PINNED_GROUPS 的说明）。
    """
    print("\n=== 视图配置钉死 ===")
    proj = load_project(PROJECT)
    pid = proj["id"]

    # 拉视图列表
    data = gql("""
        query($org: String!, $number: Int!) {
          organization(login: $org) {
            projectV2(number: $number) {
              views(first: 20) {
                nodes { id name filter fields(first: 20) { nodes { ... on ProjectV2Field { id name } ... on ProjectV2SingleSelectField { id name } } } }
              }
            }
          }
        }
    """, org=ORG, number=str(PROJECT))
    views = data["organization"]["projectV2"]["views"]["nodes"]

    fields_meta = proj["fields"]

    for v in views:
        name = v["name"]
        if name not in PINNED_VIEWS:
            continue
        spec = PINNED_VIEWS[name]
        vid = v["id"]
        cur_filter = v.get("filter") or ""
        want_filter = spec.get("filter", "")

        # 过滤器
        if cur_filter != want_filter:
            print(f"  ~ {name}: filter {cur_filter!r} → {want_filter!r}")
            if apply:
                gql(f'''
                    mutation {{
                      updateProjectV2View(input: {{ viewId: "{vid}", filter: "{want_filter}" }}) {{
                        projectV2View {{ id }}
                      }}
                    }}
                ''')

        # 可见列（configuration.visibleFieldIds）
        want_cols = spec.get("columns", [])
        if want_cols:
            want_ids = []
            for cn in want_cols:
                fm = fields_meta.get(cn)
                if fm:
                    want_ids.append(fm["id"])
            cur_col_ids = {f["id"] for f in (v.get("fields") or {}).get("nodes", [])}
            want_id_set = set(want_ids)
            if cur_col_ids != want_id_set:
                print(f"  ~ {name}: columns 不一致（{len(cur_col_ids)} vs {len(want_id_set)}）")
                if apply:
                    ids_json = json.dumps(want_ids)
                    gql(f'''
                        mutation {{
                          updateProjectV2View(input: {{
                            viewId: "{vid}",
                            configuration: {{ visibleFieldIds: {ids_json} }}
                          }}) {{ projectV2View {{ id }} }}
                        }}
                    ''')

    # 分组告警（写不了，只声明）
    for v in views:
        name = v["name"]
        if name in PINNED_GROUPS:
            print(f"  · {name}: 分组期望 = {PINNED_GROUPS[name]}（需 UI 确认）")

    print("  ✓ 视图配置检查完成")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正落盘（默认 dry-run）")
    ap.add_argument("--link", metavar="URL", help="即时把单条 issue/PR 挂进大盘")
    ap.add_argument("--state", default="open", help="--link 配套状态：open|closed|merged")
    ap.add_argument("--refresh-module", metavar="NAME", help="事件驱动：刷新单仓的板面字段")
    ap.add_argument("--selftest", action="store_true",
                    help="自测：强制走 API 路径取模块清单（CI 必须跑）")
    ap.add_argument("--selftest-board", action="store_true",
                    help="自测：看板读的取数失败（离线，不联网、不需要 token）")
    args = ap.parse_args()

    try:
        if args.selftest:
            rc = selftest()
            return rc if rc else selftest_gh_retry()
        if args.selftest_board:
            rc = selftest_board_read()
            return rc if rc else selftest_gh_retry()
        if args.link:
            link_item(args.link, args.state)
            print("\nOK")
            return 0
        if args.refresh_module:
            refresh_module(args.refresh_module)
            print("\nOK")
            return 0
        rc = sync_board(args.apply)
        sync_pinned_view_configs(args.apply)
        return rc
    except SyncError as e:
        print(f"\nFAIL: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # noqa: BLE001 —— 任何未预期异常也要让 workflow 红掉
        print(f"\nFAIL: 未预期异常 {type(e).__name__}: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
