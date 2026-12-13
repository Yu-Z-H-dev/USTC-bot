"""第二课堂筛选模式 —— 把配置里的 mode 翻译成一组能力开关。

为什么单独一层：`mode` 需要同时影响扫描推送、/sc_valid、待审补推、报名前
课表确认等多个入口。若每个入口各自判断 "是不是 overlap"，新增一个入口就会
漏掉模式判断；因此本模块是**唯一**读取 `secondclass.mode` 的地方，其余代码
只消费 :class:`FilterPolicy`。

两种模式只在「软筛选」上不同：
- normal  : AI 判定 + 感兴趣/不感兴趣 + 态度隐藏 + 课表时段，全部启用
- overlap : 只按平台规则推送；仅保留已报名去重，时间重叠只打【重】不剔除

「与已报名活动时间重叠不可报名」是**报名硬规则**，不属于筛选，两种模式都
保持拦截（`overlap_block` 恒为 True，且不开放配置覆盖）。
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from src.utils.logger import get_logger

logger = get_logger("module.secondclass.policy")

NORMAL = "normal"
OVERLAP = "overlap"
VALID_MODES = (NORMAL, OVERLAP)

# 允许通过 config 的 `secondclass.filters` 单项覆盖的能力。
# 注意：overlap_block 不在其中 —— 重叠不可报名是硬规则，不允许被配置关掉。
CAPABILITIES = ("ai", "interest", "ignore", "attitude", "time", "enrolled")


@dataclass(frozen=True)
class FilterPolicy:
    """一次运行内不可变的筛选策略。"""

    mode: str
    ai: bool          # AI 判定（对 push 与 /sc_valid 同时生效）
    interest: bool    # 感兴趣白名单恢复
    ignore: bool      # 不感兴趣库（/sc_ignore）剔除
    attitude: bool    # 「别推了」在列表/推送中隐藏
    time: bool        # 课表没空时段剔除 + 报名前课表确认
    enrolled: bool    # 已报名去重（两种模式都开：重复项没有再推的意义）
    # 与已报名活动时间重叠 → 报名硬拦截；两种模式恒为 True。
    overlap_block: bool = True

    @property
    def soft(self) -> bool:
        """是否启用了任一软筛选。

        /sc_interested 只在软筛选存在时才有对象可恢复；全关时应直接说明，
        而不是假装恢复成功。
        """
        return any(
            (self.ai, self.interest, self.ignore, self.attitude, self.time)
        )

    @property
    def only_overlap(self) -> bool:
        """是否为「只标重叠」模式。"""
        return self.mode == OVERLAP


_PRESETS: dict[str, FilterPolicy] = {
    NORMAL: FilterPolicy(
        mode=NORMAL,
        ai=True,
        interest=True,
        ignore=True,
        attitude=True,
        time=True,
        enrolled=True,
    ),
    OVERLAP: FilterPolicy(
        mode=OVERLAP,
        ai=False,
        interest=False,
        ignore=False,
        attitude=False,
        time=False,
        enrolled=True,
    ),
}


def _to_bool(value) -> bool:
    """YAML 里写成字符串（"false"/"off"）时也按布尔语义解释。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "y", "t")
    return bool(value)


def policy_from(mode: str | None, overrides: dict | None = None) -> FilterPolicy:
    """按 mode 预设构造策略，再叠加单项覆盖。

    :param mode: normal / overlap；无法识别时回退 normal 并告警
    :param overrides: config 的 `secondclass.filters` 段，未知键忽略
    """
    key = str(mode or NORMAL).strip().lower()
    if key not in _PRESETS:
        logger.warning(f"secondclass.mode={mode!r} 无法识别，回退 {NORMAL}")
        key = NORMAL

    preset = _PRESETS[key]
    if not isinstance(overrides, dict) or not overrides:
        return preset

    values: dict[str, bool] = {}
    for cap in CAPABILITIES:
        if cap in overrides and overrides[cap] is not None:
            values[cap] = _to_bool(overrides[cap])

    unknown = set(overrides) - set(CAPABILITIES)
    if unknown:
        logger.warning(
            f"secondclass.filters 含未知项 {sorted(unknown)}，已忽略；"
            f"可用项：{', '.join(CAPABILITIES)}"
        )
    return replace(preset, **values) if values else preset


def current_policy() -> FilterPolicy:
    """读取全局配置得到当前策略。

    配置未初始化时（单测直接 import 模块、或 settings 尚未 init）返回 normal，
    保证筛选行为与历史一致，而不是抛异常让整个扫描停摆。
    """
    try:
        from src.config.settings import get_settings

        cfg = get_settings().secondclass
    except Exception:  # noqa: BLE001
        return _PRESETS[NORMAL]
    return policy_from(
        getattr(cfg, "mode", NORMAL),
        getattr(cfg, "filter_overrides", None),
    )
