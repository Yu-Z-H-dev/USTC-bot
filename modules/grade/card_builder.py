"""
成绩卡片构建器 — 学期选择卡片 + column_set 表格成绩卡片。
"""

from dataclasses import dataclass


@dataclass
class CourseGrade:
    """单门课程的成绩数据。"""
    name: str       # 课程名（含代码）
    credits: float  # 学分
    gpa: float | None  # 绩点
    score: str      # 成绩（数字、字母等级、"通过"等）


@dataclass
class SemesterGrades:
    """一个学期的成绩数据。"""
    semester_name: str
    semester_id: int
    courses: list[CourseGrade]


# ──────────────────────────────────────
# 通用工具函数
# ──────────────────────────────────────

_GRADE_SCORE_MAP = {
    "A+": 98, "A": 93, "A-": 88,
    "B+": 84, "B": 80, "B-": 77,
    "C+": 74, "C": 70, "C-": 67,
    "D+": 65, "D": 63, "D-": 61,
    "F": 0,
}


def calc_summary(courses: list[CourseGrade]) -> dict:
    """计算统计摘要：GPA、加权平均分、算术平均分、总学分、总课程数。"""
    total_courses = len(courses)
    total_credits = sum(c.credits for c in courses)
    total_gpa = 0.0
    total_gpa_credits = 0.0
    total_score = 0.0
    total_score_weight = 0.0
    total_score_arithmetic = 0.0
    total_score_count = 0

    for c in courses:
        if c.gpa is not None:
            total_gpa += c.gpa * c.credits
            total_gpa_credits += c.credits

        score_str = str(c.score).strip()
        score_val = None
        if score_str.replace(".", "").replace("-", "").isdigit():
            score_val = float(score_str)
        elif score_str in _GRADE_SCORE_MAP:
            score_val = _GRADE_SCORE_MAP[score_str]

        if score_val is not None:
            total_score += score_val * c.credits
            total_score_weight += c.credits
            total_score_arithmetic += score_val
            total_score_count += 1

    avg_gpa = round(total_gpa / total_gpa_credits, 2) if total_gpa_credits else None
    weighted_score = round(total_score / total_score_weight, 1) if total_score_weight else None
    arithmetic_score = round(total_score_arithmetic / total_score_count, 1) if total_score_count else None

    return {
        "total_courses": total_courses,
        "total_credits": total_credits,
        "gpa": avg_gpa,
        "weighted_score": weighted_score,
        "arithmetic_score": arithmetic_score,
    }


def format_score(score: str) -> str:
    s = str(score).strip()
    if s == "通过":
        return "✅ 通过"
    return s


def format_gpa(gpa: float | None) -> str:
    if gpa is None:
        return "-"
    return f"{gpa:.1f}" if gpa == int(gpa) else str(gpa)


# ──────────────────────────────────────
# 学期选择卡片
# ──────────────────────────────────────

def build_semester_selection_card(
    semesters: list[tuple[int, str]],
    session_id: str = "",
) -> dict:
    """构建学期选择卡片，每个学期一个按钮 + 全体学年按钮。"""
    # 统计信息
    total_count = len(semesters)

    elements = [
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": f"共查询到 **{total_count}** 个学期，请选择要查看的学期：",
            },
        },
        {"tag": "hr"},
    ]

    # 每个学期一个按钮
    button_rows = []
    for sem_id, sem_name in semesters:
        # 缩短学期名显示：提取年份+季节
        short_name = _shorten_semester_name(sem_name)
        button_rows.append({
            "tag": "button",
            "text": {"tag": "plain_text", "content": short_name},
            "type": "primary",
            "value": {
                "action": "grade_select",
                "session_id": session_id,
                "semester_id": str(sem_id),
                "semester_name": sem_name,
                "mode": "single",
            },
        })

    # 按每行2-3个按钮排列
    chunk_size = 2
    for i in range(0, len(button_rows), chunk_size):
        chunk = button_rows[i:i + chunk_size]
        elements.append({
            "tag": "action",
            "actions": chunk,
        })

    # 分隔线 + 全体学年按钮
    elements.append({"tag": "hr"})
    elements.append({
        "tag": "action",
        "actions": [
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": "📊 全体学年"},
                "type": "default",
                "value": {
                    "action": "grade_select",
                    "session_id": session_id,
                    "semester_id": "all",
                    "mode": "all",
                },
            },
        ],
    })

    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": "📊 成绩查询"},
            "template": "blue",
        },
        "elements": elements,
    }


