import type { Dispatch, SetStateAction } from "react";
import { applyEvent, beginTurn } from "./state";
import type { SessionView } from "./types";
import { t } from "./i18n.ts";

export type MobileContext = {
  sessions: SessionView[];
  activeId: string;
  blocked: boolean;
  setSessions: Dispatch<SetStateAction<SessionView[]>>;
};
export type MobileRequest = {
  ids: string[];
  session: string;
  revision: string;
  action: "state" | "send" | "stop" | "takeover" | "append" | "respond" | "model";
  text: string;
  model: string;
  answer: "allow" | "deny";
  requestId: string;
};

export function title(s: SessionView) {
  return (s.title || s.messages[0]?.text || s.project.split(/[\\/]/).pop() || "Xuloom").slice(0, 70);
}
function models(s: SessionView) {
  return (s.config.connections || []).slice(0, 32).flatMap(c => c.models.slice(0, 100).map(model => ({
    value: JSON.stringify([c.connectionId, model]), label: (c.connectionName + " · " + model).slice(0, 150),
  })));
}
function revision(s: SessionView) {
  const last = s.messages.at(-1);
  return JSON.stringify([s.busy, s.messages.length, last?.id, last?.trace?.id, last?.trace?.startedAt,
    s.config.connectionId, s.config.model, s.permissionMode, s.interactions[0]?.requestId]);
}
function approval(s: SessionView) {
  const first = s.interactions[0];
  if (first?.type !== "permission" && first?.type !== "plan_approval") return;
  const detail = first.type === "permission" ? first.request.summary : first.content;
  // Never offer approval for incomplete or truncated text.
  if (typeof detail !== "string" || !detail.trim() || detail.length > 12000) return;
  return { id: first.requestId, tool: first.request?.tool_name || t("执行计划"), detail };
}
function blocked(s: SessionView) {
  return s.stopping || s.controlledExecution || s.contextCompacting || s.modelChanging || s.disconnected;
}
function draft(s: SessionView) {
  return !!(s.draft || s.attachments.length || s.editingId || s.goalMode || s.pendingInputs?.length);
}
function snapshot(list: SessionView[], s: SessionView) {
  let budget = 32000;
  const recent = [];
  for (let i = s.messages.length - 1; i >= Math.max(0, s.messages.length - 72) && budget > 0 && recent.length < 36; i--) {
    const m = s.messages[i];
    const text = m.text || m.trace?.pendingText || "";
    if (!text) continue;
    const size = Math.min(10000, budget);
    recent.push({ role: m.role, text: text.length > size ? "… " + text.slice(-size) : text });
    budget -= Math.min(size, text.length);
  }
  return {
    sessions: list.map(item => ({ id: item.id, title: title(item), side: !!item.sideChat, busy: item.busy })),
    id: s.id, revision: revision(s), busy: s.busy, full: s.permissionMode === "full",
    messages: recent.reverse(), activity: s.tools.slice(-4).map(tool => ({ name: tool.name, status: tool.status })),
    canSend: !blocked(s) && !s.interactions.length && (s.busy ? !!s.steering : !draft(s)),
    hasDraft: !s.busy && draft(s), canStop: !!s.busy && !s.stopping, hasError: !!s.error,
    stopped: s.messages.at(-1)?.trace?.status === "cancelled",
    approval: approval(s), waiting: !!s.interactions.length, queued: s.pendingInputs?.length || 0,
    model: JSON.stringify([s.config.connectionId, s.config.model]), modelName: s.config.model,
    models: !s.busy && !blocked(s) ? models(s) : [],
  };
}

export async function mobileRequest(id: string, req: MobileRequest, current: () => MobileContext) {
  const conflict = { error: t("电脑状态已变化，请刷新后重试。") };
  if (req.action !== "state" && !await window.xuloom.invoke("mobile.commit", { id })) return conflict;
  const { sessions, blocked: changing, setSessions } = current();
  const list = sessions.filter(s => req.ids.includes(s.id) && !s.remote && !s.disconnected);
  const s = list.find(item => item.id === req.session);
  if (!s) return conflict;
  if (req.action === "state") return snapshot(list, s);
  if (changing || req.revision !== revision(s) || s.stopping) return conflict;
  const update = (change: (item: SessionView) => SessionView) =>
    setSessions(previous => previous.map(item => item.id === s.id ? change(item) : item));
  const session = s.id, text = req.text;
  const invoke = window.xuloom.invoke;
  if (req.action === "stop" && s.busy) {
    await invoke("stop", { session });
  } else if (req.action === "respond" && approval(s)?.id === req.requestId) {
    await invoke("respond", { session, requestId: req.requestId, answer: req.answer });
  } else if (blocked(s) || s.interactions.length) return conflict;
  else if (req.action === "model" && !s.busy && models(s).some(m => m.value === req.model)) {
    const [connectionId, model] = JSON.parse(req.model);
    update(item => ({ ...item, modelChanging: true }));
    try {
      const config = await invoke("config.select", { session, connectionId, model });
      update(item => ({ ...item, config }));
    } finally { update(item => ({ ...item, modelChanging: false })); }
  } else if ((req.action === "append" || req.action === "takeover") && s.busy && s.steering) {
    const receipt = await invoke(req.action === "append" ? "prompt.append" : "prompt.takeover",
      { session, text, requestId: id });
    if (receipt.status === "queued") update(item => item.messages.some(m => m.id === receipt.id) ? item : ({
      ...item, pendingInputs: [...(item.pendingInputs || []).filter(m => m.id !== receipt.id), receipt],
    }));
  } else if (req.action === "send" && !s.busy && !draft(s)) {
    update(item => beginTurn(item, text));
    try {
      await invoke("prompt", { session, text, skills: [], mode: "normal", attachments: [] });
    } catch (error) {
      update(item => applyEvent(item, { session, type: "turn_error", message: String(error) }));
      throw error;
    }
  } else return conflict;
  return {};
}
