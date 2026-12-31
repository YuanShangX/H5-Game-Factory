import { useEffect, useRef, useState } from "react";
import {
  ArrowLeft,
  Check,
  Pause,
  Play,
  CircleStop,
  Send,
  History,
  LoaderCircle,
  AlertCircle,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  amount,
  api,
  type Detail,
  type EventItem,
  type Page,
  type Task,
  useStudio,
  message,
  path,
  stages,
  terminal,
  useData,
} from "./api";
import { Status, TaskRows } from "./Tasks";
import { PlanPanel } from "./PlanPanel";
import { Playground } from "./Playground";
import { ReportPanel } from "./ReportPanel";
import { ContinueGame } from "./ContinueGame";
import { StepProgress } from "./StepProgress";

import { DecisionView, TaskEvent } from "./Activity";
const RECENT_EVENTS = 300;
const HISTORY_PAGE = 100;

// Query an exact interval. A concurrent insert must never shift a history page.
async function readRange(
  id: string,
  after: number,
  through: number,
  signal?: AbortSignal,
) {
  const count = through - after;
  const rows = await api<EventItem[]>(
    `tasks/${id}/events?after=${after}&limit=${count}`,
    undefined,
    signal,
  );
  if (
    rows.length !== count ||
    rows.some((e, i) => e.task_id !== id || e.seq !== after + i + 1)
  ) {
    throw new Error("任务事件不连续，请重试");
  }
  return rows;
}

function Timeline({
  events,
  loadOlder,
}: {
  events: EventItem[];
  loadOlder: () => Promise<void>;
}) {
  const [loading, wait] = useState(false);
  const [error, fail] = useState("");
  const oldest = events[0]?.seq ?? 0;
  return (
    <div className="timeline">
      {[...events].reverse().map((e) => (
        <TaskEvent key={e.seq} item={e} />
      ))}
      {oldest > 1 && (
        <Button
          variant="outline"
          disabled={loading}
          onClick={async () => {
            wait(true);
            fail("");
            try {
              await loadOlder();
            } catch (e) {
              fail(message(e));
            } finally {
              wait(false);
            }
          }}
        >
          加载更早的记录
        </Button>
      )}
      {error && <p role="alert">{error}</p>}
    </div>
  );
}
function useTask(id: string) {
  const [task, setTask] = useState<Detail>();
  const synced = useRef(0);
  const capacity = useRef(RECENT_EVENTS);
  const [connected, online] = useState(false);
  const [error, fail] = useState("");
  const [key, reload] = useState(0);
  async function loadOlder() {
    const first = task?.events[0]?.seq;
    if (!first || first <= 1) return;
    const through = first - 1;
    const rows = await readRange(
      id,
      Math.max(0, through - HISTORY_PAGE),
      through,
    );
    capacity.current += HISTORY_PAGE;
    setTask((current) => {
      // A new burst may already have moved the window beyond the requested page.
      if (!current || current.events[0]?.seq !== first) return current;
      return { ...current, events: [...rows, ...current.events] };
    });
  }
  useEffect(() => {
    const abort = new AbortController();
    let source: EventSource | undefined;
    let cursor = 0;
    let timer: number | undefined;
    let busy = false;
    let dirty = false;
    async function sync() {
      if (busy) {
        dirty = true;
        return;
      }
      busy = true;
      try {
        const next = await api<Detail>("tasks/" + id, undefined, abort.signal);
        if (abort.signal.aborted) return;
        // SSE may catch up faster than the detail endpoint's latest 100 events.
        // Bridge the gap once, retaining a bounded tail after a long disconnect.
        const through = (next.events[0]?.seq ?? 1) - 1;
        const after = Math.max(synced.current, next.seq - RECENT_EVENTS);
        if (synced.current && through > after) {
          const missing = await readRange(id, after, through, abort.signal);
          if (abort.signal.aborted) return;
          next.events = [...missing, ...next.events];
        }
        synced.current = next.seq;
        const limit = capacity.current;
        setTask((old) => {
          const first = next.events[0]?.seq;
          if (!old || !first || old.seq > next.seq || old.seq < first - 1)
            return next;
          const prefix = old.events.filter((e) => e.seq < first);
          const events = [...prefix, ...next.events].slice(-limit);
          return { ...next, events };
        });
        fail("");
        if (terminal.includes(next.status)) {
          source?.close();
          online(false);
          return;
        }
        if (!source) {
          cursor = next.seq;
          source = new EventSource(
            "/api/tasks/" + id + "/stream?after=" + cursor,
          );
          source.onopen = () => online(true);
          source.onerror = () => online(false);
          source.onmessage = (e) => {
            const item: EventItem = JSON.parse(e.data);
            if (item.task_id !== id || item.seq <= cursor) return;
            if (item.seq !== cursor + 1) {
              source?.close();
              source = undefined;
              void sync();
              return;
            }
            cursor = item.seq;
            if (!timer)
              timer = window.setTimeout(() => {
                timer = undefined;
                void sync();
              }, 180);
          };
          source.addEventListener("closed", () => {
            source?.close();
            online(false);
            void sync();
          });
        }
      } catch (e) {
        if (!abort.signal.aborted) {
          fail(message(e));
          timer = window.setTimeout(() => {
            timer = undefined;
            void sync();
          }, 3000);
        }
      } finally {
        busy = false;
        if (dirty && !abort.signal.aborted) {
          dirty = false;
          void sync();
        }
      }
    }
    void sync();
    return () => {
      abort.abort();
      source?.close();
      clearTimeout(timer);
    };
  }, [id, key]);
  return {
    task,
    connected,
    error,
    loadOlder,
    refresh: () => reload((k) => k + 1),
  };
}

