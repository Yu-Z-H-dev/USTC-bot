"""第二课堂 AI 智能筛选器 — 使用大模型 API 判断用户是否对活动感兴趣。

参考原推荐系统的过滤实现，针对 USTC_bot 做了三处适配：
  1. 展示辅助函数改用本模块 `view.py`（签名一致）。
  2. AI 筛选结果缓存读写委托给 `UserPreferenceManager`（preferences.py 已具备）。
  3. 限流/重试改为内置轻量实现（`asyncio.Semaphore` + 指数退避），不再依赖
     外部限流/重试库。

调用方（UserPreferenceManager.ai_filter）负责拼接用户偏好等信息。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from typing import Optional

from openai import AsyncOpenAI, APIConnectionError, APIError, RateLimitError, APITimeoutError
from pyustc.young import SecondClass
from pyustc.young.second_class import Status

from src.utils.logger import get_logger

from .attitude import MAYBE, SKIP, VERDICT_LABELS, WANT, VERDICTS, normalize_verdict
from .models import FilteredActivity
from .view import (
    get_apply_progress,
    get_conceive_text,
    get_department_name,
    get_description_text,
    get_display_time,
    get_module_name,
    get_status_text,
)

logger = get_logger("module.secondclass.ai_filter")

# 失败（非用户真实判断）结果的 reason 前缀，用于判定缓存时跳过，避免污染缓存。
# 注意不要把「AI认为不符合用户兴趣」这类**真实判断**放进来：它是合法的拒绝理由，
# 列在这里会让以该文本开头的真实判定不被缓存，导致每次都要重新调用 API。
# 空 reason 已由 _should_save_ai_filter_result 的 `if not reason` 挡掉，无需前缀兜底。
# 只有还能报名的活动才值得调 AI：已结束/已结项的判定没有意义，纯属浪费 API。
_JUDGEABLE_STATUSES = (Status.APPLYING, Status.PUBLISHED)

_FAILED_REASON_PREFIXES = (
    "AI判断超时",
    "AI判断失败",
    "无审核结果",
    "解析失败",
    "本次AI不可用",
)

_SCORE_RE = re.compile(r"^\s*(\d{1,3})\s*分")


class AIFilterError(Exception):
    """AI 筛选的不可重试错误（如响应格式错误）。"""


class AIFilter:
    """AI 活动筛选器 — 支持并发限流、指数退避重试与结果缓存。"""

    def __init__(
            self,
            api_key: str,
            system_prompt: str,
            user_prompt: str,
            model: str,
            temperature: float,
            base_url: Optional[str] = None,
            timeout: int = 30,
            max_concurrency: int = 5,
            retry_max: int = 3,
            retry_base_delay: float = 2.0,
            retry_max_delay: float = 60.0,
            retry_on_status: Optional[list[int]] = None,
            want_threshold: int = 70,
            maybe_threshold: int = 40,
            deadline_seconds: int = 120,
            failure_threshold: int = 3,
    ):
        self.api_key = api_key
        self.system_prompt = system_prompt
        self.user_prompt = user_prompt
        self.model = model
        self.temperature = temperature
        self.timeout = timeout
        self.max_concurrency = max_concurrency
        self.retry_max = retry_max
        self.retry_base_delay = retry_base_delay
        self.retry_max_delay = retry_max_delay
        self.retry_on_status = retry_on_status or [429, 500, 502, 503, 504]
        self.want_threshold = max(1, min(100, int(want_threshold)))
        self.maybe_threshold = max(0, min(self.want_threshold - 1, int(maybe_threshold)))
        self.deadline_seconds = max(10, int(deadline_seconds))
        self.failure_threshold = max(1, int(failure_threshold))
        self._stats = {
            "last_run": None,
            "last_total": 0,
            "last_kept": 0,
            "last_skipped": 0,
            "last_failed": 0,
            "last_latency_ms": 0,
            "last_cache_hits": 0,
            "last_unavailable": False,
            "total_calls": 0,
            "total_failures": 0,
        }

        # 轻量并发限流
        self._semaphore = asyncio.Semaphore(max_concurrency)

        # LLM 客户端
        self.client: AsyncOpenAI | None = None
        if api_key:
            if not model:
                raise ValueError("AI 筛选器初始化失败：model 不能为空")
            if not system_prompt:
                raise ValueError("AI 筛选器初始化失败：system_prompt 不能为空")
            if not user_prompt:
                raise ValueError("AI 筛选器初始化失败：user_prompt 不能为空")
            if temperature is None:
                raise ValueError("AI 筛选器初始化失败：temperature 不能为空")

            client_kwargs = {"api_key": api_key}
            if base_url:
                client_kwargs["base_url"] = base_url
            self.client = AsyncOpenAI(**client_kwargs)

            logger.info(f"AI 筛选器初始化完成，模型: {model}，最大并发: {max_concurrency}，最多重试: {retry_max}")
        else:
            logger.info("AI 筛选器初始化完成（未配置 API 密钥，将跳过 AI 筛选）")

    # ── 连接测试 ──────────────────────────

    async def test_connection(self) -> tuple[bool, str]:
        """测试 API 连接与响应格式。返回 (是否成功, 详细信息)。"""
        if not self.client:
            return False, "未配置 API 密钥，无法测试连接"

        try:
            models = await self.client.models.list()
            model_ids = [m.id for m in models.data]
            if self.model not in model_ids:
                return False, f"API 连接成功，但模型 '{self.model}' 不在可用列表中"
        except Exception as e:
            emsg = str(e)
            if "authentication" in emsg.lower() or "api key" in emsg.lower():
                return False, f"API 认证失败，请检查 api_key: {emsg}"
            if "connection" in emsg.lower() or "timeout" in emsg.lower():
                return False, f"API 连接失败，请检查网络或 base_url: {emsg}"
            return False, f"API 连接测试失败: {emsg}"

        # 用一个模拟活动测试响应格式
        mock = """活动名称：AI 测试活动
