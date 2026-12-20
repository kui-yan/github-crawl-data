#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GitHub 非 fork 仓库全量爬取脚本（默认：最近一个月）
====================================================

功能
----
爬取 GitHub 上指定时间范围内（默认最近 30 天）创建的全部非 fork 仓库，
边爬边写入当前目录下的 CSV 文件（utf-8-sig 编码，Excel 可直接打开），不做任何清洗。

输出字段：项目名称(full_name)、使用语言(language)、star数量(stargazers_count)

重要提示（请先看数据量预估）
----------------------------
GitHub 每天新增非 fork 仓库约 30~40 万个，最近一个月约有 1000 万+ 个。
受官方 Search API 硬限制（单次查询最多返回 1000 条、每页最多 100 条、
匿名 10 次/分钟、认证 30 次/分钟），全量爬完需要连续运行多天：
    配置 token：约 4~5 天        匿名：约 12 天
脚本支持断点续爬：任何时候 Ctrl+C 或中断，重新运行同一命令即可从断点继续，
已写入的数据不会丢失、也不会重复。启动时会打印真实数据量与预计耗时，
如只想爬部分数据，可用 --days / --start / --end / --min-stars 缩小范围。

用法示例
--------
    python3 github_month_repos_crawler.py                      # 最近 30 天全量
    python3 github_month_repos_crawler.py --days 3             # 最近 3 天
    python3 github_month_repos_crawler.py --start 2026-11-20 --end 2026-12-19
    python3 github_month_repos_crawler.py --token ghp_xxxxxxxx # 提速到 30 次/分钟
    python3 github_month_repos_crawler.py --min-stars 1        # 只要 star>=1 的（可选）
    python3 github_month_repos_crawler.py --fresh              # 清除断点从头爬

运行后在当前目录生成：
    github近30天非fork仓库.csv              数据文件（--out 可自定义）
    github近30天非fork仓库.csv.state.json   断点状态文件（爬完后可留作幂等标记）

说明
----
- 时间范围的日期/时间参数均按 UTC 解释；行序整体从新到旧（按时间窗推进），
  同一时间窗内部为搜索接口默认顺序（GitHub 不支持按创建时间排序）。
- "非 fork"通过查询条件 fork:false 实现，即全部为原始仓库（不含任何 fork 仓库）；
  名称/语言/star 为仓库级元数据。
