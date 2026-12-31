import { ChevronDown, ChevronRight, ListChecks } from "lucide-react";
import { Dialog, DialogContent, DialogTrigger } from "@/components/ui/dialog";
import { StepInspection } from "./StepInspection";
import {
  date,
  stages,
  statuses,
  terminal,
  type Detail,
  type StepAttempt,
} from "./api";
import "./progress.css";

const results: Record<string, string> = {
  ready: "已就绪",
  pass: "通过",
  adjust: "调整原型",
  polish: "进入精修",
  shelve: "暂存",
  skip: "跳过",
  recommend: "推荐立项",
  repair_code: "退回开发",
  repair_assets: "退回素材",
  repair_package: "重新打包",
  review: "待复核",
};
const stopped: Record<string, string> = {
  interrupted: "已提交确认",
  obsolete: "已失效",
  expired: "租约到期",
  error: "执行出错",
};

function outcome(row: StepAttempt) {
  if (row.status !== "completed") return stopped[row.status] ?? row.status;
  if (row.approval) return "确认生效";
  return results[row.outcome ?? ""] ?? "已完成";
}

function pending(task: Detail) {
  const next = task.progress.next;
  if (next) {
    const when = {
      admission: "入选后",
      confirmation: "确认后",
      approved: "已确认，接下来",
      success: "通过后",
    }[next.when];
    const target =
      next.target === "delivered"
        ? "成品入库"
        : (stages[next.target] ?? statuses[next.target]);
    return when + " → " + target;
  }
  if (task.status === "paused") return "继续后恢复原进度";
  if (task.status === "needs_review") return "处理问题后可重试";
  if (terminal.includes(task.status)) return "本次任务已结束";
  if (task.stage === "judge") return "评审后决定精修、调整或暂存";
  return null;
}

export function StepProgress({ task }: { task: Detail }) {
  const { recent, more } = task.progress;
  return (
    <details className="step-progress">
      <summary>
        <ListChecks size={17} aria-hidden="true" />
        <div>
          <strong>
            第 {task.step_no} 步 · {stages[task.stage]}
          </strong>
          <small>{pending(task)}</small>
        </div>
        <span>步骤记录</span>
        <ChevronDown size={14} aria-hidden="true" />
      </summary>
      <ol aria-label="最近执行记录">
        {recent.map((row) => (
          <li key={row.id}>
            <Dialog>
              <DialogTrigger className="run-link">
                <span className="run-label">
                  <b>
                    第 {row.step_no} 步 · {stages[row.stage]}
                  </b>
                  <small>
                    需求 {row.req_no} ·{" "}
                    {row.phase === "polish" ? "精修" : "原型"} ·{" "}
                    {date(row.finished_at)}
                  </small>
                </span>
                <span
                  className="run-status"
                  data-state={
                    row.status !== "completed" ? row.status : row.outcome
                  }
                >
                  {outcome(row)}
                </span>
                <ChevronRight size={14} aria-hidden="true" />
              </DialogTrigger>
              <DialogContent className="dialog step-inspection inspection-dialog">
                <StepInspection task={task} row={row} outcome={outcome(row)} />
              </DialogContent>
            </Dialog>
          </li>
        ))}
      </ol>
      {!recent.length && <p>还没有已结束的执行。</p>}
      {more && <p>这里显示最近 30 次执行，更早的操作可在下方时间线查看。</p>}
    </details>
  );
}
