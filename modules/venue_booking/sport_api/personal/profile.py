"""
个人信息 — 个人数据相关 API
=======================
"""
from pathlib import Path
from typing import Optional

from ..core.client import USTCSportClient


def my_orders(client: USTCSportClient, page: int = 1, scene: str = "all", partner: int = 0) -> dict:
    """我的预约记录

    Args:
        client: API 客户端
        page:   页码
        scene:  筛选场景 (all/upcoming/finished 等)
        partner: 是否只看同伴邀请 (0/1)

    Returns:
        {code, data: {list: [...], kind_list_v2: {...}}}
    """
    return client.get("/order", {"page": page, "scene": scene, "partner": partner})


def order_result(client: USTCSportClient, order_no: str) -> dict:
    """查询订单结果"""
    return client.get("/order/result/", {"order_no": order_no})


def my_current(client: USTCSportClient) -> dict:
    """个人信息"""
    return client.get("/my/current")


def my_update(client: USTCSportClient, **kwargs) -> dict:
    """更新个人信息（昵称/邮箱/手机号等）

    ⚠️ 这是**裸接口**：任何 kwargs 都会原样发给服务端。bot 侧一律走
    :func:update_profile（白名单 + 校验），不要直接调用本函数。
    """
    return client.post("/my/update", kwargs)


# /my/update 允许的字段（白名单在 modules/venue_booking/validation.py 里校验，
# 这里再做一次硬拦截，避免有人绕过校验往接口里塞任意字段）。
UPDATE_FIELDS = ("nickname", "email", "mobile", "avatar")


def update_profile(client: USTCSportClient, updates: dict) -> dict:
    """按白名单更新个人信息，一次只提交被校验通过的一个字段。

    Args:
        updates: {字段: 值}，字段只能是 UPDATE_FIELDS 里的键

    Raises:
        ValueError: 传入空字典或含白名单外的字段
    """
    if not updates:
        raise ValueError("没有要提交的字段")
    unknown = [k for k in updates if k not in UPDATE_FIELDS]
    if unknown:
        raise ValueError(f"不支持修改的字段: {', '.join(unknown)}")
    return client.post("/my/update", {k: str(v) for k, v in updates.items()})


def friend_list(client: USTCSportClient) -> dict:
    """好友列表 + 待处理请求"""
    return client.get("/friend")


def friend_search(client: USTCSportClient, keyword: str) -> dict:
    """搜索用户（按昵称/学号搜索可添加的好友）"""
    return client.get("/friend/search", {"keyword": keyword, "scene": "friend"})


def friend_request(client: USTCSportClient, player: dict) -> dict:
    """发送好友请求（直接传 player 对象，如 {id, nickname, avatar, pinyin, salary_no}）"""
    return client.post("/friend/request", player)


def friend_accept(client: USTCSportClient, request_id: int, confirm: bool = True) -> dict:
    """同意/拒绝好友请求"""
    return client.request("PUT", f"/friend/request/{request_id}",
                           {"id": request_id, "confirm": confirm})


def friend_delete(client: USTCSportClient, friend_id: int) -> dict:
    """删除好友（friend_id 在 URL 路径中）"""
    return client.post(f"/friend/delete/{friend_id}")


def news(client: USTCSportClient, page: int = 1, size: int = 20) -> dict:
    """新闻列表"""
    return client.post("/news", {"page": page, "size": size})


def news_top(client: USTCSportClient) -> dict:
    """置顶新闻"""
    return client.get("/news/top")


def message(client: USTCSportClient, page: int = 1) -> dict:
    """消息列表（GET，只传 page）"""
    return client.get("/message", {"page": page})


def overflow(client: USTCSportClient) -> dict:
    """违约记录"""
    return client.get("/overflow")


def punish(client: USTCSportClient, kind_id: int = 0, page: int = 1) -> dict:
    """惩罚/违规详情"""
    return client.get(f"/punish/{kind_id}", {"kind_id": kind_id, "page": page})


def feedback(client: USTCSportClient, content: str) -> dict:
    """提交反馈"""
    return client.post("/feedback", {"content": content})


def chart(client: USTCSportClient, tag: str = "", scene: str = "month") -> dict:
    """运动统计（GET /chart）。

    参数名以反编译记录为准是 sport_event（项目 ID），不是 sport_id。
    实测服务端对 sport_event 传非空值返回 9991（不支持单项过滤），
    因此这里只在非空时才带，单项筛选由调用方在返回的 sport_pie 上本地做。
    """
    params: dict = {"scene": scene}
    if tag:
        params["sport_event"] = tag
    return client.get("/chart", params)


def print_orders(orders: list, limit: int = None):
    """友好打印预约记录"""
    items = orders[:limit] if limit else orders
    print(f"共 {len(orders)} 条订单，显示前 {len(items)} 条：")
    print(f"  {'订单编号':<22} {'场馆':<10} {'日期':<12} {'时间':<14} {'状态':<10}")
    print(f"  {'-'*70}")
    for o in items:
        flag = o.get("order_flag_str", "")
        print(f"  {o.get('order_no', ''):<22} {o.get('kind_name', ''):<10} "
              f"{o.get('book_date_short', ''):<12} {o.get('book_time_short', ''):<14} {flag:<10}")


def print_current(client: USTCSportClient):
    """显示个人信息摘要"""
    r = my_current(client)
    data = r.get("data", {})
    if not data:
        print(f"获取失败: {r.get('message', '')}")
        return
    player = data.get("player", {})
    stats = data.get("statistics", {})
    print(f"用户: {player.get('nickname', '?')}")
    print(f"学工号: {player.get('salary_no', '?')}")
    print(f"邮箱: {player.get('email', '?')}")
    print(f"手机: {player.get('mobile', '?')}")
    print(f"本月违约: {stats.get('overflow_count_month', 0)} 次")
    print(f"累计违约: {stats.get('overflow_count', 0)} 次")
