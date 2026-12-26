import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  Blocks,
  ChevronRight,
  Folder,
  FolderOpen,
  FolderTree,
  LoaderCircle,
  MessageSquare,
  PanelRightClose,
  PanelRightOpen,
  Paperclip,
  Pencil,
  Plus,
  Settings2,
  Workflow,
  X,
} from "lucide-react";
import type { SessionView, ModelConfig, SessionCatalog, PermissionMode, FileChange, Attachment } from "./types";
import { applyEvent, beginTurn, createSession, draftPatch, rejectedPrompt } from "./state";
import CapabilityPanel, { PanelTabs } from "./CapabilityPanel";
import { Mobile } from "./Mobile";
import { InteractionCard } from "./Dialogs";
import Markdown from "./Markdown";
import { ReferenceNavigation } from "./ReferenceNavigation";
import type { FileReference } from "./references";
import MessageActions from "./MessageActions";
import GitStatus from "./GitStatus";
import SessionSummary from "./SessionSummary";
import SessionSidebar from "./SessionSidebar";
import { CatalogPreferences } from "./catalog-preferences";
import PanelResizer from "./PanelResizer";
import TurnProcess from "./TurnProcess";
import SelectionActions from "./SelectionActions";
import SideChat from "./SideChat";
import { quoteDraft, type QuotedSelection } from "./quoted-selection";
import FileChanges, { relativeFile } from "./FileChanges";
import GeneratedImages from "./GeneratedImages";
import { CORE, PRODUCT_NAME } from "./edition";
import FilePreview from "./FilePreview";
import { clampPanelWidth, clampSidebarWidth, defaultSidebarWidth, DEFAULT_PANEL_WIDTH } from "./panel-width";
import useConversationScroll from "./useConversationScroll";
import Attachments from "./Attachments";
import { displayName, t, tServer, tx } from "./i18n";
import { notifyOnFinish, type TurnOutcome } from "./turn-notify";
import WorkbenchWelcome from "./WorkbenchWelcome";
import WorkbenchComposer from "./WorkbenchComposer";
import WorkbenchDialogs from "./WorkbenchDialogs";
const basename = (value: string) =>
  value.split(/[\\/]/).filter(Boolean).pop() || value;

