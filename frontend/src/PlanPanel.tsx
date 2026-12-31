import { useRef, useState } from "react";
import { PencilLine, Save } from "lucide-react";
import { Button } from "@/components/ui/button";
import { api, message, terminal, type Detail, type Page, useData } from "./api";
import type { MediaItem } from "./Assets";
import "./plan.css";

const fields = {
  title: "游戏标题",
  concept: "核心玩法",
  controls: "操作方式",
  feedback: "操作反馈",
  art: "画面风格",
  round_end: "一局如何结束",
};
const caseNames: Record<string, string> = {
  load: "启动加载",
  play: "核心操作",
  finish: "结算",
  restart: "重新开始",
};
const methods: Record<string, string> = {
  draw: "程序绘制",
  image: "图片生成",
  sfx: "音效",
  reuse: "授权复用",
};
type Spec = Record<keyof typeof fields, string> & {
  engine: string;
  attraction?: Record<string, unknown> | null;
  motion_base?: string | null;
  rules: string[];
  assets: {
    key: string;
    description: string;
    phase: string;
    method: string;
    reference?: string | null;
  }[];
  scenarios: {
    key: string;
    initial: string;
    expected: string;
    actions: {
      op: string;
      target: string;
      path: string[];
      hold_ms: number;
      duration_ms: number;
    }[];
    checks: { target: string; kind: string; value: string }[];
  }[];
  performance: {
    first_frame_ms: number;
    p95_frame_ms: number;
    max_bytes: number;
  };
  devices: { name: string; width: number; height: number; touch: boolean }[];
  constraints: string[];
  schema_version: number;
};
export function PlanPanel({
  task,
  build,
  refresh,
}: {
  task: Detail;
  build: string | null;
  refresh: () => void;
}) {
  const spec = (task.plan ?? task.pending_plan) as Spec;
  const pending = !task.plan && !!task.pending_plan;
  const [draft, write] = useState({ ...spec });
  const [advanced, editAdvanced] = useState("");
  const [editing, edit] = useState(false);
  const { data: library } = useData<Page<MediaItem>>(
    editing ? "assets?limit=100" : null,
  );
  const [busy, working] = useState(false);
  const [err, fail] = useState("");
  const attempt = useRef({ id: "", content: "" });
  if (!spec?.schema_version || !spec.devices)
    return <pre>{JSON.stringify(spec, null, 2)}</pre>;
  function begin() {
    write({ ...spec });
    editAdvanced(
      JSON.stringify(
        {
          assets: spec.assets,
          scenarios: spec.scenarios,
          performance: spec.performance,
          attraction: spec.attraction,
        },
        null,
        2,
      ),
    );
    edit(true);
    fail("");
  }
  async function save() {
    if (busy) return;
    working(true);
    fail("");
    try {
      const extra = JSON.parse(advanced);
      const { schema_version, devices, constraints, motion_base, ...body } =
        draft;
      const revision = {
        ...body,
        assets: extra.assets,
        scenarios: extra.scenarios,
        performance: extra.performance,
        attraction: extra.attraction,
      };
      const changed = Object.keys(revision).filter(
        (k) =>
          JSON.stringify(revision[k as keyof typeof revision]) !==
          JSON.stringify(spec[k as keyof Spec]),
      );
      if (!changed.length) throw new Error("方案还没有改动。");
      const labels: Record<string, string> = {
        ...fields,
        assets: "素材",
        scenarios: "用例",
        performance: "性能预算",
        attraction: "物理与粒子",
        rules: "规则",
      };
      const data = {
        kind: "change",
        req_no: task.req_no,
        viewed_build_id: build,
        plan_id: task.plan_id,
        edited_plan: revision,
        text: "手动修订方案 · " + changed.map((k) => labels[k] || k).join("、"),
      };
      const content = JSON.stringify(data);
      if (content !== attempt.current.content)
        attempt.current = { id: crypto.randomUUID(), content };
      const result = await api<{ status: string; reason: string }>(
        "tasks/" + task.id + "/commands",
        { ...data, command_id: attempt.current.id },
      );
      if (result.status === "rejected") throw new Error(result.reason);
      edit(false);
      refresh();
    } catch (e) {
      fail(
        e instanceof SyntaxError
          ? "素材、用例与性能参数必须是有效的 JSON。"
          : message(e),
      );
    } finally {
      working(false);
    }
  }
  return (
    <div className="text-panel blueprint">
      <div className="row justify-between">
        <span>
          {spec.engine === "three" ? "3D · Three.js" : "2D · Canvas"} ·{" "}
          {pending ? "手动修订已保存" : "方案快照"}
        </span>
        {!pending && !editing && !terminal.includes(task.status) && (
          <Button size="sm" variant="outline" onClick={begin}>
            <PencilLine />
            编辑方案
          </Button>
        )}
      </div>
      {pending && (
        <p className="revision-tip" role="status">
          {task.status === "paused"
            ? "任务已暂停，恢复后处理。"
            : "等待策划处理。"}
          下方是已保存的手动修订，最终方案还需结合后续要求生成。
        </p>
      )}
      {editing && (
        <p className="revision-tip">
          保存后创建新需求，原确认失效。旧版和锁定要求保留。
        </p>
      )}
      {(Object.keys(fields) as (keyof typeof fields)[]).map((field) => (
        <div key={field}>
          <h3>{fields[field]}</h3>
          {editing ? (
            <textarea
              aria-label={fields[field]}
              rows={field === "title" ? 1 : 4}
              value={draft[field]}
              onChange={(e) => write({ ...draft, [field]: e.target.value })}
            />
          ) : (
            <p>{spec[field]}</p>
          )}
        </div>
      ))}
      <h3>玩法规则</h3>
      {spec.motion_base && (
        <p className="revision-tip">
          固定轨迹对比基线 ·{" "}
          {task.builds.find((b) => b.id === spec.motion_base)?.version
            ? "v" + task.builds.find((b) => b.id === spec.motion_base)?.version
            : spec.motion_base}
        </p>
      )}
      {editing ? (
        <textarea
          rows={7}
          aria-label="玩法规则，每行一条"
          value={draft.rules.join("\n")}
          onChange={(e) =>
            write({ ...draft, rules: e.target.value.split("\n") })
          }
        />
      ) : (
        <ol>
          {spec.rules.map((rule, i) => (
            <li key={i}>{rule}</li>
          ))}
        </ol>
      )}
      {spec.constraints.length > 0 && (
        <>
          <h3>锁定约束</h3>
          <p>{spec.constraints.join("\n")}</p>
        </>
      )}
      {editing ? (
        <>
          <details>
            <summary>编辑素材、用例和性能参数</summary>
            {spec.assets.map((a) => (
              <label key={a.key} className="asset-binding">
                {a.key}
                <select
                  aria-label={"复用素材 " + a.key}
                  defaultValue={a.reference ?? ""}
                  onChange={(e) => {
                    try {
                      const extra = JSON.parse(advanced);
                      const selected = e.target.value;
                      extra.assets = extra.assets.map(
                        (item: Spec["assets"][number]) =>
                          item.key !== a.key
                            ? item
                            : selected
                              ? {
                                  ...item,
                                  method: "reuse",
                                  reference: selected,
                                }
                              : a,
                      );
                      editAdvanced(JSON.stringify(extra, null, 2));
                      fail("");
                    } catch {
                      fail("请先修正详细参数的 JSON 格式。");
                    }
                  }}
                >
                  <option value="">沿用原方案</option>
                  {library?.items
                    .filter(
                      (m) =>
                        m.permitted &&
                        (a.method === "reuse" ||
                          m.type === (a.method === "sfx" ? "wav" : "png")),
                    )
                    .map((m) => (
                      <option key={m.id} value={m.id}>
                        {m.source} · {m.id.slice(0, 6)}
                      </option>
                    ))}
                </select>
              </label>
            ))}
            <textarea
              className="font-mono"
              rows={16}
              aria-label="详细参数"
              value={advanced}
              onChange={(e) => editAdvanced(e.target.value)}
            />
          </details>
          {err && <p role="alert">{err}</p>}
          <div className="row justify-end">
            <Button
              variant="outline"
              disabled={busy}
              onClick={() => edit(false)}
            >
              放弃修改
            </Button>
            <Button onClick={save} disabled={busy}>
              <Save />
              保存新方案
            </Button>
          </div>
        </>
      ) : (
        <>
          <h3>目标设备与性能预算</h3>
          <p>
            {spec.devices
              .map(
                (d) =>
                  d.width + "×" + d.height + " " + (d.touch ? "触摸" : "鼠标"),
              )
              .join(" · ")}
          </p>
          <p>
            首帧 ≤ {spec.performance.first_frame_ms} ms，P95 帧耗时 ≤{" "}
            {spec.performance.p95_frame_ms} ms，资源 ≤{" "}
            {(spec.performance.max_bytes / 1e6).toFixed(2)} MB
          </p>
          <h3>素材需求 · {spec.assets.length}</h3>
          {spec.assets.map((a) => (
            <details key={a.key}>
              <summary>
                {a.phase === "prototype" ? "原型" : "精修"} ·{" "}
                {methods[a.method]} · {a.key}
              </summary>
              <p>{a.description}</p>
            </details>
          ))}
          <h3>
            验收用例 ·{" "}
            {spec.scenarios.reduce(
              (n, s) =>
                n +
                spec.devices.filter(
                  (d) => d.touch || !s.actions.some((a) => a.op === "drag_tap"),
                ).length,
              0,
            )}
          </h3>
          {spec.scenarios.map((s) => (
            <details key={s.key}>
              <summary>{caseNames[s.key] || s.key}</summary>
              <p>初始条件 · {s.initial}</p>
              {s.actions.map((a, i) => (
                <p key={i}>
                  {a.op === "drag_tap"
                    ? "双指拖动并点击"
                    : a.op === "drag"
                      ? "拖动"
                      : a.op === "tap"
                        ? "点击"
                        : "等待"}{" "}
                  {[a.target, ...a.path].join(" → ")}{" "}
                  {a.hold_ms > 0 ? "按住 " + a.hold_ms + " ms" : ""}{" "}
                  {a.duration_ms > 0 ? a.duration_ms + " ms" : ""}
                </p>
              ))}
              <p>验证 · {s.expected}</p>
              {s.checks.map((c, i) => (
                <code key={i}>{[c.target, c.kind, c.value].join(" ")}</code>
              ))}
            </details>
          ))}
        </>
      )}
    </div>
  );
}
