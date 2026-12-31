import { useState } from "react";
import {
  ArrowRight,
  ChevronRight,
  Clock3,
  Cpu,
  Layers3,
  PencilLine,
  ReceiptText,
  RefreshCw,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
} from "@/components/ui/dialog";
import {
  amount,
  api,
  date,
  go,
  message,
  modes,
  path,
  stages,
  statuses,
  useData,
  type Mode,
  type Page,
} from "./api";

type Batch = {
  id: string;
  created_at: string;
  mode: Mode;
  selection_limit: number | null;
  titles: string[];
  counts: Record<string, number>;
  admitted: number;
  total: number;
  finished: number;
  currency: string;
  budget: string | null;
  spent: string;
  held: string;
  remaining: string | null;
  pending: number;
  receipts_due: number;
};
type Pending = {
  id: string;
  task_id: string;
  title: string;
  op_key: string;
  provider: string;
  input_hash: string;
  external_id: string | null;
  status: string;
  reserved_cost: string;
  req_no: number;
  step_no: number;
  updated_at: string;
  run_status: string;
  has_reply: boolean;
};
type BatchInfo = Batch & {
  operations: Pending[];
  capacity: number;
  adjustments: {
    command_id: string;
    budget: string | null;
    expected: string | null;
    reason: string;
    created_at: string;
  }[];
  workers: {
    task_id: string;
    worker_id: string;
    title: string;
    stage: string;
    started_at: string;
  }[];
};

function Counts({ batch }: { batch: Batch }) {
  return (
    <div className="batch-counts">
      {Object.entries(batch.counts).map(([id, n]) => (
        <span key={id} className={"status " + id}>
          {statuses[id]} {n}
        </span>
      ))}
    </div>
  );
}
function Capacity({ n }: { n: number }) {
  return (
    <span className={"capacity " + (!n ? "offline" : "")}>
      <Cpu size={15} />
      {n ? "在线并发数 " + n : "后台未连接"}
    </span>
  );
}
function Progress({ batch }: { batch: Batch }) {
  return (
    <div className="batch-progress">
      <span>
        已结束 {batch.finished} / {batch.total}
      </span>
      <progress
        aria-label="批次完成进度"
        max={Math.max(batch.total, 1)}
        value={batch.finished}
      />
    </div>
  );
}
function pendingSummary(batch: Batch) {
  const due = batch.receipts_due ?? 0;
  const active = batch.pending - due;
  return [
    due ? due + " 笔待核对" : "",
    active ? active + " 笔处理中" : "",
    "预留 " + amount(batch.held),
  ]
    .filter(Boolean)
    .join(" · ");
}

