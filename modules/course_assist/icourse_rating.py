"""
评课社区 (icourse.club) 评分抓取器

从 USTC 评课社区抓取课程评分数据，供选课辅助模块使用。

核心流程:
  1. 课程名+教师 → 搜索 icourse.club → 匹配到课程 ID
  2. 课程 ID → 访问课程页 → 解析 meta description 获取评分

注意:
  - icourse.club 有 Cloudflare 防护，请求间隔建议 1.5 秒以上
  - 搜索 token 一次性使用
  - 使用标准库 urllib 实现，无第三方依赖

用法（同步 CLI）:
  python icourse_rating.py --course "常微分方程" --teacher "赵立丰"
  python icourse_rating.py --icourse-id 13776
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, asdict
from typing import Optional


# ── 数据模型 ──────────────────────────────────────────────

@dataclass
class CourseRating:
    """一条课程评分记录"""
    icourse_id: str
    score: Optional[str]          # "9.4" 或 None（无评分）
    rating_count: Optional[int]   # 评价人数，如 37
    url: str                      # icourse.club 课程页链接
    course_name: str = ""         # icourse 上的课程名（含教师）
    source: str = ""              # 匹配来源: "search" / "direct" / "search+detail"


# ── HTTP 工具 ─────────────────────────────────────────────

_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

_REQUEST_DELAY = 1.5  # 秒，请求间隔，避免触发 Cloudflare


def _fetch(url: str, headers: dict | None = None, data: bytes | None = None) -> str:
    """发起 HTTP 请求，返回响应文本。"""
    h = dict(_DEFAULT_HEADERS)
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h, data=data)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code} for {url}") from e


# ── icourse.club 接口 ────────────────────────────────────

def get_search_token() -> str:
    """
    POST /api/search/token → 获取一次性搜索令牌

    返回: token 字符串
    """
    resp = _fetch(
        "https://www.icourse.club/api/search/token",
        headers={"Content-Type": "application/json", "Referer": "https://www.icourse.club/"},
        data=b"",
    )
    data = json.loads(resp)
    if not data.get("ok"):
        raise RuntimeError(f"Failed to get search token: {data}")
    return data["token"]


def search_courses(query: str, token: str) -> list[dict]:
    """
    GET /search/?q={query}&token={token} → 搜索课程

    返回: [{"icourse_id": "13776", "name": "羽毛球（杨旭东）", "score": "9.4", "rating_count": 37}, ...]
    """
    encoded_q = urllib.parse.quote(query)
    url = f"https://www.icourse.club/search/?q={encoded_q}&token={urllib.parse.quote(token)}"
    html = _fetch(url, headers={"Referer": "https://www.icourse.club/"})

    results = []
    blocks = re.split(r'<div class="row">', html)
    for block in blocks[1:]:
        id_m = re.search(r'href="/course/(\d+)/?"', block)
        name_m = re.search(r'href="/course/\d+/?"[^>]*>([^<]+)</a>', block)
        if not id_m:
            continue

        icourse_id = id_m.group(1)
        name = name_m.group(1).strip() if name_m else ""

        # 评分: 在纯文本中匹配 "9.4 (37 人评价)"
        text = re.sub(r"<[^>]+>", " ", block)
        text = re.sub(r"\s+", " ", text).strip()
        score_m = re.search(r"(\d+\.\d+)\s*\((\d+)\s*人评价\)", text)

        score = score_m.group(1) if score_m else None
        rating_count = int(score_m.group(2)) if score_m else None

        results.append({
            "icourse_id": icourse_id,
            "name": name,
            "score": score,
            "rating_count": rating_count,
        })

    return results


def get_course_rating(icourse_id: str) -> CourseRating:
    """
    GET /course/{id}/ → 从课程详情页解析评分

    通过 meta description 标签获取 "9.4 分，37 人评价" 格式的评分数据。
    """
    url = f"https://www.icourse.club/course/{icourse_id}/"
    html = _fetch(url, headers={"Referer": "https://www.icourse.club/"})

    meta_m = re.search(r'<meta\s+name="description"[^>]*content="([^"]+)"', html)
    score = None
    rating_count = None

    if meta_m:
        desc = meta_m.group(1)
        score_m = re.search(r"(\d+\.?\d*)\s*分", desc)
        count_m = re.search(r"(\d+)\s*人评价", desc)
        if score_m:
            score = score_m.group(1)
        if count_m:
            rating_count = int(count_m.group(1))

    # 课程名（页面标题）
    name_m = re.search(r"<title>([^<]+)</title>", html)
    name = name_m.group(1).strip() if name_m else ""

    return CourseRating(
        icourse_id=icourse_id,
        score=score,
        rating_count=rating_count,
        url=url,
        course_name=name,
        source="direct",
    )


# ── 课程匹配 ──────────────────────────────────────────────

def find_best_match(
    course_name: str,
    teacher: str,
    search_results: list[dict],
) -> Optional[dict]:
    """
    从搜索结果中找到最佳匹配的课程。

    匹配策略:
      1. 课程名包含教师名 → 优先匹配
      2. 无教师名的通用课程页 → 次优
      3. 第一个有评分的结果 → 兜底
    """
    if not search_results:
        return None

    # 策略1: 名称中包含教师名
    if teacher:
        for r in search_results:
            if teacher in r["name"]:
                return r

    # 策略2: 名称只包含课程名（无教师后缀的通用页）
    for r in search_results:
        if "(" not in r["name"] and "（" not in r["name"]:
            if course_name in r["name"]:
                return r

    # 策略3: 第一个有评分的
    for r in search_results:
        if r["score"] is not None:
            return r

    # 兜底: 第一个结果
    return search_results[0]


def fetch_rating_for_course(
    course_name: str,
    teacher: str = "",
    delay: float = _REQUEST_DELAY,
) -> Optional[CourseRating]:
    """
    完整流程: 课程名+教师 → 搜索 → 匹配 → 获取评分

    参数:
      course_name: 教务系统课程名, e.g. "常微分方程"
      teacher: 教师名, e.g. "赵立丰"
      delay: 请求间隔秒数

    返回: CourseRating 或 None（未找到）
    """
    # 1. 获取搜索 token
    token = get_search_token()
    time.sleep(delay)

    # 2. 搜索（带教师名提高精度）
    query = f"{course_name} {teacher}".strip() if teacher else course_name
    results = search_courses(query, token)
    if not results:
        return None

    time.sleep(delay)

    # 3. 匹配
    match = find_best_match(course_name, teacher, results)
    if not match:
        return None

    # 4. 如果搜索结果已有评分，直接用；否则访问课程页获取
    if match["score"] is not None:
        return CourseRating(
            icourse_id=match["icourse_id"],
            score=match["score"],
            rating_count=match["rating_count"],
            url=f"https://www.icourse.club/course/{match['icourse_id']}/",
            course_name=match["name"],
            source="search",
        )

    # 搜索结果无评分，访问课程详情页
    rating = get_course_rating(match["icourse_id"])
    rating.course_name = match["name"]
    rating.source = "search+detail"
    return rating


# ── 本地持久化缓存（JSON 文件） ────────────────────────

import os
import time as time_module

_CACHE_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "config",
    "course_assist",
    "icourse_ratings_cache.json",
)
"""缓存文件路径: USTC_bot/config/course_assist/icourse_ratings_cache.json"""

_CACHE_TTL = 2592000  # 30 天（秒）
"""缓存有效期，30 天内的缓存直接复用，过期重新请求。"""


def _load_cache() -> dict:
    """从本地 JSON 文件加载缓存。"""
    try:
        with open(_CACHE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_cache(cache: dict) -> None:
    """将缓存写入本地 JSON 文件。"""
    try:
        os.makedirs(os.path.dirname(_CACHE_FILE), exist_ok=True)
        with open(_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f, indent=2, ensure_ascii=False)
    except OSError as e:
        # 写入失败不影响主流程（静默忽略）
        pass


def _cache_entry_from_rating(cache_key: str, rating: Optional[CourseRating]) -> dict:
    """将 CourseRating 转为缓存条目（含时间戳）。"""
    entry = {
        "fetched_at": int(time_module.time()),
        "cache_key": cache_key,
    }
    if rating is not None:
        entry.update({
            "icourse_id": rating.icourse_id,
            "score": rating.score,
            "rating_count": rating.rating_count,
            "url": rating.url,
            "course_name": rating.course_name,
            "source": rating.source,
        })
    else:
        # 记录"未找到"状态，避免反复请求不存在的课程
        entry.update({
            "icourse_id": "",
            "score": None,
            "rating_count": None,
            "url": "",
            "course_name": "",
            "source": "not_found",
        })
    return entry


def _rating_from_cache_entry(entry: dict) -> Optional[CourseRating]:
    """将缓存条目转回 CourseRating。"""
    if entry.get("source") == "not_found" or not entry.get("icourse_id"):
        return None
    return CourseRating(
        icourse_id=entry["icourse_id"],
        score=entry.get("score"),
        rating_count=entry.get("rating_count"),
        url=entry.get("url", ""),
        course_name=entry.get("course_name", ""),
        source=entry.get("source", "cache"),
    )


# ── 异步包装（供 course_assist 模块使用） ────────────────

async def fetch_async(
    course_name: str,
    teacher: str = "",
    delay: float = _REQUEST_DELAY,
    use_cache: bool = True,
) -> Optional[CourseRating]:
    """
    fetch_rating_for_course 的异步版本，使用线程池运行同步代码。

    缓存策略：
      - 本地 JSON 文件持久化（config/icourse_ratings_cache.json）
      - 1 天内的缓存直接复用，过期重新请求
      - "未找到"的课程也会缓存（标记为 not_found），避免反复请求
    """
    cache_key = f"{course_name}|{teacher}"

    if use_cache:
        cache = _load_cache()
        entry = cache.get(cache_key)
        if entry is not None:
            fetched_at = entry.get("fetched_at", 0)
            age = int(time_module.time()) - fetched_at
            if age < _CACHE_TTL:
                return _rating_from_cache_entry(entry)
            # 过期了，继续往下重新请求

    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(
        None, fetch_rating_for_course, course_name, teacher, delay,
    )

    if use_cache:
        cache = _load_cache()
        cache[cache_key] = _cache_entry_from_rating(cache_key, result)
        _save_cache(cache)

    return result


def clear_rating_cache() -> None:
    """清空评分缓存（JSON 文件 + 内存）。"""
    _save_cache({})


# ── CLI ──────────────────────────────────────────────────

def main():
    import argparse
    import sys
    parser = argparse.ArgumentParser(
        description="从 icourse.club 抓取 USTC 课程评分"
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--icourse-id", help="直接用 icourse.club 课程 ID 查询")
    group.add_argument("--course", help="课程名 (配合 --teacher 使用)")
    parser.add_argument("--teacher", default="", help="教师名（提高匹配精度）")
    parser.add_argument("--json", action="store_true", help="输出 JSON 格式")

    args = parser.parse_args()

    if args.icourse_id:
        rating = get_course_rating(args.icourse_id)
    else:
        rating = fetch_rating_for_course(args.course, args.teacher)

    if rating is None:
        print("未找到匹配的课程", file=sys.stderr)
        sys.exit(1)

    if args.json:
        print(json.dumps(asdict(rating), ensure_ascii=False, indent=2))
    else:
        print(f"课程: {rating.course_name}")
        print(f"评分: {rating.score} 分 ({rating.rating_count} 人评价)" if rating.score else "评分: 暂无")
        print(f"链接: {rating.url}")
        print(f"来源: {rating.source}")


if __name__ == "__main__":
    main()
