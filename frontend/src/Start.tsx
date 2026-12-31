import { useMemo, useState } from "react";
import { Check, ArrowRight, Search, X } from "lucide-react";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import { BudgetField, useBudget } from "./BudgetField";
import {
  api,
  go,
  message,
  modes,
  stages,
  useData,
  useStudio,
  type Choice,
  type Mode,
} from "./api";

export function Start({ initial }: { initial: Choice[] }) {
  const close = useStudio((s) => s.openStart);
  const { data, error } = useData<Choice[]>("start-options");
  const [query, search] = useState("");
  const [selected, pick] = useState(initial);
  const [mode, changeMode] = useState<Mode>("interactive");
  const [gates, gate] = useState(["plan"]);
  const cost = useBudget();
  const { budget, unit } = cost;
  const [limit, setLimit] = useState("");
  const [busy, working] = useState(false);
  const [problem, show] = useState("");
  const options = useMemo(
    () =>
      (data ?? [])
        .filter((i) =>
          i.title.toLowerCase().includes(query.trim().toLowerCase()),
        )
        .slice(0, 60),
    [query, data],
  );
  const toggle = (idea: Choice) =>
    pick((list) =>
      list.some((i) => i.id === idea.id)
        ? list.filter((i) => i.id !== idea.id)
        : [...list, idea],
    );
  const payload = useMemo(
    () => ({
      batch_id: crypto.randomUUID(),
      idea_ids: selected.map((i) => i.id),
      mode,
      gates: mode === "staged" ? gates : [],
      selection_limit: limit && selected.length > 1 ? Number(limit) : null,
      budget: budget || null,
      currency: unit,
    }),
    [selected, mode, gates, limit, budget, unit],
  );
  async function submit() {
    working(true);
    show("");
    try {
      const result = await api<{ batch_id: string; task_ids: string[] }>(
        "batches",
        payload,
      );
      close(null);
      if (result.task_ids.length === 1) go("studio", result.task_ids[0]);
      else go("tasks", result.batch_id);
    } catch (e) {
      show(message(e));
    } finally {
      working(false);
    }
  }
  return (
    <Dialog
      open
      onOpenChange={(v) => {
        if (!v && !busy) close(null);
      }}
    >
      <DialogContent className="dialog">
        <DialogHeader>
          <DialogTitle>新建开发任务</DialogTitle>
          <DialogDescription>
            选择创意和推进方式。批量启动时每个游戏保留独立进度。
          </DialogDescription>
        </DialogHeader>
        <div className="search">
          <Search size={16} />
          <input
            aria-label="查找创意"
            value={query}
            placeholder="按标题查找创意"
            onChange={(e) => search(e.target.value)}
          />
        </div>
        {selected.length > 0 && (
          <div className="selected-chips">
            {selected.map((i) => (
              <button key={i.id} onClick={() => toggle(i)} title={i.title}>
                <span>{i.title}</span>
                <X size={13} />
              </button>
            ))}
          </div>
        )}
        <div className="option-list">
          {options.map((i) => (
            <button
              key={i.id}
              onClick={() => toggle(i)}
              aria-pressed={selected.some((j) => j.id === i.id)}
            >
              <span>{i.title}</span>
              {selected.some((j) => j.id === i.id) && <Check size={16} />}
            </button>
          ))}
          {!options.length && (
            <p>{data ? "没有匹配的创意" : "正在读取创意…"}</p>
          )}
        </div>
        <div className="segments">
          {(Object.keys(modes) as Mode[]).map((m) => (
            <button
              key={m}
              onClick={() => changeMode(m)}
              aria-pressed={mode === m}
            >
              {modes[m]}
            </button>
          ))}
        </div>
        {mode === "staged" && (
          <div className="row wrap">
            {["plan", "test", "judge"].map((g) => (
              <label key={g}>
                <input
                  type="checkbox"
                  checked={gates.includes(g)}
                  onChange={() =>
                    gate((gs) =>
                      gs.includes(g) ? gs.filter((x) => x !== g) : [...gs, g],
                    )
                  }
                />
                {stages[g]}后
              </label>
            ))}
          </div>
        )}
        <div className="row wrap">
          {selected.length > 1 && (
            <label>
              立项名额
              <input
                type="number"
                min={1}
                max={selected.length}
                placeholder="不限"
                value={limit}
                onChange={(e) => setLimit(e.target.value)}
              />
            </label>
          )}
          <BudgetField value={cost} />
        </div>
        {(error || problem) && <p role="alert">{problem || error}</p>}
        <Button
          onClick={submit}
          disabled={
            busy ||
            selected.length === 0 ||
            selected.length > 200 ||
            (mode === "staged" && !gates.length) ||
            (selected.length > 1 &&
              !!limit &&
              (!Number.isInteger(Number(limit)) ||
                Number(limit) < 1 ||
                Number(limit) > selected.length)) ||
            cost.invalid
          }
        >
          {busy ? "正在提交…" : "启动 " + selected.length + " 个任务"}
          <ArrowRight />
        </Button>
      </DialogContent>
    </Dialog>
  );
}
