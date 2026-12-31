import { useEffect, useState, type FormEvent } from "react";
import {
  CheckCircle2,
  Coins,
  RefreshCw,
  Save,
  Server,
  ShieldCheck,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { api, message, useData } from "./api";
import { ProviderPanel } from "./ProviderPanel";
import {
  endpoint,
  payload,
  validateGroup,
  type Config,
  type Controls,
  type Group,
  type Language,
} from "./providerConfig";
import "./management.css";
import "./providers.css";

type LeaveNotice = (notice: string) => void;

export function Settings({
  refresh,
  onLeaveNotice,
}: {
  refresh: () => void;
  onLeaveNotice: LeaveNotice;
}) {
  const [config, setConfig] = useState<Config>();
  const [error, warn] = useState("");
  const [version, reset] = useState(0);
  const [notice, notify] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    api<Config>(endpoint, undefined, controller.signal)
      .then((data) => {
        if (!controller.signal.aborted) setConfig(data);
      })
      .catch((e) => {
        if (!controller.signal.aborted) warn(message(e));
      });
    return () => controller.abort();
  }, [version]);
  function reload() {
    setConfig(undefined);
    notify("");
    warn("");
    reset((v) => v + 1);
  }
  if (error)
    return (
      <div className="row wrap">
        <p role="alert">{error}</p>
        <Button type="button" onClick={reload}>
          <RefreshCw />
          重新读取
        </Button>
      </div>
    );
  if (!config) return <p role="status">正在读取本机配置…</p>;
  return (
    <Editor
      key={config.revision}
      data={config}
      onLeaveNotice={onLeaveNotice}
      notice={notice}
      dismiss={() => notify("")}
      reload={reload}
      saved={(next) => {
        setConfig(next);
        notify("设置已保存。新任务立即生效，已开始的任务沿用原配置。");
        refresh();
      }}
    />
  );
}

