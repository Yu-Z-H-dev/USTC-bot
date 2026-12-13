"""
场馆预约 — 订单管理
==================
取消、删除、同意/拒绝邀请、退出订单、签到、邀请同伴、改签查询、占用查询。

预订（POST /venue/order）与提交改签（POST /rebook/order）走小程序的
mx_request_noise 通道，参数里必须带微信云函数生成的 noise 并参与签名，
服务端还会独立校验 noise；纯 Python 端构造不出来（反编译记录里 27 次尝试全部
HTTP 418）。因此这两个写接口**有意不实现**，只保留能安全调用的查询/管理接口。
"""
from ..core.client import USTCSportClient


def cancel_order(client: USTCSportClient, order_no: str) -> dict:
    """取消订单（order_no 在 URL 路径中，不带额外参数）"""
    return client.post(f"/order/cancel/{order_no}")


def delete_order(client: USTCSportClient, order_no: str) -> dict:
    """删除订单（order_no 在 URL 路径中，不带额外参数）"""
    return client.post(f"/order/delete/{order_no}")


def check_in(client: USTCSportClient, venue_id: str) -> dict:
    """场馆签到

    2026-09-28 补回：本函数此前在裁剪 booking.py（只留 cancel/delete/join/quit）时被误删，
    而 client_wrapper.py 的 `check_in()` 仍在 `from .sport_api.venue.booking import check_in`，
    导致该方法一调用即 ImportError。实现与另一份副本
    `USTC_Venue_Booking_cli/venue/booking.py` 的 check_in 保持一致。
    """
    return client.post("/venue/check-in", {"venue_id": venue_id})


def join_order(client: USTCSportClient, order_no: str, agree: bool) -> dict:
    """同意/拒绝加入邀请"""
    return client.post(f"/order/join/{order_no}", {"agree": agree})


def quit_order(client: USTCSportClient, order_no: str) -> dict:
    """退出订单"""
    return client.post(f"/order/quit/{order_no}")


def invite_partner(client: USTCSportClient, order_no: str, player: dict) -> dict:
    """邀请好友加入订单（同伴）

    Args:
        order_no: 订单号，如 BO00000000000032
        player:   好友的 player 对象，至少含 id/nickname，建议带 salary_no/avatar
                  （POST /friend/request 也是同样的整对象约定）

    需要订单本身 can_invite；已满员/已开始/非本人订单会被服务端拒绝。
    """
    return client.post(f"/order/invite/{order_no}", {"player": player})