def _shorten_semester_name(name: str) -> str:
    """将 '2024-2025学年秋季学期' 缩短为 '2024秋'。"""
    import re
    m = re.match(r"(\d{4})-\d{4}学年(.)季学期", name)
    if m:
        return f"{m.group(1)}{m.group(2)}"
    return name


# ──────────────────────────────────────
# 成绩展示卡片 — column_set 表格布局
# ──────────────────────────────────────

def build_grade_cards(semesters_data: list[SemesterGrades]) -> list[dict]:
    """构建成绩展示卡片列表（每个学期一张卡片）。"""
    return [_build_semester_card(sd) for sd in semesters_data]


def _build_semester_card(sem: SemesterGrades) -> dict:
    """为单个学期构建一张 column_set 表格卡片。"""
    summary = calc_summary(sem.courses)

    # 统计摘要行（只显示 GPA、均分、总学分）
    summary_parts = []
    if summary["gpa"] is not None:
        summary_parts.append(f"📈 GPA：**{summary['gpa']}**")
    if summary["weighted_score"] is not None:
        summary_parts.append(f"加权均分：**{summary['weighted_score']}**")
    if summary["arithmetic_score"] is not None:
        summary_parts.append(f"算术均分：**{summary['arithmetic_score']}**")
    summary_parts.append(f"总学分 **{summary['total_credits']}**")

    elements = [
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": "　　".join(summary_parts),
            },
        },
        {"tag": "hr"},
    ]

    # 表头行
    elements.append({
        "tag": "column_set",
        "flex_mode": "none",
        "background_style": "grey",
        "columns": [
            _col(4, "**课程**"),
            _col(1, "**学分**"),
            _col(1, "**绩点**"),
            _col(1, "**成绩**"),
        ],
    })

    # 每门课一行
    for c in sem.courses:
        elements.append({
            "tag": "column_set",
            "flex_mode": "none",
            "columns": [
                _col(4, c.name),
                _col(1, str(c.credits)),
                _col(1, format_gpa(c.gpa)),
                _col(1, format_score(c.score)),
            ],
        })

    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": f"📊 {_shorten_semester_name(sem.semester_name)}"},
            "template": "blue",
        },
        "elements": elements,
    }


def build_all_semesters_card(semesters_data: list[SemesterGrades]) -> list[dict]:
    """构建全体学年成绩卡片：
    第一张：总体统计卡片（总GPA、均分、总学分）
    后续：每个学期一张成绩卡片。"""
    if not semesters_data:
        return []

    # 汇总所有学期的课程
    all_courses = [c for sem in semesters_data for c in sem.courses]
    summary = calc_summary(all_courses)

    # 第一张：总体统计卡片
    overall_card = _build_overall_card(summary)
    cards = [overall_card]

    # 后续：各学期卡片
    cards.extend(build_grade_cards(semesters_data))
    return cards


def _build_overall_card(summary: dict) -> dict:
    """构建总体统计摘要卡片。"""
    lines = []
    if summary["gpa"] is not None:
        lines.append(f"📈 **GPA**：{summary['gpa']}")
    if summary["arithmetic_score"] is not None:
        lines.append(f"📐 **算术均分**：{summary['arithmetic_score']}")
    if summary["weighted_score"] is not None:
        lines.append(f"⚖️ **加权均分**：{summary['weighted_score']}")
    lines.append(f"📊 **总学分**：{summary['total_credits']}")
    lines.append(f"📚 **总课程**：{summary['total_courses']} 门")

    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": "📊 全体学年成绩总览"},
            "template": "indigo",
        },
        "elements": [
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": "\n".join(lines),
                },
            },
        ],
    }


def _col(weight: int, text: str) -> dict:
    """快速创建一列。"""
    return {
        "tag": "column",
        "width": "weighted",
        "weight": weight,
        "vertical_align": "center",
        "elements": [
            {
                "tag": "div",
                "text": {"tag": "lark_md", "content": text},
            }
        ],
    }
