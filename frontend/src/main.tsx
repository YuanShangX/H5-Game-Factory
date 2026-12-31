import { StrictMode, useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import {
  Activity,
  ArrowRight,
  Box,
  ChevronRight,
  ClipboardList,
  Gamepad2,
  Home,
  Layers3,
  Images,
  Lightbulb,
  Menu,
  MonitorPlay,
  Plus,
  ReceiptText,
  RefreshCw,
  Settings2,
  Sparkles,
  X,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  path,
  type Summary,
  type Page,
  type Task,
  useData,
  useStudio,
} from "./api";
import { Tasks, TaskRows } from "./Tasks";
import { Studio } from "./Studio";
import { Start } from "./Start";
import { Ideas } from "./Ideas";
import { Assets } from "./Assets";
import { Releases } from "./Releases";
import { Settings } from "./Settings";
import "./styles.css";

const pages = [
  { id: "home", icon: Home, title: "首页" },
  { id: "ideas", icon: Lightbulb, title: "创意库" },
  { id: "studio", icon: MonitorPlay, title: "开发工作台" },
  { id: "tasks", icon: ClipboardList, title: "任务中心" },
  { id: "assets", icon: Images, title: "素材库" },
  { id: "releases", icon: Box, title: "成品库" },
  { id: "settings", icon: Settings2, title: "系统设置" },
];
function Dashboard({ overview }: { overview?: Summary }) {
  const { data, error, refresh } = useData<Page<Task>>("tasks?limit=6", 4000);
  const open = useStudio((s) => s.openStart);
  const stats = [
    { name: "创意总数", value: overview?.ideas, icon: Lightbulb, tone: "gold" },
    {
      name: "正在执行",
      value: overview ? (overview.counts.running ?? 0) : undefined,
      icon: Activity,
      tone: "blue",
    },
    {
      name: "等待处理",
      value: overview
        ? (overview.counts.needs_review ?? 0) +
          (overview.counts.waiting_approval ?? 0)
        : undefined,
      icon: Layers3,
      tone: "violet",
    },
    { name: "已交付版本", value: overview?.releases, icon: Box, tone: "green" },
  ];
  return (
    <>
      <section className="hero">
        <div>
          <div className="eyebrow">
            <Sparkles size={15} /> H5 GAME FACTORY
          </div>
          <h1>从创意开始，制作新游戏</h1>
          <p>挑选玩法，跟进开发进度，随时试玩和修改。</p>
          <Button onClick={() => open([])}>
            <Plus />
            新建开发任务
          </Button>
        </div>
        <img alt="" src="/island.svg" />
      </section>
      <section className="stats">
        {stats.map((s) => (
          <div className="panel stat" key={s.name}>
            <span className={"tile " + s.tone}>
              <s.icon size={22} />
            </span>
            <div>
              <small>{s.name}</small>
              <strong>{s.value?.toLocaleString() ?? "—"}</strong>
            </div>
          </div>
        ))}
      </section>
      {!!overview?.receipts_due && (
        <div className="notice receipt-notice">
          <ReceiptText size={17} aria-hidden="true" />
          <span>{overview.receipts_due} 笔操作待核对，已保留相应额度。</span>
          <a className="inline-link" href={path("tasks", "receipts")}>
            核对回执 <ArrowRight size={15} />
          </a>
        </div>
      )}
      <section className="panel recent">
        <div className="panel-head">
          <h2>最近开发任务</h2>
          <a className="inline-link" href={path("tasks")}>
            查看全部
            <ArrowRight size={15} />
          </a>
        </div>
        {error ? (
          <p role="alert">
            {error}
            <Button variant="ghost" onClick={refresh}>
              重试
            </Button>
          </p>
        ) : data ? (
          <TaskRows items={data.items} />
        ) : (
          <p className="p-8">正在读取开发记录…</p>
        )}
      </section>
    </>
  );
}
function App() {
  const [route, navigate] = useState(location.hash);
  const [menu, toggle] = useState(false);
  const [leaveNotice, setLeaveNotice] = useState("");
  const [, page, id = ""] = route.split("/");
  const active = pages.find((p) => p.id === page) ?? pages[0];
  const { data, error, refresh } = useData<Summary>("overview", 7500);
  const start = useStudio((s) => s.start);
  const open = useStudio((s) => s.openStart);
  useEffect(() => {
    const handle = () => {
      if (leaveNotice && !window.confirm(leaveNotice)) {
        history.replaceState(history.state, "", route);
        toggle(false);
        return;
      }
      navigate(location.hash);
      toggle(false);
      window.scrollTo(0, 0);
      refresh();
    };
    window.addEventListener("hashchange", handle);
    return () => window.removeEventListener("hashchange", handle);
  }, [refresh, route, leaveNotice]);
  return (
    <div className="app-shell">
      {menu && (
        <button
          className="backdrop"
          aria-label="收起菜单"
          onClick={() => toggle(false)}
        />
      )}
      <aside className={menu ? "shown" : ""}>
        <a className="brand" href={path("home")}>
          <span>
            <Gamepad2 size={25} />
          </span>
          <div>
            游造 <small>2.0</small>
            <em>H5 Game Factory</em>
          </div>
        </a>
        <nav>
          {pages.map((p) => (
            <a
              key={p.id}
              href={path(p.id)}
              aria-current={active.id === p.id ? "page" : undefined}
              onClick={() => toggle(false)}
            >
              <p.icon size={19} />
              {p.title}
              {p.id === "tasks" && !!data?.counts.running && (
                <small>{data.counts.running}</small>
              )}
            </a>
          ))}
        </nav>
        <div className="connection">
          <i className={error ? "bad" : data ? "ok" : ""} />
          {error ? "服务连接中断" : data ? "本地服务已连接" : "正在连接服务"}
        </div>
      </aside>
      <div className="workspace">
        <header>
          <button
            className="mobile"
            aria-label="导航菜单"
            onClick={() => toggle(!menu)}
          >
            {menu ? <X /> : <Menu />}
          </button>
          <span className="crumb">
            工作空间 <ChevronRight size={14} />
          </span>
          <strong>{active.title}</strong>
          <div className="ml-auto row">
            <Button
              variant="ghost"
              size="icon"
              aria-label="刷新状态"
              onClick={refresh}
            >
              <RefreshCw />
            </Button>
            <Button onClick={() => open([])}>
              <Plus />
              新建任务
            </Button>
          </div>
        </header>
        <main>
          {error && <p role="alert">{error}，请检查本机 API 和数据库。</p>}
          {active.id === "home" && <Dashboard overview={data} />}
          {active.id === "ideas" && <Ideas />}
          {active.id === "tasks" && <Tasks key={id} batch={id} />}
          {active.id === "assets" && <Assets />}
          {active.id === "releases" && <Releases key={id} initial={id} />}
          {active.id === "studio" && <Studio id={id} />}
          {active.id === "settings" && (
            <Settings refresh={refresh} onLeaveNotice={setLeaveNotice} />
          )}
        </main>
      </div>
      {start && <Start initial={start} />}
    </div>
  );
}
createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
