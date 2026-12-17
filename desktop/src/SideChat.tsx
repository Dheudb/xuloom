import { useEffect, useLayoutEffect, useRef, type ReactNode } from "react";
import { ArrowUp, ChevronDown, CornerUpRight, MessagesSquare, Plus, RefreshCw, Square, X } from "lucide-react";
import ModelPicker from "./ModelPicker";
import { ReasoningControls } from "./ReasoningControls";
import type { ReasoningProfile, SessionView } from "./types";
import Markdown from "./Markdown";
import TurnProcess from "./TurnProcess";
import GeneratedImages from "./GeneratedImages";
import { InteractionCard } from "./Dialogs";
import { t, tServer } from "./i18n";

export default function SideChat({ session, changeModel, openSettings, tabs, choices, choose, create, pending, sync, close, update, send, stop, onError, resizer, takeover, sending }: {
  changeModel: (value: string | Partial<Pick<ReasoningProfile, "thinking" | "effort">>) => void;
  openSettings: () => void;
  tabs: ReactNode; choices: { id: string; busy: boolean }[]; choose: (id: string) => void; create: () => void;
  session?: SessionView; pending: boolean; sync: () => void; close: () => void; update: (draft: string) => void;
  send: () => void; stop: () => void; onError: (error: unknown) => void;
  resizer: ReactNode; takeover: () => void; sending: boolean;
}) {
  const input = useRef<HTMLTextAreaElement>(null), feed = useRef<HTMLDivElement>(null);
  const following = useRef(true);
  useEffect(() => { if (!pending) input.current?.focus(); }, [session?.id, pending]);
  useLayoutEffect(() => {
    if (feed.current && following.current) feed.current.scrollTop = feed.current.scrollHeight;
  }, [session?.messages, session?.interactions]);
  const busy = !!session?.busy;
  const context = session?.sideContext;
  const openedAt = useRef<number | undefined>(undefined);
  useEffect(() => { if (openedAt.current === undefined && session) openedAt.current = context?.syncedAt || 0; }, [session, context]);
  const time = context && new Date(context.syncedAt).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false });
  const locked = pending || !!session?.modelChanging || !!session?.stopping || !!session?.disconnected;
  const ready = !!session?.draft.trim() && !locked && !sending;
  function submit() {
    if (!ready) return;
    following.current = true;
    if (busy) takeover(); else send();
  }
  return <section className="side-chat inspector" aria-label={t("侧边聊天")} aria-busy={pending}
    onKeyDown={event => {
      if (event.key === "Escape" && !event.defaultPrevented && !event.nativeEvent.isComposing) {
        event.stopPropagation(); close();
      }
    }}>
    {resizer}
    {tabs}
    <header>
      {choices.length > 0 && <div className="side-picker">
        <select aria-label={t("切换侧聊")} value={session?.id || ""} disabled={pending}
          onChange={event => choose(event.target.value)}>
          {choices.map(({ id, busy }, index) => <option key={id} value={id}>
            {t("侧聊 {number}", { number: index + 1 })}{busy && t(" · 执行中")}
          </option>)}
        </select>
        <ChevronDown size={14} aria-hidden />
      </div>}
      <button className="side-create" type="button" disabled={pending} onClick={create}>
        <Plus size={15} aria-hidden />{t("新建侧聊")}
      </button>
      <button className="icon-button" title={t("关闭侧边聊天")} aria-label={t("关闭侧边聊天")} onClick={close}><X size={17} /></button>
    </header>
    {session && <div className="side-context">
      <span role="status" title={context && new Date(context.syncedAt).toLocaleString()}>
        {pending ? t("正在同步…") : context
          ? <>{openedAt.current !== undefined && openedAt.current !== context.syncedAt ? t("已同步") : t("主对话快照")} · {time}{context.truncated && t(" · 节选")}</>
          : t("尚未同步主对话")}
      </span>
      <button type="button" className="text-button" disabled={locked || busy}
        onClick={sync} title={busy ? t("请等侧聊结束后再同步") : t("更新参考内容，保留侧聊记录和草稿")}>
        <RefreshCw size={13} aria-hidden />{t("同步主对话")}
      </button>
    </div>}
    <div className="side-chat-messages" aria-live="polite" ref={feed} onScroll={event => {
      const el = event.currentTarget;
      following.current = el.scrollHeight - el.scrollTop - el.clientHeight < 56;
    }}>
      {pending && !session ? <p role="status">{t("正在打开侧聊…")}</p> :
        !session?.messages.length && <div className="side-empty">
          <MessagesSquare size={27} strokeWidth={1.5} />
          <strong>{t("在这里单独提问")}</strong>
          <p>{t("侧聊会参考主对话快照。主任务有新进展时，点击同步即可更新。")}</p>
        </div>}
      {session?.messages.map((message, index) => <article key={index} className={"side-message " + message.role}>
        {message.trace && <TurnProcess trace={message.trace} sessionId={session.id} />}
        <div className="markdown" data-quote-owner={session.id} data-quote-source={t("侧聊 · 消息 {number}", { number: index + 1 })}>
          {message.role === "user" ? <div className="user-prompt-text">{message.text}</div> : <Markdown text={message.text} sessionId={session.id} />}
        </div>
        <GeneratedImages files={message.trace?.files} sessionId={session.id} />
      </article>)}
      {session?.interactions.map(interaction => <InteractionCard singleApproval key={interaction.requestId} interaction={interaction}
        respond={(requestId, answer) => window.xuloom.invoke("respond", { session: session.id, requestId, answer }).catch(onError)} />)}
    </div>
    {session?.error && <p className="error" role="alert">{tServer(session.error)}</p>}
    {session && <form onSubmit={event => { event.preventDefault(); submit(); }}>
      <textarea ref={input} rows={1} aria-label={t("侧聊输入")}
        placeholder={busy ? t("按 Enter 接管当前侧聊…") : t("问个相关问题…")} value={session.draft}
        disabled={pending || session.stopping || (busy && !session.steering)} onChange={event => update(event.target.value)}
        onKeyDown={event => {
          if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing && event.keyCode !== 229) {
            event.preventDefault(); submit();
          }
        }} />
      <footer>
        <div className="side-model-controls" aria-busy={!!session.modelChanging}>
          <ModelPicker config={session.config} label={t("选择侧聊模型")} disabled={locked || busy}
            select={changeModel} openSettings={openSettings} />
          <ReasoningControls profile={session.config.modelReasoning?.[session.config.model]}
            disabled={locked || busy} change={changeModel} />
        </div>
        {busy && ready && <button type="submit" className="takeover-button"><CornerUpRight size={14}/>{t("立即接管")}</button>}
        {busy ? <button type="button" className="side-submit" title={t("停止侧聊")} aria-label={t("停止侧聊")} onClick={stop}>
          <Square size={12} fill="currentColor" /></button> :
          <button type="submit" className="side-submit" title={t("发送侧聊")} aria-label={t("发送侧聊")} disabled={!ready}>
            <ArrowUp size={18} /></button>}
      </footer>
    </form>}
  </section>;
}
