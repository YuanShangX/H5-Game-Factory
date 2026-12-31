import { useState } from "react";
import { useData, type Summary } from "./api";

export function useBudget() {
  const { data, error } = useData<Summary>("overview");
  const [custom, edit] = useState<string>();
  const [selected, select] = useState<string>();
  const unit = selected ?? data?.default_unit ?? "TOK";
  const budget = custom ?? data?.default_budget ?? "";
  const invalid =
    !data || (budget !== "" && !/^[0-9]{1,12}(?:\.[0-9]{1,6})?$/.test(budget));
  return {
    budget,
    unit,
    invalid,
    error,
    edit,
    select: (next: string) => {
      select(next);
      edit(next === data?.default_unit ? (data.default_budget ?? "") : "");
    },
    currency: data?.currency,
  };
}
export function BudgetField({
  value,
}: {
  value: ReturnType<typeof useBudget>;
}) {
  return (
    <div className="row wrap budget-input">
      <label>
        预算上限
        <input
          type="number"
          min={0}
          step="0.000001"
          placeholder="不限"
          value={value.budget}
          onChange={(e) => value.edit(e.target.value)}
        />
      </label>
      {value.currency && value.currency !== "TOK" ? (
        <select
          aria-label="计费单位"
          value={value.unit}
          onChange={(e) => value.select(e.target.value)}
        >
          <option value="TOK">TOK</option>
          <option value={value.currency}>{value.currency}</option>
        </select>
      ) : (
        <small>{value.unit}</small>
      )}
      {value.error && <p role="alert">{value.error}</p>}
    </div>
  );
}
