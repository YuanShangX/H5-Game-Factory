import { useState } from "react";
import {
  ArrowLeft,
  Pause,
  Play,
  CircleStop,
  Layers3,
  ChevronRight,
  Gamepad2,
  ListChecks,
  Plus,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  type Task,
  type Page,
  api,
  go,
  terminal,
  message,
  useData,
  stages,
  statuses,
  modes,
  date,
  path,
  useStudio,
} from "./api";
import { BatchPanel, BatchList } from "./Batches";

export function Status({ value }: { value: string }) {
  return <span className={"status " + value}>{statuses[value] ?? value}</span>;
}
export function TaskRows({ items }: { items: Task[] }) {
  const open = useStudio((s) => s.openStart);
  if (!items.length)
    return (
      <div className="empty">
        <ListChecks />
        <b>暂无匹配任务</b>
        <p>从创意库选一个玩法，启动第一项开发任务。</p>
        <Button variant="outline" onClick={() => open([])}>
          <Plus />
          新建任务
        </Button>
      </div>
    );
  return (
    <div className="task-rows">
      {items.map((item) => (
        <a href={path("studio", item.id)} key={item.id} className="task-row">
          <span className="tile">
            <Gamepad2 size={21} />
          </span>
          <div className="task-name">
            <strong title={item.title}>{item.title}</strong>
            <small>
              {modes[item.mode]} · 需求 {item.req_no}
            </small>
          </div>
          <span className="stage">
            {item.phase === "polish" ? "精修" : "原型"} / {stages[item.stage]}
          </span>
          <Status value={item.status} />
          <time>{date(item.created_at)}</time>
          <ChevronRight size={16} />
        </a>
      ))}
    </div>
  );
}
function ManagedTask({
  item,
  refresh,
  showBatch,
}: {
  item: Task;
  refresh: () => void;
  showBatch: boolean;
}) {
  const [error, warn] = useState("");
  const [busy, wait] = useState(false);
  const [token] = useState(() => crypto.randomUUID());
  const paused = item.status === "paused";
  async function act(kind: "pause" | "resume" | "cancel") {
    if (
      busy ||
      (kind === "cancel" &&
        !window.confirm(
          "确认取消《" + item.title + "》的当前任务？已提交的费用仍会核对。",
        ))
    )
      return;
    wait(true);
    warn("");
    try {
      const res = await api<{ status: string; reason: string }>(
        "tasks/" + item.id + "/commands",
        {
          kind,
          req_no: item.req_no,
          command_id: kind === "cancel" ? crypto.randomUUID() : token,
        },
      );
      if (res.status === "rejected") warn(res.reason);
      refresh();
    } catch (e) {
      warn(message(e));
    } finally {
      wait(false);
    }
  }
  return (
    <article className="managed-task">
      <div className="managed-line">
        <a className="batch-title" href={path("studio", item.id)}>
          <span className="tile">
            <Gamepad2 size={20} />
          </span>
          <div className="task-name">
            <strong>{item.title}</strong>
            <small>
              {item.phase === "polish" ? "精修" : "原型"} · {stages[item.stage]}{" "}
              · 需求 {item.req_no}
            </small>
          </div>
        </a>
        <Status value={item.status} />
        <div className="row actions wrap">
          {showBatch && (
            <a className="inline-link" href={path("tasks", item.batch_id)}>
              <Layers3 size={15} />
              批次
            </a>
          )}
          {!terminal.includes(item.status) && (
            <>
              <Button
                size="sm"
                variant="outline"
                disabled={busy}
                onClick={() => act(paused ? "resume" : "pause")}
              >
                {paused ? <Play /> : <Pause />}
                {paused ? "继续" : "暂停"}
              </Button>
              <Button
                size="icon-sm"
                variant="ghost"
                title="取消任务"
                aria-label="取消任务"
                disabled={busy}
                onClick={() => act("cancel")}
              >
                <CircleStop />
              </Button>
            </>
          )}
          <Button
            size="sm"
            variant="secondary"
            onClick={() => go("studio", item.id)}
          >
            工作台
            <ChevronRight />
          </Button>
        </div>
      </div>
      {item.reason && <p className="task-reason">{item.reason}</p>}
      {error && <p role="alert">{error}</p>}
    </article>
  );
}

export function Tasks({ batch }: { batch: string }) {
  const listing = batch === "batches" || batch === "receipts";
  const selected = batch && !listing;
  const [filter, change] = useState("");
  const [offset, page] = useState(0);
  const { data, error, refresh } = useData<Page<Task>>(
    listing
      ? null
      : "tasks?limit=20&offset=" +
          offset +
          (filter ? "&status=" + filter : "") +
          (batch ? "&batch_id=" + encodeURIComponent(batch) : ""),
    4000,
  );
  return (
    <>
      {selected ? (
        <>
          <a className="inline-link" href={path("tasks", "batches")}>
            <ArrowLeft size={16} />
            全部批次
          </a>
          <BatchPanel id={batch} onChange={refresh} />
        </>
      ) : (
        <div className="segments task-switch">
          <button aria-pressed={!listing} onClick={() => go("tasks")}>
            所有任务
          </button>
          <button aria-pressed={listing} onClick={() => go("tasks", "batches")}>
            批次总览
          </button>
        </div>
      )}
      {listing ? (
        <BatchList needsReceipt={batch === "receipts"} />
      ) : (
        <section className="panel">
          <div className="panel-head">
            <h2>{batch ? "本批次任务" : "所有开发任务"}</h2>
            <select
              aria-label="筛选状态"
              value={filter}
              onChange={(e) => {
                page(0);
                change(e.target.value);
              }}
            >
              <option value="">全部状态</option>
              <option value="active">未结束</option>
              {Object.entries(statuses).map(([id, text]) => (
                <option key={id} value={id}>
                  {text}
                </option>
              ))}
            </select>
          </div>
          {error && <p role="alert">{error}</p>}
          {data ? (
            data.items.length ? (
              data.items.map((t) => (
                <ManagedTask
                  key={t.id + "-" + t.status + "-" + t.req_no}
                  item={t}
                  refresh={refresh}
                  showBatch={!batch}
                />
              ))
            ) : (
              <div className="empty">暂无匹配任务</div>
            )
          ) : (
            !error && <p className="p-6">正在加载…</p>
          )}
          {!!(offset || data?.more) && (
            <div className="pages">
              <Button
                variant="outline"
                disabled={!offset}
                onClick={() => page(offset - 20)}
              >
                上一页
              </Button>
              {offset / 20 + 1}
              <Button
                variant="outline"
                disabled={!data?.more}
                onClick={() => page(offset + 20)}
              >
                下一页
              </Button>
            </div>
          )}
        </section>
      )}
    </>
  );
}