function StudioTask({ id }: { id: string }) {
  const { task, connected, error, refresh, loadOlder } = useTask(id);
  const [tab, setTab] = useState("进度");
  const [draft, write] = useState("");
  const [continuing, openContinue] = useState(false);
  const [locked, lock] = useState("");
  const [problem, warn] = useState("");
  const [busy, working] = useState(false);
  const [confirmed, confirmSettings] = useState("");
  const review = task?.status === "needs_review";
  const available = useData<{
    revision: string;
    configured: boolean;
    options: { llm_model: string };
  }>(review ? "system/settings" : null, 15000);
  const reference = available.data?.revision + "/" + task?.seq;
  const replaceSettings = review && confirmed === reference;
  const retry = useRef<{ key: string; id: string } | null>(null);
  const selected = useStudio((s) => s.selected[id]);
  const choose = useStudio((s) => s.choose);
  if (!task)
    return <div className="panel empty">{error || "正在读取任务…"}</div>;
  const pinned = task.builds.some((b) => b.id === selected);
  const build = pinned && selected ? selected : task.default_build_id;
  const done = terminal.includes(task.status);
  const version = task.builds.find((v) => v.id === build);
  const paused = task.status === "paused";
  async function send(kind: string) {
    if (!task || busy) return;
    if (
      kind === "cancel" &&
      !window.confirm("确定取消当前任务？已生成的文件和费用记录将保留。")
    )
      return;
    const input = {
      kind,
      req_no: task.req_no,
      viewed_build_id: build,
      gate_id: kind === "approve" ? task.gate_id : null,
      settings_revision:
        kind === "resolve" && replaceSettings
          ? available.data?.revision
          : undefined,
      text: ["change", "resolve"].includes(kind) ? draft.trim() : "",
      locked:
        kind === "change"
          ? locked
              .split("\n")
              .map((v) => v.trim())
              .filter(Boolean)
          : [],
    };
    const key = JSON.stringify(input);
    if (retry.current?.key !== key)
      retry.current = { key, id: crypto.randomUUID() };
    working(true);
    warn("");
    try {
      const res = await api<{ status: string; reason: string }>(
        "tasks/" + id + "/commands",
        { ...input, command_id: retry.current.id },
      );
      retry.current = null;
      if (res.status === "rejected") warn(res.reason);
      else if (input.text) {
        confirmSettings("");
        write("");
        lock("");
      }
      refresh();
    } catch (e) {
      if (input.settings_revision) {
        confirmSettings("");
        available.refresh();
      }
      warn(message(e));
    } finally {
      working(false);
    }
  }
  return (
    <>
      <section className="panel studio-head">
        <a href={path("tasks", task.batch_id)} title="返回本批次">
          <ArrowLeft size={18} />
        </a>
        <div className="task-name">
          <h2 title={task.title}>{task.title}</h2>
          <small>
            需求 {task.req_no} · {task.phase === "prototype" ? "原型" : "精修"}{" "}
            · {stages[task.stage]}
          </small>
        </div>
        <Status value={task.status} />
        {!done && (
          <div className="row">
            <Button
              size="sm"
              variant="outline"
              disabled={busy}
              onClick={() => send(paused ? "resume" : "pause")}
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
              onClick={() => send("cancel")}
            >
              <CircleStop />
            </Button>
          </div>
        )}
      </section>
      <section className="studio-grid">
        <div className="panel preview">
          <Playground
            task={task}
            current={build}
            pinned={pinned}
            choose={(key) => choose(id, key)}
          />
          <div className="foot">
            <a className="inline-link" href={path("tasks", task.batch_id)}>
              批次预算
            </a>
            <span>
              累计 {amount(task.spent)} {task.currency}
            </span>
            {amount(task.reserved) !== "0" && (
              <span>预留 {amount(task.reserved)}</span>
            )}
            {build && !done && (
              <Button
                variant="outline"
                size="sm"
                onClick={() => send("rollback")}
              >
                <History />
                以此版回退
              </Button>
            )}
            {done && version?.kind === "zip" && (
              <a className="inline-link" href={path("releases", version.id)}>
                查看成品
              </a>
            )}
            {done && version && (
              <Button
                variant="outline"
                size="sm"
                onClick={() => openContinue(true)}
              >
                继续开发
              </Button>
            )}
            {continuing && version && (
              <ContinueGame
                base={{
                  title: task.title,
                  task_id: id,
                  id: version.id,
                  version: version.version,
                }}
                close={() => openContinue(false)}
              />
            )}
          </div>
        </div>
        <div className="panel inspector">
          <div className="tabs">
            {["进度", "需求", "方案", "实测"].map((t) => (
              <button
                aria-pressed={t === tab}
                key={t}
                onClick={() => setTab(t)}
              >
                {t}
              </button>
            ))}
            {!done && (
              <small className="ml-auto">
                {connected ? "实时连接" : "连接中…"}
              </small>
            )}
          </div>
          {task.reason && (
            <div className="notice">
              <AlertCircle size={16} />
              <span>
                {review && task.stage === "evaluate" && "评估未完成 · "}
                {task.reason}
              </span>
              {task.status === "waiting_approval" && (
                <Button
                  size="sm"
                  onClick={() => send("approve")}
                  disabled={busy}
                >
                  <Check />
                  确认
                </Button>
              )}
            </div>
          )}
          <div className="scroll-area">
            {tab === "进度" ? (
              <>
                {task.progress && <StepProgress task={task} />}
                <Timeline events={task.events} loadOlder={loadOlder} />
              </>
            ) : tab === "需求" ? (
              <div className="text-panel">
                <h3>本次要求</h3>
                <p>{task.instruction}</p>
                {task.locked.length > 0 && (
                  <>
                    <h3>锁定约束</h3>
                    <p>{task.locked.join("\n")}</p>
                  </>
                )}
                {task.decisions.map((d) => (
                  <DecisionView key={d.run_id} decision={d} />
                ))}
              </div>
            ) : tab === "实测" ? (
              <>
                {version && version.task_id !== id && (
                  <p className="report-note">
                    v{version.version} 来自
                    <a
                      className="inline-link"
                      href={path("studio", version.task_id)}
                    >
                      另一个任务
                    </a>
                    ，下方显示该任务的实测记录。
                  </p>
                )}
                <ReportPanel
                  task={version?.task_id ?? id}
                  viewed={build}
                  key={build}
                />
              </>
            ) : task.plan || task.pending_plan ? (
              <PlanPanel
                task={task}
                build={build}
                refresh={refresh}
                key={task.plan_id}
              />
            ) : (
              <p className="p-6">暂无已冻结的策划方案。</p>
            )}
          </div>
          {(error || problem) && <p role="alert">{problem || error}</p>}
          {!done && (
            <div className="composer">
              <textarea
                aria-label="追加要求"
                rows={2}
                value={draft}
                onChange={(e) => write(e.target.value)}
                placeholder={
                  review
                    ? "说明已核对的内容，或提出新要求"
                    : "告诉 AI 想修改什么…"
                }
              />
              <details>
                <summary>锁定约束</summary>
                <textarea
                  rows={2}
                  value={locked}
                  onChange={(e) => lock(e.target.value)}
                  placeholder="每行一条，需要一直保留的规则"
                />
              </details>
              {review && (
                <div className="review-settings">
                  <small>
                    重试可能产生新费用。请先在
                    <a
                      className="inline-link"
                      href={path("tasks", task.batch_id)}
                    >
                      批次详情
                    </a>
                    核对原操作与剩余预算。
                  </small>
                  {available.data?.configured ? (
                    <label>
                      <input
                        type="checkbox"
                        checked={replaceSettings}
                        disabled={busy || !!task.gate_id}
                        onChange={(e) => {
                          warn("");
                          confirmSettings(e.target.checked ? reference : "");
                        }}
                      />
                      <span>
                        重试时改用当前模型和运行设置（
                        {available.data.options.llm_model}）
                      </span>
                    </label>
                  ) : (
                    available.data && (
                      <small>
                        新配置尚缺文本模型或密钥，前往
                        <a className="inline-link" href={path("settings")}>
                          系统设置
                        </a>
                        补全。
                      </small>
                    )
                  )}
                </div>
              )}
              <div className="row justify-end">
                {review && (
                  <Button
                    variant="outline"
                    size="sm"
                    disabled={busy || !draft.trim()}
                    onClick={() => send("resolve")}
                  >
                    已复核，重试
                  </Button>
                )}
                <Button
                  size="sm"
                  disabled={busy || !draft.trim()}
                  onClick={() => send("change")}
                >
                  {busy ? <LoaderCircle /> : <Send />}追加要求
                </Button>
              </div>
            </div>
          )}
        </div>
      </section>
    </>
  );
}
export function Studio({ id }: { id: string }) {
  const { data, error } = useData<Page<Task>>(
    id ? null : "tasks?limit=30",
    5000,
  );
  return id ? (
    <StudioTask id={id} key={id} />
  ) : (
    <section className="panel">
      <div className="panel-head">
        <h2>选择开发任务</h2>
      </div>
      {data ? (
        <TaskRows items={data.items} />
      ) : (
        <p className="p-6">{error || "正在读取…"}</p>
      )}
    </section>
  );
}
