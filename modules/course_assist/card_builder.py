"""选课辅助卡片构建 — 人数报告、空位通知、抽签链确认、抽签结果卡片。"""

from datetime import datetime

from .service import CourseInfo, SelectedCourse


# ── 通用辅助 ─────────────────────────────────

def _col(weight: int, text: str) -> dict:
    """快速创建 column_set 的一列。"""
    return {
        "tag": "column",
        "width": "weighted",
        "weight": weight,
        "vertical_align": "center",
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": text}},
        ],
    }


def _build_card(header_title: str, header_template: str, elements: list) -> dict:
    """构建一张标准卡片。"""
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": header_title},
            "template": header_template,
        },
        "elements": elements,
    }


# ── Feature 1: 选课人数报告卡片 ─────────────────

def build_report_card(courses: list[SelectedCourse]) -> dict:
    """构建选课人数报告卡片。"""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    total = len(courses)
    pinned_count = sum(1 for c in courses if c.pinned)
    lottery_count = total - pinned_count
    total_credits = sum(c.credits for c in courses)

    elements = [
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": (
                    f"🕐 **{now_str}**\n"
                    f"已选 **{total}** 门课（总学分 **{total_credits:.1f}**）\n"
                    f"✅ 已选中 **{pinned_count}** | "
                    f"⏳ 待抽签 **{lottery_count}**"
                ),
            },
        },
        {"tag": "hr"},
    ]

    # 表头
    elements.append({
        "tag": "column_set",
        "flex_mode": "none",
        "background_style": "grey",
        "columns": [
            _col(4, "**课程**"),
            _col(1, "**学分**"),
            _col(2, "**人数/容量**"),
            _col(1, "**状态**"),
        ],
    })

    for c in courses:
        enrolled_str = str(c.enrolled) if c.enrolled is not None else "?"
        limit_str = str(c.limit)
        if c.pinned:
            status = "✅ 已选中"
        else:
            status = "⏳ 待抽签"
        credits_str = str(c.credits) if c.credits else "-"

        elements.append({
            "tag": "column_set",
            "flex_mode": "none",
            "columns": [
                _col(4, f"{c.name}\n{c.code}"),
                _col(1, credits_str),
                _col(2, f"{enrolled_str} / {limit_str}"),
                _col(1, status),
            ],
        })

    return _build_card(
        header_title="📊 选课人数报告",
        header_template="blue",
        elements=elements,
    )


# ── Feature 2: 空位通知卡片 ─────────────────

def build_vacancy_card(course: CourseInfo) -> dict:
    """构建空位通知卡片。"""
    remaining = course.limit - course.enrolled if course.enrolled is not None else 0
    remain_str = f"还剩 **{remaining}** 个名额！" if remaining > 0 else "可能还有余位！"

    lines = [
        f"**{course.name}** ({course.code})",
        "",
    ]
    if course.enrolled is not None:
        lines.append(f"当前：**{course.enrolled}** / **{course.limit}**")
    else:
        lines.append(f"容量：**{course.limit}**")
    lines.append(remain_str)
    if course.teachers:
        lines.append(f"教师：{'、'.join(course.teachers)}")
    if course.schedule:
        lines.append(f"时间：{course.schedule}")

    elements = [
        {
            "tag": "div",
            "text": {"tag": "lark_md", "content": "\n".join(lines)},
        },
    ]

    return _build_card(
        header_title="🎯 空位提醒！",
        header_template="green",
        elements=elements,
    )


# ── Feature 3 Phase A: 抽签链确认卡片 ──────────

