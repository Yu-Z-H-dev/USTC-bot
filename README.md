# USTC Bot

面向中国科学技术大学学生的个人飞书机器人，通过 [pyustc](https://github.com/USTC-XeF2/pyustc) 接入校园服务。本项目非校方官方应用，不提供托管账号或公共机器人。

**仅限个人自托管：每个实例必须只服务一个飞书私聊。** 本版只接受配置的私聊及其卡片回调，不支持群聊或共享实例。多个会话共用回复、推送和账号上下文会有信息串发和误操作风险；请把应用可用范围限制为本人，不要把密码发到聊天里。需要另一位使用者时，请使用独立的应用、实例、配置及运行数据。请遵守学校和服务平台的使用规则。

## 能做什么

| 模块 | 试用命令 | 用途 |
| --- | --- | --- |
| 基础 | `/ping`、`/health`、`/help all` | 测试连接、检查后台任务、查看完整用法 |
| 成绩 | `/get_grade`、`/grade_monitor` | 查询成绩、新成绩提醒 |
| 课程 | `/course_list`、`/course_search`、`/course_fit`、`/course_vacancy` | 查看最终课表、搜索、时间匹配、空位监控、选课与退课 |
| 第二课堂 | `/sc_valid`、`/sc_info`、`/sc_stats` | 筛选、报名、日历同步、学时统计和参加提醒 |
| 场馆 | `/sport_me`、`/sport_orders`、`/sport_stats` | 管理已有订单、好友及邀请，查看运动统计 |
| 网络通 | `/net start`、`/net stop` | 开关出校访问续订巡检（周期、范围在配置里） |

## 安装与配置

推荐 Linux 和 [uv](https://docs.astral.sh/uv/)，默认 Python 3.14，项目要求 Python 3.11 及以上。进入仓库根目录：

~~~bash
uv sync --locked --no-dev
# 仅首次创建，避免覆盖已有配置
umask 077
cp -n config/config.example.yaml config/config.yaml
chmod 600 config/config.yaml
~~~

1. 在[飞书开放平台](https://open.feishu.cn/)创建企业自建应用，启用机器人能力，将应用可用范围限制为本人。授予接收私聊消息和以应用身份发消息的权限；使用消息表情、日历时另授予相应权限。
2. 在 [配置模板](config/config.example.yaml) 对应的本地副本中填入 `feishu.app_id`、`feishu.app_secret` 和本人的 `ustc.username` / `ustc.password`。每个实例只使用配置的本人账号。所有凭据仅放在部署机器上。
3. 填入 `feishu.chat_id`：它是本人和机器人的私聊会话 ID（`oc_` 开头），不是用户 open_id。可从飞书开放平台调试工具或已接收私聊事件中的 `event.message.chat_id` 取得。首次配置长连接需要先启动实例时，可暂用 `oc_setup` 作为不可用的占位会话，只做连接调试；获取真实 ID 后务必替换并重启。
4. 将事件与回调的接收方式设为长连接，订阅接收消息（`im.message.receive_v1`）和卡片回传交互（`card.action.trigger`），完成应用版本发布。配置过程中若平台需要检测连接，请先运行下方启动命令。

~~~bash
uv run --locked --no-dev python src/main.py
~~~

私聊机器人发送 `/ping`，收到回复后再发送 `/help`。Linux 下也可用 `./botctl.sh start` 在后台运行，使用 `status`、`logs`、`stop` 查看或停止。两种启动方式选一种即可。

### 操作与数据

- 选退课、活动报名和取消、场馆订单操作、好友邀请、资料修改、每日科气值签到与网络预约等会改变平台数据。遇到超时先核对平台结果，不要重复操作。网络巡检可能恢复之前保存的启用状态。
- 二课「想去」只改偏好，「去报名」只尝试本次报名。满员后可选「只提醒我」「有空位帮我报名」或「不跟踪」；只有明确选择第二项才可能后台报名。`/sc_queue` 可查看和停止跟踪，关闭扫描不等于停止跟踪。升级前无明确授权的旧记录不执行。
- `/course_list` 查本周，`/course_list all` 查教务当前学期；不提供历史课表归档，缓存降级时会标明。
- 模板默认不开启 AI 筛选与日历同步。启用 AI 后会向指定模型服务发送活动资料和偏好，可能产生费用；AI 打分只推送 want，maybe/skip 用 `/sc_valid all` 查看。活动提醒按北京时间计算，科气值每日签到不是活动考勤。
- 无回复时检查会话 ID、可用范围、事件订阅和应用版本。卡片回调缺少会话标识或来自其他会话时会拒绝执行。某个业务不可用时先检查网络、账号及平台状态。
- 日志、数据库和会话缓存留在本机。请阅读 [安全说明](SECURITY.md)，不要将这些文件发到 issue 或提交到版本库。

## 开发与测试

~~~bash
uv sync --locked
./run_tests.sh -q
uv lock --check
~~~

测试使用模拟服务，不需要真实账号。详见[贡献指南](CONTRIBUTING.md)与[更新记录](CHANGELOG.md)。

## 许可

本项目自有代码采用 [MIT](LICENSE)，第三方组件见[许可声明](THIRD_PARTY_NOTICES.md)。