export function BatchList({ needsReceipt }: { needsReceipt: boolean }) {
  const [offset, page] = useState(0);
  const { data, error, refresh } = useData<Page<Batch> & { capacity: number }>(
    "batches?limit=12&offset=" + offset + "&needs_receipt=" + needsReceipt,
    4000,
  );
  return (
    <section className="panel batch-list">
      <div className="panel-head">
        <h2>{needsReceipt ? "待核对的批次" : "批次总览"}</h2>
        <div className="row wrap">
          <a
            className="inline-link"
            href={path("tasks", needsReceipt ? "batches" : "receipts")}
          >
            <ReceiptText size={15} />
            {needsReceipt ? "显示全部批次" : "只看待核对"}
          </a>
          {data && <Capacity n={data.capacity} />}
          <Button
            size="icon-sm"
            variant="ghost"
            aria-label="刷新批次"
            onClick={refresh}
          >
            <RefreshCw />
          </Button>
        </div>
      </div>
      {error && <p role="alert">{error}</p>}
      {data?.items.map((b) => (
        <a className="batch-row" key={b.id} href={path("tasks", b.id)}>
          <div className="batch-title">
            <span className="tile violet">
              <Layers3 size={20} />
            </span>
            <div className="task-name">
              <strong title={b.titles.join("、")}>
                {b.titles.join("、")}
                {b.total > 3 ? " 等 " + b.total + " 款" : ""}
              </strong>
              <small>
                {date(b.created_at)} · {modes[b.mode]} · 立项 {b.admitted}
                {b.selection_limit ? " / " + b.selection_limit : ""}
              </small>
            </div>
          </div>
          <div>
            <Progress batch={b} />
            <Counts batch={b} />
          </div>
          <div className="batch-cost">
            <b>
              {amount(b.spent)} {b.currency}
            </b>
            <small className={b.receipts_due ? "receipt-due" : ""}>
              {b.pending ? pendingSummary(b) : "预算 " + amount(b.budget)}
            </small>
          </div>
          <ChevronRight size={17} />
        </a>
      ))}
      {!data && !error && <p className="p-6">读取批次中…</p>}
      {data && !data.items.length && (
        <div className="empty">
          <Layers3 />
          <b>
            {offset
              ? "本页没有批次"
              : needsReceipt
                ? "暂无待核对的操作"
                : "尚无生产批次"}
          </b>
          {!needsReceipt && !offset && (
            <button className="inline-link" onClick={() => go("ideas")}>
              从创意库开始 <ArrowRight size={16} />
            </button>
          )}
        </div>
      )}
      {!!(offset || data?.more) && (
        <div className="pages">
          <Button
            variant="outline"
            disabled={!offset}
            onClick={() => page(offset - 12)}
          >
            上一页
          </Button>
          {offset / 12 + 1}
          <Button
            variant="outline"
            disabled={!data?.more}
            onClick={() => page(offset + 12)}
          >
            下一页
          </Button>
        </div>
      )}
    </section>
  );
}

function Adjust({
  batch,
  close,
}: {
  batch: Batch;
  close: (note?: string) => void;
}) {
  const [key] = useState(() => crypto.randomUUID());
  const [next, edit] = useState(batch.budget ?? "");
  const [reason, write] = useState("");
  const [resume, toggle] = useState(true);
  const [error, warn] = useState("");
  const [busy, wait] = useState(false);
  async function submit() {
    warn("");
    wait(true);
    try {
      const result = await api<{ resumed: string[] }>(
        "batches/" + batch.id + "/budget",
        {
          command_id: key,
          expected: batch.budget,
          budget: next || null,
          currency: batch.currency,
          reason: reason.trim(),
          resume_waiting: resume,
        },
      );
      close(
        result.resumed.length
          ? "已更新额度，重新排队 " + result.resumed.length + " 款游戏。"
          : "预算已更新。",
      );
    } catch (e) {
      warn(message(e));
    } finally {
      wait(false);
    }
  }
  return (
    <Dialog
      open
      onOpenChange={(v) => {
        if (!v && !busy) close();
      }}
    >
      <DialogContent className="dialog bill-dialog">
        <DialogHeader>
          <DialogTitle>调整批次预算</DialogTitle>
          <DialogDescription>
            已结算 {amount(batch.spent)}，预留 {amount(batch.held)}{" "}
            {batch.currency}。新上限须覆盖这两项。
          </DialogDescription>
        </DialogHeader>
        <label>
          新上限（{batch.currency}）
          <input
            type="number"
            step="0.000001"
            min={0}
            value={next}
            placeholder="留空取消上限"
            onChange={(e) => edit(e.target.value)}
          />
        </label>
        {!next && <p role="alert">保存后，本批次不再限制费用。</p>}
        <label>
          调整原因
          <textarea
            rows={2}
            maxLength={400}
            value={reason}
            onChange={(e) => write(e.target.value)}
            placeholder="记录本次调整的依据"
          />
        </label>
        <label className="row">
          <input
            type="checkbox"
            checked={resume}
            onChange={(e) => toggle(e.target.checked)}
          />
          增加额度后，恢复因预算不足而停止的任务
        </label>
        {error && <p role="alert">{error}</p>}
        <Button
          onClick={submit}
          disabled={
            busy ||
            !reason.trim() ||
            next === (batch.budget ?? "") ||
            Number(next) < 0
          }
        >
          {busy ? "提交中…" : "保存预算"}
        </Button>
      </DialogContent>
    </Dialog>
  );
}

