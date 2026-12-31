import { useState } from "react";
import { Button } from "@/components/ui/button";
import {
  DialogHeader,
  DialogDescription,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  date,
  stages,
  useData,
  type Detail,
  type EventItem,
  type StepAttempt,
} from "./api";
import { DecisionView, TaskEvent } from "./Activity";
import { ReportPanel } from "./ReportPanel";
import { BuildChanges } from "./Playground";

const PAGE_SIZE = 100;
const routine = new Set([
  "model.streaming",
  "operation.reserved",
  "operation.submitted",
  "operation.succeeded",
]);

function RunEvents({ task, run }: { task: string; run: string }) {
  const [earlier, keep] = useState<EventItem[]>([]);
  const [compact, filter] = useState(true);
  const cursor = earlier.at(-1)?.seq ?? 0;
  const query = new URLSearchParams({
    run_id: run,
    after: String(cursor),
    limit: String(PAGE_SIZE + 1),
  });
  const { data, error, refresh } = useData<EventItem[]>(
    "tasks/" + task + "/events?" + query,
  );
  // Never reuse a task-wide response from a previous API version for an attempt.
  if (
    data?.some(
      (e, i) =>
        e.task_id !== task ||
        e.run_id !== run ||
        e.seq <= (data[i - 1]?.seq ?? cursor),
    )
  ) {
    return <p role="alert">执行记录与所选步骤不一致，请刷新工作台。</p>;
  }
  const loaded = data ? [...earlier, ...data.slice(0, PAGE_SIZE)] : earlier;
  const focused = loaded.filter((e) => !routine.has(e.kind));
  const shown = compact ? focused : loaded;
  const more = data && data.length > PAGE_SIZE;
  return (
    <section className="run-events">
      <div className="run-options">
        <b>
          执行记录 · {shown.length} 条{more ? "（已加载）" : ""}
        </b>
        {loaded.length > focused.length && (
          <label>
            <input
              type="checkbox"
              checked={!compact}
              onChange={(e) => filter(!e.target.checked)}
            />
            显示流式进度和用量明细（{loaded.length - focused.length}）
          </label>
        )}
      </div>
      <div className="timeline">
        {shown.map((e) => (
          <TaskEvent key={e.seq} item={e} />
        ))}
        {error ? (
          <div>
            <p role="alert">{error}</p>
            <Button size="sm" variant="outline" onClick={refresh}>
              重新读取
            </Button>
          </div>
        ) : !data ? (
          <p role="status">正在读取执行记录…</p>
        ) : !loaded.length ? (
          <p>本次执行没有关联事件。</p>
        ) : null}
        {more && (
          <Button variant="outline" onClick={() => keep(loaded)}>
            加载后续记录
          </Button>
        )}
      </div>
    </section>
  );
}

export function StepInspection({
  task,
  row,
  outcome,
}: {
  task: Detail;
  row: StepAttempt;
  outcome: string;
}) {
  const [expanded, show] = useState(false);
  const decision = task.decisions.find((d) => d.run_id === row.id);
  const build = task.builds.find((b) => b.run_id === row.id);
  const test =
    (row.stage === "test" || row.stage === "verify") && !row.approval;
  return (
    <>
      <DialogHeader>
        <DialogTitle>
          第 {row.step_no} 步 · {stages[row.stage]}
        </DialogTitle>
        <DialogDescription>
          需求 {row.req_no} · {row.phase === "polish" ? "精修" : "原型"} ·{" "}
          {date(row.finished_at)} · {outcome}
        </DialogDescription>
      </DialogHeader>
      <div className="inspection-body">
        {["obsolete", "expired"].includes(row.status) && (
          <p className="report-note">
            这次执行没有生效。下方仅保留当时的记录。
          </p>
        )}
        {decision && (
          <div className="text-panel">
            <DecisionView decision={decision} />
          </div>
        )}
        {(build || test) && (
          <details
            className="run-output"
            onToggle={(event) => show(event.currentTarget.open)}
          >
            <summary>
              {build
                ? "v" + build.version + " · 源码差异与引用素材"
                : "查看本次实测报告"}
            </summary>
            {expanded &&
              (build ? (
                <BuildChanges task={task.id} build={build.id} />
              ) : (
                <ReportPanel task={task.id} run={row.id} />
              ))}
          </details>
        )}
        <RunEvents task={task.id} run={row.id} />
      </div>
    </>
  );
}
