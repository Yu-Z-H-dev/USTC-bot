"""SecondClass 与活动快照数据库行之间的转换。"""

from __future__ import annotations

import json
import time
from datetime import datetime
from typing import Any, Mapping

from pyustc.young import SecondClass
from pyustc.young.second_class import Status
from pyustc.young.filter import Department, Module


def secondclass_from_db_row(row: Mapping[str, Any]) -> SecondClass:
    """从活动快照数据库行恢复 ``SecondClass`` 实例。"""

    data: dict[str, Any] = {
        "id": row["id"],
        "itemName": row["name"],
        "itemStatus": row["status"],
        "tel": row["tel"],
        "booleanRegistration": row["applied"],
        "needSignInfo": "1" if row["need_sign_info"] else "0",
        "conceive": row["conceive"],
        "itemCategory": "1" if row["is_series"] else "0",
    }

    if row.get("create_time"):
        try:
            create_data = json.loads(row["create_time"])
            if create_data and "datetime" in create_data:
                dt = datetime.strptime(create_data["datetime"], "%Y-%m-%d %H:%M:%S")
                data["createTime"] = dt.strftime("%Y-%m-%d %H:%M:%S")
        except (json.JSONDecodeError, ValueError, KeyError):
            pass

    if row.get("apply_time"):
        try:
            apply_data = json.loads(row["apply_time"])
            if apply_data:
                if "start" in apply_data:
                    data["applySt"] = apply_data["start"]
                if "end" in apply_data:
                    data["applyEt"] = apply_data["end"]
        except (json.JSONDecodeError, KeyError):
            pass

    if row.get("hold_time"):
        try:
            hold_data = json.loads(row["hold_time"])
            if hold_data:
                if "start" in hold_data:
                    data["st"] = hold_data["start"]
                if "end" in hold_data:
                    data["et"] = hold_data["end"]
        except (json.JSONDecodeError, KeyError):
            pass

    if row.get("valid_hour") is not None:
        data["validHour"] = row["valid_hour"]

    if row.get("apply_num") is not None:
        data["applyNum"] = row["apply_num"]

    if row.get("apply_limit") is not None:
        data["peopleNum"] = row["apply_limit"]

    if row.get("module") and row["module"] != "null":
        try:
            module_data = json.loads(row["module"])
            if module_data:
                data["module"] = module_data.get("value")
                data["moduleName"] = module_data.get("text")
        except (json.JSONDecodeError, TypeError):
            pass

    if row.get("department") and row["department"] != "null":
        try:
            dept_data = json.loads(row["department"])
            if dept_data:
                data["businessDeptId"] = dept_data.get("id")
                # 双键都写：本地 fork 的 SecondClass.department 读双 s 的 bussinessDeptName，
                # 官方 PyPI 版读单 s 的 businessDeptName，两者都写防「组织单位:未知」。
                data["bussinessDeptName"] = dept_data.get("name")
                data["businessDeptName"] = dept_data.get("name")
        except (json.JSONDecodeError, TypeError):
            pass

    if row.get("labels") and row["labels"] != "null":
        try:
            labels_data = json.loads(row["labels"])
            if labels_data and isinstance(labels_data, list):
                # itemLable 是逗号串（pyustc 会 .split(",")），
                # lableNames 必须是**列表**：pyustc 的 SecondClass.labels 是
                #   map(Label, itemLable.split(","), lableNames)
                # 若这里 join 成字符串，map 会逐**字符**配对，把标签名拆成单个汉字
                # 且每轮往返进一步漂移（实测生产快照 424/424 条标签名已损坏为单字）。
                data["itemLable"] = ",".join(str(label.get("id", "")) for label in labels_data)
                data["lableNames"] = [str(label.get("name", "")) for label in labels_data]
        except (json.JSONDecodeError, TypeError):
            pass

    if row.get("children_id"):
        try:
            children_data = json.loads(row["children_id"])
            if children_data and isinstance(children_data, list):
                data["childrenIds"] = children_data
        except (json.JSONDecodeError, TypeError):
            pass

    if row.get("parent_id"):
        data["parentId"] = row["parent_id"]

    if row.get("place_info") is not None:
        data["placeInfo"] = row["place_info"]

    if row.get("participation_form") is not None:
        data["form"] = str(row["participation_form"])

    # 重叠标记虽然是「派生列」（由 update_overlap_marks 全量重算），也必须一起
    # 还原：secondclass_to_db_row 会把它写回库，若这里不读，则「从库读出 → 写回」
    # 的路径（如 upsert_all_batch 深更新）会把 is_overlap 抹成 0、overlap_reason
    # 置空。当前所有写入点后面都紧跟 update_overlap_marks() 才没暴露问题，
    # 属隐性依赖 —— 一旦新增写入路径就会静默丢掉全部【重】标签。
    data["is_overlap"] = row.get("is_overlap") or 0
    data["overlap_reason"] = row.get("overlap_reason")

    sc = SecondClass.from_dict(data)
    sc.data.clear()
    sc.data.update(data)
    return sc


