import { useRef, useState } from "react";
import {
  Code2,
  Columns2,
  Expand,
  Gamepad2,
  RotateCw,
  Smartphone,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { useData, terminal, type Detail } from "./api";
import "./playground.css";

type BuildInfo = {
  commit: string;
  digest: string;
  diff: string | null;
  truncated: boolean;
  assets: { path: string; permitted: boolean; id: string }[];
};
export function GameFrame({
  task,
  build,
  phone = false,
}: {
  task: string;
  build: string;
  phone?: boolean;
}) {
  const { data, error, refresh } = useData<{ url: string; version: number }>(
    "tasks/" + task + "/builds/" + build + "/preview",
  );
  if (error)
    return (
      <div className="empty">
        <p role="alert">{error}</p>
        <Button onClick={refresh} variant="outline">
          重新读取
        </Button>
      </div>
    );
  return data ? <GameView data={data} phone={phone} /> : <p>正在核对构建…</p>;
}
export function GameView({
  data,
  phone = false,
}: {
  data: { url: string; version: number };
  phone?: boolean;
}) {
  const target = new URL(data.url);
  if (
    target.protocol !== "http:" ||
    target.hostname !== "127.0.0.1" ||
    target.origin === window.location.origin
  )
    return <p role="alert">预览未分配独立的本机来源。</p>;
  return (
    <iframe
      title={"试玩 v" + data.version}
      sandbox="allow-scripts allow-same-origin"
      referrerPolicy="no-referrer"
      className={phone ? "game-frame phone" : "game-frame"}
      src={data.url}
    />
  );
}
export function BuildChanges({
  task,
  build,
  before,
}: {
  task: string;
  build: string;
  before?: string;
}) {
  const { data, error } = useData<BuildInfo>(
    "tasks/" +
      task +
      "/builds/" +
      build +
      "/details" +
      (before ? "?before=" + before : ""),
  );
  return (
    <>
      {error && <p role="alert">{error}</p>}
      {data ? (
        <>
          <p>Git · {data.commit}</p>
          <p>SHA-256 · {data.digest}</p>
          <details>
            <summary>引用素材 · {data.assets.length}</summary>
            {data.assets.map((a) => (
              <p key={a.path}>
                {a.path} · {a.permitted ? "可使用" : "未授权"}
              </p>
            ))}
          </details>
          <pre>
            {data.diff === null
              ? "此版本没有独立的源码改动记录。"
              : data.diff || "源码相同"}
            {data.truncated && "\n仅展示前 150,000 字符"}
          </pre>
        </>
      ) : (
        !error && "正在读取…"
      )}
    </>
  );
}

export function Playground({
  task,
  current,
  pinned,
  choose,
}: {
  task: Detail;
  current: string | null;
  pinned: boolean;
  choose: (id: string | null) => void;
}) {
  const screen = useRef<HTMLDivElement>(null);
  const [counter, bump] = useState(0);
  const [phone, simulate] = useState(false);
  const [comparison, compare] = useState("");
  const [code, show] = useState(false);
  const [err, warn] = useState("");
  const alternatives = task.builds.filter((v) => v.id !== current);
  const side = alternatives.some((v) => v.id === comparison) ? comparison : "";
  const target = task.builds.find((v) => v.id === task.default_build_id);
  const done = terminal.includes(task.status);
  const label = (id: string) =>
    [
      id === task.accepted_build_id ? "已验收" : "",
      id === task.playable_build_id ? "最新可玩" : "",
      id === task.base_build_id ? "需求基线" : "",
      id === task.candidate_build_id && task.stage === "test" && !done
        ? "测试中"
        : "",
    ]
      .filter(Boolean)
      .join(" · ");
  return (
    <>
      <div className="panel-head preview-toolbar">
        <h2>游戏预览</h2>
        {current && (
          <>
            <select
              aria-label="试玩版本"
              value={current}
              onChange={(e) => {
                choose(e.target.value);
                compare("");
              }}
            >
              {task.builds.map((v) => (
                <option key={v.id} value={v.id}>
                  v{v.version} {label(v.id)}
                </option>
              ))}
            </select>
            {pinned && target && !done && (
              <Button
                variant="outline"
                size="sm"
                title="自动显示本次需求的新预览和验收成品"
                onClick={() => {
                  choose(null);
                  compare("");
                }}
              >
                跟随任务 · v{target.version}
              </Button>
            )}
            <div className="row gap-1">
              <Button
                size="icon-sm"
                variant="ghost"
                title="重新加载"
                aria-label="重新加载游戏"
                onClick={() => bump((n) => n + 1)}
              >
                <RotateCw />
              </Button>
              <Button
                size="icon-sm"
                variant="ghost"
                aria-pressed={phone}
                aria-label="切换竖屏"
                title="切换竖屏"
                onClick={() => simulate(!phone)}
              >
                <Smartphone />
              </Button>
              {alternatives.length > 0 && (
                <Button
                  size="icon-sm"
                  variant="ghost"
                  aria-pressed={!!side}
                  aria-label="对比版本"
                  title="对比版本"
                  onClick={() => compare(side ? "" : alternatives[0].id)}
                >
                  <Columns2 />
                </Button>
              )}
              <Button
                size="icon-sm"
                variant="ghost"
                title="源码差异与引用"
                aria-pressed={code}
                aria-label="源码差异与引用"
                onClick={() => show(!code)}
              >
                <Code2 />
              </Button>
              <Button
                size="icon-sm"
                variant="ghost"
                title="全屏试玩"
                aria-label="全屏试玩"
                onClick={() =>
                  screen.current
                    ?.requestFullscreen()
                    .catch(() => warn("当前环境未允许全屏"))
                }
              >
                <Expand />
              </Button>
            </div>
          </>
        )}
      </div>
      {side && (
        <div className="compare-head">
          <select
            value={side}
            aria-label="对照版本"
            onChange={(e) => compare(e.target.value)}
          >
            {alternatives.map((v) => (
              <option key={v.id} value={v.id}>
                对照 v{v.version}
              </option>
            ))}
          </select>
          <span>
            当前 v{task.builds.find((v) => v.id === current)?.version}
          </span>
        </div>
      )}
      {err && <p role="alert">{err}</p>}
      <div
        className={"screen play-screen " + (side ? "compare" : "")}
        ref={screen}
      >
        {side && (
          <GameFrame
            task={task.id}
            build={side}
            key={side + counter}
            phone={phone}
          />
        )}
        {current ? (
          <GameFrame
            task={task.id}
            build={current}
            key={current + counter}
            phone={phone}
          />
        ) : (
          <div className="empty">
            <Gamepad2 />
            <b>还没有可玩版本</b>
            <p>
              {done ? "本次任务已结束。" : "构建并启动检查通过后，在这里试玩。"}
            </p>
          </div>
        )}
        {code && current && (
          <div className="code-diff">
            <div className="row justify-between">
              <b>{side ? "对照版本至当前版本" : "本次提交"}</b>
              <Button size="sm" variant="outline" onClick={() => show(false)}>
                关闭差异
              </Button>
            </div>
            <BuildChanges task={task.id} build={current} before={side} />
          </div>
        )}
      </div>
    </>
  );
}
