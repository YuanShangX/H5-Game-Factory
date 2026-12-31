import { useEffect, useId, useRef, useState } from "react";
import { ChevronDown, PlugZap } from "lucide-react";
import { Button } from "@/components/ui/button";

type Props = {
  title: string;
  value: string;
  models: string[];
  discover?: () => void;
  placeholder?: string;
  testLabel: string;
  onTest: () => void;
  onChange: (value: string) => void;
};

export function ModelPicker({
  title,
  value,
  models,
  discover,
  placeholder = "输入模型 ID",
  testLabel,
  onTest,
  onChange,
}: Props) {
  const id = useId();
  const input = useRef<HTMLInputElement>(null);
  const [open, show] = useState(false);
  const [filtered, filter] = useState(false);
  const [cursor, highlight] = useState(-1);
  const choices =
    filtered && value.trim()
      ? models.filter((name) =>
          name.toLowerCase().includes(value.trim().toLowerCase()),
        )
      : models;
  const rows = choices.slice(0, 100);
  const visible = open && models.length > 0;
  function pick(name: string) {
    onChange(name);
    show(false);
    input.current?.focus();
  }
  useEffect(() => {
    if (visible && cursor >= 0)
      document
        .getElementById(id + "-" + cursor)
        ?.scrollIntoView({ block: "nearest" });
  }, [cursor, visible, id]);
  return (
    <div className="model-field">
      <label htmlFor={id}>{title}</label>
      <div className="model-choices">
        <div
          className="model-input"
          onBlur={(e) => {
            if (!e.currentTarget.contains(e.relatedTarget)) show(false);
          }}
        >
          <input
            id={id}
            ref={input}
            autoComplete="off"
            spellCheck={false}
            maxLength={256}
            placeholder={models.length ? "选择或手动填写" : placeholder}
            role="combobox"
            aria-autocomplete="list"
            aria-controls={visible ? id + "-list" : undefined}
            aria-expanded={visible}
            aria-activedescendant={
              visible && rows[cursor] ? id + "-" + cursor : undefined
            }
            value={value}
            onClick={() => {
              discover?.();
              filter(false);
              highlight(-1);
              show(true);
            }}
            onChange={(e) => {
              onChange(e.target.value);
              filter(true);
              highlight(-1);
              show(true);
            }}
            onKeyDown={(e) => {
              if (e.nativeEvent.isComposing) return;
              if (e.key === "Escape") show(false);
              if (discover && e.key === "ArrowDown") {
                e.preventDefault();
                discover();
                show(true);
                return;
              }
              if (e.key === "Enter") {
                e.preventDefault();
                if (visible && rows[cursor]) pick(rows[cursor]);
                else show(false);
              }
              if (
                models.length &&
                (e.key === "ArrowDown" || e.key === "ArrowUp")
              ) {
                e.preventDefault();
                show(true);
                if (!visible) filter(false);
                highlight(
                  e.key === "ArrowDown"
                    ? Math.min(cursor + 1, rows.length - 1)
                    : Math.max(cursor - 1, 0),
                );
              }
            }}
          />
          {(!!models.length || discover) && (
            <button
              type="button"
              className="model-drop"
              aria-label={"展开" + title + "列表"}
              onMouseDown={(e) => e.preventDefault()}
              onClick={() => {
                input.current?.focus();
                discover?.();
                filter(false);
                highlight(-1);
                show(!visible);
              }}
            >
              <ChevronDown size={16} />
            </button>
          )}
          {visible && (
            <div
              className="model-popup"
              role="listbox"
              id={id + "-list"}
              aria-label={title + "列表"}
            >
              {rows.map((name, index) => (
                <div
                  key={name}
                  id={id + "-" + index}
                  role="option"
                  aria-selected={name === value}
                  className={index === cursor ? "highlighted" : ""}
                  onMouseDown={(e) => e.preventDefault()}
                  onClick={() => pick(name)}
                >
                  {name}
                </div>
              ))}
              {!rows.length && <small>未匹配模型，可直接保存手填名称</small>}
              {rows.length < choices.length && (
                <small>仅列出前 100 个，请输入关键词筛选</small>
              )}
            </div>
          )}
        </div>
        <Button type="button" variant="outline" onClick={onTest}>
          <PlugZap />
          {testLabel}
        </Button>
      </div>
    </div>
  );
}
