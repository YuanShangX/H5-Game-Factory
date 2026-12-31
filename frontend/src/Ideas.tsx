import { useEffect, useMemo, useState } from "react";
import {
  Plus,
  Sparkles,
  Search,
  Upload,
  ArrowUpRight,
  FileText,
  Tags,
  Check,
  Lightbulb,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { api, type Choice, date, message, useData, useStudio } from "./api";
import "./ideas.css";

type Origin = {
  no: string;
  kind: string;
  prior_uses: number;
  filename?: string;
  model?: string;
  key: string;
  imported_at: string;
};
type Idea = Choice & {
  description: string;
  tags: string[];
  sources: Origin[];
  uses: number;
};
type Result = { new_ideas: number; new_sources: number; sources: number };
const kinds: Record<string, string> = {
  csv: "CSV",
  json: "JSON",
  manual: "手动录入",
  ai: "AI 生成",
};
const split = (tags: string) =>
  Array.from(
    new Set(
      tags
        .split(/[,，]/)
        .map((t) => t.trim())
        .filter(Boolean),
    ),
  );
const actions = { manual: "手动录入", generate: "AI 生成", import: "导入文件" };
type Action = keyof typeof actions;
function SourceForm({
  mode,
  finish,
  close,
}: {
  mode: Action;
  finish: (r: Result) => void;
  close: () => void;
}) {
  const [text, write] = useState("");
  const [tags, setTags] = useState("");
  const [count, setCount] = useState(3);
  const [file, choose] = useState<File>();
  const [error, fail] = useState("");
  const [busy, wait] = useState(false);
  const payload = useMemo(
    () => ({
      request_id: crypto.randomUUID(),
      ...(mode === "manual"
        ? { description: text, tags: split(tags) }
        : { topic: text, count }),
    }),
    [mode, text, tags, count],
  );
  async function save() {
    wait(true);
    fail("");
    try {
      if (mode === "import" && file) {
        const res = await fetch(
          "/api/ideas/import?filename=" + encodeURIComponent(file.name),
          {
            method: "POST",
            headers: { "Content-Type": "application/octet-stream" },
            body: file,
          },
        );
        const info = await res.json();
        if (!res.ok) throw new Error(info.error?.message || "导入失败");
        finish(info);
      } else finish(await api<Result>("ideas/" + mode, payload));
    } catch (e) {
      fail(message(e));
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
      <DialogContent className="dialog" showCloseButton={!busy}>
        <DialogHeader>
          <DialogTitle>{actions[mode]}</DialogTitle>
          <DialogDescription>
            {mode === "import"
              ? "支持 CSV 和 JSON，最大 8 MiB。相同正文只建立一条创意，原始来源分别保存。"
              : mode === "manual"
                ? "首行作为标题，请另起一行描述玩法。"
                : "将通过当前模型生成原创玩法并保存至创意库。本次调用独立于任务预算。"}
          </DialogDescription>
        </DialogHeader>
        {mode === "import" ? (
          <>
            <input
              type="file"
              aria-label="上传创意"
              accept=".csv,.json"
              onChange={(e) => choose(e.target.files?.[0])}
            />
            <p>
              CSV 表头为「序号、创意描述、调用次数」。JSON
              为包含相同字段的对象数组。
            </p>
          </>
        ) : (
          <>
            <textarea
              aria-label="创意正文"
              value={text}
              maxLength={mode === "manual" ? 10000 : 1000}
              rows={6}
              placeholder={
                mode === "manual"
                  ? "输入创意标题与玩法描述"
                  : "描述主题、交互方式或目标用户"
              }
              onChange={(e) => write(e.target.value)}
            />
            {mode === "manual" ? (
              <input
                placeholder="标签，用逗号分隔"
                value={tags}
                onChange={(e) => setTags(e.target.value)}
              />
            ) : (
              <label>
                生成数量
                <select
                  value={count}
                  onChange={(e) => setCount(Number(e.target.value))}
                >
                  {Array.from({ length: 8 }, (_, i) => (
                    <option key={i}>{i + 1}</option>
                  ))}
                </select>
              </label>
            )}
          </>
        )}
        {error && <p role="alert">{error}</p>}
        <Button
          onClick={save}
          disabled={busy || (mode === "import" ? !file : !text.trim())}
        >
          {busy
            ? "正在处理…"
            : mode === "generate"
              ? "生成并保存"
              : mode === "manual"
                ? "保存创意"
                : "确认导入"}
        </Button>
      </DialogContent>
    </Dialog>
  );
}
function Detail({
  item,
  close,
  refresh,
  find,
}: {
  item: Idea;
  close: () => void;
  refresh: () => void;
  find: (q: string) => void;
}) {
  const open = useStudio((s) => s.openStart);
  const [tags, edit] = useState(item.tags.join("，"));
  const [status, show] = useState("");
  const similar = useData<(Choice & { similarity: number })[]>(
    "ideas/" + item.id + "/related",
  );
  async function save() {
    try {
      await api("ideas/" + item.id + "/tags", { tags: split(tags) });
      show("已保存");
      refresh();
    } catch (e) {
      show(message(e));
    }
  }
  return (
    <Dialog
      open
      onOpenChange={(v) => {
        if (!v) close();
      }}
    >
      <DialogContent className="dialog idea-detail">
        <DialogHeader>
          <DialogTitle>{item.title}</DialogTitle>
          <DialogDescription>
            已启动 {item.uses} 次开发 · {item.sources.length} 条来源
          </DialogDescription>
        </DialogHeader>
        <article>{item.description}</article>
        <div className="row">
          <Tags size={18} />
          <input
            className="flex-1"
            aria-label="修改标签"
            placeholder="用逗号分隔标签"
            value={tags}
            onChange={(e) => {
              show("");
              edit(e.target.value);
            }}
          />
          <Button variant="outline" onClick={save}>
            保存标签
          </Button>
        </div>
        {status && <p role="status">{status}</p>}
        <div>
          <h3>来源记录</h3>
          {item.sources.map((s) => (
            <p key={s.key + s.no}>
              {s.filename || s.model || kinds[s.kind]} · 第 {s.no} 条 · 历史调用{" "}
              {s.prior_uses} 次 · {date(s.imported_at)}
            </p>
          ))}
        </div>
        {similar.data && similar.data.length > 0 && (
          <div>
            <h3>正文相似，供人工比较</h3>
            {similar.data.map((i) => (
              <button
                className="inline-link"
                key={i.id}
                onClick={() => {
                  find(i.title);
                  close();
                }}
              >
                {i.title} · {Math.round(100 * i.similarity)}%
                <ArrowUpRight size={14} />
              </button>
            ))}
          </div>
        )}
        <Button
          onClick={() => {
            close();
            open([item]);
          }}
        >
          从此创意开发
          <ArrowUpRight />
        </Button>
      </DialogContent>
    </Dialog>
  );
}
export function Ideas() {
  const [text, query] = useState("");
  const [q, search] = useState("");
  const [kind, filter] = useState("");
  const [tag, group] = useState("");
  const [offset, page] = useState(0);
  const [selected, pick] = useState<Choice[]>([]);
  const [focus, detail] = useState<Idea>();
  const [mode, show] = useState<Action>();
  const [messageText, inform] = useState("");
  const open = useStudio((s) => s.openStart);
  const tags = useData<string[]>("ideas/tags");
  const limit = 12;
  const { data, error, refresh } = useData<{ total: number; items: Idea[] }>(
    "ideas?" +
      new URLSearchParams({
        q,
        offset: String(offset),
        limit: String(limit),
        ...(kind ? { kind } : {}),
        tag,
      }),
  );
  useEffect(() => {
    const t = window.setTimeout(() => {
      search(text);
      page(0);
    }, 250);
    return () => clearTimeout(t);
  }, [text]);
  function update() {
    refresh();
    tags.refresh();
  }
  function finish(r: Result) {
    inform(
      "已读取 " +
        r.sources +
        " 条，新增 " +
        r.new_ideas +
        " 条创意、" +
        r.new_sources +
        " 条来源。",
    );
    query("");
    search("");
    page(0);
    filter("");
    group("");
    show(undefined);
    update();
  }
  return (
    <>
      <div className="catalog-head">
        <h2>
          创意库 <small>{data ? "共 " + data.total + " 条" : ""}</small>
        </h2>
        <div className="row wrap">
          <Button variant="outline" onClick={() => show("import")}>
            <Upload />
            导入文件
          </Button>
          <Button variant="outline" onClick={() => show("manual")}>
            <Plus />
            手动录入
          </Button>
          <Button onClick={() => show("generate")}>
            <Sparkles />
            AI 生成
          </Button>
        </div>
      </div>
      <div className="catalog-filter">
        <div className="search">
          <Search size={17} />
          <input
            aria-label="搜索创意"
            placeholder="搜索标题、正文或来源序号"
            value={text}
            onChange={(e) => query(e.target.value)}
          />
        </div>
        <select
          aria-label="来源筛选"
          value={kind}
          onChange={(e) => {
            filter(e.target.value);
            page(0);
          }}
        >
          <option value="">全部来源</option>
          {Object.entries(kinds).map(([v, label]) => (
            <option key={v} value={v}>
              {label}
            </option>
          ))}
        </select>
        <select
          aria-label="分类标签"
          value={tag}
          onChange={(e) => {
            group(e.target.value);
            page(0);
          }}
        >
          <option value="">全部标签</option>
          {tags.data?.map((t) => (
            <option key={t}>{t}</option>
          ))}
        </select>
      </div>
      {messageText && (
        <div role="status" className="feedback">
          {messageText}
          <button onClick={() => inform("")}>关闭</button>
        </div>
      )}
      {selected.length > 0 && (
        <div className="selection-bar panel row">
          <b>已选 {selected.length} 条</b>
          <Button
            className="ml-auto"
            variant="ghost"
            size="sm"
            onClick={() => pick([])}
          >
            清空
          </Button>
          <Button size="sm" onClick={() => open(selected)}>
            批量开发
            <ArrowUpRight />
          </Button>
        </div>
      )}
      {error && <p role="alert">{error}</p>}
      {data && data.total === 0 && (
        <div className="panel empty">
          <Lightbulb />
          <b>没有找到匹配的创意</b>
          <p>换一个关键词，或录入新的玩法。</p>
        </div>
      )}
      <div className="idea-grid">
        {data?.items.map((item) => {
          const checked = selected.some((i) => i.id === item.id);
          const first = item.sources[0];
          return (
            <article
              className={"panel idea" + (checked ? " picked" : "")}
              key={item.id}
            >
              <div className="row">
                <FileText size={15} />
                <small>
                  {first ? kinds[first.kind] + " · " + first.no : "未分类"}
                  {item.sources.length > 1
                    ? " 等 " + item.sources.length + " 条来源"
                    : ""}
                </small>
                <button
                  aria-label={"选择" + item.title}
                  className="pick"
                  aria-pressed={checked}
                  onClick={() =>
                    pick((list) =>
                      checked
                        ? list.filter((i) => i.id !== item.id)
                        : [...list, item],
                    )
                  }
                >
                  {checked && <Check size={14} />}
                </button>
              </div>
              <button className="idea-body" onClick={() => detail(item)}>
                <h3>{item.title}</h3>
                <p>
                  {item.description.split("\n").slice(1).join(" ").trim() ||
                    item.description}
                </p>
              </button>
              <div className="row tags">
                {item.tags.slice(0, 3).map((t) => (
                  <button
                    key={t}
                    onClick={() => {
                      group(t);
                      page(0);
                    }}
                  >
                    {t}
                  </button>
                ))}
              </div>
              <div className="row">
                <small>开发 {item.uses} 次</small>
                <button
                  className="inline-link ml-auto"
                  onClick={() => open([item])}
                >
                  开始开发
                  <ArrowUpRight size={15} />
                </button>
              </div>
            </article>
          );
        })}
      </div>
      {data && data.total > limit && (
        <div className="pages">
          <Button
            variant="outline"
            disabled={!offset}
            onClick={() => page(offset - limit)}
          >
            上一页
          </Button>
          {offset / limit + 1} / {Math.ceil(data.total / limit)}
          <Button
            variant="outline"
            disabled={offset + limit >= data.total}
            onClick={() => page(offset + limit)}
          >
            下一页
          </Button>
        </div>
      )}
      {mode && (
        <SourceForm mode={mode} close={() => show(undefined)} finish={finish} />
      )}
      {focus && (
        <Detail
          item={focus}
          close={() => detail(undefined)}
          refresh={update}
          find={(v) => {
            query(v);
            filter("");
            group("");
          }}
        />
      )}
    </>
  );
}