function Account({
  op,
  unit,
  close,
}: {
  op: Pending;
  unit: string;
  close: (note?: string) => void;
}) {
  const [reference, setRef] = useState(op.external_id ?? "");
  const [actual, cost] = useState("");
  const [evidence, write] = useState("");
  const [outcome, choose] = useState("");
  const [error, warn] = useState("");
  const [busy, wait] = useState(false);
  const [agreed, confirm] = useState(false);
  async function submit() {
    warn("");
    wait(true);
    try {
      await api("operations/" + op.id + "/account", {
        input_hash: op.input_hash,
        provider: op.provider,
        provider_id: reference.trim(),
        unit,
        actual_cost: actual,
        outcome,
        evidence: evidence.trim(),
      });
      close("已按凭证结算。待复核任务需在工作台确认后继续。");
    } catch (e) {
      warn(message(e));
    } finally {
      wait(false);
    }
  }
  return (
    <Dialog
      open
      onOpenChange={(v) => {
        if (!v && !busy) close();
      }}
    >
      <DialogContent className="dialog bill-dialog">
        <DialogHeader>
          <DialogTitle>登记供应商凭证</DialogTitle>
          <DialogDescription>
            请逐项核对原请求与账单。尚未查到记录时请保留预留额度。
          </DialogDescription>
        </DialogHeader>
        <div className="receipt-id">
          <b>
            {op.title} · {op.op_key}
          </b>
          <small>请求 {op.id}</small>
          <small>供应商 {op.provider}</small>
          <small>输入摘要 {op.input_hash}</small>
        </div>
        <label>
          供应商回执编号
          <input
            maxLength={512}
            readOnly={!!op.external_id}
            value={reference}
            onChange={(e) => setRef(e.target.value)}
          />
        </label>
        <label>
          核实结果
          <select value={outcome} onChange={(e) => choose(e.target.value)}>
            <option value="">请选择实际结果</option>
            {op.has_reply ? (
              <option value="confirmed_reply">已核实费用，复用原始回复</option>
            ) : (
              <>
                <option value="billed_without_result">
                  已扣费，缺少可用产物
                </option>
                <option value="failed">确认失败</option>
                <option value="cancelled">确认取消</option>
              </>
            )}
          </select>
        </label>
        <label>
          实际费用（{unit}）
          <input
            type="number"
            min={0}
            step="0.000001"
            value={actual}
            onChange={(e) => cost(e.target.value)}
          />
        </label>
        <label>
          核对依据
          <textarea
            value={evidence}
            onChange={(e) => write(e.target.value)}
            maxLength={1000}
            rows={2}
            placeholder="如账单日期与明细行，至少 6 个字，不填写密钥"
          />
        </label>
        <label className="row">
          <input
            type="checkbox"
            checked={agreed}
            onChange={(e) => confirm(e.target.checked)}
          />
          我已核实凭证，确认登记为最终费用
        </label>
        {error && <p role="alert">{error}</p>}
        <Button
          disabled={
            busy ||
            !agreed ||
            !outcome ||
            !reference.trim() ||
            !actual ||
            Number(actual) < 0 ||
            evidence.trim().length < 6
          }
          onClick={submit}
        >
          确认入账
        </Button>
      </DialogContent>
    </Dialog>
  );
}

