import { useEffect, useRef, useState } from "react";
import {
  Cable,
  CheckCircle2,
  ChevronDown,
  Download,
  Image,
  LoaderCircle,
  LockKeyhole,
  Plus,
  Trash2,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { api, message } from "./api";
import { ModelPicker } from "./ModelPicker";
import {
  blank,
  changedRoot,
  choose,
  endpoint,
  hasStoredKey,
  model,
  needsConfirmation,
  transport,
  type Group,
  type Kind,
  type Profile,
  type Probe,
  type Transport,
} from "./providerConfig";

type Props = {
  kind: Kind;
  group: Group;
  saved: Profile[];
  revision: string;
  timeout: number | string;
  onChange: (group: Group) => void;
  onBusy: (active: boolean) => void;
};

type Result = { models?: string[]; message?: string; elapsed_ms: number };
type Action = Exclude<Probe, "models"> | "delete";

const targets = {
  text: "文本模型",
  vision: "视觉模型",
  image: "图片模型",
};

export function ProviderPanel({
  kind,
  group,
  saved,
  revision,
  timeout,
  onChange,
  onBusy,
}: Props) {
  const [row, ...rest] = group.items;
  const label = kind === "llm" ? "LLM" : "Image";
  const previous = saved.find((item) => item.id === row.id);
  const changing = row.id !== saved[0].id;
  const backupAvailable = changing && rest.some((p) => p.id === saved[0].id);
  const moved = changedRoot(row, previous);
  const stored = hasStoredKey(row, previous);
  const switching = needsConfirmation(row, saved);
  const ready =
    !!row.base_url.trim() && !!(stored || row.api_key) && !!model(row).trim();
  const [models, setModels] = useState<string[]>([]);
  const [discovered, markDiscovered] = useState(false);
  const [result, report] = useState("");
  const [error, warn] = useState("");
  const [busy, wait] = useState<Probe>();
  const [action, ask] = useState<Action>();
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);
  function reset() {
    request.current?.abort();
    request.current = null;
    wait(undefined);
    markDiscovered(false);
    setModels([]);
    report("");
    warn("");
  }
  function patch(changes: Partial<Profile>, connection = false) {
    if (connection) reset();
    else if (!result.startsWith("已获取")) {
      report("");
      warn("");
    }
    onChange({ ...group, items: [{ ...row, ...changes }, ...rest] });
  }
  function select(items: Profile[]) {
    reset();
    onChange({
      items: items.map((item) => ({ ...item, confirm_key: false })),
      backup: false,
    });
  }
  function check(probe: Probe) {
    warn("");
    report("");
    if (!row.base_url.trim()) return warn("请先填写 Base URL。");
    if (!row.api_key && !stored) return warn("请先输入这个地址的 API Key。");
    if (switching && !row.confirm_key)
      return warn("请先确认使用该供应商的已存密钥。");
    if ((probe === "text" || probe === "image") && !model(row).trim())
      return warn("请先选择或手动填写模型。");
    if (
      probe === "vision" &&
      "llm_vision_model" in row &&
      !row.llm_vision_model.trim()
    )
      return warn("请先选择或手动填写视觉模型。");
    if (probe === "models") void run(probe);
    else {
      if (busy === "models") reset();
      ask(probe);
    }
  }
  // A user opening a saved profile's picker can continue typing while discovery runs.
  // Do not send drafts, disabled credentials, or unconfirmed keys on focus or mount.
  const discover =
    !discovered &&
    stored &&
    !row.api_key &&
    row.enabled &&
    (!switching || row.confirm_key)
      ? () => check("models")
      : undefined;
  async function run(probe: Probe) {
    if (request.current) return;
    const controller = new AbortController();
    request.current = controller;
    if (probe === "models") markDiscovered(true);
    else onBusy(true);
    wait(probe);
    warn("");
    report("");
    const connection = {
      kind,
      id: row.id,
      base_url: row.base_url,
      api_key: row.api_key || undefined,
      confirm_key: !!row.confirm_key,
      clear_key: !!row.clear_key,
      model: model(row),
      transport: transport(row),
      vision: "llm_vision_model" in row ? row.llm_vision_model : "",
    };
    try {
      const data = await api<Result>(
        endpoint + (probe === "models" ? "/models" : "/test"),
        {
          revision,
          connection,
          timeout,
          ...(probe === "models" ? {} : { target: probe, confirm_cost: true }),
        },
        controller.signal,
      );
      if (controller.signal.aborted) return;
      if (data.models) {
        setModels(data.models);
        report(
          "已获取 " +
            data.models.length +
            " 个模型，可从下方列表选择或手动填写。",
        );
      } else
        report(
          data.message + " · " + (data.elapsed_ms / 1000).toFixed(2) + " 秒",
        );
    } catch (e) {
      if (controller.signal.aborted) return;
      const reason = message(e);
      if (probe === "models") setModels([]);
      warn(
        reason +
          (probe === "models" && !reason.includes("手动填写")
            ? "。仍可手动填写模型 ID。"
            : ""),
      );
    } finally {
      if (request.current === controller) {
        request.current = null;
        wait(undefined);
        if (probe !== "models") onBusy(false);
      }
    }
  }
  const status = !row.enabled
    ? "已停用"
    : !ready
      ? !row.base_url && !model(row)
        ? "未配置"
        : "待补全"
      : "image_model" in row &&
          (!row.image_usage_terms.trim() || row.image_cost === null)
        ? "待补计费与许可"
        : "已配置";
  const actionModel =
    action === "vision" && "llm_vision_model" in row
      ? row.llm_vision_model
      : model(row);
  return (
    <section className="panel provider-panel" aria-label={label + " 配置"}>
      <div className="panel-head">
        <h2>
          {kind === "llm" ? <Cable /> : <Image />}
          {kind === "llm" ? "LLM 文本与视觉" : "Image 图片生成"}
        </h2>
        <span
          className={"provider-state " + (status === "已配置" ? "good" : "")}
        >
          {status}
        </span>
      </div>
      <div className="runtime-fields">
        <div className="wide provider-bar">
          <label htmlFor={kind + "-provider"}>{label} 供应商</label>
          <div className="provider-actions">
            <select
              id={kind + "-provider"}
              value={row.id}
              onChange={(e) => select(choose(group.items, e.target.value))}
            >
              {group.items.map((item) => (
                <option value={item.id} key={item.id}>
                  {item.name || "未命名"}
                  {item.id === saved[0].id ? " · 当前" : ""}
                </option>
              ))}
            </select>
            <Button
              type="button"
              variant="outline"
              aria-label={"新增 " + label + " 供应商"}
              disabled={group.items.length >= 32}
              onClick={() => select([blank(kind, group.items), ...group.items])}
            >
              <Plus />
              新增
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              aria-label={"删除 " + label + " 供应商"}
              title="删除此配置"
              onClick={() => ask("delete")}
            >
              <Trash2 />
            </Button>
          </div>
        </div>
        {backupAvailable && (
          <label className="wide check-line">
            <input
              type="checkbox"
              checked={!group.backup}
              onChange={(e) =>
                onChange({ ...group, backup: !e.target.checked })
              }
            />
            保存后设为当前供应商，取消勾选则仅保存为备用
          </label>
        )}
        <label>
          供应商名称
          <input
            value={row.name}
            required
            maxLength={64}
            autoComplete="off"
            onChange={(e) => patch({ name: e.target.value })}
          />
        </label>
        <label>
          传输方式
          <select
            value={transport(row)}
            onChange={(e) => {
              const method = e.target.value as Transport;
              patch(
                kind === "llm"
                  ? { llm_transport: method }
                  : { image_transport: method },
                true,
              );
            }}
          >
            <option value="httpx">HTTPX</option>
            <option value="curl">系统 curl</option>
          </select>
        </label>
        <label className="wide">
          Base URL
          <input
            type="url"
            inputMode="url"
            autoComplete="off"
            spellCheck={false}
            value={row.base_url}
            maxLength={2048}
            placeholder="https://api.example.com/v1"
            onChange={(e) =>
              patch(
                {
                  base_url: e.target.value,
                  api_key: "",
                  confirm_key: false,
                  clear_key: false,
                },
                true,
              )
            }
          />
        </label>
        <div className="wide key-field">
          <div className="secret-label">
            <label htmlFor={kind + "-key"}>API Key</label>
            {row.key_hint && (
              <button
                type="button"
                className="inline-link"
                onClick={() =>
                  patch(
                    {
                      clear_key: !row.clear_key,
                      api_key: "",
                      confirm_key: false,
                    },
                    true,
                  )
                }
              >
                {row.clear_key ? "撤销清除" : "清除密钥"}
              </button>
            )}
          </div>
          <div className="key-box">
            <LockKeyhole size={15} />
            <input
              id={kind + "-key"}
              key={row.id}
              type="password"
              autoComplete="new-password"
              spellCheck={false}
              maxLength={4096}
              value={row.api_key || ""}
              placeholder={
                row.clear_key
                  ? "保存后移除密钥"
                  : stored
                    ? row.key_hint + "　留空沿用"
                    : "粘贴供应商密钥"
              }
              onChange={(e) =>
                patch(
                  {
                    api_key: e.target.value,
                    clear_key: false,
                    confirm_key: false,
                  },
                  true,
                )
              }
            />
          </div>
          {!!row.key_hint && moved && !row.api_key && !row.clear_key && (
            <p className="key-warning">
              地址已改变，请重新输入该地址的密钥。原密钥不会转发。
            </p>
          )}
          {switching && (
            <label className="check-line key-confirm">
              <input
                type="checkbox"
                checked={!!row.confirm_key}
                onChange={(e) => patch({ confirm_key: e.target.checked }, true)}
              />
              确认使用「{row.name}」的已存密钥 {row.key_hint}
            </label>
          )}
        </div>
        <div className="wide model-heading">
          <strong>模型</strong>
          <Button
            type="button"
            size="sm"
            variant="ghost"
            disabled={busy === "models"}
            onClick={() => check("models")}
          >
            {busy === "models" ? (
              <LoaderCircle className="animate-spin" />
            ) : (
              <Download />
            )}
            {busy === "models"
              ? "获取中…"
              : models.length
                ? "重新获取模型"
                : "获取模型列表"}
          </Button>
        </div>
        {busy && busy !== "models" && (
          <p role="status" className="provider-feedback">
            <LoaderCircle size={14} className="animate-spin" />
            正在测试{targets[busy]}…
          </p>
        )}
        {error && <p role="alert">{error}</p>}
        {result && (
          <p role="status" className="provider-feedback successful">
            <CheckCircle2 size={15} />
            {result}
          </p>
        )}
        {"llm_model" in row ? (
          <>
            <ModelPicker
              title="文本模型"
              discover={discover}
              value={row.llm_model}
              models={models}
              onChange={(llm_model) => patch({ llm_model })}
              onTest={() => check("text")}
              testLabel="测试连接"
            />
            <ModelPicker
              title="视觉模型"
              discover={discover}
              value={row.llm_vision_model}
              models={models}
              placeholder="留空时，关键画面需人工复核"
              onChange={(llm_vision_model) => patch({ llm_vision_model })}
              onTest={() => check("vision")}
              testLabel="测试视觉"
            />
            <label className="wide">
              结构化输出
              <select
                value={row.llm_response_format}
                onChange={(e) =>
                  patch({
                    llm_response_format:
                      e.target.value === "json_object"
                        ? "json_object"
                        : "json_schema",
                  })
                }
              >
                <option value="json_schema">JSON Schema</option>
                <option value="json_object">JSON 对象</option>
              </select>
            </label>
          </>
        ) : (
          <>
            <ModelPicker
              title="图片模型"
              discover={discover}
              value={row.image_model}
              models={models}
              onChange={(image_model) => patch({ image_model })}
              onTest={() => check("image")}
              testLabel="测试出图"
            />
            <label>
              每张费用
              <input
                value={row.image_cost ?? ""}
                type="number"
                min="0"
                step="0.000001"
                placeholder="未设置"
                onChange={(e) => patch({ image_cost: e.target.value || null })}
              />
            </label>
            <label>
              计费单位
              <input
                value={row.image_unit}
                required
                pattern="[A-Z]{3}"
                maxLength={3}
                onChange={(e) =>
                  patch({ image_unit: e.target.value.toUpperCase() })
                }
              />
            </label>
            <label className="wide">
              使用许可
              <textarea
                rows={2}
                value={row.image_usage_terms}
                maxLength={4000}
                placeholder="填写实际获得的授权范围"
                onChange={(e) => patch({ image_usage_terms: e.target.value })}
              />
            </label>
            <p>
              生产出图需单价、许可和匹配的计费单位。未配置时可使用程序绘制和导入素材。
            </p>
          </>
        )}
        <details className="wide provider-extra">
          <summary>
            服务与回执选项
            <ChevronDown size={15} />
          </summary>
          <label className="check-line">
            <input
              type="checkbox"
              checked={row.enabled}
              onChange={(e) =>
                patch({ enabled: e.target.checked, confirm_key: false }, true)
              }
            />
            启用{label}服务
          </label>
          <label>
            回执查询相对路径
            <input
              value={row.receipt_path}
              maxLength={160}
              autoComplete="off"
              spellCheck={false}
              pattern="([A-Za-z0-9_\-]+/)*"
              placeholder="例如 receipts/"
              onChange={(e) => patch({ receipt_path: e.target.value })}
            />
          </label>
          <p>仅在供应商支持原操作查询协议时填写，留空只查本机回执。</p>
        </details>
      </div>
      <Dialog
        open={!!action}
        onOpenChange={(open) => {
          if (!open) ask(undefined);
        }}
      >
        <DialogContent className="probe-dialog">
          <DialogHeader>
            <DialogTitle>
              {action === "delete"
                ? "删除供应商配置"
                : action
                  ? "测试" + targets[action]
                  : ""}
            </DialogTitle>
            <DialogDescription>
              {action === "delete"
                ? "保存设置后移除「" +
                  row.name +
                  "」。已开始的任务和未结回执继续使用原配置。"
                : "将向「" +
                  row.name +
                  "」发送一次真实请求，可能产生费用，费用不计入任务预算。"}
            </DialogDescription>
          </DialogHeader>
          {action && action !== "delete" && (
            <div className="probe-summary">
              <strong>{actionModel}</strong>
              <p>{row.base_url}</p>
              <p>
                {action === "image"
                  ? "将生成并解码一张 1024 × 1024 的图片，不保存到素材库。"
                  : action === "vision"
                    ? "发送一张随机色块，检查模型能否正确识别颜色。"
                    : "发送一条简短测试消息，检查完整的流式响应。"}
              </p>
            </div>
          )}
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              onClick={() => ask(undefined)}
            >
              取消
            </Button>
            <Button
              type="button"
              variant={action === "delete" ? "destructive" : "default"}
              onClick={() => {
                ask(undefined);
                if (action === "delete")
                  select(rest.length ? rest : [blank(kind, [])]);
                else if (action) void run(action);
              }}
            >
              {action === "delete" ? "确认删除" : "确认测试"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </section>
  );
}
