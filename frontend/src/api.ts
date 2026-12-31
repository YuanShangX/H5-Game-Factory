import { useEffect, useState, useCallback } from "react";
import { create } from "zustand";

export type Summary = {
  ideas: number;
  assets: number;
  releases: number;
  receipts_due: number;
  counts: Record<string, number>;
  model: string;
  vision: string;
  configured: boolean;
  image_configured: boolean;
  currency: string | null;
  timeout: number;
  default_budget: string | null;
  default_unit: string;
  worker_count: number;
};
export type Mode = "interactive" | "automatic" | "staged";
export type Choice = { id: string; title: string };
export type Task = Choice & {
  game_id: string;
  batch_id: string;
  idea_id: string;
  mode: Mode;
  status: string;
  stage: string;
  phase: string;
  reason: string | null;
  error_code: string | null;
  admitted: boolean;
  step_no: number;
  req_no: number;
  seq: number;
  created_at: string;
  playable_build_id: string | null;
  accepted_build_id: string | null;
  gate_id: string | null;
};
export type EventItem = {
  seq: number;
  kind: string;
  created_at: string;
  run_id: string | null;
  task_id: string;
  payload: Record<string, unknown>;
};
export type Build = {
  id: string;
  task_id: string;
  run_id: string;
  req_no: number;
  digest: string;
  version: number;
  kind: string;
  commit: string;
  created_at: string;
};
export type StepAttempt = {
  id: string;
  req_no: number;
  step_no: number;
  stage: string;
  phase: string;
  status: string;
  finished_at: string;
  outcome: string | null;
  approval: boolean;
};
export type Detail = Task & {
  progress: {
    next: {
      when: "admission" | "confirmation" | "approved" | "success";
      target: string;
    } | null;
    recent: StepAttempt[];
    more: boolean;
  };
  instruction: string;
  base_build_id: string | null;
  default_build_id: string | null;
  candidate_build_id: string | null;
  locked: string[];
  plan: Record<string, unknown> | null;
  pending_plan: Record<string, unknown> | null;
  plan_id: string | null;
  builds: Build[];
  events: EventItem[];
  spent: string;
  reserved: string;
  budget: string | null;
  currency: string;
  decisions: {
    run_id: string;
    req_no: number;
    outcome: string;
    rationale: string;
    evidence: Record<string, unknown>;
  }[];
};
export type Page<T> = { items: T[]; more: boolean };
export function amount(value: string | null) {
  if (value === null) return "不限";
  const [whole, fraction] = value.split(".");
  const decimals = fraction?.replace(/0+$/, "");
  return (
    (whole === "-0" ? "-0" : BigInt(whole).toLocaleString("zh-CN")) +
    (decimals ? "." + decimals : "")
  );
}
export const stages: Record<string, string> = {
  evaluate: "AI 选题",
  plan: "游戏策划",
  assets: "素材制作",
  develop: "游戏开发",
  test: "试玩测试",
  judge: "原型决策",
  package: "正式打包",
  verify: "解压验收",
};
export const statuses: Record<string, string> = {
  queued: "排队中",
  running: "执行中",
  waiting_selection: "等待选题",
  waiting_approval: "等待确认",
  needs_review: "待复核",
  paused: "已暂停",
  skipped: "已跳过",
  shelved: "已暂存",
  delivered: "已交付",
  cancelled: "已取消",
  failed: "执行失败",
};
export const modes: Record<Mode, string> = {
  interactive: "交互模式",
  automatic: "全自动模式",
  staged: "分阶段确认",
};
export const terminal = [
  "skipped",
  "shelved",
  "delivered",
  "cancelled",
  "failed",
];
export const date = (s: string) =>
  new Date(s).toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
export const message = (e: unknown) =>
  e instanceof Error ? e.message : "请求未完成";
export const path = (page: string, id = "") =>
  "#/" + page + (id ? "/" + id : "");
export const go = (page: string, id = "") => {
  location.hash = path(page, id);
};
export async function api<T>(
  url: string,
  payload?: unknown,
  signal?: AbortSignal,
): Promise<T> {
  const response = await fetch("/api/" + url, {
    signal,
    cache: "no-store",
    ...(payload === undefined
      ? {}
      : {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        }),
  });
  const data = await response.json().catch(() => null);
  if (!response.ok)
    throw new Error(
      data?.error?.message || "请求未完成 (" + response.status + ")",
    );
  return data as T;
}
export function useData<T>(url: string | null, poll = 0) {
  const [entry, set] = useState<{ url: string; data: T }>();
  const [error, fail] = useState("");
  const [revision, bump] = useState(0);
  const refresh = useCallback(() => bump((x) => x + 1), []);
  useEffect(() => {
    if (!url) return;
    const abort = new AbortController();
    let timer: number | undefined;
    async function load() {
      try {
        const result = await api<T>(url!, undefined, abort.signal);
        if (!abort.signal.aborted) {
          set({ url: url!, data: result });
          fail("");
        }
      } catch (e) {
        if (!abort.signal.aborted) fail(message(e));
      } finally {
        if (!abort.signal.aborted && poll)
          timer = window.setTimeout(load, poll);
      }
    }
    fail("");
    void load();
    return () => {
      abort.abort();
      clearTimeout(timer);
    };
  }, [url, poll, revision]);
  return { data: entry?.url === url ? entry?.data : undefined, error, refresh };
}
interface Studio {
  selected: Record<string, string | null>;
  choose: (id: string, build: string | null) => void;
  start: Choice[] | null;
  openStart: (ideas: Choice[] | null) => void;
}
export const useStudio = create<Studio>((set) => ({
  selected: {},
  choose: (id, build) =>
    set((s) => ({ selected: { ...s.selected, [id]: build } })),
  start: null,
  openStart: (start) => set({ start }),
}));
