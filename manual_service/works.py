"""检修工单与设备占用周期领域。

建立在 :class:`manual_service.store.Store`（章节、原文版本 ``EditRevision``、
同一把 ``RLock`` 与 JSON 持久化）之上，实现现场班组共用的检修流程：

* **开单**：按「章节 + 已有原文版本」开单，把该版本的正文快照进工单，
  此后校订产生的新版本不改变本工单的依据；同时给出待签核步骤、每个步骤的
  前置步骤与所需设备条件。步骤号唯一、前置步骤必须存在、依赖图无环。
* **设备占用**：开单即一次为所有必需设备取得占用。设备当前没有占用周期
  时开启一个新周期（唯一编号，条件固定），等待设备值班员确认就绪；周期
  可被要求同一条件的多张工单共用。任一设备条件不符 / 正在交回，整张开单
  被拒，且不留下任何部分占用。
* **签核**：只有前置步骤全部签核、且本工单所需设备在本工单占用的周期里
  全部就绪时才能签核；每步只签一次，记录签核人与实际依赖的设备周期。
  某台设备已没有本工单未签的依赖步骤时，立即解除本单对它的占用。
* **停工与结案**：主动停工解除本单剩余占用、保留已签记录、之后不得再签核；
  全部步骤签完即结案。
* **交回**：周期没有占用时值班员才能开始交回，等待就绪的周期也可这样结束；
  开始交回后设备暂停接收新工单，直到值班员确认交回完成。就绪 / 开始交回 /
  交回完成都针对确切周期，跨周期迟到的操作不会改动新周期，重复操作也不会
  把阶段推进到别处。

并发一致性：所有方法都在宿主 ``Store`` 的同一把 ``RLock`` 内完成，因此
「取得占用」与「开始交回」之间的竞争一定分出先后，不会同时成立。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from .store import (
    ConflictError,
    ManualError,
    NotFoundError,
    _new_id,
    _now,
)

# 周期阶段
STAGE_AWAITING_READY = "awaiting_ready"
STAGE_READY = "ready"
STAGE_HANDING_BACK = "handing_back"
STAGE_COMPLETED = "completed"

STAGE_ZH = {
    STAGE_AWAITING_READY: "等待就绪",
    STAGE_READY: "已就绪",
    STAGE_HANDING_BACK: "交回中",
    STAGE_COMPLETED: "已交回",
}

# 工单状态
WO_OPEN = "open"
WO_CLOSED = "closed"
WO_STOPPED = "stopped"

WO_STATUS_ZH = {
    WO_OPEN: "进行中",
    WO_CLOSED: "已结案",
    WO_STOPPED: "已停工",
}


def _as_id_list(value: Any, field_name: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if not isinstance(value, (list, tuple)):
        raise ManualError(f"{field_name} 必须是字符串或字符串列表",
                          code="invalid_field")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ManualError(f"{field_name} 中的编号必须是非空字符串",
                              code="invalid_field")
        text = item.strip()
        if text not in result:
            result.append(text)
    return result


def _condition_map(value: Any) -> dict[str, str]:
    """把顶层条件声明归一为 ``equipment_id -> condition``。

    接受 ``{"eq-1": "lockout"}`` 与 ``[{"equipment_id": ..., "condition": ...}]``
    两种形式；同一设备出现两个不同条件时整单拒绝。
    """
    result: dict[str, str] = {}
    if value is None:
        return result
    items: list[tuple[Any, Any]] = []
    if isinstance(value, dict):
        items = list(value.items())
    elif isinstance(value, (list, tuple)):
        for raw in value:
            if not isinstance(raw, dict):
                raise ManualError("设备条件列表的每一项必须是对象",
                                  code="invalid_field")
            eid = (raw.get("equipment_id") or raw.get("equipment")
                   or raw.get("id"))
            cond = raw.get("condition") if "condition" in raw else raw.get(
                "required_condition")
            items.append((eid, cond))
    else:
        raise ManualError("设备条件必须是对象或对象列表", code="invalid_field")

    for eid, cond in items:
        if not isinstance(eid, str) or not eid.strip():
            raise ManualError("设备编号必须是非空字符串",
                              code="invalid_field")
        if not isinstance(cond, str) or not cond.strip():
            raise ManualError(f"设备 {eid} 的条件必须是非空字符串",
                              code="invalid_field")
        eid, cond = eid.strip(), cond.strip()
        if eid in result and result[eid] != cond:
            raise ConflictError(
                f"同一工单对设备 {eid} 只能使用一种条件："
                f"{result[eid]!r} 与 {cond!r}",
                code="mixed_equipment_condition",
                details={"equipment_id": eid,
                         "conditions": [result[eid], cond]})
        result[eid] = cond
    return result


def _find_step_cycle(edges: dict[str, list[str]]) -> Optional[list[str]]:
    """在步骤前置图里找环，返回具体环路径（含首尾重复），无环返回 None。"""
    state: dict[str, int] = {}       # 0/未访问 1/栈上 2/完成
    stack: list[str] = []

    def visit(node: str) -> Optional[list[str]]:
        state[node] = 1
        stack.append(node)
        for dep in edges.get(node, []):
            if dep not in edges:
                continue
            if state.get(dep, 0) == 1:
                idx = stack.index(dep)
                return stack[idx:] + [dep]
            if state.get(dep, 0) == 0:
                found = visit(dep)
                if found is not None:
                    return found
        stack.pop()
        state[node] = 2
        return None

    for node in edges:
        if state.get(node, 0) == 0:
            found = visit(node)
            if found is not None:
                return found
    return None


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------


@dataclass
class WorkOrderStep:
    step_id: str
    title: str
    depends_on: list[str] = field(default_factory=list)
    equipment: list[str] = field(default_factory=list)
    signed: bool = False
    signer: Optional[str] = None
    signed_at: Optional[str] = None
    #: 签核时实际依赖的设备周期：equipment_id -> cycle_id
    equipment_cycles: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "title": self.title,
            "depends_on": list(self.depends_on),
            "prerequisites": list(self.depends_on),
            "equipment": list(self.equipment),
            "signed": self.signed,
            "signer": self.signer,
            "signed_at": self.signed_at,
            "equipment_cycles": dict(self.equipment_cycles),
        }


@dataclass
class WorkOrder:
    id: str
    chapter_id: str
    chapter_title: str
    revision_id: Optional[str]
    source_version: int
    content: str
    conditions: dict[str, str]
    steps: list[WorkOrderStep]
    status: str = WO_OPEN
    created_by: str = ""
    created_at: str = field(default_factory=_now)
    closed_at: Optional[str] = None
    stopped_at: Optional[str] = None
    stop_reason: str = ""

    def step(self, step_id: str) -> Optional[WorkOrderStep]:
        for step in self.steps:
            if step.step_id == step_id:
                return step
        return None

    def required_equipment(self) -> list[str]:
        result: list[str] = []
        for step in self.steps:
            for eid in step.equipment:
                if eid not in result:
                    result.append(eid)
        return result

    def to_dict(self) -> dict[str, Any]:
        return {
            "work_order_id": self.id,
            "id": self.id,
            "chapter_id": self.chapter_id,
            "chapter_title": self.chapter_title,
            "revision_id": self.revision_id,
            "source_version": self.source_version,
            "version": self.source_version,
            "content": self.content,
            "conditions": dict(self.conditions),
            "status": self.status,
            "status_zh": WO_STATUS_ZH.get(self.status, self.status),
            "closed": self.status == WO_CLOSED,
            "stopped": self.status == WO_STOPPED,
            "created_by": self.created_by,
            "created_at": self.created_at,
            "closed_at": self.closed_at,
            "stopped_at": self.stopped_at,
            "stop_reason": self.stop_reason,
            "steps": [s.to_dict() for s in self.steps],
        }


@dataclass
class EquipmentCycle:
    id: str
    number: int
    equipment_id: str
    condition: str
    stage: str = STAGE_AWAITING_READY
    #: 仍持有本周期占用的工单编号（有序）
    holders: list[str] = field(default_factory=list)
    created_at: str = field(default_factory=_now)
    created_by: str = ""
    ready_at: Optional[str] = None
    ready_by: str = ""
    handback_started_at: Optional[str] = None
    handback_started_by: str = ""
    completed_at: Optional[str] = None
    completed_by: str = ""
    events: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self, *, include_events: bool = False) -> dict[str, Any]:
        payload = {
            "cycle_id": self.id,
            "cycle_number": self.number,
            "equipment_id": self.equipment_id,
            "condition": self.condition,
            "stage": self.stage,
            "stage_zh": STAGE_ZH.get(self.stage, self.stage),
            "ready": self.stage in (STAGE_READY, STAGE_HANDING_BACK),
            "holders": list(self.holders),
            "held_by_work_orders": list(self.holders),
            "created_at": self.created_at,
            "created_by": self.created_by,
            "ready_at": self.ready_at,
            "ready_by": self.ready_by,
            "handback_started_at": self.handback_started_at,
            "handback_started_by": self.handback_started_by,
            "completed_at": self.completed_at,
            "completed_by": self.completed_by,
            "completed": self.stage == STAGE_COMPLETED,
        }
        if include_events:
            payload["events"] = [dict(e) for e in self.events]
        return payload


@dataclass
class Equipment:
    id: str
    name: str = ""
    cycles: list[str] = field(default_factory=list)
    active_cycle_id: Optional[str] = None
    created_at: str = field(default_factory=_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "equipment_id": self.id,
            "name": self.name or self.id,
            "active_cycle_id": self.active_cycle_id,
            "cycles": list(self.cycles),
            "created_at": self.created_at,
        }


# ---------------------------------------------------------------------------
# 领域服务
# ---------------------------------------------------------------------------


class WorkOrderService:
    """检修工单、设备占用周期、就绪与交回。所有方法在宿主 RLock 内执行。"""

    def __init__(self, host: Any) -> None:
        self.host = host
        self.work_orders: dict[str, WorkOrder] = {}
        self.work_order_order: list[str] = []
        self.equipment: dict[str, Equipment] = {}
        self.cycles: dict[str, EquipmentCycle] = {}

    # ----- 持久化 -----------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        return {
            "work_orders": [self.work_orders[wid].to_dict()
                            for wid in self.work_order_order
                            if wid in self.work_orders],
            "work_order_order": list(self.work_order_order),
            "equipment": [e.to_dict() for e in self.equipment.values()],
            "cycles": [c.to_dict(include_events=True)
                       for c in self.cycles.values()],
        }

    def restore(self, data: Optional[dict[str, Any]]) -> None:
        if not data:
            return
        self.work_orders = {}
        for item in data.get("work_orders", []):
            steps = [WorkOrderStep(
                step_id=s["step_id"], title=s.get("title", ""),
                depends_on=list(s.get("depends_on")
                                or s.get("prerequisites") or []),
                equipment=list(s.get("equipment") or []),
                signed=bool(s.get("signed")),
                signer=s.get("signer"), signed_at=s.get("signed_at"),
                equipment_cycles=dict(s.get("equipment_cycles") or {}),
            ) for s in item.get("steps", [])]
            wo = WorkOrder(
                id=item.get("id") or item["work_order_id"],
                chapter_id=item["chapter_id"],
                chapter_title=item.get("chapter_title", ""),
                revision_id=item.get("revision_id"),
                source_version=int(item.get("source_version")
                                   or item.get("version") or 1),
                content=item.get("content", ""),
                conditions=dict(item.get("conditions") or {}),
                steps=steps,
                status=item.get("status", WO_OPEN),
                created_by=item.get("created_by", ""),
                created_at=item.get("created_at") or _now(),
                closed_at=item.get("closed_at"),
                stopped_at=item.get("stopped_at"),
                stop_reason=item.get("stop_reason", ""),
            )
            self.work_orders[wo.id] = wo
        order = data.get("work_order_order")
        self.work_order_order = ([wid for wid in order
                                  if wid in self.work_orders]
                                 if order is not None
                                 else list(self.work_orders))
        self.equipment = {}
        for item in data.get("equipment", []):
            eq = Equipment(
                id=item.get("equipment_id") or item["id"],
                name=item.get("name", ""),
                cycles=list(item.get("cycles") or []),
                active_cycle_id=item.get("active_cycle_id"),
                created_at=item.get("created_at") or _now())
            self.equipment[eq.id] = eq
        self.cycles = {}
        for item in data.get("cycles", []):
            cyc = EquipmentCycle(
                id=item.get("cycle_id") or item["id"],
                number=int(item.get("cycle_number")
                           or item.get("number") or 1),
                equipment_id=item["equipment_id"],
                condition=item.get("condition", ""),
                stage=item.get("stage", STAGE_AWAITING_READY),
                holders=list(item.get("holders")
                             or item.get("held_by_work_orders") or []),
                created_at=item.get("created_at") or _now(),
                created_by=item.get("created_by", ""),
                ready_at=item.get("ready_at"),
                ready_by=item.get("ready_by", ""),
                handback_started_at=item.get("handback_started_at"),
                handback_started_by=item.get("handback_started_by", ""),
                completed_at=item.get("completed_at"),
                completed_by=item.get("completed_by", ""),
                events=[dict(e) for e in item.get("events", [])],
            )
            self.cycles[cyc.id] = cyc

    def _persist_locked(self) -> None:
        self.host._persist_locked()

    # ----- 查询辅助 ---------------------------------------------------------

    def _require_work_order_locked(self, work_order_id: str) -> WorkOrder:
        wo = self.work_orders.get(work_order_id)
        if wo is None:
            raise NotFoundError(f"工单 {work_order_id} 不存在",
                                code="work_order_not_found")
        return wo

    def _require_equipment_locked(self, equipment_id: str) -> Equipment:
        eq = self.equipment.get(equipment_id)
        if eq is None:
            raise NotFoundError(f"设备 {equipment_id} 不存在",
                                code="equipment_not_found")
        return eq

    def _active_cycle_locked(self, eq: Equipment) -> Optional[EquipmentCycle]:
        if not eq.active_cycle_id:
            return None
        cycle = self.cycles.get(eq.active_cycle_id)
        if cycle is None or cycle.stage == STAGE_COMPLETED:
            return None
        return cycle

    def _cycle_summary_locked(self, cycle: EquipmentCycle) -> dict[str, Any]:
        return cycle.to_dict()

    def _equipment_dict_locked(self, eq: Equipment) -> dict[str, Any]:
        active = self._active_cycle_locked(eq)
        cycles = [self.cycles[cid].to_dict() for cid in eq.cycles
                  if cid in self.cycles]
        return {
            **eq.to_dict(),
            "active_cycle": active.to_dict() if active is not None else None,
            "current_cycle": active.to_dict() if active is not None else None,
            "condition": active.condition if active is not None else None,
            "stage": active.stage if active is not None else None,
            "stage_zh": (STAGE_ZH.get(active.stage, active.stage)
                         if active is not None else None),
            "held_by_work_orders": (list(active.holders)
                                    if active is not None else []),
            "can_start_handback": (active is not None
                                   and not active.holders),
            "cycle_history": cycles,
        }

    def _work_order_dict_locked(self, wo: WorkOrder) -> dict[str, Any]:
        equipment_rows = []
        for eid in wo.required_equipment():
            eq = self.equipment.get(eid)
            active = self._active_cycle_locked(eq) if eq else None
            equipment_rows.append({
                "equipment_id": eid,
                "condition": wo.conditions.get(eid),
                "cycle_id": active.id if active else None,
                "cycle_number": active.number if active else None,
                "stage": active.stage if active else None,
                "stage_zh": (STAGE_ZH.get(active.stage, active.stage)
                             if active else None),
                "ready": bool(active and active.stage == STAGE_READY),
                "held": bool(active and wo.id in active.holders),
            })
        signed_steps = [s.step_id for s in wo.steps if s.signed]
        return {
            **wo.to_dict(),
            "progress": {
                "total": len(wo.steps),
                "signed": len(signed_steps),
                "remaining": len(wo.steps) - len(signed_steps),
                "signed_step_ids": signed_steps,
            },
            "signatures": [{
                "step_id": s.step_id,
                "signer": s.signer,
                "signed_at": s.signed_at,
                "equipment_cycles": dict(s.equipment_cycles),
            } for s in wo.steps if s.signed],
            "equipment": equipment_rows,
        }

    def get_work_order(self, work_order_id: str) -> dict[str, Any]:
        with self.host._lock:
            return self._work_order_dict_locked(
                self._require_work_order_locked(work_order_id))

    def list_work_orders(self, status: Optional[str] = None
                         ) -> dict[str, Any]:
        with self.host._lock:
            items = [self._work_order_dict_locked(self.work_orders[wid])
                     for wid in self.work_order_order
                     if wid in self.work_orders
                     and (status is None
                          or self.work_orders[wid].status == status)]
            return {"work_orders": items, "count": len(items)}

    def get_equipment(self, equipment_id: str) -> dict[str, Any]:
        with self.host._lock:
            return self._equipment_dict_locked(
                self._require_equipment_locked(equipment_id))

    def list_equipment(self) -> dict[str, Any]:
        with self.host._lock:
            items = [self._equipment_dict_locked(e)
                     for e in self.equipment.values()]
            return {"equipment": items, "count": len(items)}

    def get_cycle(self, cycle_id: str) -> dict[str, Any]:
        with self.host._lock:
            cycle = self.cycles.get(cycle_id)
            if cycle is None:
                raise NotFoundError(f"设备周期 {cycle_id} 不存在",
                                    code="cycle_not_found")
            return {
                **cycle.to_dict(),
                "equipment": self._equipment_dict_locked(
                    self._require_equipment_locked(cycle.equipment_id)),
            }

    def register_equipment(self, equipment_id: Any, name: str = ""
                           ) -> dict[str, Any]:
        if not isinstance(equipment_id, str) or not equipment_id.strip():
            raise ManualError("equipment_id 必须是非空字符串",
                              code="missing_field")
        equipment_id = equipment_id.strip()
        with self.host._lock:
            eq = self.equipment.get(equipment_id)
            if eq is None:
                eq = Equipment(id=equipment_id, name=name or "")
                self.equipment[equipment_id] = eq
                self._persist_locked()
                return {**self._equipment_dict_locked(eq),
                        "already_registered": False}
            if name and not eq.name:
                eq.name = name
                self._persist_locked()
            return {**self._equipment_dict_locked(eq),
                    "already_registered": True}

    # ----- 开单 -------------------------------------------------------------

    @staticmethod
    def _normalise_steps_locked(raw_steps: Any
                                ) -> tuple[list[WorkOrderStep],
                                           dict[str, str]]:
        if not isinstance(raw_steps, (list, tuple)) or not raw_steps:
            raise ManualError("开单至少需要一个待签核步骤",
                              code="missing_field",
                              details={"field": "steps"})
        steps: list[WorkOrderStep] = []
        condition_hints: dict[str, str] = {}
        seen: set[str] = set()
        for idx, raw in enumerate(raw_steps):
            if not isinstance(raw, dict):
                raise ManualError(f"步骤 #{idx + 1} 必须是对象",
                                  code="invalid_field")
            step_id = raw.get("step_id") or raw.get("id") or raw.get("no")
            if not isinstance(step_id, str) or not step_id.strip():
                raise ManualError(f"步骤 #{idx + 1} 缺少 step_id",
                                  code="missing_field")
            step_id = step_id.strip()
            if step_id in seen:
                raise ConflictError(f"步骤编号 {step_id} 重复",
                                    code="duplicate_step",
                                    details={"step_id": step_id})
            seen.add(step_id)
            depends_on = _as_id_list(
                raw.get("depends_on") if "depends_on" in raw
                else raw.get("prerequisites", raw.get("prereq")),
                f"步骤 {step_id} 的前置步骤")
            # 步骤里也可以直接写「设备 -> 条件」或设备对象列表
            step_conditions = _condition_map(
                raw.get("conditions") if "conditions" in raw
                else raw.get("equipment_conditions"))
            equipment_raw = raw.get("equipment", [])
            equipment: list[str] = []
            if isinstance(equipment_raw, dict):
                # {"eq-1": "lockout"} 形式
                for eid, cond in _condition_map(equipment_raw).items():
                    if eid not in equipment:
                        equipment.append(eid)
                    if eid in step_conditions and step_conditions[eid] != cond:
                        raise ConflictError(
                            f"同一工单对设备 {eid} 只能使用一种条件",
                            code="mixed_equipment_condition")
                    step_conditions.setdefault(eid, cond)
            elif isinstance(equipment_raw, (list, tuple)):
                for item in equipment_raw:
                    if isinstance(item, str):
                        if item.strip() and item.strip() not in equipment:
                            equipment.append(item.strip())
                    elif isinstance(item, dict):
                        eid = (item.get("equipment_id") or item.get("id")
                               or item.get("equipment"))
                        if not isinstance(eid, str) or not eid.strip():
                            raise ManualError(
                                f"步骤 {step_id} 的设备条目缺少 equipment_id",
                                code="invalid_field")
                        eid = eid.strip()
                        if eid not in equipment:
                            equipment.append(eid)
                        cond = item.get("condition")
                        if cond is not None:
                            if not isinstance(cond, str) or not cond.strip():
                                raise ManualError(
                                    f"设备 {eid} 的条件必须是非空字符串",
                                    code="invalid_field")
                            cond = cond.strip()
                            if (eid in step_conditions
                                    and step_conditions[eid] != cond):
                                raise ConflictError(
                                    f"同一工单对设备 {eid} 只能使用一种条件",
                                    code="mixed_equipment_condition")
                            step_conditions.setdefault(eid, cond)
                    else:
                        raise ManualError(
                            f"步骤 {step_id} 的设备条目格式不正确",
                            code="invalid_field")
            elif equipment_raw is not None:
                raise ManualError(f"步骤 {step_id} 的 equipment 格式不正确",
                                  code="invalid_field")
            for eid, cond in step_conditions.items():
                if eid in condition_hints and condition_hints[eid] != cond:
                    raise ConflictError(
                        f"同一工单对设备 {eid} 只能使用一种条件："
                        f"{condition_hints[eid]!r} 与 {cond!r}",
                        code="mixed_equipment_condition",
                        details={"equipment_id": eid})
                condition_hints[eid] = cond
                if eid not in equipment:
                    equipment.append(eid)
            steps.append(WorkOrderStep(
                step_id=step_id,
                title=str(raw.get("title") or raw.get("name") or step_id),
                depends_on=depends_on,
                equipment=equipment))
        # 前置步骤必须存在
        ids = {s.step_id for s in steps}
        for step in steps:
            for dep in step.depends_on:
                if dep not in ids:
                    raise ManualError(
                        f"步骤 {step.step_id} 的前置步骤 {dep} 不存在",
                        code="unknown_prerequisite",
                        details={"step_id": step.step_id,
                                 "prerequisite": dep})
                if dep == step.step_id:
                    raise ConflictError(
                        f"步骤 {step.step_id} 不能以自己为前置步骤",
                        code="dependency_cycle",
                        details={"cycle": [step.step_id, step.step_id]})
        cycle = _find_step_cycle({s.step_id: list(s.depends_on)
                                  for s in steps})
        if cycle is not None:
            raise ConflictError("步骤前置依赖成环",
                                code="dependency_cycle",
                                details={"cycle": cycle})
        return steps, condition_hints

    def create_work_order(self, *, chapter_id: Any = None,
                          revision_id: Any = None,
                          version: Any = None,
                          conditions: Any = None,
                          steps: Any = None,
                          created_by: str = "",
                          work_order_id: Any = None) -> dict[str, Any]:
        with self.host._lock:
            if not isinstance(chapter_id, str) or not chapter_id.strip():
                raise ManualError("开单需要 chapter_id（章节）",
                                  code="missing_field")
            chapter_id = chapter_id.strip()
            chapter = self.host.chapters.get(chapter_id)
            if chapter is None:
                raise NotFoundError(f"章节 {chapter_id} 不存在",
                                    code="chapter_not_found")
            if revision_id is None and version is None:
                raise ManualError(
                    "开单需要已有原文版本：revision_id 或 version",
                    code="missing_field")
            source_version, resolved_revision_id, content = \
                self.host.offline._resolve_source_locked(
                    chapter, revision_id=revision_id, version=version)

            wo_steps, step_conditions = self._normalise_steps_locked(steps)
            declared = _condition_map(conditions)
            # 合并：步骤里显式写出的条件与顶层条件必须一致
            merged: dict[str, str] = dict(declared)
            for eid, cond in step_conditions.items():
                if eid in merged and merged[eid] != cond:
                    raise ConflictError(
                        f"同一工单对设备 {eid} 只能使用一种条件："
                        f"{merged[eid]!r} 与 {cond!r}",
                        code="mixed_equipment_condition",
                        details={"equipment_id": eid})
                merged[eid] = cond
            required = []
            for step in wo_steps:
                for eid in step.equipment:
                    if eid not in required:
                        required.append(eid)
            for eid in required:
                if eid not in merged:
                    raise ManualError(
                        f"步骤需要设备 {eid}，但没有给出该设备的条件",
                        code="missing_equipment_condition",
                        details={"equipment_id": eid})
            # 只保留本工单实际需要的设备条件
            wo_conditions = {eid: merged[eid] for eid in required}

            # ---- 先做全量占用校验，任一不满足整单拒绝（此阶段不写状态）----
            plans: list[tuple[str, Optional[EquipmentCycle]]] = []
            for eid in required:
                eq = self.equipment.get(eid)
                if eq is None:
                    plans.append((eid, None))
                    continue
                active = self._active_cycle_locked(eq)
                if active is None:
                    plans.append((eid, None))
                    continue
                if active.condition != merged[eid]:
                    raise ConflictError(
                        f"设备 {eid} 当前周期 {active.id} 的条件是 "
                        f"{active.condition!r}，与本工单要求的 "
                        f"{merged[eid]!r} 不同，须等当前周期交回",
                        code="equipment_condition_conflict",
                        details={"equipment_id": eid,
                                 "required_condition": merged[eid],
                                 "active_cycle_id": active.id,
                                 "active_condition": active.condition,
                                 "active_stage": active.stage})
                if active.stage == STAGE_HANDING_BACK:
                    raise ConflictError(
                        f"设备 {eid} 正在交回（周期 {active.id}），"
                        "暂停接收新工单",
                        code="equipment_handing_back",
                        details={"equipment_id": eid,
                                 "active_cycle_id": active.id})
                plans.append((eid, active))

            # ---- 原子生效：开周期 / 加入现有周期 ----
            if work_order_id is not None:
                if not isinstance(work_order_id, str) or \
                        not work_order_id.strip():
                    raise ManualError("work_order_id 必须是非空字符串",
                                      code="invalid_field")
                work_order_id = work_order_id.strip()
                if work_order_id in self.work_orders:
                    raise ConflictError(
                        f"工单 {work_order_id} 已存在",
                        code="work_order_exists",
                        details={"work_order_id": work_order_id})
            else:
                work_order_id = _new_id("wo")

            for eid, active in plans:
                eq = self.equipment.get(eid)
                if eq is None:
                    eq = Equipment(id=eid)
                    self.equipment[eid] = eq
                if active is None:
                    cycle = EquipmentCycle(
                        id=_new_id("cyc"), number=len(eq.cycles) + 1,
                        equipment_id=eid, condition=merged[eid],
                        created_by=created_by or "")
                    cycle.events.append({
                        "type": "cycle_opened", "at": cycle.created_at,
                        "by": created_by or "", "work_order_id": work_order_id,
                        "detail": f"条件 {merged[eid]}"})
                    self.cycles[cycle.id] = cycle
                    eq.cycles.append(cycle.id)
                    eq.active_cycle_id = cycle.id
                    active = cycle
                if work_order_id not in active.holders:
                    active.holders.append(work_order_id)
                active.events.append({
                    "type": "hold_acquired", "at": _now(),
                    "by": created_by or "", "work_order_id": work_order_id})

            wo = WorkOrder(
                id=work_order_id, chapter_id=chapter_id,
                chapter_title=chapter.title,
                revision_id=resolved_revision_id,
                source_version=source_version, content=content,
                conditions=wo_conditions, steps=wo_steps,
                created_by=created_by or "")
            self.work_orders[wo.id] = wo
            self.work_order_order.append(wo.id)
            self._persist_locked()
            return self._work_order_dict_locked(wo)

    # ----- 签核 -------------------------------------------------------------

    def _release_hold_locked(self, wo: WorkOrder, equipment_id: str,
                             reason: str) -> None:
        eq = self.equipment.get(equipment_id)
        active = self._active_cycle_locked(eq) if eq else None
        if active is None or wo.id not in active.holders:
            return
        active.holders.remove(wo.id)
        active.events.append({
            "type": "hold_released", "at": _now(), "by": wo.id,
            "work_order_id": wo.id, "detail": reason})

    def sign_step(self, work_order_id: str, step_id: str,
                  signer: str = "") -> dict[str, Any]:
        with self.host._lock:
            wo = self._require_work_order_locked(work_order_id)
            if wo.status == WO_STOPPED:
                raise ConflictError(
                    f"工单 {wo.id} 已停工，不能再签核",
                    code="work_order_stopped")
            if wo.status == WO_CLOSED:
                raise ConflictError(
                    f"工单 {wo.id} 已结案",
                    code="work_order_closed")
            step = wo.step(step_id)
            if step is None:
                raise NotFoundError(
                    f"工单 {wo.id} 没有步骤 {step_id}",
                    code="step_not_found")
            if step.signed:
                raise ConflictError(
                    f"步骤 {step_id} 已签核，每步只能签核一次",
                    code="step_already_signed",
                    details={"step_id": step_id,
                             "signed_at": step.signed_at,
                             "signer": step.signer})
            unsigned = [dep for dep in step.depends_on
                        if wo.step(dep) is not None
                        and not wo.step(dep).signed]
            if unsigned:
                raise ConflictError(
                    f"步骤 {step_id} 的前置步骤尚未签核：{unsigned}",
                    code="prerequisite_unsigned",
                    details={"step_id": step_id,
                             "unsigned_prerequisites": unsigned})
            not_ready = []
            cycle_ids: dict[str, str] = {}
            for eid in step.equipment:
                eq = self.equipment.get(eid)
                active = self._active_cycle_locked(eq) if eq else None
                if active is None or wo.id not in active.holders:
                    not_ready.append({"equipment_id": eid,
                                      "reason": "not_held",
                                      "cycle_id": None,
                                      "stage": None})
                    continue
                if active.stage != STAGE_READY:
                    not_ready.append({"equipment_id": eid,
                                      "reason": "not_ready",
                                      "cycle_id": active.id,
                                      "stage": active.stage})
                    continue
                cycle_ids[eid] = active.id
            if not_ready:
                raise ConflictError(
                    f"步骤 {step_id} 所需设备尚未全部就绪",
                    code="equipment_not_ready",
                    details={"step_id": step_id,
                             "equipment": not_ready})
            signed_at = _now()
            step.signed = True
            step.signer = signer or ""
            step.signed_at = signed_at
            step.equipment_cycles = dict(cycle_ids)
            # 某设备已没有本单未签的依赖步骤 -> 立即解除本单对它的占用
            for eid in step.equipment:
                still_needed = any(
                    (not s.signed) and eid in s.equipment for s in wo.steps)
                if not still_needed:
                    self._release_hold_locked(
                        wo, eid, f"步骤 {step_id} 签核后本单不再依赖")
            if all(s.signed for s in wo.steps):
                wo.status = WO_CLOSED
                wo.closed_at = signed_at
                for eid in wo.required_equipment():
                    self._release_hold_locked(wo, eid, "工单结案")
            self._persist_locked()
            return self._work_order_dict_locked(wo)

    def stop_work_order(self, work_order_id: str, reason: str = "",
                        stopped_by: str = "") -> dict[str, Any]:
        with self.host._lock:
            wo = self._require_work_order_locked(work_order_id)
            if wo.status == WO_CLOSED:
                raise ConflictError(f"工单 {wo.id} 已结案，不能停工",
                                    code="work_order_closed")
            if wo.status == WO_STOPPED:
                # 重复停工幂等，不改变已签记录
                return self._work_order_dict_locked(wo)
            wo.status = WO_STOPPED
            wo.stopped_at = _now()
            wo.stop_reason = reason or ""
            for eid in wo.required_equipment():
                self._release_hold_locked(
                    wo, eid, f"工单停工（{stopped_by or '未署名'}）")
            self._persist_locked()
            return self._work_order_dict_locked(wo)

    # ----- 设备周期：就绪 / 开始交回 / 交回完成 ------------------------------

    def _target_cycle_locked(self, equipment_id: str,
                             cycle_id: Any) -> EquipmentCycle:
        eq = self._require_equipment_locked(equipment_id)
        active = self._active_cycle_locked(eq)
        if cycle_id is None:
            if active is None:
                raise NotFoundError(
                    f"设备 {equipment_id} 当前没有占用周期",
                    code="no_active_cycle")
            return active
        if not isinstance(cycle_id, str) or not cycle_id.strip():
            raise ManualError("cycle_id 必须是非空字符串",
                              code="invalid_field")
        cycle_id = cycle_id.strip()
        cycle = self.cycles.get(cycle_id)
        if cycle is None or cycle.equipment_id != equipment_id:
            raise NotFoundError(
                f"设备 {equipment_id} 没有周期 {cycle_id}",
                code="cycle_not_found")
        if active is not None and active.id == cycle.id:
            return cycle
        # 跨周期迟到（或已完成周期）的操作：明确拒绝，绝不改动当前周期
        raise ConflictError(
            f"周期 {cycle.id} 不是设备 {equipment_id} 的当前周期"
            + (f"（当前周期 {active.id}）" if active is not None
               else "（设备当前没有占用周期）"),
            code="stale_cycle",
            details={"equipment_id": equipment_id,
                     "requested_cycle_id": cycle.id,
                     "requested_stage": cycle.stage,
                     "active_cycle_id": active.id if active else None})

    def mark_cycle_ready(self, equipment_id: str, cycle_id: Any = None,
                         confirmed_by: str = "") -> dict[str, Any]:
        with self.host._lock:
            if not isinstance(equipment_id, str) or not equipment_id.strip():
                raise ManualError("需要 equipment_id", code="missing_field")
            cycle = self._target_cycle_locked(equipment_id.strip(), cycle_id)
            if cycle.stage == STAGE_AWAITING_READY:
                cycle.stage = STAGE_READY
                cycle.ready_at = _now()
                cycle.ready_by = confirmed_by or ""
                cycle.events.append({
                    "type": "ready", "at": cycle.ready_at,
                    "by": confirmed_by or "", "cycle_id": cycle.id})
                self._persist_locked()
            elif cycle.stage in (STAGE_READY, STAGE_HANDING_BACK):
                # 重复确认就绪：幂等，不推进到别的阶段
                pass
            else:
                raise ConflictError(
                    f"周期 {cycle.id} 阶段为 {cycle.stage}，不能标记就绪",
                    code="invalid_cycle_transition",
                    details={"cycle_id": cycle.id, "stage": cycle.stage})
            return self._equipment_dict_locked(
                self._require_equipment_locked(cycle.equipment_id))

    def start_handback(self, equipment_id: str, cycle_id: Any = None,
                       started_by: str = "") -> dict[str, Any]:
        with self.host._lock:
            if not isinstance(equipment_id, str) or not equipment_id.strip():
                raise ManualError("需要 equipment_id", code="missing_field")
            cycle = self._target_cycle_locked(equipment_id.strip(), cycle_id)
            if cycle.stage == STAGE_HANDING_BACK:
                # 重复开始交回：幂等，不再推进
                return self._equipment_dict_locked(
                    self._require_equipment_locked(cycle.equipment_id))
            if cycle.stage == STAGE_COMPLETED:
                raise ConflictError(
                    f"周期 {cycle.id} 已交回完成",
                    code="invalid_cycle_transition",
                    details={"cycle_id": cycle.id, "stage": cycle.stage})
            if cycle.holders:
                raise ConflictError(
                    f"周期 {cycle.id} 仍被工单占用，不能开始交回："
                    f"{cycle.holders}",
                    code="equipment_in_use",
                    details={"cycle_id": cycle.id,
                             "holders": list(cycle.holders)})
            cycle.stage = STAGE_HANDING_BACK
            cycle.handback_started_at = _now()
            cycle.handback_started_by = started_by or ""
            cycle.events.append({
                "type": "handback_started", "at": cycle.handback_started_at,
                "by": started_by or "", "cycle_id": cycle.id})
            self._persist_locked()
            return self._equipment_dict_locked(
                self._require_equipment_locked(cycle.equipment_id))

    def complete_handback(self, equipment_id: str, cycle_id: Any = None,
                          confirmed_by: str = "") -> dict[str, Any]:
        with self.host._lock:
            if not isinstance(equipment_id, str) or not equipment_id.strip():
                raise ManualError("需要 equipment_id", code="missing_field")
            equipment_id = equipment_id.strip()
            eq = self._require_equipment_locked(equipment_id)
            active = self._active_cycle_locked(eq)
            if cycle_id is not None:
                if not isinstance(cycle_id, str) or not cycle_id.strip():
                    raise ManualError("cycle_id 必须是非空字符串",
                                      code="invalid_field")
                requested = self.cycles.get(cycle_id.strip())
                if requested is None or requested.equipment_id != equipment_id:
                    raise NotFoundError(
                        f"设备 {equipment_id} 没有周期 {cycle_id}",
                        code="cycle_not_found")
                if requested.stage == STAGE_COMPLETED:
                    # 对确切周期的重复完成：幂等
                    return self._equipment_dict_locked(eq)
                if active is None or requested.id != active.id:
                    raise ConflictError(
                        f"周期 {requested.id} 不是设备 {equipment_id} 的"
                        "当前周期，迟到的交回完成不生效",
                        code="stale_cycle",
                        details={
                            "equipment_id": equipment_id,
                            "requested_cycle_id": requested.id,
                            "active_cycle_id": active.id if active else None})
            else:
                if active is None:
                    raise NotFoundError(
                        f"设备 {equipment_id} 当前没有占用周期",
                        code="no_active_cycle")
            cycle = active
            if cycle.stage != STAGE_HANDING_BACK:
                raise ConflictError(
                    f"周期 {cycle.id} 尚未开始交回，不能确认交回完成",
                    code="invalid_cycle_transition",
                    details={"cycle_id": cycle.id, "stage": cycle.stage})
            cycle.stage = STAGE_COMPLETED
            cycle.completed_at = _now()
            cycle.completed_by = confirmed_by or ""
            cycle.events.append({
                "type": "handback_completed", "at": cycle.completed_at,
                "by": confirmed_by or "", "cycle_id": cycle.id})
            eq.active_cycle_id = None
            self._persist_locked()
            return self._equipment_dict_locked(eq)


# ---------------------------------------------------------------------------
# 入口便捷别名（供 HTTP 层按需使用）
# ---------------------------------------------------------------------------

STAGES = {
    STAGE_AWAITING_READY,
    STAGE_READY,
    STAGE_HANDING_BACK,
    STAGE_COMPLETED,
}