- language 为空表示 GitHub 未检测到该仓库的编程语言，属原始数据。
- "最新"以 GitHub 搜索索引为准，最近几分钟新建的仓库可能因索引延迟略有缺失。
- 仅使用 Python 标准库，Python 3.7+ 可直接运行，无需安装任何第三方包。
"""

import argparse
import csv
import datetime as dt
import io
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API_URL = "https://api.github.com/search/repositories"
PER_PAGE = 100               # 每页条数（API 上限 100）
MAX_QUERY_RESULTS = 1000     # 单次查询最多返回 1000 条（API 硬限制）
INITIAL_WINDOW_MINUTES = 15  # 顶层时间窗宽度（分钟）
MIN_WINDOW_SECONDS = 30      # 时间窗最小粒度（秒），到粒度仍超限则仅取前 1000 条
MAX_DEPTH = 24               # 时间窗二分细分最大深度

ONE_SEC = dt.timedelta(seconds=1)

# 运行期全局配置（由命令行参数初始化）
INTERVAL = 7.0       # 请求间隔（秒）
TOKEN = None         # GitHub token（可选）
STARS_FILTER = ""    # star 过滤条件（可选）

_limiter_remaining = None
_limiter_reset_at = 0.0
_last_request_ts = 0.0


# ---------------- HTTP 层：限流与重试 ----------------
def _update_rate_limit(headers):
    global _limiter_remaining, _limiter_reset_at
    try:
        if headers.get("X-RateLimit-Remaining") is not None:
            _limiter_remaining = int(headers["X-RateLimit-Remaining"])
        if headers.get("X-RateLimit-Reset"):
            _limiter_reset_at = float(headers["X-RateLimit-Reset"])
    except (TypeError, ValueError):
        pass


def _wait_if_exhausted():
    global _limiter_remaining
    if _limiter_remaining == 0 and _limiter_reset_at > time.time():
        wait = _limiter_reset_at - time.time() + 2
        print("[限流] 搜索配额耗尽，休眠 {:.0f} 秒等待重置 ...".format(wait), flush=True)
        time.sleep(wait)
        _limiter_remaining = None


def api_get_json(url, max_retry=5):
    """GET 并返回 JSON；自动处理限流(403/429)、网络抖动与服务端错误。"""
    global _last_request_ts
    last_err = None
    for attempt in range(max_retry + 1):
        _wait_if_exhausted()
        idle = INTERVAL - (time.time() - _last_request_ts)
        if idle > 0:
            time.sleep(idle)
        req = urllib.request.Request(url, headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "github-repos-monthly-crawler/1.0",
        })
        if TOKEN:
            req.add_header("Authorization", "Bearer " + TOKEN)
        try:
            _last_request_ts = time.time()
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                _update_rate_limit(resp.headers)
                return data
        except urllib.error.HTTPError as e:
            last_err = e
            _update_rate_limit(e.headers or {})
            if e.code == 422:
                raise RuntimeError(
                    "GitHub 拒绝了查询(422)，请检查时间范围/过滤参数是否合法。")
            if e.code in (403, 429):
                hdrs = e.headers or {}
                retry_after = hdrs.get("Retry-After")
                reset = hdrs.get("X-RateLimit-Reset")
                if retry_after:
                    wait = float(retry_after) + 1
                elif reset:
                    wait = max(float(reset) - time.time(), 0) + 2
                else:
                    wait = 60
                print("[限流] HTTP {}，休眠 {:.0f} 秒后重试 ...".format(e.code, wait), flush=True)
                time.sleep(wait)
            elif 500 <= e.code < 600:
                wait = 2 ** attempt
                print("[网络] HTTP {}，{} 秒后重试 ...".format(e.code, wait), flush=True)
                time.sleep(wait)
            else:
                raise
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            last_err = e
            wait = 2 ** attempt
            print("[网络] {}，{} 秒后重试 ...".format(type(e).__name__, wait), flush=True)
            time.sleep(wait)
    raise RuntimeError("请求多次失败：{}".format(url))


# ---------------- 查询构造 ----------------
def fmt_utc(t):
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_state_time(s):
    return dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)


def base_query():
    q = "fork:false"
    if STARS_FILTER:
        q += " " + STARS_FILTER
    return q


def fetch_page(query, page):
    params = {"q": query, "per_page": PER_PAGE, "page": page}
    data = api_get_json(API_URL + "?" + urllib.parse.urlencode(params))
    return (int(data.get("total_count", 0) or 0),
            bool(data.get("incomplete_results")),
            data.get("items") or [])


def fetch_total(query):
    params = {"q": query, "per_page": 1}
    data = api_get_json(API_URL + "?" + urllib.parse.urlencode(params))
    return int(data.get("total_count", 0) or 0)


def estimate_requests(remain_rows):
    """估算剩余请求次数：翻页请求 + 时间窗二分探测请求（约每 1000 条 2 次首查）。"""
    pages = remain_rows / float(PER_PAGE) * 1.15   # 15% 余量
    probes = remain_rows / 500.0                   # 二分探测首查
    return int(pages + probes) + 1


# ---------------- 采集层 ----------------
def collect_window(q_lo, hi, depth=0):
    """完整采集一个时间窗内的全部命中仓库，返回行缓冲（列表的列表）。

    q_lo : 查询下界（datetime）。调用方已处理好边界语义：
           非末窗、细分后的较新半段使用 mid+1s（不含边界秒），
           末窗、较旧半段包含边界秒——保证相邻窗口不重不漏。
    hi   : 查询上界（datetime，包含）。
    """
    query = "created:{}..{} {}".format(fmt_utc(q_lo), fmt_utc(hi), base_query())
    total, incomplete, items = fetch_page(query, 1)
    print("[窗口] {} ~ {}  命中 {} 条（深度 {}）".format(
        fmt_utc(q_lo), fmt_utc(hi), total, depth), flush=True)

    span = hi - q_lo
    if total > MAX_QUERY_RESULTS or (incomplete and span > dt.timedelta(seconds=MIN_WINDOW_SECONDS)):
        if span <= dt.timedelta(seconds=MIN_WINDOW_SECONDS) or depth >= MAX_DEPTH:
            print("[警告] 窗口已达最小粒度仍命中 {} 条，仅取前 {} 条，可能漏少量数据。".format(
                total, MAX_QUERY_RESULTS), flush=True)
        else:
            mid = q_lo + span / 2
            rows = collect_window(mid + ONE_SEC, hi, depth + 1)  # 较新半段（不含 mid 秒）
            rows += collect_window(q_lo, mid, depth + 1)         # 较旧半段（含 mid 秒）
            return rows

    rows = []
    pages = (min(total, MAX_QUERY_RESULTS) + PER_PAGE - 1) // PER_PAGE
    for page in range(1, pages + 1):
        page_items = items if page == 1 else fetch_page(query, page)[2]
        for it in page_items:
            rows.append([
                (it.get("full_name") or "").strip(),
                it.get("language") or "",
                int(it.get("stargazers_count") or 0),
            ])
    return rows


# ---------------- CSV 与断点 ----------------
def rows_to_csv_bytes(rows):
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    for r in rows:
        writer.writerow(r)
    return buf.getvalue().encode("utf-8")


def load_state(path):
    try:
        with io.open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def save_state(path, state):
    tmp = path + ".tmp"
    with io.open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def init_csv(out_path):
    with io.open(out_path, "wb") as f:
        f.write("\ufeff".encode("utf-8"))  # BOM，便于 Excel 识别 UTF-8
        f.write(rows_to_csv_bytes([["项目名称", "使用语言", "star数量"]]))
        f.flush()
        os.fsync(f.fileno())


# ---------------- 入口 ----------------
def parse_time_arg(s):
    s = s.strip()
    if s.endswith("Z"):  # 兼容 ISO 8601 的 Z 后缀（按 UTC）
        s = s[:-1]
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(s, fmt).replace(tzinfo=dt.timezone.utc)
        except ValueError:
            pass
    raise argparse.ArgumentTypeError(
        "时间格式应为 YYYY-MM-DD 或 YYYY-MM-DDTHH:MM:SS（按 UTC 解释）：{}".format(s))


def main():
    global INTERVAL, TOKEN, STARS_FILTER

    ap = argparse.ArgumentParser(
        description="爬取 GitHub 最近 N 天（默认 30，即最近一个月）创建的全部非 fork 仓库，"
                    "在当前目录生成 CSV。支持断点续爬。")
    ap.add_argument("--days", type=int, default=30,
                    help="时间范围：最近多少天（默认 30 = 最近一个月）")
    ap.add_argument("--start", type=parse_time_arg, default=None,
                    help="起始时间（UTC，含边界），如 2026-11-20 或 2026-11-20T08:00:00")
    ap.add_argument("--end", type=parse_time_arg, default=None,
                    help="结束时间（UTC，含边界），默认为脚本运行时刻")
    ap.add_argument("--out", default=None,
                    help="输出 CSV 路径（默认：当前目录下 github近30天非fork仓库.csv）")
    ap.add_argument("--token", default=None,
                    help="GitHub Personal Access Token（无需任何权限；也可用环境变量 GITHUB_TOKEN），"
                         "搜索限额由 10 次/分钟提升到 30 次/分钟")
    ap.add_argument("--interval", type=float, default=None,
                    help="请求间隔秒数（默认：有 token 2.5，匿名 7）")
    ap.add_argument("--min-stars", dest="min_stars", type=int, default=0,
                    help="只采集 star 数不低于该值的仓库（默认 0 = 不过滤）")
    ap.add_argument("--fresh", action="store_true",
                    help="清除断点，从头重新爬取（覆盖已有 CSV）")
    args = ap.parse_args()

    TOKEN = (args.token or os.environ.get("GITHUB_TOKEN")
             or os.environ.get("GH_TOKEN") or "").strip() or None
    INTERVAL = max(args.interval if args.interval else (2.5 if TOKEN else 7.0), 1.0)
    if args.min_stars > 0:
        STARS_FILTER = "stars:>={}".format(args.min_stars)

    end_dt = args.end or dt.datetime.now(dt.timezone.utc)
    start_dt = args.start or (end_dt - dt.timedelta(days=args.days))
    if start_dt >= end_dt:
        ap.error("--start 必须早于 --end")

    out_path = args.out or "github近{}天非fork仓库.csv".format(args.days)
    state_path = out_path + ".state.json"

    print("=" * 64)
    print("GitHub 非 fork 仓库爬取（范围按 UTC 计）")
    print("  时间范围 : {} ~ {}".format(fmt_utc(start_dt), fmt_utc(end_dt)))
    print("  过滤条件 : {}".format(base_query()))
    print("  输出文件 : {}".format(os.path.abspath(out_path)))
    print("  请求节奏 : 每 {:.1f} 秒 1 次（约 {:.1f} 次/分钟）".format(INTERVAL, 60.0 / INTERVAL))
    print("=" * 64)

    # ---- 断点处理 ----
    state = load_state(state_path)
    rows_done = 0
    cursor_hi = end_dt  # 下一个待爬窗口的包含上界
    resuming = False
    if state and not args.fresh:
        if (state.get("start") != fmt_utc(start_dt)
                or state.get("end") != fmt_utc(end_dt)
                or state.get("query") != base_query()):
            print("[退出] 发现属于另一次运行的断点（时间范围或过滤条件不同）：{}".format(state_path))
            print("       如需重新开始请加 --fresh；如需继续原任务请使用原参数运行。")
            sys.exit(1)
        if not os.path.exists(out_path):
            print("[警告] 断点存在但 CSV 文件丢失，按全新开始处理。")
        else:
            rows_done = int(state.get("rows", 0) or 0)
            cursor_hi = parse_state_time(state["next_hi"])
            offset = int(state.get("offset", 0) or 0)
            with io.open(out_path, "rb+") as f:
                size = f.seek(0, os.SEEK_END)
                if size > offset:  # 上次中断时有未登记的写入，回滚
                    f.truncate(offset)
                    print("[续爬] 回滚 {} 字节未完成数据。".format(size - offset))
            resuming = True
            print("[续爬] 已有 {} 行，从 {} 继续爬取。".format(rows_done, fmt_utc(cursor_hi)))
    if args.fresh and state:
        print("[fresh] 清除旧断点。")
    if not resuming:
        init_csv(out_path)
        try:
            os.remove(state_path)
        except OSError:
            pass
        print("[开始] CSV 已初始化，从头爬取。")

    # ---- 体量预估 ----
    est_total = None
    try:
        est_total = fetch_total("created:{}..{} {}".format(
            fmt_utc(start_dt), fmt_utc(end_dt), base_query()))
    except RuntimeError as e:
        print("[警告] 体量预估失败：{}".format(e))
    if est_total is not None:
        remain_total = max(est_total - rows_done, 0)
        est_req = estimate_requests(remain_total)
        est_hours = est_req * INTERVAL / 3600.0
        print("[预估] 范围内共 {:,} 个非 fork 仓库，已写入 {:,} 行；".format(est_total, rows_done))
        print("       剩余约 {:,} 条，预计还需 {:,} 次请求、连续运行约 {:.1f} 小时。".format(
            remain_total, est_req, est_hours))
        if remain_total > 100000:
            print("[提示] 数据量很大：可随时 Ctrl+C 中断，重新运行同一命令即从断点继续；")
            print("       也可用 --days / --start / --end / --min-stars 缩小范围。")

    # ---- 主循环：从新到旧逐窗口采集 ----
    t0 = time.time()
    done_windows = 0
    try:
        while cursor_hi > start_dt:
            win_lo = cursor_hi - dt.timedelta(minutes=INITIAL_WINDOW_MINUTES)
            is_final = win_lo <= start_dt
            lo_bound = start_dt if is_final else win_lo
            q_lo = lo_bound if is_final else lo_bound + ONE_SEC

            rows = collect_window(q_lo, cursor_hi)

            with io.open(out_path, "ab") as f:
                f.write(rows_to_csv_bytes(rows))
                f.flush()
                os.fsync(f.fileno())
                offset = f.tell()
            rows_done += len(rows)
            done_windows += 1
            save_state(state_path, {
                "start": fmt_utc(start_dt),
                "end": fmt_utc(end_dt),
                "query": base_query(),
                "next_hi": fmt_utc(lo_bound),
                "offset": offset,
                "rows": rows_done,
                "windows": done_windows,
                "updated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            })

            elapsed_min = (time.time() - t0) / 60.0
            if est_total:
                remain = max(est_total - rows_done, 0)
                eta_hours = estimate_requests(remain) * INTERVAL / 3600.0
                print("[进度] 累计 {:,} 行 | 本次窗口 {} 行 | 用时 {:.0f} 分 | 预计剩余 {:.1f} 小时".format(
                    rows_done, len(rows), elapsed_min, eta_hours), flush=True)
            else:
                print("[进度] 累计 {:,} 行 | 本次窗口 {} 行 | 用时 {:.0f} 分".format(
                    rows_done, len(rows), elapsed_min), flush=True)

            if is_final:
                break
            cursor_hi = lo_bound
    except KeyboardInterrupt:
        print("\n[中断] 断点已保存（每完成一个窗口即落盘）。重新运行同一命令即可继续。")
        sys.exit(130)

    print("-" * 64)
    print("[完成] 范围 {} ~ {} 共写入 {:,} 行 -> {}".format(
        fmt_utc(start_dt), fmt_utc(end_dt), rows_done, os.path.abspath(out_path)))
    if est_total is not None and rows_done < est_total:
        print("[注意] 实写入 ({:,}) 少于预估 ({:,})，多为窗口粒度边缘的少量缺失，".format(rows_done, est_total))
        print("       或曾出现\"最小粒度仍超限\"警告导致个别窗口只取了前 1000 条。")


if __name__ == "__main__":
    main()
# 注：部分内容可能由AI生成
