import { useRef, useState } from "react";
import {
  ArrowUpRight,
  Box,
  CheckCircle2,
  Download,
  Gamepad2,
  Layers3,
  Play,
  RefreshCw,
  RotateCw,
  Search,
  SquarePen,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogTitle,
  DialogDescription,
} from "@/components/ui/dialog";
import {
  api,
  date,
  go,
  message,
  path,
  useData,
  useStudio,
  type Page,
} from "./api";
import { ContinueGame, type BaseVersion } from "./ContinueGame";
import { GameView } from "./Playground";
import { ReportPanel } from "./ReportPanel";
import "./releases.css";

type Product = BaseVersion & {
  game_id: string;
  active_task_id: string | null;
  is_current: boolean;
  engine: string;
  concept: string;
  controls: string;
  accepted_at: string;
  commit: string;
  digest: string;
  report_id: string;
  source_preview_id: string;
  source_test_run_id: string;
  zip_bytes: number;
  files: string[];
  devices: number;
  p95_ms: number | null;
  local_opens: number;
  visual: string;
};
type Playback = { url: string; version: number };
function size(n: number) {
  return n >= 1048576
    ? (n / 1048576).toFixed(2) + " MiB"
    : (n / 1024).toFixed(1) + " KiB";
}
function Cover({ item }: { item: Product }) {
  const [broken, failed] = useState(false);
  const frame =
    "/api/tasks/" + item.task_id + "/reports/" + item.report_id + "/play/frame";
  return (
    <div className="release-cover">
      {broken ? (
        <span role="alert">实测截图不可用</span>
      ) : (
        <>
          <img alt="" aria-hidden="true" src={frame} loading="lazy" />
          <img
            alt={item.title + " 实测画面"}
            src={frame}
            loading="lazy"
            onError={() => failed(true)}
          />
        </>
      )}
      <span className="release-version">
        v{item.version} · {item.engine === "three" ? "3D" : "2D"}
      </span>
      {item.is_current && <span className="release-latest">当前成品</span>}
    </div>
  );
}
function ReleaseCard({
  item,
  onPlayed,
}: {
  item: Product;
  onPlayed: () => void;
}) {
  const [playing, play] = useState<Playback>();
  const [editing, edit] = useState(false);
  const [details, inspect] = useState(false);
  const [error, warn] = useState("");
  const [busy, working] = useState("");
  const [restart, reset] = useState(0);
  const request = useRef("");
  const choose = useStudio((s) => s.choose);
  async function act(action: "play" | "download") {
    working(action);
    warn("");
    const prefix = "releases/" + item.id + "/";
    try {
      if (action === "play") {
        request.current ||= crypto.randomUUID();
        const result = await api<Playback>(prefix + "play", {
          request_id: request.current,
        });
        request.current = "";
        play(result);
        onPlayed();
      } else {
        const response = await fetch("/api/" + prefix + "download", {
          cache: "no-store",
        });
        if (!response.ok)
          throw new Error(
            (await response.json().catch(() => null))?.error?.message ||
              "下载失败",
          );
        const raw = await response.arrayBuffer();
        const hash = Array.from(
          new Uint8Array(await crypto.subtle.digest("SHA-256", raw)),
          (n) => n.toString(16).padStart(2, "0"),
        ).join("");
        if (hash !== item.digest)
          throw new Error("下载内容与成品摘要不符，文件未保存");
        const file = URL.createObjectURL(
          new Blob([raw], { type: "application/zip" }),
        );
        const a = document.createElement("a");
        a.href = file;
        a.download =
          item.title.replace(/[^\p{L}\p{N}_-]/gu, "").slice(0, 48) +
          "-v" +
          item.version +
          ".zip";
        a.click();
        window.setTimeout(() => URL.revokeObjectURL(file), 1000);
      }
    } catch (e) {
      warn(message(e));
    } finally {
      working("");
    }
  }
  return (
    <article className="panel release-card">
      <Cover item={item} />
      <div className="release-body">
        <h2 title={item.title}>{item.title}</h2>
        <small>
          {date(item.accepted_at)} 入库 · {size(item.zip_bytes)}
        </small>
        <p className="release-concept">{item.concept}</p>
        <div className="release-facts">
          <span>
            <CheckCircle2 size={14} /> {item.devices} 种视口通过
          </span>{" "}
          <span title="工作台打开此版本的次数，不包含自动化验收">
            <Gamepad2 size={15} /> 本机试玩 {item.local_opens} 次
          </span>
        </div>
        <div className="release-actions">
          <Button disabled={!!busy} onClick={() => act("play")}>
            <Play />
            {busy === "play" ? "校验中…" : "试玩"}
          </Button>
          <Button
            disabled={!!busy}
            variant="outline"
            onClick={() => act("download")}
          >
            <Download />
            {busy === "download" ? "校验中…" : "下载 ZIP"}
          </Button>
        </div>
        <div className="release-links">
          <button onClick={() => inspect(true)}>
            <Layers3 size={15} />
            验收与版本
          </button>
          {item.active_task_id ? (
            <a href={path("studio", item.active_task_id)}>
              查看开发中任务
              <ArrowUpRight size={15} />
            </a>
          ) : (
            <button onClick={() => edit(true)}>
              <SquarePen size={15} />
              继续开发
            </button>
          )}
        </div>
        {error && <p role="alert">{error}</p>}
      </div>
      {editing && <ContinueGame base={item} close={() => edit(false)} />}
      {playing && (
        <Dialog open onOpenChange={(open) => !open && play(undefined)}>
          <DialogContent className="dialog release-play">
            <div className="row">
              <DialogTitle>
                {item.title} · v{item.version}
              </DialogTitle>
              <Button
                variant="ghost"
                size="icon-sm"
                aria-label="重载成品"
                onClick={() => reset((x) => x + 1)}
              >
                <RotateCw />
              </Button>
            </div>
            <div className="release-screen">
              <GameView key={restart} data={playing} />
            </div>
            <DialogDescription>{item.controls}</DialogDescription>
          </DialogContent>
        </Dialog>
      )}
      {details && (
        <Dialog open onOpenChange={(open) => !open && inspect(false)}>
          <DialogContent className="dialog release-details inspection-dialog">
            <DialogTitle>
              {item.title} · v{item.version}
            </DialogTitle>
            <div className="inspection-body">
              <DialogDescription>
                验收于 {date(item.accepted_at)} · 正式 ZIP ·{" "}
                {size(item.zip_bytes)}
              </DialogDescription>
              <Button
                variant="outline"
                onClick={() => {
                  choose(item.task_id, item.id);
                  go("studio", item.task_id);
                }}
              >
                查看方案、源码差异和版本对比
                <ArrowUpRight />
              </Button>
              <details>
                <summary>交付文件与来源 · {item.files.length} 项</summary>
                <p>游戏编号</p>
                <code>{item.game_id}</code>
                <p>正式构建</p>
                <code>{item.id}</code>
                <p>Git 提交</p>
                <code>{item.commit}</code>
                <p>ZIP SHA-256</p>
                <code>{item.digest}</code>
                <p>精修预览</p>
                <code>{item.source_preview_id}</code>
                <p>精修报告</p>
                <code>{item.source_test_run_id}</code>
                <p>包内清单</p>
                {item.files.map((f) => (
                  <code key={f}>{f}</code>
                ))}
              </details>
              <ReportPanel task={item.task_id} viewed={item.id} />
            </div>
          </DialogContent>
        </Dialog>
      )}
    </article>
  );
}
export function Releases({ initial }: { initial: string }) {
  const [search, query] = useState("");
  const [latest, toggle] = useState(!initial);
  const [offset, skip] = useState(0);
  const [pinned, pin] = useState(initial);
  const params = new URLSearchParams({
    q: search.trim(),
    offset: String(offset),
    limit: "12",
    latest: String(latest),
  });
  if (pinned) params.set("build_id", pinned);
  const { data, error, refresh } = useData<Page<Product>>(
    "releases?" + params,
    15000,
  );
  return (
    <section className="release-library">
      <div className="release-tools">
        <div>
          <h1>成品库</h1>
          <p>已通过解压验收的游戏。下载后通过 HTTP 或 HTTPS 运行。</p>
        </div>
        <div className="row flex-wrap">
          <div className="search">
            <Search size={16} />
            <input
              aria-label="检索成品"
              placeholder="搜索游戏名称"
              value={search}
              maxLength={160}
              onChange={(e) => {
                query(e.target.value);
                skip(0);
                pin("");
              }}
            />
          </div>
          <label className="row">
            <input
              type="checkbox"
              checked={!latest}
              onChange={(e) => {
                toggle(!e.target.checked);
                skip(0);
                pin("");
              }}
            />
            显示历史版本
          </label>
          <Button
            variant="outline"
            size="icon"
            aria-label="刷新成品"
            onClick={refresh}
          >
            <RefreshCw />
          </Button>
        </div>
      </div>
      {pinned && (
        <Button
          variant="outline"
          className="mb-4"
          onClick={() => go("releases")}
        >
          查看全部成品
        </Button>
      )}
      {error && <p role="alert">{error}</p>}
      {data ? (
        <>
          {data.items.length ? (
            <div className="release-grid">
              {data.items.map((item) => (
                <ReleaseCard item={item} key={item.id} onPlayed={refresh} />
              ))}
            </div>
          ) : (
            <div className="panel empty">
              <Box size={32} />
              <h2>
                {search || pinned
                  ? "没有匹配的成品"
                  : "还没有通过正式验收的游戏"}
              </h2>
              <a className="inline-link" href={path("tasks")}>
                查看开发任务
                <ArrowUpRight size={15} />
              </a>
            </div>
          )}
          {(offset > 0 || data.more) && (
            <div className="pages row">
              <Button
                variant="outline"
                disabled={!offset}
                onClick={() => skip(offset - 12)}
              >
                上一页
              </Button>
              <span>{offset / 12 + 1}</span>
              <Button
                variant="outline"
                disabled={!data.more}
                onClick={() => skip(offset + 12)}
              >
                下一页
              </Button>
            </div>
          )}
        </>
      ) : (
        !error && <p>正在读取成品…</p>
      )}
    </section>
  );
}