def secondclass_to_db_row(
    sc: SecondClass,
    children_ids: list[str] | None = None,
    parent_id: str | None = None,
    scan_timestamp: int | None = None,
    deep_scaned: bool = False,
    deep_scaned_time: int | None = None,
) -> dict[str, Any]:
    """将 ``SecondClass`` 转为活动快照数据库行。"""

    timestamp = scan_timestamp or int(time.time())
    status_val = sc.data.get("itemStatus")
    status_code = int(status_val) if status_val is not None else None
    resolved_children_ids = _resolve_children_ids(sc, children_ids)
    resolved_parent_id = parent_id if parent_id is not None else _resolve_parent_id(sc)

    def _json_time(key):
        v = sc.data.get(key)
        if v:
            return json.dumps({"datetime": v})
        return None

    def _json_period(start_key, end_key):
        s = sc.data.get(start_key)
        e = sc.data.get(end_key)
        if s and e:
            return json.dumps({"start": s, "end": e})
        return None

    return {
        "id": sc.id,
        "name": sc.data.get("itemName") or "",
        "status": status_code,
        "create_time": _json_time("createTime"),
        "apply_time": _json_period("applySt", "applyEt"),
        "hold_time": _json_period("st", "et"),
        "tel": sc.data.get("tel") or "",
        "valid_hour": sc.data.get("validHour"),
        "apply_num": sc.data.get("applyNum"),
        "apply_limit": sc.data.get("peopleNum"),
        "applied": 1 if sc.data.get("booleanRegistration") == 1 else 0,
        "need_sign_info": 1 if sc.data.get("needSignInfo") == "1" else 0,
        "module": json.dumps(_module_to_json(sc.module)),
        "department": json.dumps(_department_to_json(sc.department)),
        "labels": json.dumps(_labels_from_data(sc)),
        "conceive": sc.data.get("conceive") or "",
        "is_series": 1 if sc.data.get("itemCategory") == "1" else 0,
        "place_info": sc.data.get("placeInfo") if sc.data.get("placeInfo") is not None else None,
        "children_id": json.dumps(resolved_children_ids) if resolved_children_ids is not None else None,
        "parent_id": resolved_parent_id,
        "scan_timestamp": timestamp,
        "deep_scaned": deep_scaned,
        "deep_scaned_time": deep_scaned_time or None,
        "participation_form": sc.data.get("form"),
        "is_overlap": sc.data.get("is_overlap", 0) if sc.data.get("is_overlap") is not None else 0,
        "overlap_reason": sc.data.get("overlap_reason"),
    }


def _module_to_json(module: Module | None) -> dict[str, str] | None:
    if module is None:
        return None
    return {"value": module.value, "text": module.text}


def _department_to_json(dept: Department | None) -> dict[str, Any] | None:
    if dept is None:
        return None
    return {"id": dept.id, "name": dept.name, "level": dept.level}


def _labels_from_data(sc: SecondClass) -> list[dict[str, str]] | None:
    """从 sc.data 直接构造标签列表，**不依赖** SecondClass.labels 属性。

    为什么必须绕开那个属性：它是
        map(Label, itemLable.split(","), lableNames)
    —— map 会**迭代** lableNames。而 young 接口返回的 lableNames 是
    **逗号分隔的字符串**（不是列表），于是每个标签 id 只配到一个汉字，
    「讲座」被拆成「讲」「座」，实测生产快照 415/415 条标签名全部损坏。
    这是上游 pyustc 的属性缺陷，纯读属性无法规避，只能在写入侧自行对齐。

    同时兼容两种入参形态（历史数据里两种都出现过）：
    - lableNames 为列表  → 直接按位配对
    - lableNames 为字符串 → 按逗号切分后配对
    """
    raw_names = sc.data.get("lableNames")
    if raw_names is None:
        return None
    names = raw_names.split(",") if isinstance(raw_names, str) else list(raw_names)
    ids = str(sc.data.get("itemLable") or "").split(",")
    return [{"id": i, "name": n} for i, n in zip(ids, names)]


def _resolve_children_ids(sc: SecondClass, children_ids: list[str] | None) -> list[str] | None:
    if children_ids is not None:
        return children_ids
    raw_children_ids = sc.data.get("childrenIds")
    if isinstance(raw_children_ids, list):
        return [str(child_id) for child_id in raw_children_ids]
    return None


def _resolve_parent_id(sc: SecondClass) -> str | None:
    parent_id = sc.data.get("parentId")
    return str(parent_id) if parent_id is not None else None
