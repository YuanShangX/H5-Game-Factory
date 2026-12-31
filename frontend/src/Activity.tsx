import { useState } from "react";
import { date, stages, statuses, type Detail, type EventItem } from "./api";

const eventNames: Record<string, string> = {
  "task.created": "创建任务",
  "task.settings_changed": "已更新任务配置",
  "step.started": "开始执行",
  "operation.reserved": "预留用量",
  "operation.submitted": "已请求服务",
  "operation.succeeded": "操作完成",
  "operation.unknown": "等待核对",
  "operation.failed": "操作失败",
  "tool.started": "调用工具",
  "tool.completed": "工具完成",
  "tool.rejected": "工具请求已拒绝",
  "step.completed": "步骤完成",
  "step.error": "步骤中断",
  "step.expired": "租约到期",
  "model.streaming": "正在生成",
  "model.completed": "模型返回",
  "source.committed": "提交源码",
  "approval.required": "等待确认",
  "command.applied": "指令已生效",
  "command.rejected": "指令已拒绝",
  "receipt.checked": "已核对回执",
  "receipt.accounted": "已核对费用",
  "budget.changed": "批次预算已更新",
  "budget.resumed": "预算补足，重新排队",
  "selection.allocated": "分配名额",
  "preview.ready": "预览已就绪",
  "asset.ready": "素材就绪",
  "plan.invalid": "方案校正",
  "trial.case": "实测用例",
  "trial.motion": "三维轨迹重放",
  "plan.motion_locked": "物理基线已锁定",
  "source.restored": "恢复已核对的草稿",
  "step.discarded": "旧执行已忽略",
  "trial.visual": "视觉复核",
  "release.accepted": "成品已入库",
  "release.opened": "成品试玩",
  "repair.stalled": "修复暂停",
  "repair.local": "已登记本地修复",
  "source.patched": "已应用源码补丁",
};
const commands: Record<string, string> = {
  change: "追加要求",
  pause: "暂停",
  resume: "继续",
  cancel: "取消任务",
  approve: "确认",
  resolve: "完成复核",
  rollback: "回退版本",
};
const verdicts: Record<string, string> = {
  recommend: "推荐立项",
  skip: "跳过",
  polish: "进入精修",
  adjust: "调整原型",
  shelve: "暂存原型",
};
const criteria: Record<string, string> = {
  quality: "质量分",
  fun: "玩法乐趣",
  controls: "操作反馈",
  feasibility: "可实现性",
  risks: "风险",
  observations: "试玩观察",
  next_action: "后续建议",
  version: "试玩版本",
};
function eventText(e: EventItem) {
  const p = e.payload;
  return String(
    p.summary ||
      p.reason ||
      p.tool ||
      (p.characters
        ? "已接收 " + p.characters + " 字符"
        : p.output_tokens
          ? "输出 " + p.output_tokens + " tokens"
          : commands[String(p.command)] || stages[String(p.stage)] || ""),
  );
}

const methods: Record<string, string> = {
  draw: "程序绘制",
  image: "图像生成",
  sfx: "音效合成",
  reuse: "素材库复用",
};

function EventFields({ item }: { item: EventItem }) {
  const [raw, show] = useState(false);
  const p = item.payload;
  const result =
    p.result && typeof p.result === "object"
      ? (p.result as Record<string, unknown>)
      : {};
  const fields: [string, unknown][] = [
    ["事件序号", item.seq],
    ["需求版本", p.previous_req_no ?? p.operation_req_no ?? p.req_no],
    [
      "执行步骤",
      p.previous_step_no ??
        p.completed_step ??
        p.operation_step_no ??
        p.step_no,
    ],
    ["任务状态", statuses[String(p.status)]],
    ["下一阶段", stages[String(p.next_stage)]],
    ["文件", p.path ?? result.path],
    [
      "文件大小",
      typeof result.size === "number" ? result.size + " 字节" : null,
    ],
    [
      "源码变更",
      typeof result.changed === "boolean"
        ? result.changed
          ? "已修改"
          : "无变化"
        : null,
    ],
    [
      "构建检查",
      typeof result.ok === "boolean" ? (result.ok ? "通过" : "未通过") : null,
    ],
    ["素材说明", p.description],
    ["制作方式", methods[String(p.method)]],
    [
      "素材来源",
      typeof p.reused === "boolean"
        ? p.reused
          ? "复用已有素材"
          : "本次生成"
        : null,
    ],
    ["测试用例", p.case],
    ["测试进度", p.total && p.position ? p.position + " / " + p.total : null],
    ["输入 token", p.input_tokens],
    ["输出 token", p.output_tokens],
    ["Git 提交", p.commit],
    ["操作编号", p.operation_id],
  ];
  return (
    <div className="event-fields">
      <dl>
        {fields.map(
          ([name, value]) =>
            (typeof value === "string" || typeof value === "number") && (
              <div key={name}>
                <dt>{name}</dt>
                <dd>{value}</dd>
              </div>
            ),
        )}
      </dl>
      <button
        type="button"
        className="inline-link"
        aria-expanded={raw}
        onClick={() => show(!raw)}
      >
        {raw ? "收起事件字段" : "查看完整事件字段"}
      </button>
      {raw && <pre>{JSON.stringify(p, null, 2)}</pre>}
    </div>
  );
}

export function TaskEvent({ item: e }: { item: EventItem }) {
  const [open, expand] = useState(false);
  return (
    <details onToggle={(event) => expand(event.currentTarget.open)}>
      <summary>
        <i />
        <div>
          <strong>{eventNames[e.kind] ?? e.kind}</strong>
          <time>{date(e.created_at)}</time>
          <p>{eventText(e)}</p>
        </div>
      </summary>
      {e.kind === "asset.ready" &&
        typeof e.payload.id === "string" &&
        (String(e.payload.path).endsWith(".png") ? (
          <img
            className="max-h-32 mx-auto"
            loading="lazy"
            alt={String(e.payload.description)}
            src={"/api/assets/" + e.payload.id + "/file"}
          />
        ) : (
          <audio
            controls
            preload="none"
            className="w-full"
            src={"/api/assets/" + e.payload.id + "/file"}
          />
        ))}
      {open && <EventFields item={e} />}
    </details>
  );
}

export function DecisionView({
  decision: d,
}: {
  decision: Detail["decisions"][number];
}) {
  return (
    <div>
      <h3>
        需求 {d.req_no} · {verdicts[d.outcome] ?? d.outcome}
      </h3>
      <p>{d.rationale}</p>
      <details className="mt-2 text-sm">
        <summary className="cursor-pointer">查看决策依据</summary>
        {Object.entries(criteria).map(([key, label]) => {
          const value = d.evidence[key];
          if (value == null || (Array.isArray(value) && !value.length))
            return null;
          return (
            <p key={key}>
              <strong>{label} </strong>
              {Array.isArray(value) ? value.join(" · ") : String(value)}
            </p>
          );
        })}
      </details>
    </div>
  );
}
