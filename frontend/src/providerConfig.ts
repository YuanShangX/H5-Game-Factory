export type Kind = "llm" | "image";
export type Transport = "httpx" | "curl";
export type Probe = "models" | "text" | "vision" | "image";
export const endpoint = "system/providers";

type Identity = {
  id: string;
  name: string;
  base_url: string;
  receipt_path: string;
  enabled: boolean;
  key_hint: string;
  // Write-only form fields. An unchanged key is never put into the form.
  api_key?: string;
  clear_key?: boolean;
  confirm_key?: boolean;
};

export type Language = Identity & {
  llm_model: string;
  llm_vision_model: string;
  llm_response_format: "json_object" | "json_schema";
  llm_transport: Transport;
  price_currency: string | null;
  input_per_million: string | null;
  output_per_million: string | null;
};

export type Picture = Identity & {
  image_model: string;
  image_transport: Transport;
  image_unit: string;
  image_usage_terms: string;
  image_cost: string | null;
};

export type Profile = Language | Picture;
export type Controls = {
  llm_timeout: number | string;
  step_timeout: number | string;
  source_limit: number | string;
  worker_count: number | string;
  receipt_poll_seconds: number | string;
  default_budget: string | null;
  default_unit: string;
};

export type Config = {
  revision: string;
  source: "saved" | "environment" | "legacy";
  book: { llm: Language[]; image: Picture[]; controls: Controls };
  configured: boolean;
  image_configured: boolean;
  capacity: number;
};

export type Group = {
  items: Profile[];
  backup: boolean;
};

export function blank(kind: Kind, others: Profile[]): Profile {
  const label = others.length
    ? "新供应商"
    : kind === "llm"
      ? "默认 LLM"
      : "默认 Image";
  let name = label;
  for (let i = 2; others.some((s) => s.name === name); i++)
    name = label + " " + i;
  const item = {
    id: crypto.randomUUID(),
    name,
    enabled: true,
    base_url: "",
    receipt_path: "",
    key_hint: "",
  };
  return kind === "llm"
    ? {
        ...item,
        llm_model: "",
        llm_vision_model: "",
        llm_response_format: "json_schema",
        llm_transport: "httpx",
        price_currency: null,
        input_per_million: null,
        output_per_million: null,
      }
    : {
        ...item,
        image_model: "",
        image_transport: "httpx",
        image_unit: "TOK",
        image_cost: null,
        image_usage_terms: "",
      };
}

export function model(row: Profile) {
  return "llm_model" in row ? row.llm_model : row.image_model;
}

export function transport(row: Profile) {
  return "llm_model" in row ? row.llm_transport : row.image_transport;
}

export function changedRoot(row: Profile, original?: Profile) {
  return (
    !!original && row.base_url.trim().replace(/\/+$/, "") !== original.base_url
  );
}

export function hasStoredKey(row: Profile, original?: Profile) {
  return !!row.key_hint && !row.clear_key && !changedRoot(row, original);
}

export function needsConfirmation(row: Profile, saved: Profile[]) {
  return (
    (row.id !== saved[0].id || !saved[0].enabled) &&
    hasStoredKey(
      row,
      saved.find((it) => it.id === row.id),
    ) &&
    !row.api_key
  );
}

export function choose(items: Profile[], id: string) {
  const first = items.find((p) => p.id === id);
  return first ? [first, ...items.filter((p) => p.id !== id)] : items;
}

export function payload(group: Group, saved: Profile[]) {
  const items = group.backup ? choose(group.items, saved[0].id) : group.items;
  return items.map(({ key_hint: _hint, ...fields }) => fields);
}

export function validateGroup(group: Group, saved: Profile[]) {
  const names = new Set<string>();
  for (const row of group.items) {
    const name = row.name.trim().toLowerCase();
    if (!name) return "请输入供应商名称。";
    if (names.has(name)) return "同类供应商名称不可重复。";
    names.add(name);
    const original = saved.find((s) => s.id === row.id);
    if (
      row.key_hint &&
      changedRoot(row, original) &&
      !row.api_key &&
      !row.clear_key
    )
      return "「" + row.name + "」的地址已改变，请重新输入 API Key。";
    if (row.api_key && !row.base_url.trim())
      return "请先填写「" + row.name + "」的 Base URL。";
    if ("price_currency" in row && row.price_currency === "TOK")
      return "使用 TOK 时请留空计价币种。";
  }
  const chosen = group.items[0];
  if (
    !group.backup &&
    (chosen.enabled || chosen.id !== saved[0].id) &&
    needsConfirmation(chosen, saved) &&
    !chosen.confirm_key
  )
    return "请确认使用「" + chosen.name + "」的已存密钥，或重新输入 API Key。";
  return "";
}
