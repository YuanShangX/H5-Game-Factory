import { useState } from "react";
import { ExternalLink, Route } from "lucide-react";
import { useData } from "./api";

type Device = { width: number; height: number; touch: boolean };
type Action = {
  op: "tap" | "drag" | "drag_tap" | "wait";
  target: string;
  duration_ms: number;
  hold_ms: number;
  elapsed_ms?: number;
  move_ms?: number;
  coalesced?: number;
  schedule_shift_ms?: number;
  points: [number, number, number][];
  secondary?: { target: string; point: [number, number]; time_ms: number };
};
type RecordData = {
  case: string;
  digest: string;
  build_id: string;
  expected: { device: Device };
  actual: { actions: Action[] };
};
const labels = {
  tap: "点按",
  drag: "拖动",
  drag_tap: "双指操作",
  wait: "等待",
};

function RouteMarks({
  action,
  index,
  device,
}: {
  action: Action;
  index: number;
  device: Device;
}) {
  const [ms, x, y] = action.points[index];
  const path = action.points
    .slice(0, index + 1)
    .map(([, a, b]) => a + "," + b)
    .join(" ");
  const second = action.secondary;
  const r = Math.max(9, device.width / 65);
  return (
    <svg
      viewBox={"0 0 " + device.width + " " + device.height}
      aria-hidden="true"
    >
      <polyline
        points={path}
        fill="none"
        stroke="#112649"
        strokeWidth={r * 0.7}
        strokeLinejoin="round"
      />
      <polyline
        points={path}
        fill="none"
        stroke="#67f5dc"
        strokeWidth={r * 0.36}
        strokeLinejoin="round"
      />
      <g stroke="white" strokeWidth={r * 0.28}>
        <circle
          cx={action.points[0][1]}
          cy={action.points[0][2]}
          r={r * 0.72}
          fill="#008370"
        />
        {second && ms >= second.time_ms && (
          <circle
            cx={second.point[0]}
            cy={second.point[1]}
            r={r}
            fill="#823dcf"
          />
        )}
        <circle cx={x} cy={y} r={r} fill="#e24d12" />
      </g>
    </svg>
  );
}

export function InputTrace({
  base,
  caseKey,
  device,
  build,
  digest,
  hasFrame,
  count,
}: {
  base: string;
  caseKey: string;
  device: Device;
  build: string;
  digest: string;
  hasFrame: boolean;
  count: number;
}) {
  const [show, toggle] = useState(false);
  const [broken, fail] = useState(false);
  const [selected, select] = useState(0);
  const [sample, seek] = useState<number>();
  const endpoint = base + "/" + caseKey;
  const frame = "/api/" + endpoint + "/frame";
  const { data, error, refresh } = useData<RecordData>(
    show ? endpoint + "/trace" : null,
  );
  const viewport = data?.expected?.device;
  const matched =
    data &&
    data.build_id === build &&
    data.digest === digest &&
    data.case === caseKey &&
    viewport?.width === device.width &&
    viewport.height === device.height &&
    viewport.touch === device.touch &&
    Array.isArray(data.actual?.actions) &&
    data.actual.actions.length === count &&
    data.actual.actions.every(
      (a) =>
        Array.isArray(a?.points) &&
        a.points.every(
          (p) => Array.isArray(p) && p.length === 3 && p.every(Number.isFinite),
        ),
    );
  const actions = matched && !error ? data.actual.actions : [];
  const action = actions[selected];
  const index = action ? (sample ?? action.points.length - 1) : -1;
  const point = action?.points[index];
  return (
    <section className="input-trace">
      <div className="row wrap">
        {count > 0 && (
          <button
            type="button"
            className="inline-link"
            aria-expanded={show}
            onClick={() => toggle(!show)}
          >
            <Route size={15} /> {show ? "收起操作" : "查看操作"} · {count}
          </button>
        )}
        <a
          className="inline-link"
          href={"/api/" + endpoint + "/trace"}
          target="_blank"
          rel="noreferrer"
        >
          原始记录 <ExternalLink size={14} />
        </a>
      </div>
      {show &&
        (error ? (
          <p role="alert">
            {error}{" "}
            <button className="inline-link" type="button" onClick={refresh}>
              重新读取
            </button>
          </p>
        ) : !data ? (
          <p role="status">正在读取操作记录…</p>
        ) : !matched ? (
          <p role="alert">操作记录与当前版本或用例不一致。</p>
        ) : (
          <div className="trace-controls">
            <select
              aria-label="选择实测动作"
              value={selected}
              onChange={(event) => {
                select(Number(event.target.value));
                seek(undefined);
              }}
            >
              {actions.map((a, i) => (
                <option key={i} value={i}>
                  {i + 1}. {labels[a.op]}{" "}
                  {a.op === "wait" ? a.duration_ms + " ms" : a.target}
                </option>
              ))}
            </select>
            <p>
              {device.touch ? "触摸" : "鼠标"} ·{" "}
              {action.elapsed_ms == null
                ? "未记录完成时间"
                : "实耗 " + action.elapsed_ms + " ms"}
              {action.hold_ms > 0 && " · 预设按住 " + action.hold_ms + " ms"}
            </p>
            {action.move_ms != null && (
              <p>
                拖动用时 {action.move_ms} ms · 预设 {action.duration_ms} ms
                {!!action.coalesced &&
                  " · 合并 " + action.coalesced + " 个采样点"}
                {!!action.schedule_shift_ms &&
                  " · 输入延迟后顺延 " + action.schedule_shift_ms + " ms"}
              </p>
            )}
            {action.secondary && (
              <p>
                副指点按 {action.secondary.target} · {action.secondary.time_ms}{" "}
                ms
              </p>
            )}
            {point && (
              <>
                {action.points.length > 1 && (
                  <input
                    type="range"
                    aria-label="查看输入采样点"
                    min={0}
                    max={action.points.length - 1}
                    value={index}
                    onChange={(event) => seek(Number(event.target.value))}
                  />
                )}
                <output>
                  第 {index + 1} / {action.points.length} 点 · {point[0]} ms · (
                  {point[1]}, {point[2]})
                </output>
                {hasFrame && !broken && (
                  <p className="trace-hint">
                    下图为用例结束时的截图。橙点标示所选位置，
                    {action.secondary && point[0] >= action.secondary.time_ms
                      ? "紫点标示副指位置，"
                      : ""}
                    点击图片可看原图。
                  </p>
                )}
              </>
            )}
          </div>
        ))}
      {hasFrame &&
        (broken ? (
          <p role="alert">截图不可用或内容已变化</p>
        ) : (
          <a
            className="trace-frame"
            style={{
              width: Math.min(
                device.width,
                (device.width * 360) / device.height,
              ),
            }}
            href={frame}
            rel="noreferrer"
            target="_blank"
          >
            <img
              alt={caseKey + " 实测截图"}
              src={frame}
              width={device.width}
              height={device.height}
              onError={() => fail(true)}
              onLoad={({ currentTarget }) =>
                fail(
                  currentTarget.naturalWidth !== device.width ||
                    currentTarget.naturalHeight !== device.height,
                )
              }
            />
            {show && point && (
              <RouteMarks device={device} action={action} index={index} />
            )}
          </a>
        ))}
    </section>
  );
}