export function BatchPanel({
  id,
  onChange,
}: {
  id: string;
  onChange: () => void;
}) {
  const {
    data: b,
    error,
    refresh,
  } = useData<BatchInfo>("batches/" + encodeURIComponent(id), 3500);
  const [budget, setBudget] = useState<Batch>();
  const [current, select] = useState<Pending>();
  const [busy, check] = useState("");
  const [notice, notify] = useState("");
  const [problem, warn] = useState("");
  function close(note?: string) {
    select(undefined);
    setBudget(undefined);
    if (note) {
      notify(note);
      warn("");
      refresh();
      onChange();
    }
  }
  async function lookup(op: Pending) {
    check(op.id);
    notify("");
    warn("");
    try {
      const result = await api<{
        source: string;
        status: string;
        resumed: boolean;
      }>("operations/" + op.id + "/check", {});
      if (result.source === "unconfirmed" || result.status === "unknown")
        notify("未查到完整回执，仍保留预留额度。");
      else
        notify(
          result.resumed ? "已复用原回执，任务重新排队。" : "已核对原操作。",
        );
      refresh();
      onChange();
    } catch (e) {
      warn(message(e));
    } finally {
      check("");
    }
  }
  if (!b)
    return <p role={error ? "alert" : "status"}>{error || "正在读取批次…"}</p>;
  return (
    <section className="panel batch-info">
      <div className="panel-head">
        <div>
          <h2>批次 {id.slice(0, 8)}</h2>
          <small>
            {date(b.created_at)} · {modes[b.mode]} · 立项 {b.admitted} /{" "}
            {b.selection_limit ?? b.total} · 已交付 {b.counts.delivered ?? 0}
          </small>
        </div>
        <div className="row wrap">
          <Capacity n={b.capacity} />
          <Button size="sm" variant="outline" onClick={() => setBudget(b)}>
            <PencilLine />
            调整预算
          </Button>
        </div>
      </div>
      <div className="batch-content">
        <div className="batch-numbers">
          <div>
            <small>已结束</small>
            <b>
              {b.finished} / {b.total}
            </b>
          </div>
          {[
            ["预算上限", b.budget],
            ["已结算", b.spent],
            ["预留", b.held],
            ["可用余额", b.remaining],
          ].map(([label, value]) => (
            <div key={label}>
              <small>
                {label} · {b.currency}
              </small>
              <b className={value?.startsWith("-") ? "negative" : ""}>
                {amount(value)}
              </b>
            </div>
          ))}
        </div>
        <Counts batch={b} />
        {!!b.workers.length && (
          <div className="worker-strip">
            {b.workers.map((w) => (
              <a
                key={w.task_id}
                href={path("studio", w.task_id)}
                title={w.worker_id}
              >
                <Clock3 size={14} />
                {w.title} · {stages[w.stage]} · {date(w.started_at)} 开始
              </a>
            ))}
          </div>
        )}
        {!b.capacity && !!b.counts.queued && (
          <p className="notice">有任务在排队。请检查后台 Worker 是否已启动。</p>
        )}
        {(error || problem) && <p role="alert">{error || problem}</p>}
        {notice && <p role="status">{notice}</p>}
        {!!b.operations.length && (
          <div className="receipt-list">
            <b className="row">
              <ReceiptText size={17} />
              在途与待核对操作 · {b.pending}
            </b>
            {b.operations.map((op) => (
              <div className="receipt-row" key={op.id}>
                <div className="receipt-id">
                  <a href={path("studio", op.task_id)}>
                    <strong>{op.title}</strong> · {op.op_key}
                  </a>
                  <small>
                    需求 {op.req_no} · 步骤 {op.step_no} · 预留{" "}
                    {amount(op.reserved_cost)} {b.currency}
                  </small>
                  <small>{op.id}</small>
                  {op.has_reply && <small>已保存原始回复，待核实用量</small>}
                </div>
                {op.run_status === "running" ? (
                  <span className="status running">处理中</span>
                ) : (
                  <div className="row wrap">
                    <Button
                      variant="outline"
                      size="sm"
                      disabled={!!busy}
                      onClick={() => lookup(op)}
                    >
                      {busy === op.id ? "核对中…" : "查询回执"}
                    </Button>
                    {/^(chat|images):/.test(op.provider) && (
                      <Button
                        variant="ghost"
                        size="sm"
                        disabled={!!busy}
                        onClick={() => select(op)}
                      >
                        凭证入账
                      </Button>
                    )}
                  </div>
                )}
              </div>
            ))}
          </div>
        )}
        {!!b.adjustments.length && (
          <details className="adjustments">
            <summary>预算调整记录</summary>
            {b.adjustments.map((a) => (
              <p key={a.command_id}>
                {date(a.created_at)}　{amount(a.expected)} → {amount(a.budget)}{" "}
                {b.currency}　{a.reason}
              </p>
            ))}
          </details>
        )}
      </div>
      {budget && <Adjust batch={budget} close={close} />}
      {current && <Account op={current} unit={b.currency} close={close} />}
    </section>
  );
}
