"""配置管理 — 加载 config.yaml。"""

import logging
import re
from pathlib import Path

import yaml

logger = logging.getLogger("config")

# 学号形如 PB00000064 / JW0000001 / SA000001；只把这种键当作账号，
# 避免把 username/password/default 等配置项误判成账号。
_ACCOUNT_ID_RE = re.compile(r"^[A-Za-z]{1,4}\d{4,}$")
_USTC_META_KEYS = {"username", "password", "totp_secret", "default", "accounts"}


class Account:
    """一个 USTC 账号（只在本进程内存中出现，不写日志）。"""

    def __init__(self, username: str, password: str):
        self.username = username
        self.password = password

    def __repr__(self) -> str:  # 避免密码进入日志/异常
        return f"Account(username={self.username!r}, password='***')"


class USTCConfig:
    """账号配置。

    支持两种写法（可混用）：

        ustc:
          PB00000064:
            password: "..."
          PB00000031: "..."
          default: PB00000064        # 可省略；省略时用第一个账号

    以及旧的单账号写法：

        ustc:
          username: PB00000064
          password: "..."

    对外仍暴露 username/password，且它们始终等于**默认账号**，
    因此 AuthService、会话保鲜、扫描器等默认路径无需改动。
    """

    def __init__(self, data: dict):
        data = data or {}
        # totp_secret 为兼容字段：登录不校验动态口令，留空即可。
        self.totp_secret: str = data.get("totp_secret", "")
        self.accounts: list[Account] = self._parse_accounts(data)

        default_id = str(data.get("default", "") or "").strip()
        default = next(
            (a for a in self.accounts if a.username == default_id), None
        )
        if default is None and default_id:
            logger.warning(
                "ustc.default=%s 不在已配置账号中，改用其他账号", default_id
            )
        if default is None:
            # 未写 default 时：旧的 ustc.username 优先（保持升级前的默认账号），
            # 否则用第一个配置的账号。
            legacy_username = str(data.get("username", "") or "").strip()
            default = next(
                (a for a in self.accounts if a.username == legacy_username), None
            )
        if default is None:
            default = self.accounts[0] if self.accounts else Account("", "")
        self.default_account = default
        self.username: str = default.username
        self.password: str = default.password

        if not self.username or not self.password:
            logger.warning(
                "缺少 ustc 账号或密码：请在 config.yaml 的 ustc 下配置"
            )

    @staticmethod
    def _account_from_entry(username: str, value) -> Account | None:
        username = str(username or "").strip()
        if not username:
            return None
        if isinstance(value, dict):
            password = value.get("password", "")
        else:
            password = value
        return Account(username, str(password or ""))

    def _parse_accounts(self, data: dict) -> list[Account]:
        accounts: list[Account] = []
        seen: set[str] = set()

        def add(account: Account | None) -> None:
            if account is None or not account.username:
                return
            if account.username in seen:
                logger.warning("ustc 账号 %s 重复配置，已忽略后一条", account.username)
                return
            seen.add(account.username)
            accounts.append(account)

        # 显式 accounts: 兼容 mapping / list 两种写法（旧配置或文档示例）
        raw_accounts = data.get("accounts")
        if isinstance(raw_accounts, dict):
            for username, value in raw_accounts.items():
                add(self._account_from_entry(username, value))
        elif isinstance(raw_accounts, list):
            for item in raw_accounts:
                if isinstance(item, dict):
                    add(self._account_from_entry(item.get("username", ""), item))

        # 学号直接作为 ustc 下的键：PB00000064: {password: ...}
        for key, value in data.items():
            if key in _USTC_META_KEYS:
                continue
            if not isinstance(key, str) or not _ACCOUNT_ID_RE.match(key):
                continue
            add(self._account_from_entry(key, value))

        # 旧单账号写法：没有 accounts 时作为兜底；有 accounts 但用户名不在其中时也补进去
        legacy_username = str(data.get("username", "") or "").strip()
        legacy_password = str(data.get("password", "") or "")
        if legacy_username and legacy_username not in seen:
            add(Account(legacy_username, legacy_password))

        return accounts


class FeishuConfig:
    def __init__(self, data: dict):
        self.app_id: str = data.get("app_id", "")
        self.app_secret: str = data.get("app_secret", "")
        self.chat_id: str = data.get("chat_id", "")
        self.user_id: str = data.get("user_id", "")