function Editor({
  data,
  onLeaveNotice,
  notice,
  dismiss,
  reload,
  saved,
}: {
  data: Config;
  onLeaveNotice: LeaveNotice;
  notice: string;
  dismiss: () => void;
  reload: () => void;
  saved: (data: Config) => void;
}) {
  const health = useData<{ database: { migration: string } }>(
    "system/health",
    15000,
  );
  const live = useData<Pick<Config, "capacity" | "revision">>(
    "system/settings",
    10000,
  );
  const stale = !!live.data && live.data.revision !== data.revision;
  const [llm, setLLM] = useState<Group>({
    items: data.book.llm,
    backup: false,
  });
  const [image, setImage] = useState<Group>({
    items: data.book.image,
    backup: false,
  });
  const [controls, setControls] = useState(data.book.controls);
  const [error, warn] = useState("");
  const [busy, wait] = useState(false);
  const [saving, savePending] = useState(false);
  const dirty =
    llm.items !== data.book.llm ||
    image.items !== data.book.image ||
    controls !== data.book.controls;
  const language = llm.items[0] as Language;

  useEffect(() => {
    if (!dirty && !busy && !saving) return;
    onLeaveNotice(
      busy
        ? "测试请求已发送，离开后仍可能收费，未保存的修改将丢失。确定离开？"
        : saving
          ? "正在保存设置，离开后需重新核对保存结果。确定离开？"
          : "离开会放弃未保存的设置，是否继续？",
    );
    const beforeUnload = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = true;
    };
    window.addEventListener("beforeunload", beforeUnload);
    return () => {
      onLeaveNotice("");
      window.removeEventListener("beforeunload", beforeUnload);
    };
  }, [dirty, busy, saving, onLeaveNotice]);

  function changed() {
    warn("");
    dismiss();
  }
  function setControl(key: keyof Controls, value: string | null) {
    changed();
    setControls({ ...controls, [key]: value });
  }
  function updatePrices(changes: Partial<Language>) {
    changed();
    setLLM({
      ...llm,
      items: [{ ...language, ...changes }, ...llm.items.slice(1)],
    });
  }
  function numberField(
    key: keyof Controls,
    title: string,
    min: number,
    max: number,
    step = "1",
  ) {
    return (
      <label>
        {title}
        <input
          type="number"
          required
          value={controls[key] ?? ""}
          min={min}
          max={max}
          step={step}
          onChange={(e) => setControl(key, e.target.value)}
        />
      </label>
    );
  }
  async function save(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (busy || saving) return;
    changed();
    const issue =
      validateGroup(llm, data.book.llm) ||
      validateGroup(image, data.book.image);
    if (issue) return warn(issue);
    const text = payload(llm, data.book.llm);
    const pictures = payload(image, data.book.image);
    const activePrice = text[0];
    if (
      controls.default_unit !== "TOK" &&
      (!("price_currency" in activePrice) ||
        controls.default_unit !== activePrice.price_currency ||
        !activePrice.input_per_million ||
        !activePrice.output_per_million)
    ) {
      return warn(
        "按金额设置默认预算时，请填写当前供应商对应币种和输入、输出单价。",
      );
    }
    const kept = new Set([...text, ...pictures].map((p) => p.id));
    const removed = [...data.book.llm, ...data.book.image]
      .filter((p) => !kept.has(p.id))
      .map((p) => p.id);
    savePending(true);
    try {
      const updated = await api<Config>(endpoint, {
        revision: data.revision,
        book: { controls, llm: text, image: pictures },
        removed,
      });
      saved(updated);
    } catch (e) {
      warn(message(e));
    } finally {
      savePending(false);
    }
  }

  return (
    <form className="runtime-form" onSubmit={save} autoComplete="off">
      <div className="panel runtime-head">
        <div>
          <div className="row wrap">
            <h2>本机运行设置</h2>
            <span className={"save-state " + (dirty ? "pending" : "")}>
              {dirty
                ? "有未保存的更改"
                : data.source === "saved"
                  ? "已加密保存"
                  : data.source === "legacy"
                    ? "已载入旧设置"
                    : "初始配置 · .env"}
            </span>
          </div>
          <p>
            数据库{" "}
            {health.error ||
              (health.data
                ? "已就绪 · " + health.data.database.migration
                : "检查中")}
            　·　在线并发数{" "}
            {live.error ? "未知" : (live.data?.capacity ?? data.capacity)}
          </p>
        </div>
        <div className="row wrap">
          <Button
            type="button"
            variant="outline"
            disabled={busy || saving}
            onClick={() => {
              if (
                !dirty ||
                window.confirm("重新读取会放弃未保存的设置，是否继续？")
              )
                reload();
            }}
          >
            <RefreshCw />
            重新读取
          </Button>
          <Button disabled={busy || saving} type="submit">
            <Save />
            {saving ? "保存中…" : "保存设置"}
          </Button>
        </div>
        {error && <p role="alert">{error}</p>}
        {stale && !error && (
          <p role="alert">
            其他窗口已更新设置。请先核对未保存的修改，再点「重新读取」。
          </p>
        )}
        {notice && !stale && (
          <p className="provider-feedback successful" role="status">
            <CheckCircle2 size={15} />
            {notice}
          </p>
        )}
      </div>
      <div className="settings-note">
        <ShieldCheck size={17} />
        <p>
          保存后密钥在本机加密，新任务立即生效，已开始的任务保持原配置。点击模型框可自动获取已存供应商的模型，也可手动填写。
        </p>
      </div>
      <fieldset disabled={busy || saving} className="runtime-grid">
        <ProviderPanel
          kind="llm"
          group={llm}
          saved={data.book.llm}
          revision={data.revision}
          timeout={controls.llm_timeout}
          onBusy={wait}
          onChange={(next) => {
            changed();
            setLLM(next);
          }}
        />
        <ProviderPanel
          kind="image"
          group={image}
          saved={data.book.image}
          revision={data.revision}
          timeout={controls.llm_timeout}
          onBusy={wait}
          onChange={(next) => {
            changed();
            setImage(next);
          }}
        />
        <section className="panel">
          <div className="panel-head">
            <h2>
              <Coins />
              计价与新批次预算
            </h2>
          </div>
          <div className="runtime-fields">
            <label>
              默认预算上限
              <input
                type="number"
                min="0"
                step="0.000001"
                value={controls.default_budget ?? ""}
                placeholder="不限"
                onChange={(e) =>
                  setControl("default_budget", e.target.value || null)
                }
              />
            </label>
            <label>
              默认单位
              <input
                maxLength={3}
                pattern="[A-Z]{3}"
                required
                value={controls.default_unit}
                onChange={(e) =>
                  setControl("default_unit", e.target.value.toUpperCase())
                }
              />
            </label>
            <p className="price-owner">下方单价属于「{language.name}」</p>
            <label className="wide">
              计价币种
              <input
                maxLength={3}
                pattern="[A-Z]{3}"
                value={language.price_currency ?? ""}
                placeholder="如 CNY 或 USD，按 TOK 计量时留空"
                onChange={(e) =>
                  updatePrices({
                    price_currency: e.target.value.toUpperCase() || null,
                  })
                }
              />
            </label>
            <label>
              每百万输入单价
              <input
                type="number"
                min="0"
                step="0.000001"
                value={language.input_per_million ?? ""}
                placeholder="未设置"
                onChange={(e) =>
                  updatePrices({ input_per_million: e.target.value || null })
                }
              />
            </label>
            <label>
              每百万输出单价
              <input
                type="number"
                min="0"
                step="0.000001"
                value={language.output_per_million ?? ""}
                placeholder="未设置"
                onChange={(e) =>
                  updatePrices({ output_per_million: e.target.value || null })
                }
              />
            </label>
            <p>
              TOK
              统计输入和输出用量之和。金额预算需要同币种的实际单价。修改默认值不影响已有批次。
            </p>
          </div>
        </section>
        <section className="panel">
          <div className="panel-head">
            <h2>
              <Server />
              执行环境
            </h2>
          </div>
          <div className="runtime-fields">
            {numberField("worker_count", "并行任务数", 1, 12)}
            {numberField("llm_timeout", "请求超时（秒）", 0.1, 1800, "0.1")}
            {numberField("step_timeout", "单步超时（秒）", 5, 7200)}
            {numberField("receipt_poll_seconds", "核对间隔（秒）", 10, 86400)}
            {numberField("source_limit", "源码上限（字节）", 4096, 10000000)}
            <p>减少并发数会等待当前步骤完成。启动时指定的并发数优先。</p>
          </div>
        </section>
      </fieldset>
    </form>
  );
}
