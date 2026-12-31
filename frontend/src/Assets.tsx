import { useState } from "react";
import { Images, Upload, Copy, Search } from "lucide-react";
import { Button } from "@/components/ui/button";
import { api, date, message, path, useData, type Page } from "./api";
import "./assets.css";

export type MediaItem = {
  id: string;
  source: string;
  description: string | null;
  terms: string;
  type: "png" | "wav";
  digest: string;
  permitted: boolean;
  created_at: string;
  uses: { build_id: string; task_id: string; version: number; path: string }[];
};
export function Media({ item }: { item: MediaItem }) {
  const [broken, fail] = useState(false);
  const url = "/api/assets/" + item.id + "/file";
  if (!item.permitted || broken) return <span>原件缺失或授权不可用</span>;
  return item.type === "png" ? (
    <img
      src={url}
      loading="lazy"
      alt={item.source}
      onError={() => fail(true)}
    />
  ) : (
    <audio controls preload="none" src={url} onError={() => fail(true)} />
  );
}
function read(file: File) {
  return new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error("文件读取失败"));
    reader.onload = () => resolve(String(reader.result).split(",")[1]);
    reader.readAsDataURL(file);
  });
}
export function Assets() {
  const [q, query] = useState("");
  const [page, move] = useState(0);
  const [form, open] = useState(false);
  const [status, tell] = useState("");
  const [busy, pending] = useState(false);
  const { data, error, refresh } = useData<Page<MediaItem>>(
    "assets?q=" + encodeURIComponent(q.trim()) + "&offset=" + page * 24,
    12000,
  );
  async function submit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const values = new FormData(event.currentTarget);
    const file = values.get("file") as File;
    pending(true);
    tell("");
    try {
      if (!file.size || file.size > 8 * 1024 * 1024)
        throw new Error("请选择大小在 8 MiB 以内的文件。");
      await api("assets", {
        source: values.get("source"),
        terms: values.get("terms"),
        permitted: values.has("permitted"),
        content: await read(file),
      });
      query("");
      move(0);
      refresh();
      open(false);
      tell("已保存素材，可以在方案编辑时选择复用。");
    } catch (e) {
      tell(message(e));
    } finally {
      pending(false);
    }
  }
  return (
    <section className="panel media-list">
      <div className="panel-head">
        <h2>素材库</h2>
        <label className="search">
          <Search size={16} />
          <input
            aria-label="搜索素材"
            value={q}
            onChange={(e) => {
              query(e.target.value);
              move(0);
            }}
            placeholder="名称、用途或编号"
          />
        </label>
        <Button
          variant="outline"
          onClick={() => {
            tell("");
            open(!form);
          }}
        >
          <Upload />
          {form ? "收起" : "导入素材"}
        </Button>
      </div>
      {form && (
        <form onSubmit={submit} className="media-upload">
          <p>支持 PNG、JPEG、WebP 和 15 秒以内的 16 位 PCM WAV，最大 8 MiB。</p>
          <input
            name="file"
            type="file"
            required
            aria-label="选择素材文件"
            accept=".png,.jpg,.jpeg,.webp,.wav"
          />
          <input
            name="source"
            required
            aria-label="素材来源"
            placeholder="名称和来源"
            maxLength={200}
          />
          <input
            name="terms"
            required
            aria-label="使用条件"
            placeholder="授权范围与使用条件"
            maxLength={1000}
          />
          <label>
            <input name="permitted" type="checkbox" required />{" "}
            确认有权将此文件随游戏提供给玩家
          </label>
          <Button disabled={busy}>保存素材</Button>
        </form>
      )}
      {error && <p role="alert">{error}</p>}
      {status && (
        <p className="p-4" role="status">
          {status}
        </p>
      )}
      {data?.items.length === 0 ? (
        <div className="empty p-12">
          <Images />
          <b>{q ? "未找到匹配素材" : "暂无素材"}</b>
          <p>可导入授权文件，也可在制作游戏时按策划方案自动生成。</p>
        </div>
      ) : (
        <div className="media-grid">
          {data?.items.map((a) => (
            <article key={a.id}>
              <div className="media-frame">
                <Media item={a} />
              </div>
              <h3>{a.source}</h3>
              <small>
                {a.type.toUpperCase()} · {date(a.created_at)}
              </small>
              <p>{a.description}</p>
              <details>
                <summary>授权与引用 · {a.uses.length}</summary>
                <p>{a.terms}</p>
                <code>{a.digest}</code>
                {a.uses.map((use) => (
                  <a
                    key={use.build_id + use.path}
                    href={path("studio", use.task_id)}
                  >
                    v{use.version} · {use.path}
                  </a>
                ))}
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={async () => {
                    try {
                      await navigator.clipboard.writeText(a.id);
                      tell("已复制素材编号");
                    } catch {
                      tell(a.id);
                    }
                  }}
                >
                  <Copy />
                  复制编号
                </Button>
              </details>
            </article>
          ))}
        </div>
      )}
      {(page > 0 || data?.more) && (
        <div className="pages">
          <Button
            variant="outline"
            disabled={page === 0}
            onClick={() => move(page - 1)}
          >
            上一页
          </Button>
          {page + 1}
          <Button
            variant="outline"
            disabled={!data?.more}
            onClick={() => move(page + 1)}
          >
            下一页
          </Button>
        </div>
      )}
    </section>
  );
}
