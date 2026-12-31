import { useMemo, useState } from "react";
import { ArrowRight } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogTitle,
  DialogHeader,
} from "@/components/ui/dialog";
import { api, go, message } from "./api";
import { BudgetField, useBudget } from "./BudgetField";

export type BaseVersion = {
  id: string;
  task_id: string;
  title: string;
  version: number;
};

export function ContinueGame({
  base,
  close,
}: {
  base: BaseVersion;
  close: () => void;
}) {
  const [draft, edit] = useState("");
  const cost = useBudget();
  const { budget, unit } = cost;
  const [confirm, gate] = useState(false);
  const [locked, lock] = useState("");
  const [busy, wait] = useState(false);
  const [error, warn] = useState("");
  const payload = useMemo(
    () => ({
      batch_id: crypto.randomUUID(),
      instruction: draft.trim(),
      locked: locked
        .split("\n")
        .map((x) => x.trim())
        .filter(Boolean),
      mode: confirm ? "staged" : "interactive",
      gates: confirm ? ["plan"] : [],
      budget: budget || null,
      currency: unit,
    }),
    [draft, budget, locked, confirm, unit],
  );
  async function submit() {
    if (busy || !draft.trim()) return;
    wait(true);
    warn("");
    try {
      const task = await api<{ id: string }>(
        "tasks/" + base.task_id + "/builds/" + base.id + "/continue",
        payload,
      );
      close();
      go("studio", task.id);
    } catch (e) {
      warn(message(e));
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
      <DialogContent className="dialog">
        <DialogHeader>
          <DialogTitle>从 v{base.version} 继续开发</DialogTitle>
          <DialogDescription>
            {base.title} ·
            新任务从精修策划开始，沿用此版本的源码和锁定要求。已交付版本保留。
          </DialogDescription>
        </DialogHeader>
        <label>
          修改要求
          <textarea
            className="mt-2 w-full"
            rows={4}
            maxLength={12000}
            placeholder="描述想改变的体验"
            value={draft}
            onChange={(e) => edit(e.target.value)}
          />
        </label>
        <label>
          需要保持不变的内容
          <textarea
            className="mt-2 w-full"
            rows={2}
            maxLength={12000}
            placeholder="每行一项，可留空"
            value={locked}
            onChange={(e) => lock(e.target.value)}
          />
        </label>
        <BudgetField value={cost} />
        <label className="row">
          <input
            type="checkbox"
            checked={confirm}
            onChange={(e) => gate(e.target.checked)}
          />
          策划完成后等我确认
        </label>
        {error && <p role="alert">{error}</p>}
        <Button
          disabled={busy || !draft.trim() || cost.invalid}
          onClick={submit}
        >
          {busy ? "正在创建…" : "创建精修任务"}
          <ArrowRight />
        </Button>
      </DialogContent>
    </Dialog>
  );
}
