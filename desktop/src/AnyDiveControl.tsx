import { useEffect, useRef, useState } from "react";
import { MonitorPlay } from "lucide-react";
import { t, tServer } from "./i18n";
import type { SessionView } from "./types";

type Pilot = { running: boolean; owned: boolean; hasResult: boolean };
type Props = {
  session: SessionView;
  update: (patch: Partial<SessionView>, id?: string) => void;
  disabled: boolean;
};

export default function AnyDiveControl({ session, update, disabled }: Props) {
  const [visible, setVisible] = useState(false);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [state, setState] = useState<Pilot>();
  const container = useRef<HTMLDivElement>(null);
  const latest = useRef(session);
  latest.current = session;
  const id = session.id;
  useEffect(() => {
    if (!visible) return;
    let live = true;
    const refresh = () => window.xuloom.invoke<Pilot>("anydive.status", { session: id })
      .then(value => { if (live) setState(value); })
      .catch(reason => { if (live) setError(String(reason)); });
    void refresh();
    const timer = window.setInterval(refresh, 1500);
    const outside = (event: PointerEvent) => {
      if (!container.current?.contains(event.target as Node)) setVisible(false);
    };
    document.addEventListener("pointerdown", outside);
    return () => {
      live = false;
      window.clearInterval(timer);
      document.removeEventListener("pointerdown", outside);
    };
  }, [visible, id]);

  async function action(name: "open" | "close" | "result", draft = "") {
    setError("");
    setPending(true);
    try {
      const result = await window.xuloom.invoke("anydive." + name, { session: id, draft });
      if (!container.current) return;
      if (name === "result" && typeof result === "string" && result && !latest.current.busy && !latest.current.editingId) {
        update({ draft: [latest.current.draft, "AnyDive · " + result].filter(Boolean).join("\n\n") }, id);
      }
      setVisible(false);
      setState(undefined);
    } catch (reason) { setError(String(reason)); }
    finally { setPending(false); }
  }
  const locked = pending || !state || (state.running && !state.owned);
  const canShare = !disabled && !session.busy && !session.editingId && !session.goalMode;
  return <div ref={container} className="pilot-entry" onKeyDown={e => {
    if (e.key === "Escape") { setVisible(false); e.stopPropagation(); }
  }}>
    <button type="button" className="pilot-toggle" title="AnyDive" aria-label="AnyDive"
      aria-expanded={visible} onClick={() => { setError(""); setVisible(!visible); }}><MonitorPlay size={16} /></button>
    {visible && <div className="pilot-popover" role="group" aria-label="AnyDive">
      <strong>AnyDive</strong>
      <p>{t("独立配置模型和语音。运行时可能向所选服务发送屏幕和音频。按 Esc 暂停，连按两次停止。")}</p>
      <button type="button" disabled={locked} onClick={() => void action("open")}>{t("打开桌面助手")}</button>
      <button type="button" disabled={locked || !canShare || !session.draft.trim() || !!session.attachments.length}
        onClick={() => void action("open", session.draft)}>{t("复制文本草稿到助手，确认后运行")}</button>
      {state?.owned && <>
        <button type="button" disabled={!canShare || pending || !state.hasResult}
          onClick={() => void action("result")}>{t("将最近结果追加到草稿")}</button>
        <button type="button" disabled={pending} onClick={() => void action("close")}>{t("停止并退出桌面助手")}</button>
      </>}
      {state?.running && !state.owned && <p>{t("请先在原会话退出 AnyDive")}</p>}
      {error && <p role="alert" className="error">{tServer(error)}</p>}
    </div>}
  </div>;
}
