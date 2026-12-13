"""
成绩变动监控服务 — 定期检测最新学期成绩是否有变化。
"""

import asyncio
import hashlib
import json
from datetime import datetime
from pathlib import Path

from src.utils.logger import get_logger

from .card_builder import (
    CourseGrade,
    SemesterGrades,
    calc_summary,
    _shorten_semester_name,
)
from .grade_service import GradeService

logger = get_logger("module.grade.monitor")

SNAPSHOT_DIR = Path(__file__).resolve().parent.parent.parent / "config" / "grade"
SNAPSHOT_FILE = SNAPSHOT_DIR / "grade_monitor.json"


def _compute_courses_hash(courses: list[CourseGrade]) -> str:
    """计算课程列表的 MD5 校验和，用于快速判断是否有变化。"""
    data = json.dumps(
        [
            {"name": c.name, "credits": c.credits, "gpa": c.gpa, "score": c.score}
            for c in courses
        ],
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.md5(data.encode()).hexdigest()


def _load_snapshot() -> dict | None:
    """加载上次的成绩快照。"""
    if not SNAPSHOT_FILE.exists():
        return None
    try:
        return json.loads(SNAPSHOT_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def _save_snapshot(
    semester_name: str,
    courses_hash: str,
    courses: list[dict],
    summary: dict,
) -> None:
    """保存成绩快照到本地缓存。"""
    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    data = {
        "semester_name": semester_name,
        "courses_hash": courses_hash,
        "courses": courses,
        "summary": summary,
        "updated_at": datetime.now().isoformat(),
    }
    SNAPSHOT_FILE.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _format_courses_for_snapshot(courses: list[CourseGrade]) -> list[dict]:
    return [
        {
            "name": c.name,
            "credits": c.credits,
            "gpa": c.gpa,
            "score": c.score,
        }
        for c in courses
    ]


def _build_change_message(
    old_courses: list[dict],
    new_courses: list[CourseGrade],
    semester_name: str,
    summary: dict,
) -> str:
    """检测变化并生成通知文本。"""
    old_map = {c["name"]: c for c in old_courses}
    new_map = {c.name: c for c in new_courses}

    old_names = set(old_map.keys())
    new_names = set(new_map.keys())

    added = new_names - old_names          # 新增课程
    removed = old_names - new_names        # 删除课程
    changed = {                             # 分数变动的课程
        name
        for name in (old_names & new_names)
        if old_map[name]["score"] != new_map[name].score
        or old_map[name]["gpa"] != new_map[name].gpa
    }

    lines = [f"📊 **{semester_name}** 成绩有更新！", ""]

    short = _shorten_semester_name(semester_name)

    if added:
        lines.append(f"🆕 **新增课程（{len(added)}门）**")
        for name in sorted(added):
            c = new_map[name]
            lines.append(f"  · {name}  {c.credits}学分  GPA {c.gpa or '-'}  {c.score}")
        lines.append("")

    if removed:
        lines.append(f"🗑️ **移除了 {len(removed)} 门课**")
        for name in sorted(removed):
            lines.append(f"  · {name}")
        lines.append("")

    if changed:
        lines.append(f"📝 **成绩变动（{len(changed)}门）**")
        for name in sorted(changed):
            old = old_map[name]
            new = new_map[name]
            lines.append(f"  · {name}: {old['score']}(GPA {old['gpa']}) → {new.score}(GPA {new.gpa})")
        lines.append("")

    # 总体统计
    lines.append(f"📈 当前 GPA：**{summary['gpa']}**")
    if summary["weighted_score"] is not None:
        lines.append(f"加权均分：**{summary['weighted_score']}**")
    if summary["arithmetic_score"] is not None:
        lines.append(f"算术均分：**{summary['arithmetic_score']}**")
    lines.append(f"总学分：**{summary['total_credits']}**")

    return "\n".join(lines)


async def check_grades_changed(auth=None) -> str | None:
    """检测最新学期成绩是否有变化。有变化返回通知文本，无变化返回 None。"""
    try:
        service = GradeService(auth=auth)

        # 获取所有学期（按学年倒序，第一个就是最新学期）
        semesters = await service.get_semesters()
        if not semesters:
            return None

        latest_sid, latest_name = semesters[0]

        # 获取最新学期成绩
        sem_grades = await service.get_grade_by_semester(latest_sid)
        if not sem_grades.courses:
            return None

        new_hash = _compute_courses_hash(sem_grades.courses)
        summary = calc_summary(sem_grades.courses)

        old_snapshot = _load_snapshot()

        # 首次运行：保存快照，不发通知
        if old_snapshot is None:
            _save_snapshot(
                latest_name,
                new_hash,
                _format_courses_for_snapshot(sem_grades.courses),
                summary,
            )
            logger.info(f"成绩监控: 已建立初始快照 ({latest_name}, {len(sem_grades.courses)}门课)")
            return None

        # 哈希相同 → 无变化
        if old_snapshot.get("courses_hash") == new_hash:
            return None

        # 有变化！生成通知
        message = _build_change_message(
            old_snapshot.get("courses", []),
            sem_grades.courses,
            latest_name,
            summary,
        )

        # 更新快照
        _save_snapshot(
            latest_name,
            new_hash,
            _format_courses_for_snapshot(sem_grades.courses),
            summary,
        )
        logger.info(f"成绩监控: 检测到成绩变化 ({latest_name})")

        return message

    except Exception as e:
        logger.error(f"成绩监控检测失败: {e}")
        return None
