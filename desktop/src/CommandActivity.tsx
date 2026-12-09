import { useEffect, useState } from "react";
import { Terminal } from "lucide-react";
import type { SessionView } from "./types";
import { t, tx } from "./i18n";

function duration(milliseconds: number) {
  const seconds = Math.floor(Math.max(0, milliseconds) / 1000);
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}

export default function CommandActivity({ commands, inspect }: { commands: SessionView["commands"]; inspect: () => void }) {
  const running = Object.values(commands).filter(command => command.status === "running");
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    if (!running.length) return;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [running.length]);
  if (!running.length) return null;
  // Output activity is observable; it does not establish task progress or a deadlock.
  const ages = running.filter(command => command.activity).map(command => {
    const since = Math.max(0, now - (command.receivedAt || now));
    return { elapsed: command.activity!.elapsed_ms + since, quiet: command.activity!.output_idle_ms + since };
  });
  const oldest = ages.sort((a, b) => b.quiet - a.quiet)[0];
  return <button className="worker-strip command-activity" onClick={inspect}
    title={t("仅记录进程与输出活动，不能据此判定任务进展或死循环。")}
    aria-label={t("查看命令活动")}>
    <Terminal size={13} />
    <span>{tx("{count} 个命令运行中", { count: running.length })}</span>
    {oldest && <span data-command-output-age>
      {tx("已运行 {elapsed} · {quiet} 无新输出", { elapsed: duration(oldest.elapsed), quiet: duration(oldest.quiet) })}
    </span>}
  </button>;
}