class LogConfig:
    def __init__(self, data: dict):
        self.level: str = data.get("level", "INFO")


class GradeConfig:
    """成绩查询模块配置。"""

    def __init__(self, data: dict):
        self.monitor_on_start: bool = data.get("monitor_on_start", False)


class CourseAssistConfig:
    """选课辅助模块配置。"""

    def __init__(self, data: dict):
        self.report_on_start: bool = data.get("report_on_start", False)
        self.vacancy_on_start: bool = data.get("vacancy_on_start", False)


class SessionConfig:
    """会话保鲜/自愈配置（保活机制 Phase C）。"""

    def __init__(self, data: dict):
        # 周期性会话保鲜巡检间隔（分钟）；0=关闭（只保留失效时被动自愈）。
        self.keepalive_interval_minutes: int = int(
            data.get("keepalive_interval_minutes", 30) or 0
        )
        # 会话失效自动刷新总开关。
        self.auto_refresh: bool = data.get("auto_refresh", True)
        # 启动预热会额外建立独立 CAS/EAMS/young 会话。默认关闭，首次业务请求
        # 由 AuthService 统一创建并缓存；需要降低首次请求延迟时可显式开启。
        self.preheat_on_start: bool = data.get("preheat_on_start", False)


class VenueBookingConfig:
    """场馆运动模块配置。"""

    def __init__(self, data: dict):
        self.enabled: bool = data.get("enabled", True)


class NetConfig:
    """网络通出校访问模块配置（策略的唯一来源）。"""

    SCOPES = ("domestic", "international")

    def __init__(self, data: dict):
        data = data or {}
        # 网络通数字账户 ID 不再由用户配置：客户端登录后从页面自动识别。
        # 随 bot 启动自动开启每日巡检；/net stop 只停本次运行
        self.auto_start: bool = bool(data.get("auto_start", False))
        # 每日巡检时刻（HH:MM，北京时间）
        self.check_time: str = str(data.get("check_time", "00:05") or "00:05")
        self._validate_time(self.check_time)
        # 订阅周期（天）：1=每天，2=订一天空一天，范围 1–60
        raw_cycle = data.get("cycle_days", 2)
        if raw_cycle is None or raw_cycle == "":
            raw_cycle = 2
        if isinstance(raw_cycle, bool) or (isinstance(raw_cycle, float)
                                             and not raw_cycle.is_integer()):
            raise ValueError("net.cycle_days 必须是整数天数（1–60）")
        try:
            self.cycle_days: int = int(raw_cycle)
        except (TypeError, ValueError):
            raise ValueError("net.cycle_days 必须是整数天数（1–60）") from None
        if not 1 <= self.cycle_days <= 60:
            raise ValueError("net.cycle_days 必须在 1–60 天之间")
        # 出校范围：domestic=国内，international=国际
        self.scope: str = str(data.get("scope", "domestic") or "domestic")
        if self.scope not in self.SCOPES:
            raise ValueError("net.scope 只能是 domestic（国内）或 international（国际）")
        # 实际提交或失败时推送飞书；空档日跳过不打扰
        self.notify: bool = bool(data.get("notify", True))

    @staticmethod
    def _validate_time(value: str) -> None:
        parts = value.split(":")
        try:
            hour, minute = (int(part) for part in parts)
        except ValueError:
            raise ValueError("net.check_time 必须是 HH:MM 格式") from None
        if len(parts) != 2 or not (0 <= hour < 24 and 0 <= minute < 60):
            raise ValueError("net.check_time 必须是 00:00–23:59 之间的 HH:MM")


