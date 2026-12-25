# USTC Bot

面向中国科学技术大学学生的个人飞书机器人，通过 [pyustc](https://github.com/USTC-XeF2/pyustc) 接入校园服务。本项目非校方官方应用，不提供托管账号或公共机器人。

**仅限个人自托管：每个实例必须只服务一个飞书私聊。** 本版只接受配置的私聊及其卡片回调，不支持群聊或共享实例。多个会话共用回复、推送和账号上下文会有信息串发和误操作风险；请把应用可用范围限制为本人，不要把密码发到聊天里。需要服务另一位使用者时，请使用独立的应用、实例、配置及运行数据。请遵守学校和服务平台的使用规则。

## 能做什么

| 模块 | 常用命令 | 用途 |
| --- | --- | --- |
| 基础 | `/ping`、`/health`、`/help all` | 检查连接与后台任务、查看完整用法 |
| 成绩 | `/get_grade`、`/grade_monitor` | 查询成绩、新成绩提醒 |
| 课程 | `/course_list`、`/course_search`、`/course_fit`、`/course_vacancy` | 查看最终课表、搜索课程、时间匹配、空位监控 |
| 第二课堂 | `/sc_valid`、`/sc_info`、`/sc_stats`、`/sc_queue` | 筛选活动、报名、日历同步、学时统计与提醒 |
| 场馆 | `/sport_me`、`/sport_orders`、`/sport_stats` | 管理已有订单、好友、邀请和运动统计 |
| 网络通 | `/net start`、`/net stop` | 开启/关闭出校访问自动续订巡检 |

## 部署流程

整体流程：**准备环境 → 创建飞书应用 → 获取私聊会话 ID → 配置账号与参数 → 首次启动验证 → 后台常驻 → 按需启用后台功能**。

### 1. 准备环境

推荐 Linux，Python 3.11 及以上（项目默认使用 Python 3.14），并用 [uv](https://docs.astral.sh/uv/) 管理依赖。部署机器需要能访问飞书开放平台以及 USTC CAS/EAMS/Young 等校园服务。

```bash
git clone https://github.com/Yu-Z-H-dev/USTC-bot.git
cd USTC-bot
uv sync --locked --no-dev
```

`uv sync` 会创建 `.venv` 并安装锁定后的依赖，不需要系统 Python 预先安装项目依赖。

### 2. 创建飞书自建应用

1. 打开[飞书开放平台](https://open.feishu.cn/)，创建企业自建应用。
2. 在「应用能力」中启用机器人，并将应用可用范围限制为本人。不要加入群聊，也不要把应用提供给其他人。
3. 在「权限管理」中启用机器人收发私聊消息所需权限；如果使用消息表情回应或飞书日历同步，再启用相应权限。
4. 在「事件与回调」中将订阅方式设为「长连接」，并订阅：
   - `im.message.receive_v1`：接收私聊消息；
   - `card.action.trigger`：接收卡片按钮回调。
5. 在「版本管理与发布」中创建并发布应用版本。修改权限或事件订阅后，需要重新发布版本。

> 应用凭证（App ID / App Secret）和机器人私聊会话 ID 是部署必需项，不要提交到 Git，也不要发到聊天中。

### 3. 获取本人和机器人的私聊 `chat_id`

`feishu.chat_id` 必须是本人和机器人私聊的会话 ID（以 `oc_` 开头），不是用户的 `open_id`。可以在飞书开放平台调试工具中查看，或者从机器人收到的私聊消息事件中的 `event.message.chat_id` 获取。

首次部署如果需要先验证长连接，可暂时填写 `oc_setup` 作为占位会话 ID；拿到真实 `chat_id` 后必须替换并重启。占位值只用于连接调试，无法接收正常的私聊消息。

### 4. 配置账号与参数

```bash
umask 077
cp -n config/config.example.yaml config/config.yaml
chmod 600 config/config.yaml
```

编辑 `config/config.yaml`，至少填写：

- `feishu.app_id`、`feishu.app_secret`、`feishu.chat_id`；
- `ustc.username`、`ustc.password`（本实例使用的本人账号）；
- `ustc.totp_secret` 保留空字符串即可，这是兼容字段。

其余配置可以保持模板默认值，先完成基本启动；需要时再启用：

- `secondclass.scan_on_start`：启动后定时扫描第二课堂活动；
- `secondclass.reminders.enabled`：活动开始前和结束时的提醒；
- `secondclass.calendar_sync.enabled`：同步到飞书日历（需要日历权限）；
- `secondclass.ai.enabled`：AI 活动评分（会向模型服务发送活动信息和偏好，可能产生费用，需要填写 `api_key`、`model`、`user_info`）；
- `secondclass.vacancy_monitor.enabled`、`grade.monitor_on_start`、`course_assist.report_on_start`、`course_assist.vacancy_on_start`：对应的后台任务；
- `venue_booking.enabled`：场馆后台任务（不影响手动命令）；
- `net.auto_start`：启动后自动开启网络通续订巡检；
- `session.auto_refresh`、`session.preheat_on_start`：会话保活与启动预热。

修改配置后需要重启实例生效；部分运行时状态记录在 `config/net/state.json` 等文件中，不属于配置项。

### 5. 首次启动与验证

```bash
uv run --locked --no-dev python src/main.py
```

启动日志应能看到时区固定为 `Asia/Shanghai (UTC+0800)`，以及「飞书机器人已启动」。随后在飞书里向机器人私聊发送：

- `/ping`：应收到 `pong! 🏓`；
- `/help`：查看常用命令；
- `/health`：确认后台任务状态。

验证完成后按 `Ctrl+C` 停止前台进程，再选择下面的后台运行方式。

### 6. 后台常驻运行

#### 方式 A：使用 `botctl.sh`（推荐）

```bash
./botctl.sh start
./botctl.sh status
./botctl.sh logs       # Ctrl+C 退出日志跟踪
./botctl.sh restart
./botctl.sh stop
```

`botctl.sh` 会先执行 `uv sync --locked --no-dev --inexact`，再以独立会话启动 `.venv/bin/python src/main.py`，PID 记录在 `.local_state_bak/bot.pid`，控制台输出写入 `logs/console.log`。它不会自动设置开机自启；需要开机自启时使用方式 B。

#### 方式 B：使用 systemd 用户服务（可选，开机自启）

创建 `~/.config/systemd/user/ustc-bot.service`：

```ini
[Unit]
Description=USTC Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/path/to/USTC-bot
ExecStart=/path/to/USTC-bot/.venv/bin/python /path/to/USTC-bot/src/main.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
```

把 `/path/to/USTC-bot` 替换为实际绝对路径，然后执行：

```bash
systemctl --user daemon-reload
systemctl --user enable --now ustc-bot
systemctl --user status ustc-bot
loginctl enable-linger "$USER"   # 用户退出登录后仍保持运行
```

不要同时使用 `botctl.sh` 和 systemd 启动同一个实例。

### 7. 按需启用后台功能

完成基本启动后，再按需要打开模板中的后台任务。几个常用选项：

- **会话保活**：`session.keepalive_interval_minutes`、`session.auto_refresh`；
- **成绩/选课提醒**：`grade.monitor_on_start`、`course_assist.report_on_start`、`course_assist.vacancy_on_start`；
- **第二课堂**：`secondclass.scan_on_start`、`secondclass.reminders.enabled`、`secondclass.vacancy_monitor.enabled`；
- **日历同步**：`secondclass.calendar_sync.enabled`（需要飞书日历权限）；
- **网络通**：`net.auto_start`、`net.check_time`、`net.cycle_days`、`net.scope`；
- **场馆**：`venue_booking.enabled`。

修改后执行 `./botctl.sh restart`（或重启 systemd 服务），再发送 `/health` 检查后台任务是否正常。

### 8. 更新版本

更新前建议备份 `config/config.yaml`、`data/` 和需要保留的运行记录。然后：

```bash
cd /path/to/USTC-bot
git pull --ff-only
uv sync --locked --no-dev
./botctl.sh restart
```

如果使用 systemd，把最后一行改为 `systemctl --user restart ustc-bot`。

### 9. 数据、日志与备份

- 敏感配置在 `config/config.yaml`，权限应保持 `600`；
- 运行日志在 `logs/`；
- 业务数据与缓存主要在 `data/`、`config/net/state.json` 等本机文件中；
- 这些内容只保留在部署机器上，不要提交到版本库或发送给他人；
- 迁移或重装时，备份上述配置和运行数据即可，新环境重新执行 `uv sync --locked --no-dev`。

### 10. 常见问题

- **启动提示缺少 `feishu.app_id`、`app_secret` 或 `chat_id`**：检查 `config/config.yaml` 是否填写完整，`chat_id` 是否以 `oc_` 开头且长度大于 3。
- **私聊发送 `/ping` 没有回复**：依次检查 `chat_id` 是否为本人的私聊 ID、应用可用范围是否包含本人、事件订阅是否为长连接、是否订阅了 `im.message.receive_v1`，以及应用版本是否已发布。
- **卡片按钮没有反应**：确认已订阅 `card.action.trigger` 并重新发布应用版本；回调缺少会话标识或来自其他会话时会被拒绝。
- **时区警告**：项目启动时会把进程固定为 `Asia/Shanghai`；日志中应显示 `UTC+0800`。若出现偏移警告，检查系统 tzdata。
- **登录或校园服务请求失败**：检查网络、USTC 账号密码和服务可用性；遇到超时先核对平台实际结果，不要重复提交写操作。
- **后台进程被关闭**：不要用裸 `python src/main.py &` 长期运行，改用 `./botctl.sh start` 或 systemd，并查看 `logs/`。

### 操作提醒

- 选退课、活动报名和取消、场馆订单操作、好友邀请、资料修改、每日科气值签到与网络预约等会改变平台数据。遇到超时先核对平台结果，不要重复操作。网络巡检可能恢复之前保存的启用状态。
- 二课「想去」只改偏好，「去报名」只尝试本次报名。满员后可选「只提醒我」「有空位帮我报名」或「不跟踪」；只有明确选择第二项才可能后台报名。`/sc_queue` 可查看和停止跟踪，关闭扫描不等于停止跟踪。升级前无明确授权的旧记录不执行。
- `/course_list` 查本周，`/course_list all` 查教务当前学期；不提供历史课表归档，缓存降级时会标明。
- 模板默认不开启 AI 筛选与日历同步。启用 AI 后会向指定模型服务发送活动资料和偏好，可能产生费用；AI 打分只推送 want，maybe/skip 用 `/sc_valid all` 查看。活动提醒按北京时间计算，科气值每日签到不是活动考勤。
- 日志、数据库和会话缓存留在本机。请阅读[安全说明](SECURITY.md)，不要将这些文件发到 issue 或提交到版本库。

## 开发与测试

```bash
uv sync --locked
./run_tests.sh -q
uv lock --check
```

测试使用模拟服务，不需要真实账号。详见[贡献指南](CONTRIBUTING.md)与[更新记录](CHANGELOG.md)。

## 许可

本项目自有代码采用 [MIT](LICENSE)，第三方组件见[许可声明](THIRD_PARTY_NOTICES.md)。
