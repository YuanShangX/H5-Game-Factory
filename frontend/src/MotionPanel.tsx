import { useState } from "react";
import { ExternalLink } from "lucide-react";

export type Motion = {
  version: number;
  seed: number;
  device: string;
  samples: number;
  inputs: number;
  camera_shift: number;
  initial_mass: number;
  final_mass: number;
  absorbed: number;
  launched: number;
  speed: number;
  peak_particles: number;
  final_particles: number;
  frames: Record<string, { ms: number }>;
};
export type Comparison = {
  version: number;
  max_position_error: number;
  max_speed_error: number;
  position_tolerance: number;
  speed_tolerance: number;
  state_mismatch_ms: number[];
  changed_pixels: Record<string, number>;
};

function Still({ src, label }: { src: string; label: string }) {
  const [broken, fail] = useState(false);
  return (
    <figure>
      <figcaption>{label}</figcaption>
      {broken ? (
        <p role="alert">关键帧不可用或内容已变更</p>
      ) : (
        <a href={src} target="_blank" rel="noreferrer">
          <img
            loading="lazy"
            src={src}
            alt={label + " 三维重放"}
            onError={() => fail(true)}
          />
        </a>
      )}
    </figure>
  );
}
export function MotionPanel({
  base,
  motion: m,
  prior,
  comparison: c,
}: {
  base: string;
  motion: Motion;
  prior?: Motion;
  comparison?: Comparison;
}) {
  const frames = Object.entries(m.frames).sort(
    ([a, x], [b, y]) =>
      Number(a === "alternate") - Number(b === "alternate") || x.ms - y.ms,
  );
  const [frame, choose] = useState("initial");
  return (
    <section className="spatial">
      <h3>三维重放{prior ? "与基线对比" : ""}</h3>
      <p>
        种子 {m.seed} · {m.inputs} 个输入 · {m.samples} 次采样
        <br />
        独立时钟重放 · 切换视角后最大位移 {m.camera_shift} px
      </p>
      <p>
        质量 {m.initial_mass} → {m.final_mass} · 吞噬 {m.absorbed} · 喷出{" "}
        {m.launched} · 初速 {m.speed}
        <br />
        吞噬粒子峰值 {m.peak_particles} · 结束时 {m.final_particles}
      </p>
      {c && (
        <p>
          对照 v{c.version}，最大位置偏差 {c.max_position_error}（容差{" "}
          {c.position_tolerance}），初速偏差 {c.max_speed_error}（容差{" "}
          {c.speed_tolerance}）。
          {c.state_mismatch_ms.length
            ? "首个状态偏差在 " + c.state_mismatch_ms[0] + " ms。"
            : "各采样点状态一致。"}
        </p>
      )}
      <select
        aria-label="选择三维关键帧"
        value={frame}
        onChange={(e) => choose(e.target.value)}
      >
        {frames.map(([key, f]) => (
          <option value={key} key={key}>
            {key === "alternate"
              ? "切换视角"
              : key === "initial"
                ? "初始画面"
                : (key.startsWith("pull_") ? "牵引" : "喷射") +
                  " · " +
                  f.ms +
                  " ms"}
          </option>
        ))}
      </select>
      {prior && (
        <Still
          key={"base" + frame}
          label={"基线 v" + prior.version}
          src={base + "/baseline/" + frame}
        />
      )}
      <Still
        key={"current" + frame}
        label={
          "本次 v" +
          m.version +
          (c ? " · 变化 " + c.changed_pixels[frame] + " 像素" : "")
        }
        src={base + "/motion/" + frame}
      />
      {prior && (
        <a
          className="inline-link"
          target="_blank"
          rel="noreferrer"
          href={base + "/baseline/trace"}
        >
          基线轨迹 <ExternalLink size={13} />
        </a>
      )}
      <a
        className="inline-link"
        target="_blank"
        rel="noreferrer"
        href={base + "/motion/trace"}
      >
        本次轨迹 <ExternalLink size={13} />
      </a>
    </section>
  );
}