活动状态：报名中
举办时间：2024-01-01 14:00
模块：创新创业
组织单位：测试部门
学时：2
已报名/名额：10/100
活动简介：这是一个用于测试 AI 响应格式的模拟活动，请正常返回 JSON 格式。"""
        try:
            user_prompt = self.user_prompt.format(
                user_info="用户对所有类型的活动都感兴趣",
                ai_user_profile="",
                interested_samples="（暂无）",
                ignored_samples="（暂无）",
                n_interested="0",
                n_ignored="0",
                activity_info=mock,
            )
            params = self._build_params(user_prompt)
            response = await self.client.chat.completions.create(**params)
            content = response.choices[0].message.content.strip()
            result = self._parse_response(content)
            score, verdict, _reason = self._validate_result(result, content)
            return True, (
                f"API 连接成功，模型 '{self.model}' 可用，"
                f"响应格式正确 (score={score}, verdict={verdict})"
            )
        except Exception as e:
            return False, f"API 连接成功，但 AI 响应测试失败: {e}"

    # ── /health 状态 ─────────────────────

    def status_text(self) -> str:
        if not self.client:
            return "未启用（缺少 API 配置）"
        s = self._stats
        last = s["last_run"] or "暂无判定"
        lines = [
            f"模型 {self.model} · 并发 {self.max_concurrency} · "
            f"阈值 want≥{self.want_threshold} / maybe≥{self.maybe_threshold}",
            f"最近 {last} · 保留 {s['last_kept']}/{s['last_total']} · "
            f"失败 {s['last_failed']} · 耗时 {s['last_latency_ms']}ms",
            f"缓存命中 {s['last_cache_hits']} · 累计调用 {s['total_calls']} · "
            f"累计失败 {s['total_failures']}",
        ]
        if s["last_unavailable"]:
            lines.append("最近一次存在 AI 不可用，失败活动已直接推送")
        return "\n".join(lines)

    # ── 活动信息格式化 ────────────────────

    def _format_activity_info(self, activity: SecondClass) -> str:
        lines = [
            f"活动名称：{activity.name}",
            f"活动状态：{get_status_text(activity)}",
            f"举办时间：{get_display_time(activity, 'hold_time')}",
            f"模块：{get_module_name(activity)}",
            f"组织单位：{get_department_name(activity)}",
        ]
        if not activity.is_series:
            lines.append(f"学时：{activity.valid_hour or '未知'}")
            lines.append(f"已报名/名额：{get_apply_progress(activity)}")

        conceive = get_conceive_text(activity)
        if conceive:
            lines.append(f"活动构想：{conceive}")

        desc = get_description_text(activity)
        if desc:
            lines.append(f"活动简介: {desc}")

        return "\n".join(lines)

    # ── 配置指纹（缓存失效） ──────────────

    def _config_hash(self, user_info: str) -> str:
        """当前筛选配置的指纹：模型 + 两段提示词 + 用户画像。

        只要其中任何一项变了，旧判定就不再可信 —— 读缓存时按指纹过滤，
        不匹配的自然落到「需要 API 审核」，实现自动重判。
        """
        payload = json.dumps(
            {
                "model": self.model,
                "system_prompt": self.system_prompt,
                "user_prompt": self.user_prompt,
                "user_info": user_info,
                "temperature": self.temperature,
                "want_threshold": self.want_threshold,
                "maybe_threshold": self.maybe_threshold,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    # ── 主筛选入口 ────────────────────────

    async def filter_activities(
            self,
            activities: list[SecondClass],
            user_info: str,
            prefer_cached: bool = True,
            preference_manager=None,
            progress_cb=None,
            push_only: bool = True,
    ) -> tuple[list[SecondClass], list[FilteredActivity], dict[str, str]]:
        """筛选活动。返回 (保留的活动, 被过滤的活动, {id: 保留理由})。

        push_only=True：只保留 want（推送路径）；maybe/skip 进入 filtered。
        push_only=False：全部保留（/sc_valid 主动查看），按分数从高到低排序。
        未配置 api_key 时不筛选，全部保留。
        """
        if not activities:
            return [], [], {}

        if not self.client:
            logger.warning("未配置 API 密钥，跳过 AI 筛选")
            keep_reasons = {a.id: "未启用AI筛选，默认保留" for a in activities}
            return activities, [], keep_reasons

        started = time.monotonic()
        # 只判定「还可能报名」的活动；其余原样保留、不判定也不落库
        judgeable = [a for a in activities if a.status in _JUDGEABLE_STATUSES]
        skipped = [a for a in activities if a.status not in _JUDGEABLE_STATUSES]
        if skipped:
            logger.info(f"AI 判定：{len(skipped)} 个活动已不可报名，跳过判定")

        config_hash = self._config_hash(user_info)
        preference_context = await self._build_preference_context(
            preference_manager, user_info
        ) if preference_manager is not None else {}

        cached_results: dict[str, str] = {}
        cached_reasons: dict[str, str] = {}
        cached_scores: dict[str, int] = {}
        activities_to_judge = judgeable
        attitude_store = getattr(preference_manager, "attitude_store", None) if preference_manager else None
        if not judgeable:
            activities_to_judge = []
        if prefer_cached and attitude_store is not None:
            records = await attitude_store.get_many([a.id for a in judgeable])
            stale = 0
            for aid, record in records.items():
                if record.ai_verdict not in VERDICTS:
                    continue
                if record.ai_hash != config_hash:
                    stale += 1
                    continue
                reason = record.ai_reason or ""
                if not self._should_save_ai_filter_result(reason):
                    continue
                cached_results[aid] = record.ai_verdict
                cached_reasons[aid] = reason
                cached_scores[aid] = self._score_from_reason(reason, record.ai_verdict)
            cached_ids = set(cached_results)
            activities_to_judge = [a for a in judgeable if a.id not in cached_ids]
            stale_hint = f"，{stale} 条旧判定因配置变化作废" if stale else ""
            logger.info(
                f"AI 判定: {len(cached_results)} 个活动用缓存"
                f"（指纹 {config_hash[:8]}）{stale_hint}，"
                f"{len(activities_to_judge)} 个需要 API 判定"
            )
        elif judgeable:
            logger.info(f"开始 AI 判定 {len(judgeable)} 个活动（限流+重试）...")

        judged: list[tuple[SecondClass, Optional[int], str, str]] = []
        if activities_to_judge:
            judged = await self._judge_batch(
                activities_to_judge, user_info, preference_context, progress_cb=progress_cb,
                persist=self._make_persister(preference_manager, config_hash),
            )

        merged = self._merge_results(
            judgeable, cached_results, cached_reasons, cached_scores, judged
        )

        kept: list[SecondClass] = []
        filtered: list[FilteredActivity] = []
        keep_reasons: dict[str, str] = {}
        scores: dict[str, Optional[int]] = {}
        for activity, score, verdict, reason in merged:
            scores[activity.id] = score
            label = VERDICT_LABELS.get(verdict, verdict)
            text = self._format_reason(score, label, reason)
            if push_only and verdict != WANT:
                filtered.append(FilteredActivity(
                    activity,
                    text or reason or "AI 判定不推送",
                    "ai",
                ))
            else:
                kept.append(activity)
                keep_reasons[activity.id] = text or reason or "【没有提供原因】"

        # 推送路径保持原顺序（卡片序号稳定）；主动查看按分数从高到低。
        ordered: list[SecondClass] = []
        if push_only:
            kept_ids = {a.id for a in kept}
            skip_ids = {a.id for a in skipped}
            for activity in activities:
                if activity.id in skip_ids:
                    ordered.append(activity)
                    keep_reasons[activity.id] = "活动已不可报名，跳过判定"
                elif activity.id in kept_ids:
                    ordered.append(activity)
        else:
            ordered = sorted(kept, key=lambda a: scores.get(a.id) or 0, reverse=True)
            ordered.extend(skipped)
            for activity in skipped:
                keep_reasons[activity.id] = "活动已不可报名，跳过判定"

        failed = sum(
            1 for _a, _s, _v, r in merged if self._is_failure_reason(r)
        )
        elapsed_ms = int((time.monotonic() - started) * 1000)
        self._stats.update({
            "last_run": time.strftime("%Y-%m-%d %H:%M:%S"),
            "last_total": len(activities),
            "last_kept": len(kept),
            "last_skipped": len(skipped),
            "last_failed": failed,
            "last_latency_ms": elapsed_ms,
            "last_cache_hits": len(cached_results),
            "last_unavailable": failed > 0,
            "total_calls": self._stats["total_calls"] + len(activities_to_judge),
            "total_failures": self._stats["total_failures"] + failed,
        })
        logger.info(
            f"AI 判定完成：保留 {len(kept)}/{len(activities)} 个"
            f"（不推送 {len(filtered)} 个，跳过判定 {len(skipped)} 个，"
            f"失败 {failed} 个，耗时 {elapsed_ms}ms）"
        )
        return ordered, filtered, keep_reasons

    # ── 并发审核 ──────────────────────────

    def _make_persister(self, preference_manager, config_hash: str):
        """把单条判定写进态度表的回调；未接存储时返回 None。

        用锁串行化写入：并发生效后多条任务会同时判定完成，SQLite 同一时刻
        只允许一个写者，靠 busy_timeout 赌不如自己排队。
        """
        store = getattr(preference_manager, "attitude_store", None)
        if store is None:
            return None

        lock = asyncio.Lock()

        async def persist(activity: SecondClass, score: Optional[int],
                          verdict: str, reason: str) -> None:
            stored_reason = reason if score is None else f"{score}分：{reason}"
            if not self._should_save_ai_filter_result(stored_reason):
                return
            async with lock:
                await store.set_ai(
                    activity.id, verdict, stored_reason, config_hash=config_hash
                )

        return persist

    async def _judge_batch(
        self, activities, user_info, preference_context: dict[str, str] | None = None,
        progress_cb=None, persist=None,
    ) -> list[tuple[SecondClass, Optional[int], str, str]]:
        pctx = preference_context or {}
        started = time.monotonic()
        deadline = started + self.deadline_seconds
        state = {"failures": 0, "unavailable": False}

        def unavailable(activity: SecondClass, error: str = "") -> tuple:
            state["failures"] += 1
            if state["failures"] >= self.failure_threshold and not state["unavailable"]:
                state["unavailable"] = True
                logger.warning(
                    f"AI 连续失败 {state['failures']} 次，本次扫描剩余活动直接放行"
                )
            if error:
                logger.warning(f"AI 判断活动 '{activity.name}' 失败: {error}，直接推送")
            return (activity, None, WANT, "本次AI不可用，直接推送")

        async def judge_one(activity: SecondClass):
            async with self._semaphore:
                now = time.monotonic()
                if state["unavailable"] or now >= deadline:
                    return (activity, None, WANT, "本次AI不可用，直接推送")
                remaining = max(1.0, deadline - now)
                try:
                    score, verdict, reason = await asyncio.wait_for(
                        self._judge_with_retry(activity, user_info, pctx),
                        timeout=remaining,
                    )
                    return (activity, score, verdict, reason)
                except (asyncio.TimeoutError, APITimeoutError):
                    return unavailable(activity, "请求超时")
                except Exception as e:
                    return unavailable(activity, str(e))

        total = len(activities)
        judged_map: dict[int, tuple[SecondClass, Optional[int], str, str]] = {}
        done = 0

        async def tracked(i: int, activity: SecondClass) -> None:
            nonlocal done
            try:
                result = await judge_one(activity)
            except asyncio.CancelledError:
                logger.info(
                    f"AI 筛选被取消：已完成 {done}/{total} 个，其余将在下次扫描重判"
                )
                raise
            except Exception as e:
                logger.error(f"AI 筛选任务异常: {e}", exc_info=True)
                result = (activity, None, WANT, "本次AI不可用，直接推送")
            # 出了并发闸门再落盘：不占并发槽，且写完这一条才算数
            if persist is not None:
                await persist(*result)
            judged_map[i] = result
            done += 1
            if progress_cb:
                await progress_cb(done, total)

        await asyncio.gather(*(tracked(i, a) for i, a in enumerate(activities)))
        if state["unavailable"]:
            self._stats["last_unavailable"] = True
        processed = [judged_map[i] for i in range(total) if i in judged_map]
        return processed

    async def _judge_with_retry(
        self, activity: SecondClass, user_info: str, preference_context: dict[str, str] | None = None
    ) -> tuple[int, str, str]:
        """带指数退避重试的 AI 判断。"""
        attempt = 0
        while True:
            try:
                return await self._judge_activity(activity, user_info, preference_context)
            except (RateLimitError, APITimeoutError, APIError) as e:
                status = getattr(e, "status_code", None)
                retriable = (
                    isinstance(e, (RateLimitError, APITimeoutError, APIConnectionError))
                    or status in self.retry_on_status
                )
                if not retriable or attempt >= self.retry_max:
                    raise
                delay = min(self.retry_base_delay * (2 ** attempt), self.retry_max_delay)
                logger.warning(
                    f"AI 请求{type(e).__name__}(状态{status})，第{attempt + 1}次重试，"
                    f"等待{delay:.1f}s (活动'{activity.name}')"
                )
                await asyncio.sleep(delay)
                attempt += 1

    async def _judge_activity(
        self, activity: SecondClass, user_info: str, preference_context: dict[str, str] | None = None
    ) -> tuple[int, str, str]:
        pctx = preference_context or {}
        user_prompt = self.user_prompt.format(
            user_info=user_info,
            ai_user_profile=pctx.get("ai_user_profile", ""),
            interested_samples=pctx.get("interested_samples", ""),
            ignored_samples=pctx.get("ignored_samples", ""),
            n_interested=pctx.get("n_interested", "0"),
            n_ignored=pctx.get("n_ignored", "0"),
            activity_info=self._format_activity_info(activity),
        )
        response = await self.client.chat.completions.create(**self._build_params(user_prompt))
        content = response.choices[0].message.content.strip()
        result = self._parse_response(content)
        score, verdict, reason = self._validate_result(result, content)
        logger.debug(f"AI 判定 '{activity.name}': {score}分/{verdict}（{reason}）")
        return score, verdict, reason

    async def _build_preference_context(
        self, preference_manager, user_info: str
    ) -> dict[str, str]:
        """从 preference_manager 取历史样本 + AI 沉淀描述，格式化为 prompt 片段。"""
        context: dict[str, str] = {}
        try:
            interested_samples, ignored_samples = await preference_manager.get_preference_samples()
            context["interested_samples"] = preference_manager._format_samples(interested_samples)
            context["ignored_samples"] = preference_manager._format_samples(ignored_samples)
            context["n_interested"] = str(len(interested_samples))
            context["n_ignored"] = str(len(ignored_samples))
        except Exception as e:
            logger.debug(f"获取偏好样本失败: {e}")
            context["interested_samples"] = "（暂无）"
            context["ignored_samples"] = "（暂无）"
            context["n_interested"] = "0"
            context["n_ignored"] = "0"
        try:
            context["ai_user_profile"] = await preference_manager.get_ai_profile()
        except Exception:
            context["ai_user_profile"] = ""
        return context

    async def consolidate(self, prompt: str) -> str:
        """调用 AI 做偏好沉淀（归纳旧样本为 user_profile 描述）。返回描述文本。"""
        if not self.client:
            return ""
        params = {
            "model": self.model,
            "temperature": self.temperature,
            "messages": [
                {"role": "system", "content": "你是一个用户偏好分析助手。"},
                {"role": "user", "content": prompt},
            ],
            "timeout": self.timeout,
        }
        try:
            response = await self.client.chat.completions.create(**params)
            return response.choices[0].message.content.strip()
        except Exception as e:
            logger.warning(f"偏好沉淀 AI 调用失败: {e}")
            return ""

    def _build_params(self, user_prompt: str) -> dict:
        return {
            "model": self.model,
            "temperature": self.temperature,
            "messages": [
                {"role": "system", "content": self.system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "timeout": self.timeout,
        }

    # ── 结果合并与缓存策略 ─────────────────

    def _merge_results(
        self, activities, cached_verdicts, cached_reasons, cached_scores, api_results
    ) -> list[tuple[SecondClass, Optional[int], str, str]]:
        """把缓存判定与新判定合并成 [(活动, 分数, 三档, 理由)]。"""
        api_dict = {
            a.id: (score, verdict, reason)
            for a, score, verdict, reason in api_results
        }
        merged = []
        for activity in activities:
            if activity.id in cached_verdicts:
                verdict = cached_verdicts[activity.id]
                reason = cached_reasons.get(activity.id, "")
                score = cached_scores.get(activity.id)
                if score is None:
                    score = self._score_from_reason(reason, verdict)
                merged.append((activity, score, verdict, reason))
            elif activity.id in api_dict:
                merged.append((activity, *api_dict[activity.id]))
            else:
                logger.warning(f"活动 '{activity.name}' 没有判定结果，直接推送")
                merged.append((activity, None, WANT, "本次AI不可用，直接推送"))
        return merged

    def _should_save_ai_filter_result(self, reason: str) -> bool:
        """只缓存 API 正常返回的判断结果，避免失败默认结果污染缓存。"""
        if not reason:
            return False
        return not reason.startswith(_FAILED_REASON_PREFIXES)

    def _is_failure_reason(self, reason: str) -> bool:
        return not reason or reason.startswith(_FAILED_REASON_PREFIXES)

    def _score_from_reason(self, reason: str, verdict: str = MAYBE) -> int:
        """缓存里理由以「82分：...」开头；老数据没有分数时按档位回退。"""
        match = _SCORE_RE.match(reason or "")
        if match:
            return max(0, min(100, int(match.group(1))))
        return {WANT: 80, MAYBE: 50, SKIP: 20}.get(verdict, 50)

    def _verdict_for(self, score: int) -> str:
        if score >= self.want_threshold:
            return WANT
        if score >= self.maybe_threshold:
            return MAYBE
        return SKIP

    def _format_reason(self, score: Optional[int], label: str, reason: str) -> str:
        if score is None:
            return reason or "本次AI不可用，直接推送"
        head = f"{score}分（{label}）"
        return f"{head}：{reason}" if reason else head

    # ── 响应解析与校验 ─────────────────────

    def _validate_result(self, result: dict, raw_content: str) -> tuple[int, str, str]:
        """校验并归一化判定结果，返回 (分数, 三档, 理由)。

        新格式要求 `score`（0-100）；同时兼容旧格式 `verdict` / `interested`，
        便于旧提示词或旧缓存平滑过渡。
        """
        score = result.get("score")
        if score is not None:
            try:
                score = int(round(float(score)))
            except (TypeError, ValueError):
                raise AIFilterError(
                    f"AI 响应的 score 不是数字: {raw_content[:200]}"
                ) from None
            if not 0 <= score <= 100:
                raise AIFilterError(
                    f"AI 响应的 score 超出 0-100: {raw_content[:200]}"
                )
            verdict = self._verdict_for(score)
        elif "verdict" in result:
            verdict = normalize_verdict(result.get("verdict"))
            if verdict is None:
                raise AIFilterError(
                    f"AI 响应的 verdict 取值非法（应为 want/maybe/skip）: {raw_content[:200]}"
                )
            score = {WANT: 80, MAYBE: 50, SKIP: 20}[verdict]
        elif "interested" in result:
            verdict = WANT if bool(result["interested"]) else SKIP
            score = 80 if verdict == WANT else 20
        else:
            raise AIFilterError(
                f"AI 响应缺少 'score' 字段: {raw_content[:200]}"
            )
        reason = result.get("reason")
        if not isinstance(reason, str):
            raise AIFilterError(f"AI 响应的 reason 字段缺失或不是字符串: {raw_content[:200]}")
        return score, verdict, reason.strip()

    def _parse_response(self, content: str) -> dict:
        """兼容纯 JSON、```json 代码块、以及散落的 JSON 对象的解析。只抛 AIFilterError。"""
        try:
            return json.loads(content)
        except json.JSONDecodeError:
            pass

        for match in re.findall(r"```(?:json)?\s*(.*?)\s*```", content, re.DOTALL):
            try:
                return json.loads(match.strip())
            except json.JSONDecodeError:
                continue

        for match in re.findall(r"(\{[\s\S]*\})", content):
            try:
                return json.loads(match.strip())
            except json.JSONDecodeError:
                continue

        raise AIFilterError(f"无法解析 AI 响应: {content[:200]}")


def build_ai_filter(config: dict | None) -> Optional[AIFilter]:
    """从 config.yaml `secondclass.ai` 段构建 AIFilter。

    ai 段结构（未继承）：

        ai:
          enabled: false
          api_key: ""
          base_url: ""          # 可选
          model: ""
          user_info: ""         # 用户偏好描述，传给 AI 判断
          system_prompt_file: "config/prompts/system_prompt.md"
          user_prompt_file: "config/prompts/user_prompt.md"
          temperature: 0.0
          timeout: 30
          max_concurrency: 5
          want_threshold: 70
          maybe_threshold: 40
          deadline_seconds: 120
          failure_threshold: 3

    未启用或缺少必填项时返回 None（调用方安全跳过 AI 筛选）。
    """
    if not config:
        return None
    ai = config.get("ai") or {}
    if not ai.get("enabled", False):
        logger.info("AI 筛选功能未启用")
        return None
    if not ai.get("api_key") or not ai.get("model"):
        logger.warning("AI 筛选已启用但缺少 api_key/model，跳过")
        return None
    if not ai.get("user_info"):
        logger.warning("AI 筛选已启用但缺少 user_info，跳过")
        return None

    from pathlib import Path
    project_root = Path(__file__).resolve().parent.parent.parent
    try:
        system_prompt = _load_prompt(project_root / ai.get("system_prompt_file", "config/prompts/system_prompt.md"))
        user_prompt = _load_prompt(project_root / ai.get("user_prompt_file", "config/prompts/user_prompt.md"))
    except OSError as e:
        logger.warning(f"AI 筛选已启用但提示词文件读取失败: {e}，跳过")
        return None

    return AIFilter(
        api_key=ai.get("api_key"),
        base_url=ai.get("base_url") or None,
        model=ai.get("model"),
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        temperature=float(ai.get("temperature", 0.0)),
        timeout=int(ai.get("timeout", 30)),
        max_concurrency=int(ai.get("max_concurrency", 5)),
        retry_max=int(ai.get("retry_max", 3)),
        retry_base_delay=float(ai.get("retry_base_delay", 2.0)),
        retry_max_delay=float(ai.get("retry_max_delay", 60.0)),
        want_threshold=int(ai.get("want_threshold", 70)),
        maybe_threshold=int(ai.get("maybe_threshold", 40)),
        deadline_seconds=int(ai.get("deadline_seconds", 120)),
        failure_threshold=int(ai.get("failure_threshold", 3)),
    )


def _load_prompt(path: Path) -> str:
    """读取提示词文件，strip 保留结构但去首尾空白。"""
    return path.read_text(encoding="utf-8").strip()
