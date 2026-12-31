"""Each graph invocation owns one lease. Approval is a separate side-effect-free node."""

import asyncio
from typing import TypedDict
from uuid import UUID, uuid4

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from langsmith import tracing_context

from app.db.models.base import STAGES
from app.db.tasks import Claim
from app.errors import AppError
from app.harness.context import Harness, authorized
from app.workflow.transitions import destination, finish_step, stage_result


class State(TypedDict, total=False):
    task_id: str
    req_no: int
    step_no: int
    run_id: str
    stage: str
    phase: str
    target: str
    gate_id: str | None
    approved: str


def approval(state: State):
    decision = interrupt(
        {k: state[k] for k in ("task_id", "req_no", "step_no", "stage", "target", "gate_id")}
    )
    if decision.get("gate_id") != state["gate_id"]:
        raise AppError(409, "gate_mismatch", "确认编号不匹配")
    return {"approved": decision["approved"]}


class Workflow:
    def __init__(self, harness: Harness, saver):
        self.harness = harness
        self.sessions = harness.sessions
        graph = StateGraph(State)
        graph.add_node("approval", approval)
        for stage in STAGES:
            graph.add_node(stage, self.execute)
            graph.add_conditional_edges(
                stage, lambda s: "approval" if s.get("gate_id") else END, ["approval", END]
            )
        graph.add_conditional_edges(START, lambda s: s["stage"], list(STAGES))
        graph.add_edge("approval", END)
        self.graph = graph.compile(checkpointer=saver)

    async def execute(self, state: State):
        claim = Claim(
            UUID(state["task_id"]),
            UUID(state["run_id"]),
            state["req_no"],
            state["step_no"],
            state["stage"],
            state["phase"],
            state["run_id"],
        )
        result = await self.harness.run_step(claim)
        target = destination(claim.stage, claim.phase, result.outcome)
        gate = await asyncio.to_thread(stage_result, self.sessions, claim, result)
        return {"target": target, "gate_id": str(uuid4()) if gate else None}

    def _resume_data(self, claim: Claim):
        with self.sessions.begin() as db:
            return dict(authorized(db, claim, lock=False).resume_data)

    async def run(self, claim: Claim):
        saved = await asyncio.to_thread(self._resume_data, claim)
        config = {"configurable": {"thread_id": claim.thread_id}}
        with tracing_context(enabled=False):
            if "gate_thread" in saved:
                if not saved.get("approved") or claim.thread_id != saved["gate_thread"]:
                    raise AppError(409, "approval_pending", "等待原确认记录")
                snapshot = await self.graph.aget_state(config)
                if (
                    snapshot.values.get("task_id") != str(claim.task_id)
                    or snapshot.values.get("req_no") != claim.req_no
                    or snapshot.values.get("step_no") != claim.step_no
                    or snapshot.values.get("gate_id") != saved["gate_id"]
                ):
                    raise AppError(409, "gate_mismatch", "需核对确认检查点")
                if snapshot.values.get("approved") == saved["approved"] and not snapshot.next:
                    await asyncio.to_thread(
                        finish_step,
                        self.sessions,
                        claim,
                        snapshot.values,
                        snapshot.config["configurable"]["checkpoint_id"],
                    )
                    return
                if snapshot.config["configurable"]["checkpoint_id"] != saved[
                    "gate_checkpoint"
                ] or snapshot.next != ("approval",):
                    raise AppError(409, "gate_mismatch", "确认位置已变更，请复核")
                data = Command(resume={"gate_id": saved["gate_id"], "approved": saved["approved"]})
            else:
                data = {
                    "task_id": str(claim.task_id),
                    "run_id": str(claim.run_id),
                    "stage": claim.stage,
                    "phase": claim.phase,
                    "req_no": claim.req_no,
                    "step_no": claim.step_no,
                }
            await self.graph.ainvoke(data, config, durability="sync")
            snapshot = await self.graph.aget_state(config)
            if snapshot.next and snapshot.next != ("approval",):
                raise AppError(409, "step_incomplete", "检查点中仍有未完成节点")
            await asyncio.to_thread(
                finish_step,
                self.sessions,
                claim,
                snapshot.values,
                snapshot.config["configurable"]["checkpoint_id"],
            )
