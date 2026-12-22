import type { Dispatch, SetStateAction } from "react";
import { mobileHistory, type Cursor } from "./mobileHistory.ts";
import { applyEvent, beginTurn } from "./state";
import type { SessionView, SessionCatalog } from "./types";
import { t } from "./i18n.ts";
import { outcomeLabel } from "./tool-presentation.ts";

export type MobileContext = {
  catalog: SessionCatalog;
  sessions: SessionView[];
  activeId: string;
  blocked: boolean;
  setSessions: Dispatch<SetStateAction<SessionView[]>>;
};
export type MobileRequest = {
  ids: string[];
  before?: Cursor;
  parent?: string;
  session: string;
  revision: string;
  permission: SessionView["permissionMode"];
  action: "state" | "send" | "stop" | "takeover" | "append" | "respond" | "model" | "effort" | "syncSide";
  effort: string;
  text: string;
  model: string;
  answer: "allow" | "deny";
  requestId: string;
};

function models(s: SessionView) {
  return (s.config.connections || []).slice(0, 32).flatMap(c => (c.models || []).slice(0, 100).map(model => ({
    value: JSON.stringify([c.connectionId, model]), label: (c.connectionName + " · " + model).slice(0, 150),
  })));
}
function reasoning(s: SessionView) {
  const profile = s.config.modelReasoning?.[s.config.model];
  if (!profile?.efforts.length || profile.thinking === "disabled") return;
  return { effort: profile.effort, options: ["default", ...profile.efforts] };
}
function revision(s: SessionView) {
  const last = s.messages.at(-1);
  return JSON.stringify([s.busy, s.messages.length, last?.id, last?.trace?.id, last?.trace?.startedAt,
    s.config.connectionId, s.config.model, reasoning(s)?.effort, s.permissionMode, s.interactions[0]?.requestId]);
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
function snapshot(s: SessionView) {
  return {
    id: s.id, revision: revision(s), busy: s.busy, full: s.permissionMode === "full",
    reasoning: reasoning(s), sideContext: s.sideContext,
    changes: (s.fileChanges || []).slice(0, 12).map(f => ({ path: f.path, added: f.added, removed: f.removed,
      diff: f.diff?.slice(0, 4000), truncated: f.truncated || f.diff?.length > 4000 })),
    ...mobileHistory(s.messages), activity: s.tools.slice(-4).map(tool => ({ name: tool.name, status: tool.status, statusLabel: outcomeLabel(tool) })),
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
  if (!s && req.action === "state") return { id: req.session, loading: true };
  if (!s || s.permissionMode !== req.permission) return conflict;
  if (req.action === "state") return req.before ? mobileHistory(s.messages, req.before) : snapshot(s);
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
  else if (req.action === "syncSide" && !s.busy && req.parent) {
    const parent = sessions.find(item => item.id === req.parent && !item.remote && !item.disconnected);
    if (!parent || !s.sideChat || s.sideChat.parentSessionId !== parent.persistedId || parent.project !== s.project) return conflict;
    const sideContext = await invoke("session.side.sync", { session, parent: parent.id });
    update(item => ({ ...item, sideContext, error: "" }));
  } else if (!s.busy && ((req.action === "model" && models(s).some(m => m.value === req.model)) ||
      (req.action === "effort" && reasoning(s)?.options.includes(req.effort)))) {
    const { connectionId, model } = s.config;
    update(item => ({ ...item, modelChanging: true }));
    try {
      const [nextId, nextModel] = req.action === "model" ? JSON.parse(req.model) : [connectionId, model];
      const config = req.action === "effort"
        ? await invoke("config.reasoning", { session, connectionId, model, effort: req.effort })
        : await invoke("config.select", { session, connectionId: nextId, model: nextModel });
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