class SecondClassConfig:
    """第二课堂模块配置。"""

    def __init__(self, data: dict):
        self.scan_on_start: bool = data.get("scan_on_start", False)
        self.scan_interval_minutes: int = data.get("scan_interval_minutes", 15)
        # 筛选模式：normal=AI 等全套软筛选；overlap=只去重已报名 + 标【重】
        # 具体能力映射见 modules/secondclass/policy.py（此处只保存原始值）
        self.mode: str = str(data.get("mode", "normal") or "normal").strip().lower()
        # 可选：单项覆盖预设，如 filters: {ai: false, attitude: true}
        filters = data.get("filters", {})
        self.filter_overrides: dict = dict(filters) if isinstance(filters, dict) else {}
        # 科气值每日签到
        sign = data.get("sign", {})
        self.sign_on_start: bool = sign.get("on_start", False)   # 随 bot 启动自动签到
        self.sign_time: str = sign.get("time", "09:00")          # 每天签到时刻 HH:MM
        self.sign_notify: bool = sign.get("notify", True)        # 是否主动推飞书结果
        # 学习统计每日汇报（学时/科气值/参与项目）
        stats = data.get("stats", {})
        self.stats_on_start: bool = stats.get("on_start", False)  # 随 bot 启动自动定时汇报
        self.stats_time: str = stats.get("time", "")              # 每天汇报时刻 HH:MM（空=22:30）
        self.stats_notify: bool = stats.get("notify", True)       # 是否主动推飞书卡片
        # 飞书日历同步
        cal = data.get("calendar_sync", {})
        self.calendar_sync_enabled: bool = cal.get("enabled", True)          # 总开关
        self.calendar_sync_delete_on_cancel: bool = cal.get("delete_on_cancel", True)  # 取消时删日程
        self.calendar_sync_reconcile_on_start: bool = cal.get("reconcile_on_start", True)  # 启动对账
        self.calendar_sync_reconcile_every_scans: int = int(cal.get("reconcile_every_scans", 1) or 1)  # 每 N 次扫描对账
        # 参加提醒：签到/签退窗口关闭前 15 分钟推送卡片（通用功能，默认关）
        rem = data.get("reminders", {})
        self.reminders_enabled: bool = rem.get("enabled", False)
        # 签退窗口守望：60 秒级盯临场项目，不依赖 15 分钟全量扫描。
        # 只影响「正在进行/1 小时内开始」的已报名项目，平时零请求。
        watch = data.get("watch", {})
        self.watch_enabled: bool = watch.get("enabled", True)
        self.watch_interval_seconds: int = max(
            20, int(watch.get("interval_seconds", 60) or 60)
        )
        self.watch_pre_start_minutes: int = int(
            watch.get("pre_start_minutes", 60) or 60
        )
        self.watch_post_end_minutes: int = int(
            watch.get("post_end_minutes", 60) or 60
        )
        self.watch_max_items: int = max(1, int(watch.get("max_items", 5) or 5))
        self.watch_notify: bool = watch.get("notify", True)
        # 偏好样本注入条数 + 沉淀触发阈值（合并为一个值）
        # 超过此条数的旧偏好记录会触发 AI 沉淀（归纳为 ai_user_profile 后删除）
        self.preference_sample_limit: int = int(data.get("preference_sample_limit", 30) or 30)
        # 感兴趣活动空位监测（独立轮询，不依赖全量扫描）
        vm = data.get("vacancy_monitor", {})
        self.vacancy_monitor_enabled: bool = vm.get("enabled", True)
        self.vacancy_monitor_interval_minutes: int = int(vm.get("interval_minutes", 5) or 5)


class Settings:
    def __init__(self, data: dict):
        self.ustc = USTCConfig(data.get("ustc", {}))
        self.feishu = FeishuConfig(data.get("feishu", {}))
        self.logging = LogConfig(data.get("logging", {}))
        self.grade = GradeConfig(data.get("grade", {}))
        self.course_assist = CourseAssistConfig(data.get("course_assist", {}))
        self.venue_booking = VenueBookingConfig(data.get("venue_booking", {}))
        self.net = NetConfig(data.get("net", {}))
        self.secondclass = SecondClassConfig(data.get("secondclass", {}))
        self.session = SessionConfig(data.get("session", {}))

    @classmethod
    def from_yaml(cls, yaml_path: Path) -> "Settings":
        if not yaml_path.exists():
            raise FileNotFoundError(f"配置文件不存在: {yaml_path}")

        with open(yaml_path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}

        return cls(data)


# 全局单例，init 时由 main.py 设置
_settings: Settings | None = None


def init(settings: Settings) -> None:
    global _settings
    _settings = settings


def get_settings() -> Settings:
    if _settings is None:
        raise RuntimeError("配置尚未加载，请先调用 init()")
    return _settings