def build_lottery_confirm_card(
    lottery_time: str,
    courses: list[CourseInfo],
    session_id: str,
) -> dict:
    """构建抽签结果链确认卡片，包含课程详情表格 + 确认/取消按钮。"""
    total = len(courses)
    selected_count = sum(1 for c in courses if c.is_selected)
    backup_count = total - selected_count

    elements = [
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": (
                    f"🕐 **抽签时间**：{lottery_time}\n"
                    f"📋 **课程数量**：{total} 门 "
                    f"（已选等待 **{selected_count}** | 替补 **{backup_count}**）"
                ),
            },
        },
        {"tag": "hr"},
    ]

    # 表头
    elements.append({
        "tag": "column_set",
        "flex_mode": "none",
        "background_style": "grey",
        "columns": [
            _col(1, "**#**"),
            _col(2, "**代码**"),
            _col(3, "**课程名称**"),
            _col(2, "**教师**"),
            _col(3, "**时间**"),
            _col(2, "**类型**"),
        ],
    })

    for idx, course in enumerate(courses, 1):
        type_text = "✅ 已选" if course.is_selected else "🔄 替补"
        teacher_str = "、".join(course.teachers[:2]) if course.teachers else "—"
        if len(course.teachers) > 2:
            teacher_str += "…"

        elements.append({
            "tag": "column_set",
            "flex_mode": "none",
            "columns": [
                _col(1, f"**{idx}**"),
                _col(2, course.code),
                _col(3, course.name),
                _col(2, teacher_str),
                _col(3, course.schedule or "—"),
                _col(2, type_text),
            ],
        })

    elements.append({"tag": "hr"})
    elements.append({
        "tag": "div",
        "text": {
            "tag": "lark_md",
            "content": (
                "**规则**：按顺序检测抽签结果 →\n"
                "未中签时自动尝试报名下一门替补课 →\n"
                "直到有课程成功或全部失败"
            ),
        },
    })

    elements.append({"tag": "hr"})

    # 确认/取消按钮
    elements.append({
        "tag": "action",
        "actions": [
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": "✅ 确认调度"},
                "type": "primary",
                "value": {
                    "action": "lottery_confirm",
                    "session_id": session_id,
                    "confirm": "true",
                },
            },
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": "❌ 取消"},
                "type": "default",
                "value": {
                    "action": "lottery_confirm",
                    "session_id": session_id,
                    "confirm": "false",
                },
            },
        ],
    })

    return _build_card(
        header_title="🎯 抽签结果链确认",
        header_template="indigo",
        elements=elements,
    )


# ── Feature 3 Phase B: 抽签结果卡片 ──────────

def build_lottery_result_card(
    results: list[dict],
    total_failed: bool = False,
) -> dict:
    """构建抽签链处理结果卡片。"""
    elements = []

    last_success_idx = -1
    for i, r in enumerate(results):
        if r["success"]:
            last_success_idx = i

    for i, r in enumerate(results):
        step_num = i + 1
        icon = "✅" if r["success"] else "❌"
        msg = r["message"]

        elements.append({
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": f"{icon} **{step_num}.** {r['code']} {r['name']}\n　{msg}",
            },
        })

    elements.append({"tag": "hr"})

    if total_failed:
        summary = "😢 **所有课程均未成功**，请在正选中自行选择其他课程"
    elif last_success_idx >= 0:
        last = results[last_success_idx]
        summary = f"🎉 **链终止**，恭喜选上 **{last['name']}**！"
    else:
        summary = "⏳ 处理完成"

    elements.append({
        "tag": "div",
        "text": {"tag": "lark_md", "content": summary},
    })

    template = "green" if not total_failed else "red"
    return _build_card(
        header_title="🔗 抽签结果处理链",
        header_template=template,
        elements=elements,
    )


# ── 共享教学班面板组件 ──────────────────

