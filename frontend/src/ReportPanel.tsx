import { useState } from "react";
import { CircleCheck, AlertCircle } from "lucide-react";
import { date, useData } from "./api";
import { InputTrace } from "./InputTrace";
import "./report.css";
import { MotionPanel, type Motion, type Comparison } from "./MotionPanel";

type Report = {
  id: string;
  run_id: string;
  version: number;
  build_id: string;
  scope: string;
  req_no: number;
  sealed_at: string;
  passed: boolean;
  digest: string;
  resource_bytes: number;
  loaded: string[];
  archive?: {
    bytes: number;
    fresh: boolean;
    missing?: string[];
    startup?: { errors: string[]; loaded: string[] };
  };
  browser: string;
  offline: boolean;
  metrics: Record<
    string,
    {
      width: number;
      height: number;
      touch: boolean;
      first_frame_ms: number | null;
      p95_frame_ms: number | null;
      active_p95_ms?: number;
      webgl2?: {
        renderer: string;
        draws: number;
        depth_draws: number;
        triangles: number;
      };
    }
  >;
  blockers: { case: string; reason: string }[];
  visual?: { observation: string };
  comparison?: Comparison;
  motion?: Motion;
  baseline?: Motion;
};
type Case = {
  key: string;
  outcome: string;
  expected: {
    initial: string;
    expected: string;
    device: { name: string; width: number; height: number; touch: boolean };
  };
  actual: {
    checks: {
      target: string;
      kind: string;
      value: string;
      observed: unknown;
      ok: boolean;
    }[];
    failures: string[];
    screenshot?: unknown;
    before?: Record<string, { text: string | null }>;
    after?: Record<string, { text: string | null }>;
    action_count: number;
    landing_error?: number;
    repeat_count?: number;
  };
};
const phases: Record<string, string> = {
  prototype: "原型",
  polish: "精修",
  package: "解压验收",
};
const scenarios: Record<string, string> = {
  load: "启动",
  play: "核心操作",
  finish: "结算",
  restart: "重开",
};
function CaseView({
  item,
  base,
  report,
}: {
  item: Case;
  base: string;
  report: Report;
}) {
  const [open, expand] = useState(false);
  const { expected: e, actual: a } = item;
  const passed = item.outcome === "pass";
  return (
    <details
      className="test-case"
      onToggle={(evt) => expand(evt.currentTarget.open)}
    >
      <summary>
        <span className={passed ? "success" : "failure"}>
          {passed ? <CircleCheck size={15} /> : <AlertCircle size={15} />}
        </span>
        {e.device.width}×{e.device.height} ·{" "}
        {scenarios[item.key.split("__")[0]] || item.key.split("__")[0]} ·{" "}
        {passed ? "通过" : item.outcome === "fail" ? "未通过" : "未验证"}
      </summary>
      <p>{e.initial}</p>
      <p>预期 · {e.expected}</p>
      {a.landing_error != null && (
        <p>
          首次落点偏差 {a.landing_error} 世界单位
          {a.repeat_count ? " · 另复测 " + a.repeat_count + " 次" : ""}
        </p>
      )}
      {a.checks?.map((c, i) => (
        <p className={c.ok ? "measure" : "failure"} key={i}>
          {c.target} · {c.kind} {c.value} · 实测 {String(c.observed)}
          {a.before?.[c.target]?.text != null &&
            a.after?.[c.target]?.text != null &&
            a.before[c.target].text !== a.after[c.target].text && (
              <b>
                （{a.before[c.target].text} → {a.after[c.target].text}）
              </b>
            )}
        </p>
      ))}
      {a.failures.map((s, i) => (
        <p key={i} className="failure">
          {s}
        </p>
      ))}
      {open && (
        <InputTrace
          base={base}
          caseKey={item.key}
          device={e.device}
          build={report.build_id}
          digest={report.digest}
          hasFrame={!!a.screenshot}
          count={a.action_count}
        />
      )}
    </details>
  );
}
export function ReportPanel({
  task,
  viewed,
  run,
}: {
  task: string;
  viewed?: string | null;
  run?: string;
}) {
  const [selected, choose] = useState("");
  const [device, changeDevice] = useState("");
  const [failed, failuresOnly] = useState(false);
  const base = "tasks/" + task + "/reports";
  const { data: reports, error } = useData<Report[]>(
    run ? base + "?run_id=" + run : base,
    run ? 0 : 7000,
  );
  const data = run ? reports?.filter((r) => r.run_id === run) : reports;
  const row =
    data?.find((r) => r.id === selected) ??
    data?.find((r) => r.build_id === viewed) ??
    data?.[0];
  const cases = useData<Case[]>(row ? base + "/" + row.id : null);
  const visible = cases.data?.filter(
    (c) =>
      (!device || device === c.expected.device.name) &&
      (!failed || c.outcome !== "pass"),
  );
  if (error) return <p role="alert">{error}</p>;
  if (!row)
    return (
      <p className="p-5">{data ? "暂无已封存的试玩报告。" : "正在读取报告…"}</p>
    );
  return (
    <div className="text-panel report-view">
      <select
        aria-label="选择实测报告"
        value={row.id}
        onChange={(e) => {
          choose(e.target.value);
          changeDevice("");
          failuresOnly(false);
        }}
      >
        {data!.map((r) => (
          <option key={r.id} value={r.id}>
            v{r.version} · {phases[r.scope]} · {date(r.sealed_at)}
          </option>
        ))}
      </select>
      {viewed && row.build_id !== viewed && (
        <p className="report-note">
          当前预览与报告对应的版本不同。以下结论仅适用于 v{row.version}。
        </p>
      )}
      <h3 className={row.passed ? "success" : "failure"}>
        {row.passed ? "本轮验收通过" : "本轮未通过"} · 需求 {row.req_no}
      </h3>
      <p>
        {row.browser} · {row.offline ? "仅本机 HTTP" : "未核实离线状态"}
      </p>
      <p>
        资源{" "}
        {row.resource_bytes == null
          ? "未测量"
          : (row.resource_bytes / 1024).toFixed(1) + " KiB"}
      </p>
      {Object.entries(row.metrics).map(([key, d]) => (
        <p key={key}>
          {d.width}×{d.height} · 首帧 {d.first_frame_ms ?? "—"} ms · P95{" "}
          {d.p95_frame_ms ?? "—"} ms
          {d.webgl2 && (
            <>
              <br />
              操作 P95 {d.active_p95_ms ?? "—"} ms · 深度绘制{" "}
              {d.webgl2.depth_draws.toLocaleString()} 次<br />
              <small>WebGL 2 · {d.webgl2.renderer}</small>
            </>
          )}
        </p>
      ))}
      <details>
        <summary>报告编号与构建摘要</summary>
        <code>{row.id}</code>
        <code>{row.digest}</code>
      </details>
      {row.archive && (
        <details>
          <summary>
            ZIP 解压检查 · {(row.archive.bytes / 1024).toFixed(1)} KiB
          </summary>
          <p>{row.archive.fresh ? "全新临时目录" : "未确认解压位置"}</p>
          {row.archive.missing?.map((f) => (
            <p key={f} className="failure">
              缺少 {f}
            </p>
          ))}
          {row.archive.startup?.errors.map((e, i) => (
            <p key={i} className="failure">
              {e}
            </p>
          ))}
        </details>
      )}
      {!!row.loaded?.length && (
        <details>
          <summary>浏览器已加载的文件 · {row.loaded.length}</summary>
          {row.loaded.map((name) => (
            <code key={name}>{name}</code>
          ))}
        </details>
      )}
      {row.blockers.length > 0 && (
        <details open>
          <summary>阻断项 · {row.blockers.length}</summary>
          {row.blockers.map((b, i) => (
            <p key={i} className="failure">
              {b.case} · {b.reason}
            </p>
          ))}
        </details>
      )}
      {row.visual && (
        <>
          <h3>画面复核</h3>
          <p>{row.visual.observation}</p>
        </>
      )}
      {row.motion && (
        <MotionPanel
          key={row.id}
          base={"/api/" + base + "/" + row.id + "/spatial"}
          motion={row.motion}
          prior={row.baseline}
          comparison={row.comparison}
        />
      )}
      <h3>
        操作与实测 · {visible?.length ?? "—"} / {cases.data?.length ?? "—"}
      </h3>
      <div className="case-filters">
        <select
          aria-label="按设备筛选用例"
          value={device}
          onChange={(e) => changeDevice(e.target.value)}
        >
          <option value="">全部设备</option>
          {Object.entries(row.metrics).map(([key, d]) => (
            <option key={key} value={key}>
              {d.width}×{d.height} · {d.touch ? "触摸" : "鼠标"}
            </option>
          ))}
        </select>
        <label>
          <input
            type="checkbox"
            checked={failed}
            onChange={(e) => failuresOnly(e.target.checked)}
          />{" "}
          仅未通过
        </label>
      </div>
      {cases.error && <p role="alert">{cases.error}</p>}
      {visible?.length === 0 && (
        <p>此筛选下没有用例。视觉与性能问题详见上方阻断项。</p>
      )}
      {visible?.map((item) => (
        <CaseView
          item={item}
          report={row}
          base={base + "/" + row.id}
          key={row.id + item.key}
        />
      ))}
    </div>
  );
}