export default function App() {
  const [sessions, setSessions] = useState<SessionView[]>([]);
  const [activeId, setActiveId] = useState("");
  const [catalog, setCatalog] = useState<SessionCatalog>({ projects: [], view: { sort: "recent" } });
  const preferences = useRef(new CatalogPreferences(catalog));
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [scalingOpen, setScalingOpen] = useState(false);
  const [navigationRepair, setNavigationRepair] = useState(false);
  const [globalModel, setGlobalModel] = useState<ModelConfig>();
  const [modelChanging, setModelChanging] = useState(false);
  const [permissionChanging, setPermissionChanging] = useState(false);
  const [goalDialog, setGoalDialog] = useState<"goal" | "all" | null>(null);
  const [createProjectOpen, setCreateProjectOpen] = useState(false);
  const [collaborationChanging, setCollaborationChanging] = useState(false);
  const [executionDialog, setExecutionDialog] = useState(false);
  const [mcpOpen, setMcpOpen] = useState(false);
  const [rightPanel, setRightPanel] = useState<"tools" | "side" | null>(null);
  const panelOpen = rightPanel === "tools", sideOpen = rightPanel === "side";
  const [sideWidth, setSideWidth] = useState(() => Number(localStorage.getItem("xuloom.sideWidth")) || 410);
  const [sidePending, setSidePending] = useState(false);
  const [sideChoice, setSideChoice] = useState<{ parent: string; id: string }>();
  const sideCreating = useRef(false), sideSending = useRef(new Set<string>());
  const [panelTab, setPanelTab] = useState("");
  const [settingsTab, setSettingsTab] = useState<string>();
  const [activityQuery, setActivityQuery] = useState("");
  const [panelWidth, setPanelWidth] = useState(DEFAULT_PANEL_WIDTH);
  const [filePanelWidth, setFilePanelWidth] = useState(700);
  const [reviewTreeWidth, setReviewTreeWidth] = useState(220);
  const [sidebarWidth, setSidebarWidth] = useState<number>();
  const [viewport, setViewport] = useState(window.innerWidth);
  const [opening, setOpening] = useState(true);
  const [notice, setNotice] = useState("");
  const [buildId, setBuildId] = useState("");
  const [appVersion, setAppVersion] = useState("");
  const [importing, setImporting] = useState(false);
  const [steeringSending, setSteeringSending] = useState(false);
  const steeringRequest = useRef<{session:string;text:string;id:string} | undefined>(undefined);
  const importOwner = useRef<{ id: string; remote: boolean } | null>(null);
  const [fileDrag, setFileDrag] = useState(false);
  const [attachmentPreview, setAttachmentPreview] = useState<{ name: string; source: string }>();
  const dragDepth = useRef(0);
  const fileInput = useRef<HTMLInputElement>(null);
  const [filePreview, setFilePreview] = useState<{ path: string; change?: FileChange; initialView: "diff" | "content"; line?: number; column?: number; directory?: boolean; referenceError?: string; ownerId?: string }>();
  const input = useRef<HTMLTextAreaElement>(null);
  const navigation = useRef(0);
  const turnOutcomes = useRef(new Map<string, TurnOutcome>());
  const active = sessions.find((item) => item.id === activeId);
  // A cold start restores only the parent. Keep the picker independent of loaded engine processes.
  const sideRows = useMemo(() => {
    const rows = active?.scope === "standalone" ? catalog.standalone || [] :
      catalog.projects.find(group => group.sessions.some(row => row.id === activeId))?.sessions || [];
    // Compare catalog paths to each other: Python may resolve Windows casing differently.
    const parent = rows.find(row => row.id === activeId);
    if (!parent || parent.sideParent) return [];
    return rows.filter(row => row.sideParent === parent.sessionId && row.project === parent.project &&
      row.remote?.key === parent.remote?.key && !row.archived && !row.error)
      .sort((a, b) => a.created - b.created || a.id.localeCompare(b.id));
  }, [catalog, active?.scope, activeId]);
  const sideKey = "xuloom.sideSelection." + activeId;
  const preferredSide = useMemo(() => sideChoice?.parent === activeId ? sideChoice.id : localStorage.getItem(sideKey),
    [sideChoice, activeId, sideKey]);
  const sideRow = sideRows.find(row => row.id === preferredSide) || sideRows[0];
  const sideSession = sessions.find(item => item.id === sideRow?.id);
  const runningSides = new Set(sessions.filter(item => item.sideChat && item.busy).map(item => item.id));
  const selectedModel = active?.config || globalModel;
  const shownPanelTab = panelTab || (active?.fileChanges?.length ? "changes" : "activity");
  const conversationScroll = useConversationScroll(activeId, active?.messages, active?.interactions);
  const effectiveSidebarWidth = clampSidebarWidth(sidebarWidth ?? defaultSidebarWidth(viewport), viewport, panelOpen);
  const sideBounds = { min: 320, max: Math.max(320, Math.min(720, viewport - effectiveSidebarWidth - 430)) };
  const sideSize = Math.min(sideBounds.max, Math.max(sideBounds.min, sideWidth));
  const draftSessions = useRef(sessions);
  draftSessions.current = sessions;
  const navigateChat = useRef<(url: string) => void>(() => {});
  navigateChat.current = (url) => { void workspaceAction("chat.open", { url }).catch(onError); };
  const openNotifiedSession = useRef<(id: string) => void>(() => {});
  openNotifiedSession.current = (id) => {
    void workspaceAction("session.select", { id }).then((result) => {
      if (result?.activeId === id) setScalingOpen(false);
    }).catch(onError);
  };
  const lastUser = active?.messages.slice().reverse().find((message) => message.role === "user");
  const lastTrace = active?.messages.at(-1)?.trace;
  const paused = !active?.busy && (["cancelled", "interrupted"].includes(lastTrace?.status || "") ||
    (lastTrace?.status === "error" && lastTrace.canResume === true));
  const resumeAvailable = paused && !active?.draft.trim() && !active?.attachments.length && !active?.editingId && !active?.goalMode &&
    (!active?.goal || ["completed", "cancelled", "budget_exhausted"].includes(active.goal.status));
  function receiveCatalog(value: SessionCatalog) {
    setCatalog(preferences.current.receive(value));
  }

  useEffect(() => {
    const flush = (event: Event) => {
      if (window.xuloom?.flushDrafts(draftSessions.current.map((session) => ({ id: session.id, ...draftPatch(session) }))) === false) {
        event.preventDefault();
        if (event.type === "beforeunload") (event as BeforeUnloadEvent).returnValue = "";
        setNotice(t("草稿保存失败，窗口已保留。请检查存储空间、权限或会话占用，恢复后重试退出。"));
      }
    };
    window.addEventListener("beforeunload", flush);
    window.addEventListener("xuloom-before-quit", flush);
    return () => { window.removeEventListener("beforeunload", flush); window.removeEventListener("xuloom-before-quit", flush); };
  }, []);
  useEffect(() => {
    if (!window.xuloom) {
      setNotice(t("请通过 Xuloom 桌面程序打开工作台。"));
      return;
    }
    window.xuloom
      .invoke("app.initialize")
      .then((value) => {
        setGlobalModel(value.config);
        setBuildId(value.buildId || "");
        setAppVersion(value.version || "");
        if (Number.isFinite(value.layout?.inspectorWidth)) setPanelWidth(value.layout.inspectorWidth);
        if (Number.isFinite(value.layout?.filePreviewWidth)) setFilePanelWidth(value.layout.filePreviewWidth);
        if (Number.isFinite(value.layout?.reviewTreeWidth)) setReviewTreeWidth(value.layout.reviewTreeWidth);
        if (Number.isFinite(value.layout?.sidebarWidth)) setSidebarWidth(value.layout.sidebarWidth);
        receiveCatalog(value.catalog);
        setSessions((value.restored || []).map(createSession));
        setActiveId(value.activeId || "");
        if (value.restoreErrors?.length) setNotice(value.restoreErrors.join("\n"));
        return window.xuloom.invoke("app.ready");
      })
      .catch((error) => setNotice(String(error)))
      .finally(() => setOpening(false));
    return window.xuloom.onEvent((event) => {
      if (event.type === "chat_link") {
        navigateChat.current(event.url);
        return;
      }
      if (event.type === "notification_open") {
        openNotifiedSession.current(event.session);
        return;
      }
      if (event.session) notifyOnFinish(turnOutcomes.current, event);
      if (event.type === "session_loaded") {
        setSessions(previous => previous.some(session => session.id === event.initial.id)
          ? previous.map(session => session.id === event.initial.id && session.disconnected
            ? { ...createSession(event.initial), draft: session.draft, editingId: session.editingId,
                attachments: session.attachments, draftBeforeEdit: session.draftBeforeEdit,
                attachmentsBeforeEdit: session.attachmentsBeforeEdit, logs: session.logs, disconnected: false } : session)
          : [...previous, createSession(event.initial)]);
        return;
      }
      if (event.type === "settings_error") {
        setNotice(event.message);
        return;
      }
      if (event.type === "catalog_changed") {
        receiveCatalog(event.catalog);
        return;
      }
      if (event.type === "session_unloaded") {
        setSessions((previous) => previous.filter((session) => session.id !== event.session));
        return;
      }
      setSessions((previous) =>
        previous.map((session) => applyEvent(session, event)),
      );
    });
  }, []);
  useEffect(() => {
    const resize = () => setViewport(window.innerWidth);
    window.addEventListener("resize", resize);
    return () => window.removeEventListener("resize", resize);
  }, []);
  useEffect(() => {
    if (!active || opening || importing) return;
    const id = active.id, patch = draftPatch(active);
    const timer = setTimeout(() => window.xuloom.invoke("session.update", { id, patch }).catch(onError), 500);
    return () => clearTimeout(timer);
  }, [activeId, active?.draft, active?.editingId, active?.attachments, opening, importing]);
  useEffect(() => {
    if (!sideSession || opening || sidePending) return;
    const { id, draft } = sideSession;
    const timer = setTimeout(() => window.xuloom.invoke("session.update", { id, patch: { draft } }).catch(onError), 500);
    return () => clearTimeout(timer);
  }, [sideSession?.id, sideSession?.draft, opening, sidePending]);
  useEffect(() => {
    if (activeId) window.xuloom.invoke("session.activate", { session: activeId }).catch(onError);
    setRightPanel(panel => panel === "side" ? null : panel);
    setGoalDialog(null);
    setExecutionDialog(false);
    setActivityQuery("");
    if (activeId && !CORE) window.xuloom.invoke("goal.get", { session: activeId }).then((goal) => update({ goal }, activeId)).catch(onError);
  }, [activeId]);
  useEffect(() => {
    input.current?.focus();
    setFilePreview(previous => previous?.ownerId === activeId ? previous : undefined);
  }, [activeId, active?.project]);
  async function navigateReference(target: FileReference, remoteUrl?: string) {
    if (!active) return;
    const intent = navigation.current + (remoteUrl ? 1 : 0);
    let owner = active.id;
    if (remoteUrl) { const loaded = await workspaceAction("chat.open", { url: remoteUrl }); if (!loaded) return; owner = loaded.activeId || loaded.existingId || loaded.id; }
    if (intent !== navigation.current) return;
    setRightPanel("tools");
    let info;
    try { info = await window.xuloom.invoke("files.reference", { session: owner, path: target.path, basePath: target.basePath }); }
    catch (error) {
      if (intent === navigation.current) setFilePreview({path: target.path, initialView: "content", ownerId: owner,
        referenceError: String(error).replace(/^Error: Error invoking remote method '[^']+': Error: /, "")});
      throw error;
    }
    if (intent !== navigation.current) return;
    setFilePreview({ path: info.path, initialView: "content", directory: info.directory, line: target.line, column: target.column, ownerId: owner });
    setRightPanel("tools");
  }
  function openFile(path: string, change?: FileChange) {
    if (!active) return;
    const initialView = change ? "diff" : "content";
    change ||= active.fileChanges?.find((file) => file.path === path || relativeFile(file.path, active.project) === path.replace(/^\.[\\/]/, ""));
    setFilePreview({ path, change, initialView, ownerId: active.id });
    setRightPanel("tools");
  }
  useEffect(() => {
    const handler = (event: KeyboardEvent) => {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "n") {
        event.preventDefault();
        if (!opening && !settingsOpen && !mcpOpen && !createProjectOpen && !scalingOpen) openSession();
      }
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  });

  function update(patch: Partial<SessionView>, id = activeId) {
    setSessions((previous) =>
      previous.map((session) =>
        session.id === id ? { ...session, ...patch } : session,
      ),
    );
  }
  function onError(error: unknown) {
    setNotice(
      String(error).replace(
        /^Error: Error invoking remote method '[^']+': Error: /,
        "",
      ),
    );
  }
  const invoke = useCallback((method: string, params: Record<string, unknown> = {}) =>
    window.xuloom.invoke(method, { session: activeId, ...params }), [activeId]);
  async function saveSideDraft() {
    if (sideSession && sideSession.draft !== (sideRow?.draft || ""))
      await window.xuloom.invoke("session.update", { id: sideSession.id, patch: { draft: sideSession.draft } });
  }
  async function workspaceAction(method: string, params: Record<string, unknown>) {
    const preferenceWrite = method === "catalog.view" ? preferences.current.begin(params as Partial<SessionCatalog["view"]>) : undefined;
    if (preferenceWrite) setCatalog(preferenceWrite.catalog);
    const changesSelection = !["chat.copy", "chat.register", "chat.protocol"].includes(method) && !method.startsWith("catalog.") && !method.startsWith("archive.") &&
      (method !== "session.update" || !!(params.patch as { archived?: boolean } | undefined)?.archived) &&
      (method !== "project.update" || !!(params.patch as { archived?: boolean } | undefined)?.archived);
    const intent = changesSelection ? ++navigation.current : navigation.current;
    if (changesSelection) setOpening(true);
    setNotice("");
    try {
      if (active && ["remote.open", "chat.open", "project.open", "project.create", "session.new", "session.open", "session.select", "session.move", "session.fork"].includes(method)) {
        await saveSideDraft();
        await window.xuloom.invoke("session.update", { id: active.id, patch: draftPatch(active) });
      }
      const result = await window.xuloom.invoke(method, params);
      if (!result) return;
      if (result.notice) setNotice(result.notice);
      if (method === "chat.copy") setNotice(t("聊天链接已复制"));
      if (preferenceWrite) setCatalog(preferences.current.finish(preferenceWrite.id, result));
      else if (result.catalog) receiveCatalog(result.catalog);
      else if (method.startsWith("catalog.")) receiveCatalog(result);
      if (result.id) {
        // A session_loaded event can precede this reply and already receive
        // live output. Never replace that state with its older initial view.
        setSessions((previous) => {
          const kept = previous.filter(session => session.id !== result.movedFrom);
          return kept.some(session => session.id === result.id) ? kept : [...kept, createSession(result)];
        });
      }
      if (changesSelection && intent === navigation.current) {
        if ("activeId" in result) setActiveId(result.activeId);
        else if (result.existingId || result.id) setActiveId(result.existingId || result.id);
      }
      return result;
    } catch (error) {
      if (preferenceWrite) {
        setCatalog(preferences.current.fail(preferenceWrite.id));
        window.xuloom.invoke("catalog.refresh").then(receiveCatalog).catch(() => {});
      }
      throw error;
    } finally {
      if (changesSelection && intent === navigation.current) setOpening(false);
    }
  }
  async function openProject(project?: string) {
    if (!project) { setCreateProjectOpen(true); return; }
    try {
      await workspaceAction("project.open", { path: project });
    } catch (error) {
      onError(error);
    }
  }
  async function openSession(resumeId?: string) {
    try {
      if (resumeId && active) await workspaceAction("session.open", { session: activeId, resumeId });
      else await workspaceAction("session.new", {});
    } catch (error) {
      onError(error);
    }
  }
  async function refresh() {
    if (active) update({ capabilities: await invoke("capabilities.list") });
  }
  function editLastPrompt() {
    if (!active || active.busy || active.editingId || !lastUser?.id) return;
    update({ editingId: lastUser.id, draftBeforeEdit: active.draft, draft: lastUser.text, attachmentsBeforeEdit: active.attachments, attachments: lastUser.attachments || [] });
    requestAnimationFrame(() => input.current?.focus());
  }
  async function branchFrom(index: number) {
    if (!active || active.busy || opening) return;
    const message = active.messages[index];
    const user = active.messages.slice(0, index).reverse().find((item) => item.role === "user");
    await workspaceAction("session.fork", { id: active.id, through: {
      turn: active.messages.slice(0, index + 1).filter((item) => item.role === "assistant").length,
      text: message.text, userId: message.trace?.userMessageId || user?.id, traceId: message.trace?.id,
    } });
  }
  function composerAction(name: string) {
    if (name === "context") { setFilePreview(undefined); setPanelTab("context"); setRightPanel("tools"); return; }
    if (name === "isolation") { setExecutionDialog(true); return; }
    if (name === "files") fileInput.current?.click();
    else if (name === "goal") {
      if (active?.goal && !["completed", "cancelled", "budget_exhausted"].includes(active.goal.status)) { setGoalDialog("goal"); return; }
      if (active?.attachments.length || active?.editingId) { onError(t("请先发送附件或结束提示词编辑，再选择目标模式。")); return; }
      update({ goalMode: true, mode: "normal" });
      requestAnimationFrame(() => input.current?.focus());
    } else if (name === "schedule") {
      if (active?.attachments.length) { onError(t("请先发送附件，或移除附件后设置目标与唤醒。")); return; }
      setGoalDialog("all");
    } else if (name === "plan") {
      if (active?.goal && !["completed", "cancelled", "budget_exhausted"].includes(active.goal.status)) { onError(t("请先结束当前目标，再切换计划模式。")); return; }
      update({ mode: active?.mode === "plan" ? "normal" : "plan", goalMode: false });
    } else if (name === "skills") {
      const draft = active?.draft || "";
      const nextDraft = draft + (draft && !/\s$/.test(draft) ? " $" : "$");
      update({ draft: nextDraft });
      requestAnimationFrame(() => {
        input.current?.setSelectionRange(nextDraft.length, nextDraft.length);
        input.current?.focus();
      });
    }
    else if (name === "mcp") setMcpOpen(true);
    else if (name === "settings") void openSettings();
  }
  async function resume() {
    if (!resumeAvailable || !active || active.disconnected || opening || importing || modelChanging || permissionChanging || collaborationChanging) return;
    const id = active.id;
    conversationScroll.followLatest();
    update({ busy: true, error: "" }, id);
    try {
      await window.xuloom.invoke("prompt.resume", { session: id });
    } catch (error) {
      update({ busy: false, error: String(error) }, id);
    }
  }
  async function appendInput(takeover = false, queued?: {id:string;text:string}, owner = active): Promise<boolean> {
    if (!owner?.busy || !owner.steering || owner.stopping || owner.controlledExecution || steeringSending) return false;
    const id = owner.id, text = queued?.text || owner.draft.trim();
    if (!text) return false;
    if (steeringRequest.current?.session !== id || steeringRequest.current?.text !== text)
      steeringRequest.current={session:id,text,id:crypto.randomUUID()};
    setSteeringSending(true);
    try {
      const receipt=await window.xuloom.invoke(takeover ? 'prompt.takeover' : 'prompt.append',
        {session:id,text,requestId:queued?.id || steeringRequest.current.id});
      setSessions(previous=>previous.map(s=>s.id===id?{...s,error:'',draft:!queued && s.draft.trim()===text?'':s.draft,
        ...(receipt.status==='queued' && !s.messages.some(m=>m.id===receipt.id)?{pendingInputs:[...(s.pendingInputs||[]).filter(item=>item.id!==receipt.id),receipt]}:{})}:s));
      steeringRequest.current=undefined;
      return true;
    } catch(error) { update({error:String(error),errorAction:undefined},id); return false; }
    finally { setSteeringSending(false); }
  }
  async function submitVoice(text: string, requestId: string): Promise<boolean> {
    const owner = active;
    if (!owner) return false;
    const preserve = () => setSessions(previous => previous.map(session => session.id === owner.id
      ? { ...session, draft: session.draft.trim() ? session.draft + "\n" + text : text }
      : session));
    if (owner.remote || owner.controlledExecution || owner.contextCompacting || owner.disconnected || owner.goalMode || owner.editingId) {
      preserve();
      return false;
    }
    if (owner.busy) {
      const takeover = !!(owner.steering && !owner.stopping && !owner.controlledExecution && !owner.disconnected && !owner.contextCompacting && owner.goal?.status !== "active");
      const delivered = await appendInput(takeover, { id: requestId, text }, owner);
      if (!delivered) preserve();
      return delivered;
    }
    if (opening || importing || modelChanging || permissionChanging || collaborationChanging || owner.attachments.some(item => item.available === false)) {
      preserve();
      return false;
    }
    if (owner.pendingInputs?.length) {
      preserve();
      onError(t("还有未送达的补充要求，请继续原任务，或先取消这些消息再开始新任务。"));
      return false;
    }
    const id = owner.id, selected = owner.selected, mode = owner.mode;
    conversationScroll.followLatest();
    setSessions(previous => previous.map(session => {
      if (session.id !== id) return session;
      const started = beginTurn({ ...session, attachments: [] }, text);
      return { ...started, draft: session.draft, attachments: session.attachments };
    }));
    try {
      await window.xuloom.invoke("prompt", { session: id, text, skills: selected, mode, attachments: [], preserveDraft: true });
      return true;
    } catch (error) {
      setSessions(previous => previous.map(session => rejectedPrompt(session, owner, text, error, true)));
      return false;
    }
  }
  async function send() {
    if (active?.controlledExecution || active?.contextCompacting || active?.disconnected) return;
    if (active?.busy && active.steering) { await appendInput(); return; }
    if (resumeAvailable) { await resume(); return; }
    if (active?.pendingInputs?.length && !active.busy) { onError(t("还有未送达的补充要求，请继续原任务，或先取消这些消息再开始新任务。")); return; }
    if (opening || importing || modelChanging || permissionChanging || collaborationChanging || !active || active.busy || (!active.draft.trim() && !active.attachments.length)) return;
    if (active.attachments.some(item => item.available === false)) { onError(t("附件上传未完成；请移除后重新添加，再发送任务。")); return; }
    if (active.goalMode) {
      if (active.attachments.length || active.editingId) { onError(t("目标模式请直接输入目标；附件或提示词编辑请先单独发送。")); return; }
      const id = active.id, objective = active.draft.trim();
      update({ busy: true, error: "" }, id);
      let created = false;
      try {
        const goal = await window.xuloom.invoke("goal.create", { session: id, objective, criteria: [objective], skills: active.selected, limits: active.goalLimits });
        created = true;
        update({ goal, goalMode: false, mode: "normal", draft: "" }, id);
        conversationScroll.followLatest();
        await window.xuloom.invoke("goal.run", { session: id });
      } catch (error) {
        update({ busy: false, error: String(error), ...(!created ? { draft: objective, goalMode: true } : {}) }, id);
      }
      return;
    }
    conversationScroll.followLatest();
    const id = active.id,
      text = active.draft.trim() || t("请查看这些附件。"),
      selected = active.selected,
      mode = active.mode,
      attached = active.attachments,
      replaceMessageId = active.editingId;
    setSessions((previous) =>
      previous.map((session) =>
        session.id === id ? replaceMessageId ? { ...session, busy: true, error: "" } : beginTurn(session, text) : session,
      ),
    );
    try {
      await window.xuloom.invoke("prompt", {
        session: id,
        text,
        skills: selected,
        mode,
        replaceMessageId,
        attachments: attached.map((item) => item.id),
      });
    } catch (error) {
      setSessions(previous => previous.map(session => rejectedPrompt(session, active, text, error)));
    }
  }
  function addQuote(quote: QuotedSelection) {
    const owner = draftSessions.current.find(item => item.id === quote.owner);
    if (!owner || owner.controlledExecution) return;
    update({ draft: quoteDraft(owner.draft, quote) }, owner.id);
    if (owner.id === activeId) requestAnimationFrame(() => input.current?.focus());
  }
  function selectPanel(tab: string) {
    if (tab === "side") {
      if (!sideOpen) void openSide();
      return;
    }
    setPanelTab(tab);
    setRightPanel("tools");
  }
  async function openSide(quote?: QuotedSelection, target: string = sideRow?.id || "new") {
    if (!active || active.sideChat || (quote && quote.owner !== active.id) || sideCreating.current || sidePending) return;
    const owner = active, intent = navigation.current;
    const create = target === "new";
    const existing = !create && draftSessions.current.find(item => item.id === target && !item.disconnected);
    setFilePreview(undefined);
    setRightPanel("side");
    sideCreating.current = true;
    setSidePending(true);
    try {
      // Persist a just-typed draft before switching, even if opening another engine evicts this one.
      if (sideSession?.id !== target) await saveSideDraft();
      let next = existing || undefined;
      if (!next) {
        const result = await window.xuloom.invoke("session.side", { session: owner.id,
          ...(create ? { create: true } : { sideId: target }),
          title: t("侧聊：{title}", { title: owner.title || t("新会话") }), draft: create && quote ? quoteDraft("", quote) : "" });
        if (result.catalog) receiveCatalog(result.catalog);
        if (result.id) {
          const initial = createSession(result);
          setSessions(previous => previous.some(item => item.id === initial.id)
            ? previous.map(item => item.id === initial.id && item.disconnected ? initial : item)
            : [...previous, initial]);
          next = initial;
        } else next = draftSessions.current.find(item => item.id === result.existingId);
      }
      if (!next || next.sideChat?.parentSessionId !== owner.persistedId) throw new Error(t("找不到当前主对话下的指定侧聊"));
      localStorage.setItem(sideKey, next.id);
      setSideChoice({ parent: owner.id, id: next.id });
      if (quote && !create) update({ draft: quoteDraft(next.draft, quote) }, next.id);
      if (!next.sideContext && !next.busy) await syncSide(next, owner);
    } catch (error) {
      onError(error);
      if (!sideSession && intent === navigation.current) setRightPanel(panel => panel === "side" ? null : panel);
    } finally { sideCreating.current = false; setSidePending(false); }
  }
  async function syncSide(side = sideSession, parent = active) {
    if (!parent || !side || side.busy || sidePending) return;
    const id = side.id;
    setSidePending(true);
    try {
      const sideContext = await window.xuloom.invoke("session.side.sync", { session: id, parent: parent.id });
      update({ sideContext, error: "" }, id);
    } catch (error) {
      update({ error: String(error) }, id);
    } finally { setSidePending(false); }
  }
  async function changeSideModel(value: string | { thinking?: "default" | "enabled" | "disabled"; effort?: string }) {
    if (!sideSession || sideSession.busy || sideSession.modelChanging || sidePending) return;
    const { id, config } = sideSession;
    update({ modelChanging: true }, id);
    try {
      const [connectionId, model] = typeof value === "string" ? JSON.parse(value) : [config.connectionId, config.model];
      const next = typeof value === "string"
        ? await window.xuloom.invoke("config.select", { session: id, connectionId, model })
        : await window.xuloom.invoke("config.reasoning", { session: id, connectionId, model, ...value });
      update({ config: next }, id);
    } catch (error) { onError(error); }
    finally { update({ modelChanging: false }, id); }
  }
  async function sendSide() {
    const session = sideSession;
    if (!session || session.modelChanging || session.busy || sideSending.current.has(session.id) || !session.draft.trim()) return;
    const text = session.draft.trim(), id = session.id;
    sideSending.current.add(id);
    setSessions(previous => previous.map(item => item.id === id ? beginTurn(item, text) : item));
    try { await window.xuloom.invoke("prompt", { session: id, text, skills: [], mode: "normal", attachments: session.attachments.map(item => item.id) }); }
    catch (error) {
      setSessions(previous => previous.map(item => rejectedPrompt(item, session, text, error)));
    } finally { sideSending.current.delete(id); }
  }
  async function importFiles(files: File[]) {
    if (active?.controlledExecution) { onError(t("此子代理只读；请回原主会话添加资料。")); return; }
    if (!files.length) return;
    if (importing || opening) { onError(importing ? t("正在添加附件，请稍后再添加") : t("会话正在打开，请稍后再添加附件")); return; }
    if (active?.busy) { onError(t("请先停止当前任务，再添加附件")); return; }
    if (active?.remote && !active.remote.attachments) { onError(t("请先更新远端 Xuloom，再传输附件。")); return; }
    setImporting(true);
    let id = activeId;
    const remote = !!active?.remote;
    try {
      const existing = active?.attachments.map((item) => item.id) || [];
      if (existing.length + files.length > 10) throw new Error(t("每条消息最多添加 10 个附件"));
      if (!active) {
        const value = await window.xuloom.invoke("session.new", { scope: "standalone" });
        if (value.catalog) receiveCatalog(value.catalog);
        setSessions((previous) => [...previous, createSession(value)]);
        id = value.id; setActiveId(id);
      }
      importOwner.current = { id, remote };
      const pending: Attachment[] = remote ? files.map(file => ({ id: crypto.randomUUID(), name: file.name || t("粘贴图片"), path: "", size: file.size,
        kind: /\.(png|jpe?g|webp|gif|bmp)$/i.test(file.name) ? "image" : "file", available: false, state: "uploading" })) : [];
      if (pending.length) setSessions(previous => previous.map(session => session.id === id ? { ...session, attachments: [...session.attachments, ...pending] } : session));
      const items = await window.xuloom.importFiles(id, files, existing, remote ? pending.map(item => item.id) : undefined);
      setSessions((previous) => previous.map((session) => session.id === id ? { ...session, attachments: items } : session));
    } catch (error) {
      if (remote && id) {
        try {
          const saved = await window.xuloom.invoke("attachments.list", { session: id });
          setSessions(previous => previous.map(session => session.id === id ? { ...session, attachments: saved.items } : session));
        } catch { /* Disconnected transfers retain their IDs for the next explicit reopen. */ }
      }
      onError(error);
    }
    finally { importOwner.current = null; setImporting(false); }
  }
  async function openAttachment(item: Attachment) {
    try {
      if (item.kind === "image") setAttachmentPreview(await invoke("attachments.preview", { id: item.id }));
      else await invoke("attachments.open", { id: item.id });
    } catch (error) { onError(error); }
  }
  function applyModel(config: ModelConfig, owner = activeId) {
    if (!owner) setGlobalModel(config);
    setSessions(previous => previous.map(session => {
      if (session.id === owner) return { ...session, config };
      // Only the catalog is shared. Each side chat owns its selection and reasoning profile.
      if (session.sideChat && session.remote?.key === active?.remote?.key)
        return { ...session, config: { ...session.config, connections: config.connections } };
      return session;
    }));
  }
  async function saveModel(value: ModelConfig & { apiKey: string }) {
    const owner = activeId;
    const config = await invoke("config.save", value);
    applyModel(config, owner);
    if (!active?.remote) setGlobalModel(await window.xuloom.invoke("config.get"));
  }
  async function selectModel(value: string) {
    if (modelChanging) return;
    setModelChanging(true);
    const owner = activeId;
    try {
      const [connectionId, model] = JSON.parse(value);
      const config = await invoke("config.select", { connectionId, model });
      applyModel(config, owner);
    } catch (error) { onError(error); }
    finally { setModelChanging(false); }
  }
  async function selectReasoning(value: { thinking?: "default" | "enabled" | "disabled"; effort?: string }) {
    if (!selectedModel || modelChanging) return;
    setModelChanging(true);
    const owner = activeId;
    try {
      const config = await invoke("config.reasoning", { connectionId: selectedModel.connectionId, model: selectedModel.model, ...value });
      applyModel(config, owner);
    } catch (error) { onError(error); }
    finally { setModelChanging(false); }
  }
  async function setPermissionMode(mode: PermissionMode) {
    if (!active || permissionChanging) return;
    const id = active.id;
    setPermissionChanging(true);
    try {
      const result = await window.xuloom.invoke("permissions.set", { session: id, mode });
      update({ permissionMode: result.permissionMode }, id);
    } catch (error) { onError(error); }
    finally { setPermissionChanging(false); }
  }
  async function setCollaborationMode(mode: SessionView["collaborationMode"]) {
    if (!active || collaborationChanging) return;
    const id = active.id;
    setCollaborationChanging(true);
    try {
      const result = await window.xuloom.invoke("collaboration.set", { session: id, mode });
      update({ collaborationMode: result.collaborationMode }, id);
    } catch (error) { onError(error); }
    finally { setCollaborationChanging(false); }
  }
  function openSettings(tab?: string) {
    setSettingsTab(tab || "model");
    setSettingsOpen(true);
  }
  const title = catalog.projects.flatMap((project) => project.sessions).find((row) => row.id === activeId)?.title ||
    active?.messages
      .find((message) => message.role === "user")
      ?.text.split("\n")[0] || t("新会话");
  const enabledSkills =
    active?.capabilities.skills.filter(
      (skill) => skill.valid && skill.enabled && !skill.shadowed,
    ) || [];
  const runningWorkers =
    active?.workers.filter((worker) => worker.status === "running" || worker.status === "queued" && worker.phase !== "awaiting_resume").length || 0;
  const runningCommands = Object.values(active?.commands || {}).filter((command) => command.status === "running").length;

  return (
    <ReferenceNavigation.Provider value={navigateReference}>
    <div className={"workbench " + (!panelOpen ? "panel-hidden " : "") + (sideOpen ? "side-chat-open" : "")} style={{ "--side-width": sideSize + "px", "--sidebar-width": effectiveSidebarWidth + "px", "--inspector-width": clampPanelWidth(filePreview ? filePanelWidth : panelWidth, viewport, effectiveSidebarWidth) + "px" } as React.CSSProperties}
      onDragEnter={(event) => { if (Array.from(event.dataTransfer.types).includes("Files")) { event.preventDefault(); dragDepth.current++; setFileDrag(true); } }}
      onDragLeave={() => { if (--dragDepth.current <= 0) { dragDepth.current = 0; setFileDrag(false); } }}
      onDragOver={(event) => { if (Array.from(event.dataTransfer.types).includes("Files")) { event.preventDefault(); event.dataTransfer.dropEffect = active?.busy || importing ? "none" : "copy"; } }}
      onDrop={(event) => { if (Array.from(event.dataTransfer.types).includes("Files")) { event.preventDefault(); event.stopPropagation(); dragDepth.current = 0; setFileDrag(false); void importFiles(Array.from(event.dataTransfer.files)); } }}>
      {fileDrag && <div className="file-drop-overlay"><Paperclip size={28} /><strong>{active?.busy ? t("请先停止当前任务") : t("松开以添加附件")}</strong><span>{t("图片、PDF 和本地文件")}</span></div>}
      <aside className="sidebar">
        <PanelResizer side="left" width={effectiveSidebarWidth} viewport={viewport} panelOpen={panelOpen} change={setSidebarWidth}
          save={(sidebarWidth) => { void window.xuloom.invoke("layout.save", { sidebarWidth }).catch(onError); }} />
        <div className="brand">
          <span className="brand-mark">
            <Workflow size={21} />
          </span>
          <strong>
            {PRODUCT_NAME}<span>{!CORE && t("序织")}</span>
          </strong>
        </div>
        <button
          className="new-task"
          disabled={opening}
          onClick={() => openSession()}
        >
          <Plus size={17} />{t("新建会话")}<span>Ctrl N</span>
        </button>
        <button
          className="sidebar-action"
          disabled={opening}
          onClick={() => openProject()}
        >
          <FolderOpen size={16} />{tx("创建项目{value}", { value: opening && <LoaderCircle size={14} className="spin" /> })}
        </button>
        <SessionSidebar catalog={catalog} activeId={activeId} live={sessions} opening={opening}
          action={workspaceAction} openProject={openProject} onError={onError} />
        <div className="sidebar-bottom">
          <Mobile catalog={catalog} sessions={sessions} activeId={activeId} setSessions={setSessions}
            blocked={!!(opening || importing || modelChanging || permissionChanging || collaborationChanging || steeringSending || sidePending)} />
          {!CORE && <button className="sidebar-action" aria-label={t("Scaling 蜂群")} onClick={() => setScalingOpen(true)}><Workflow size={16} />{t("Scaling 蜂群")} <span className="scaling-beta">{t("实验阶段")}</span></button>}
          <button
            className="sidebar-action"
            title={t("管理 Skills、子代理角色和 MCP 服务")}
            onClick={() => void openSettings(active ? "skills" : "mcp")}
          >
            <Blocks size={16} />{t("扩展")}</button>

          <button className="sidebar-action" onClick={() => void openSettings()}>
            <Settings2 size={16} />{t("设置与模型")}</button>
          <div className="local-status">
            <span />{t("本地工作区")}<span className="version" title={buildId ? t("构建 {buildId}", { buildId }) : t("开发版本")}>{appVersion ? "v" + appVersion : t("开发版")}{buildId ? " · " + buildId.slice(-4) : ""}</span>
          </div>
        </div>
      </aside>
      <main className="main-panel">
        <header className="topbar">
          <div className="breadcrumbs">
            <Folder size={15} />
            <button
              title={active?.project}
              onClick={() => { if (active?.remote) { setFilePreview(undefined); setPanelTab("files"); setRightPanel("tools"); } else if (active) void invoke("project.reveal").catch(onError); }}
            >
              {active?.remote ? <span>{`${active.remote.name} · ${active.remote.host}`}</span> : active?.scope === "standalone" ? t("独立会话") : active ? <span>{catalog.projects.find((project) => project.path.toLowerCase() === active.project.toLowerCase())?.name || basename(active.project)}</span> : t("工作台")}
            </button>
            <ChevronRight size={13} />
            <span>{active ? displayName(title).slice(0, 35) : t("开始")}</span>
          </div>
          <div className="topbar-actions">
            {active && !active.sideChat && <button className="icon-button" aria-label={t("打开侧边聊天")} title={t("打开侧边聊天")}
              aria-pressed={sideOpen} data-running={sideRows.some(row => runningSides.has(row.id))} disabled={sidePending} onClick={() => sideOpen ? setRightPanel(null) : void openSide()}><MessageSquare size={17} /></button>}
            {active && <SessionSummary key={active.id} sessionId={active.id} busy={active.busy} openFile={openFile}
              openActivity={tool => { setActivityQuery(tool || ""); setFilePreview(undefined); setPanelTab("activity"); setRightPanel("tools"); }} />}
            {active && <GitStatus key={active.id + active.project} sessionId={active.id} project={active.project} busy={active.busy} />}
            <span className="local-tag">
              <span />
              {active?.remote ? `SSH · ${active.remote.hostname || active.remote.host}${active.busy ? t(" · 执行中") : ""}` : active?.busy ? t("执行中") : t("本地")}
            </span>
            <div className="panel-shortcuts" aria-label={t("会话工具")}>
              {[
                { id: "files", label: t("文件"), icon: FolderTree },
                { id: "activity", label: t("活动"), icon: Activity },
              ].map(({ id, label, icon: Icon }) => (
                <button key={id} className="icon-button" title={label} aria-label={t("打开{label}面板", { label })}
                  aria-pressed={panelOpen && !filePreview && shownPanelTab === id}
                  onClick={() => { setActivityQuery(""); setFilePreview(undefined); setPanelTab(id); setRightPanel("tools"); }}>
                  <Icon size={17} />
                </button>
              ))}
            </div>
            <button
              className="icon-button"
              title={rightPanel ? t("收起侧栏") : t("变更、活动、代理、文件、上下文与侧聊")}
              aria-label={rightPanel ? t("收起能力面板") : t("展开能力面板")}
              aria-expanded={!!rightPanel}
              onClick={() => setRightPanel(rightPanel ? null : "tools")}
            >
              {rightPanel ? (
                <PanelRightClose size={18} />
              ) : (
                <PanelRightOpen size={18} />
              )}
            </button>
          </div>
        </header>
        {!!catalog.navigationIssues && <div className="global-notice" role="alert"><span>{tx("{navigationIssues} 项 SSH 导航数据异常，本机历史可继续使用。", { navigationIssues: catalog.navigationIssues })}</span><button onClick={() => setNavigationRepair(true)}>{t("处理 SSH 导航问题")}</button></div>}
        {notice && (
          <div className="global-notice" role="alert">
            <span>{tServer(notice)}</span>
            <button aria-label={t("关闭提示")} onClick={() => setNotice("")}>
              <X size={15} />
            </button>
          </div>
        )}
        <div className="conversation" ref={conversationScroll.ref} onScroll={conversationScroll.onScroll} onWheel={conversationScroll.onWheel}>
          {!active || !active.messages.length ? (
            <WorkbenchWelcome
              active={active}
              opening={opening}
              openSession={() => void openSession()}
              setDraft={(prompt) => update({ draft: prompt })}
            />
          ) : (
            <div className="transcript" onDragStart={(event) => {
              if ((event.target as Element).closest(".message-text")) event.preventDefault();
            }} onMouseDown={(event) => {
              const target = event.target as Element;
              if (event.button === 0 && event.detail === 1 && !event.shiftKey && !event.ctrlKey && !event.metaKey &&
                target.closest(".message-text") && !target.closest("button, a, input, textarea")) {
                // Starting a fresh selection must not turn old selected text into
                // an HTML drag operation. Double/triple-click and Shift selection remain native.
                const selected = window.getSelection();
                if (selected && !selected.isCollapsed) selected.removeAllRanges();
              }
            }}>
              {active.messages.map((message, index) => (
                <article key={index} className={"message " + message.role} aria-label={message.role === "user" ? t("你的消息") : t("Xuloom 回复")}>
                  <div className="message-avatar">
                    {message.role === "assistant" ? <Workflow size={16} /> : t("你")}
                  </div>
                  <div className="message-body">
                    <div className="message-author">
                      {message.role === "assistant" ? "Xuloom" : t("你")}
                      {message.role === "assistant" &&
                        active.busy &&
                        index === active.streamIndex && (
                          <span className="working-label">
                            <span />{t("处理中")}</span>
                        )}
                    </div>
                    {message.trace && <TurnProcess trace={message.trace} sessionId={activeId} />}
                    <div className="markdown message-text" data-quote-owner={activeId} data-quote-source={t("消息 {number} · {title}", { number: index + 1, title: active.title || t("新会话") })}>
                      {message.text ? (
                        message.role === "user" ? <div className="user-prompt-text">{message.text}</div> : <Markdown text={message.text} onOpenFile={openFile} sessionId={activeId} />
                      ) : active.busy && index === active.streamIndex ? (
                        <div className="thinking">
                          <span />
                          <span />
                          <span />
                        </div>
                      ) : !message.trace ? (
                        <span className="muted">{t("此次任务未返回文本。")}</span>
                      ) : null}
                    </div>
                    {!!message.attachments?.length && <Attachments items={message.attachments} open={openAttachment} remote={!!active?.remote} />}
                    <GeneratedImages files={message.trace?.files} sessionId={activeId} />
                    {!!message.trace?.files?.length && message.trace.status !== "running" && !(active.busy && index === active.streamIndex) && <FileChanges files={message.trace.files} project={active.project} onOpen={openFile}
                      onUndo={!active.busy && !runningWorkers && !runningCommands ? async (file) => {
                        await window.xuloom.invoke("files.undo", { session: active.id, revisionId: file.revisionId, confirm: true });
                        setFilePreview(undefined);
                      } : undefined} />}
                    {!!message.text && <MessageActions key={active.id + ":" + index} role={message.role} text={message.text} onError={onError}
                      fork={message.role === "assistant" ? () => branchFrom(index) : undefined}
                      disabled={opening || active.busy || !!runningWorkers || !!runningCommands}>
                      {message === lastUser && message.id && <button aria-label={t("编辑上一条提示词")} title={t("编辑上一条提示词（空输入框连按两次 Esc）")}
                        disabled={opening || active.busy || !!runningWorkers || !!runningCommands} onClick={editLastPrompt}><Pencil size={13} /></button>}
                    </MessageActions>}
                  </div>
                </article>
              ))}
            </div>
          )}
          {active?.interactions.map((interaction) => (
            <InteractionCard
              key={interaction.requestId}
              interaction={interaction}
              respond={(requestId, answer) =>
                invoke("respond", { requestId, answer })
              }
            />
          ))}
        </div>
        <WorkbenchComposer
          active={active}
          activeId={activeId}
          selectedModel={selectedModel}
          paused={paused}
          resumeAvailable={Boolean(resumeAvailable)}
          opening={opening}
          importing={importing}
          importRemote={Boolean(importOwner.current?.remote)}
          cancelRemoteImport={() => {
            const owner = importOwner.current;
            if (owner) void window.xuloom.invoke("stop", { session: owner.id }).catch(onError);
          }}
          modelChanging={modelChanging}
          permissionChanging={permissionChanging}
          collaborationChanging={collaborationChanging}
          steeringSending={steeringSending}
          runningWorkers={runningWorkers}
          runningCommands={runningCommands}
          enabledSkillsCount={enabledSkills.length}
          inputRef={input}
          fileInputRef={fileInput}
          invoke={invoke}
          update={update}
          onError={onError}
          openSettings={openSettings}
          openActivityPanel={() => {
            setFilePreview(undefined);
            setPanelTab("activity");
            setRightPanel("tools");
          }}
          openAgentsPanel={() => {
            setRightPanel("tools");
            setPanelTab("agents");
          }}
          openGoalDetails={() => setGoalDialog("goal")}
          importFiles={importFiles}
          openAttachment={openAttachment}
          composerAction={composerAction}
          setPermissionMode={setPermissionMode}
          setCollaborationMode={setCollaborationMode}
          selectModel={selectModel}
          selectReasoning={selectReasoning}
          appendInput={appendInput}
          submitVoice={submitVoice}
          send={send}
          editLastPrompt={editLastPrompt}
        />
      </main>
      <SelectionActions scope={activeId} add={addQuote} side={quote => void openSide(quote)}
        canSide={owner => !!sessions.find(item => item.id === owner && !item.sideChat)} onError={onError} />
      {sideOpen && active && <SideChat key={sideSession?.id || activeId} session={sideSession}
        changeModel={changeSideModel} openSettings={openSettings}
        tabs={<PanelTabs tab="side" setTab={selectPanel} />}
        choices={sideRows.map(row => ({ id: row.id, busy: runningSides.has(row.id) }))}
        choose={id => void openSide(undefined, id)} create={() => void openSide(undefined, "new")} pending={sidePending} sync={() => void syncSide()}
        resizer={<PanelResizer width={sideSize} defaultWidth={410} viewport={viewport} bounds={sideBounds}
          label={t("调整侧聊宽度")} change={setSideWidth} save={width => localStorage.setItem("xuloom.sideWidth", String(width))} />}
        close={() => { setRightPanel(null); input.current?.focus(); }}
        takeover={() => void appendInput(true, undefined, sideSession)} sending={steeringSending}
        update={draft => { if (sideSession) update({ draft }, sideSession.id); }} send={() => void sendSide()}
        stop={() => { if (sideSession) void window.xuloom.invoke("stop", { session: sideSession.id }).catch(onError); }} onError={onError} />}
      {panelOpen && (
        <div className="inspector-shell">
        <PanelResizer width={clampPanelWidth(filePreview ? filePanelWidth : panelWidth, viewport, effectiveSidebarWidth)} viewport={viewport} sidebarWidth={effectiveSidebarWidth} change={filePreview ? setFilePanelWidth : setPanelWidth}
          save={(width) => { void window.xuloom.invoke("layout.save", { [filePreview ? "filePreviewWidth" : "inspectorWidth"]: width }).catch(onError); }} />
        {filePreview && active && filePreview.ownerId === active.id ? <FilePreview sessionId={activeId} project={active.project}
          treeWidth={reviewTreeWidth} setTreeWidth={setReviewTreeWidth}
          saveTreeWidth={(value) => { void window.xuloom.invoke("layout.save", { reviewTreeWidth: value }).catch(onError); }}
          version={active.fileChanges?.find((file) => file.path === (filePreview.change?.path || filePreview.path) || relativeFile(file.path, active.project) === filePreview.path)?.updatedAt}
          {...filePreview} onAuthorize={!active.remote && filePreview.referenceError ? async () => {
            const info = await window.xuloom.invoke("files.authorizePreview", {session: active.id, path: filePreview.path});
            if (!info.cancelled) await navigateReference({path: info.path});
          } : undefined} changes={active.fileChanges || []} close={() => setFilePreview(undefined)} onOpen={openFile} /> : <CapabilityPanel
            onOpenFile={openFile}
          key={activeId || "empty"}
          session={active}
          activityQuery={activityQuery}
          contextBusy={opening || modelChanging || !!active?.busy || !!runningWorkers || !!runningCommands || !!active?.controlledExecution}
          tab={shownPanelTab}
          setTab={selectPanel}
          invoke={invoke}
          refresh={refresh}
          update={update}
          onError={onError}
          onNavigateChat={(url) => navigateChat.current(url)}
          onManage={(kind) => void openSettings(kind)}
        />}
        </div>
      )}
      <WorkbenchDialogs
        active={active}
        activeId={activeId}
        catalog={catalog}
        opening={opening}
        runningWorkers={runningWorkers}
        runningCommands={runningCommands}
        navigationRepair={navigationRepair}
        setNavigationRepair={setNavigationRepair}
        executionDialog={executionDialog}
        setExecutionDialog={setExecutionDialog}
        createProjectOpen={createProjectOpen}
        setCreateProjectOpen={setCreateProjectOpen}
        goalDialog={goalDialog}
        setGoalDialog={setGoalDialog}
        settingsOpen={settingsOpen}
        setSettingsOpen={setSettingsOpen}
        settingsTab={settingsTab}
        mcpOpen={mcpOpen}
        setMcpOpen={setMcpOpen}
        scalingOpen={scalingOpen}
        setScalingOpen={setScalingOpen}
        attachmentPreview={attachmentPreview}
        setAttachmentPreview={setAttachmentPreview}
        inputRef={input}
        invoke={invoke}
        workspaceAction={workspaceAction}
        update={update}
        onError={onError}
        applyModel={applyModel}
        saveModel={saveModel}
        refreshGlobalModel={async () => setGlobalModel(await window.xuloom.invoke("config.get"))}
        openSession={() => void openSession()}
      />
    </div>
    </ReferenceNavigation.Provider>
  );
}