def _lesson_panel(course_name: str, c, *, intro: str = "", ratings: list[dict] | None = None) -> dict:
    """构建单个教学班的 collapsible_panel。

    包含课程简介、评课社区评分（多条，合授+单人）、教师、时间地点、人数、选课/退课按钮。

    :param ratings: 可选，[{"label": "侯中怀、李群祥", "score": "9.7", "ratingCount": 70}, ...]
    """
    teacher_str = "、".join(c.teachers) if c.teachers else "—"
    count_str = f"{c.enrolled}/{c.limit}" if c.enrolled is not None else f"–/{c.limit}"

    detail = []
    if intro:
        detail.append({"tag": "markdown", "content": f"**📖 课程简介**\n{intro}"})

    # 评课社区评分（多条）
    if ratings:
        rating_lines = ["**🏫 评课社区评分**"]
        for r in ratings:
            score = r.get("score", "")
            count = r.get("ratingCount", 0)
            label = r.get("label", "")
            if score:
                rating_lines.append(f"  {label}：**{score} 分**（{count} 人评价）")
        if len(rating_lines) > 1:
            detail.append({"tag": "markdown", "content": "\n".join(rating_lines)})
    detail.extend([
        {"tag": "markdown", "content": f"**教师**：{teacher_str}"},
        {"tag": "markdown", "content": f"**时间地点**：{c.schedule or '—'}"},
        {"tag": "markdown", "content": f"**人数**：{count_str}"},
        {"tag": "hr"},
        {
            "tag": "action",
            "actions": [
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "📝 选这门课"},
                    "type": "primary",
                    "value": {"action": "enroll_lesson", "code": c.code, "name": course_name},
                },
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "⏪ 退这门课"},
                    "type": "danger",
                    "value": {"action": "drop_lesson", "code": c.code, "name": course_name},
                },
            ],
        },
    ])

    return {
        "tag": "collapsible_panel",
        "expanded": False,
        "header": {
            "title": {
                "tag": "plain_text",
                "content": f"{course_name}  {c.code}",
            },
        },
        "elements": detail,
    }


# ── 搜索课程结果卡片 ──────────────────

def build_search_results_card(
    keyword: str, time_filter: str, courses: list,
    intros: dict[str, str] | None = None,
    ratings: dict[str, list[dict]] | None = None,
) -> dict:
    """构建课程搜索结果卡片，每个教学班用 collapsible_panel 展示详情 + 选课/退课按钮。

    :param ratings: 可选，{教学班代码: [{"label": "侯中怀、李群祥", "score": "9.4", "ratingCount": 37}, ...]}
    """
    total = len(courses)
    filter_desc = f"时间 {time_filter} " if time_filter else ""

    elements = [
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": (
                    f"🔍 搜索关键词 {keyword} {filter_desc}\n"
                    f"共找到 **{total}** 门可选课程"
                ),
            },
        },
        {"tag": "hr"},
    ]

    if not courses:
        elements.append({
            "tag": "div",
            "text": {"tag": "lark_md", "content": "😢 未找到符合条件的课程"},
        })
        return _build_card(header_title="🔍 课程搜索", header_template="indigo", elements=elements)

    # 同名课程简介只展示一次（紧随其后的是该课程的教学班面板）
    shown_intros: set[str] = set()
    for c in courses[:40]:
        name = getattr(c, "name", getattr(c, "course_name", ""))
        intro = (intros or {}).get(name, "")
        if intro and name not in shown_intros:
            shown_intros.add(name)
            elements.append({
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": f"**📖 {name} — 课程简介**\n{intro}",
                },
            })
        code = getattr(c, "code", "")
        ratings_list = (ratings or {}).get(code) if code else None
        elements.append(_lesson_panel(name or code, c, intro="", ratings=ratings_list))

    if len(courses) > 40:
        elements.append({
            "tag": "div",
            "text": {"tag": "lark_md", "content": f"... 以及 {len(courses) - 40} 门其他课程"},
        })

    return _build_card(header_title="🔍 课程搜索结果", header_template="indigo", elements=elements)


# ── 空闲查课卡片（collapsible_panel） ─────────

def build_fit_card(
    course_groups: list[tuple[str, list]],
    desc: str,
    page: int = 1,
    total_pages: int = 1,
    intros: dict[str, str] | None = None,
    ratings: dict[str, dict] | None = None,
) -> dict:
    """构建空闲查课卡片，每门课用 collapsible_panel 折叠展示课程概览。

    展开后显示：课程简介、评课社区评分、授课教师、上课时间概况、教学班数量与容量。
    教学班过多时不会撑爆卡片，因为只展示汇总信息。

    :param ratings: 可选，{教学班代码: [{"label": "侯中怀、李群祥", "score": "9.4", "ratingCount": 37}, ...]}
    """
    total_lessons = sum(len(items) for _, items in course_groups)

    lines = [f"🕐 空闲时间：{desc}", f"共 **{total_lessons}** 个教学班，归属 **{len(course_groups)}** 门课程"]
    header_text = "📋 空闲时间推荐课程"
    page_title = f"（第 {page}/{total_pages} 页）" if total_pages > 1 else ""
    header_text += page_title

    elements = [
        {
            "tag": "div",
            "text": {"tag": "lark_md", "content": "\n".join(lines)},
        },
        {"tag": "hr"},
    ]

    for name, lessons in course_groups:
        all_teachers = []
        all_schedules = []
        total_capacity = 0
        seen_t = set()
        seen_s = set()
        for c in lessons:
            for t in c.teachers:
                if t and t not in seen_t:
                    all_teachers.append(t)
                    seen_t.add(t)
            if c.schedule and c.schedule not in seen_s:
                all_schedules.append(c.schedule)
                seen_s.add(c.schedule)
            total_capacity += c.limit

        teacher_str = "、".join(all_teachers[:5]) if all_teachers else "未知"
        if len(all_teachers) > 5:
            teacher_str += f" 等{len(all_teachers)}位"
        sched_str = "；".join(all_schedules[:3]) if all_schedules else "多种安排"
        if len(all_schedules) > 3:
            sched_str += f" 等{len(all_schedules)}种"

        panel_children = [
            {"tag": "markdown", "content": f"**授课教师**：{teacher_str}"},
            {"tag": "markdown", "content": f"**上课时间**：{sched_str}"},
            {"tag": "markdown", "content": f"**教学班**：{len(lessons)} 个 | **总容量**：{total_capacity} 人"},
        ]

        # 评课社区评分（如果有）
        rating = (ratings or {}).get(name)
        if rating and rating.get("score"):
            score = rating["score"]
            count = rating.get("ratingCount", 0)
            panel_children.insert(0, {
                "tag": "markdown",
                "content": f"**🏫 评课社区评分**：**{score} 分**（{count} 人评价）",
            })

        # 课程简介（如果有）
        intro = (intros or {}).get(name)
        if intro:
            panel_children.insert(0, {
                "tag": "markdown",
                "content": f"**课程简介**：{intro}",
            })

        elements.append({
            "tag": "collapsible_panel",
            "expanded": False,
            "header": {
                "title": {
                    "tag": "plain_text",
                    "content": f"📚 {name}（{len(lessons)} 个教学班）",
                },
            },
            "elements": panel_children + [
                {"tag": "hr"},
                {
                    "tag": "action",
                    "actions": [
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": "📋 查看教学班详情"},
                            "type": "primary",
                            "value": {
                                "action": "course_fit_quick",
                                "course_name": name,
                            },
                        },
                    ],
                },
            ],
        })

    return _build_card(
        header_title=header_text,
        header_template="indigo",
        elements=elements,
    )


def build_fit_detail_card(
    lessons: list, course_name: str, intro: str, desc: str,
    page: int = 1, total_pages: int = 1,
    ratings: dict[str, list[dict]] | None = None,
) -> dict:
    """构建某门课的教学班详情卡片（课程详情页）。

    每个教学班是一个 collapsible_panel，展开后显示详情 + 选课/退课按钮。

    :param ratings: 可选，{教学班代码: [{"label": "侯中怀、李群祥", "score": "9.4", "ratingCount": 37}, ...]}
    """
    page_str = f"（第 {page}/{total_pages} 页）" if total_pages > 1 else ""

    elements = [
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": f"📚 **{course_name}**\n🕐 空闲时间：{desc}\n📄 共 {len(lessons)} 个教学班 {page_str}",
            },
        },
        {"tag": "hr"},
    ]

    # 中文简介
    if intro:
        elements.append({
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": f"**📖 课程简介**\n{intro}",
            },
        })
        elements.append({"tag": "hr"})

    # 每个教学班一个折叠面板（简介已在顶部展示，不重复传入）
    for c in lessons:
        code = getattr(c, "code", "")
        ratings_list = (ratings or {}).get(code) if code else None
        elements.append(_lesson_panel(course_name, c, intro="", ratings=ratings_list))

    return _build_card(
        header_title=f"📖 {course_name}",
        header_template="indigo",
        elements=elements,
    )
