export type Skill = {
  id: string;
  name: string;
  description: string;
  root: string;
  path: string;
  scope: string;
  enabled: boolean;
  valid: boolean;
  error: string;
  shadowed: boolean;
  compatibility: string;
};
export type AgentDefinition = {
  name: string;
  description?: string;
  when_to_use?: string;
  scope: string;
  valid: boolean;
  shadowed: boolean;
  error?: string;
  model?: string;
  allowed_tools?: string[];
  skills?: string[];
  path?: string;
};
export type Capabilities = {
  skills: Skill[];
  agents: AgentDefinition[];
  settings: {
    skill_roots?: string[];
    agent_roots?: string[];
    disabled_skills?: string[];
    projectSkillsRoot?: string;
    projectAgentsRoot?: string;
    globalSkillsRoot?: string;
    globalAgentsRoot?: string;
  };
};
export type ReasoningProfile = {
  adapter: "openai" | "deepseek" | "qwen" | "qwen-local" | "anthropic" | "anthropic-budget";
  efforts: string[];
  canDisable: boolean;
  thinking: "default" | "enabled" | "disabled";
  effort: string;
  budgetTokens: number;
};
export type ModelConfig = {
  adapters?: string[];
  modelSpecs?: Record<string, { window: number; maxOutput: number; transport: string; efforts: string[] }>;
  modelContext?: Record<string, { window: number; reserve: number; keepRecent: number; backend: "summary" | "openai-responses" }>;
  nativeSearch?: { backend: string; model: string; baseUrl: string; service?: string };
  connectionId?: string;
  connectionName?: string;
  provider: string;
  model: string;
  baseUrl: string;
  hasKey: boolean;
  credentialUnavailable?: boolean;
  credentialStorage?: { mode: string; unavailable: string[] };
  networkMode?: "auto" | "direct" | "system";
  models?: string[];
  modelInputs?: Record<string, ("text" | "image" | "document")[]>;
  modelReasoning?: Record<string, ReasoningProfile>;
  connections?: ModelConnection[];
};
export type ModelConnection = Omit<ModelConfig, "connections"> & { connectionId: string; connectionName: string; models: string[] };
export type CompactionNotice = { id: string; status: "running" | "completed" | "failed" | "cancelled" | "interrupted"; before?: number; after?: number; elapsedMs?: number };
export type RetryNotice = { status: string; reason?: string; title?: string; message: string; attempt?: number; limit?: number; detail?: string; diagnostic?: string };
export type TurnTrace = {
  canResume?: boolean;
  outputChannel?: "answer" | "commentary";
  runtimeStatus?: string;
  modelStreams?: { turn: number; status: string; elapsedMs?: number; connectedMs?: number; firstChunkMs?: number; firstTextMs?: number; lastProgressMs?: number; textChars?: number; reasoningChunks?: number; reasoningItems?: number; reasoningTokens?: number; finishReason?: string; error?: string }[];
  userMessageId?: string;
  files?: FileChange[];
  id: string;
  status: string;
  startedAt?: number;
  finishedAt?: number;
  elapsedMs?: number;
  resumedAt?: number;
  elapsedBeforeResumeMs?: number;
  approximate?: boolean;
  /** Main-agent model usage of this turn; costUsd is the task total (subagents included) when priced. */
  usage?: { inputTokens: number; outputTokens: number; requests: number; unpricedRequests: number; estimated: boolean; costUsd?: number; costAmounts?: Record<string, number> };
  answer?: string;
  pendingText?: string;
  steps: ({ kind: "text"; text: string; provisional?: boolean; protocolError?: { retrying?: boolean; detail?: string; diagnostic?: string } } | { kind: "tool"; tool: ToolActivity } | { kind: "compaction"; compaction: CompactionNotice } | { kind: "notice"; notice: RetryNotice })[];
};
export type Attachment = { id: string; name: string; path: string; size: number; kind: "image" | "file"; preview?: string; available?: boolean; state?: string };
export type HistoryItem = { id?: string; role: "user" | "assistant"; text: string; trace?: TurnTrace; attachments?: Attachment[] };
export type SavedSession = { id: string; title: string; updated: number };
export type CatalogSession = SavedSession & {
  sideParent?: string;
  remote?: RemoteLocation;
  scope?: "project" | "standalone";
  permissionMode: PermissionMode;
  sessionId: string;
  project: string;
  created: number;
  pinned: boolean;
  archived: boolean;
  error?: string;
  draft?: string;
  draftAttachments?: string[];
};
export type CatalogProject = {
  remote?: RemoteLocation;
  path: string;
  name: string;
  open: boolean;
  pinned: boolean;
  archived: boolean;
  collapsed?: boolean;
  error?: string;
  sessions: CatalogSession[];
};
export type SessionCatalog = {
  navigationIssues?: number;
  standalone?: CatalogSession[];
  revision?: number;
  projects: CatalogProject[];
  view: { sort: "recent" | "oldest" | "name" | "created" };
};
export type InitialSession = {
  sideChat?: { parentSessionId: string };
  sideContext?: { syncedAt: number; count: number; truncated: boolean };
  steering?: boolean;
  pendingInputs?: { id: string; text: string }[];
  controlledExecution?: boolean;
  controlledModel?: string;
  remote?: RemoteLocation;
  executionMode?: "host" | "workspace";
  collaborationMode?: "solo" | "auto" | "ultra";
  fileChanges?: FileChange[];
  scope?: "project" | "standalone";
  permissionMode?: PermissionMode;
  id: string;
  persistedId?: string;
  project: string;
  title?: string;
  savedDraft?: string;
  savedDraftEditId?: string;
  savedAttachments?: Attachment[];
  savedDraftBeforeEdit?: string;
  savedAttachmentsBeforeEdit?: Attachment[];
  config: ModelConfig;
  capabilities: Capabilities;
  sessions: SavedSession[];
  history: HistoryItem[];
  activity?: ToolActivity[];
  workers?: Worker[];
};
export type RemoteLocation = { connectionId: string; host: string; name: string; key: string; hostname?: string; attachments?: boolean };
export type EngineEvent = { session: string; type: string; [key: string]: any };
export type Worker = {
  backend?: "native" | "claude" | "pi" | "codex" | "dsh";
  executor?: string;
  outcome_unknown?: boolean;
  external_recovery?: { resumable: boolean; reason: string } | null;
  pending_message_count?: number;
  remote_reference?: { url: string; host: string; cwd: string; machine: string; session_id: string; connection_id: string };
  agent_id: string;
  agent_type?: string;
  description?: string;
  status: string;
  task?: string;
  phase?: string;
  started_at?: number;
  finished_at?: number;
  result?: string;
  model?: string;
  background?: boolean;
};
export type ToolMedia = { id?: string; kind: "image"; name: string; width?: number; height?: number; error?: string };
export type ToolOutcome = {
  execution_status?: "success" | "failed" | "cancelled" | "not_executed" | "running" | "interrupted" | "uncertain";
  execution_started?: boolean;
  delivery_status?: "delivered" | "failed" | "filtered";
  error_code?: string;
};
export type ToolActivity = ToolOutcome & {
  id: string;
  name: string;
  status: string;
  result?: string;
  media?: ToolMedia[];
  input?: Record<string, any>;
  agentId?: string;
  agentRole?: string;
  startedAt?: number;
  finishedAt?: number;
  waitingRequestId?: string;
};
export type SessionView = InitialSession & {
  modelChanging?: boolean;
  errorAction?: "settings" | "activity" | "reconnect";
  disconnected?: boolean;
  goal?: { id?: string; objective: string; status: string; accepted_by?: string; reason?: string; check_results?: { kind: string; path: string; passed: boolean }[]; elapsed_seconds?: number; round_started_at?: number; phase?: string; rounds?: number; output_used?: number; budget?: { seconds?: number | null; rounds?: number | null; output_tokens?: number | null } } | null;
  goalMode?: boolean;
  goalLimits?: { seconds?: number; output_tokens?: number; rounds?: number };
  collaborationMode: "solo" | "auto" | "ultra";
  permissionMode: PermissionMode;
  persistedId?: string;
  busy: boolean;
  stopping?: boolean;
  error: string;
  messages: HistoryItem[];
  contextCompacting?: boolean;
  contextCompactError?: string;
  streamIndex: number | null;
  tools: ToolActivity[];
  workers: Worker[];
  commands: Record<string, { id: string; status: string; owner: string; receivedAt?: number;
    started_at?: number; last_output_at?: number | null;
    activity?: { elapsed_ms: number; output_idle_ms: number; output_bytes: number; progress: "unknown" } }>;
  interactions: EngineEvent[];
  loaded: string[];
  logs: string[];
  selected: string[];
  mode: string;
  draft: string;
  editingId?: string;
  draftBeforeEdit?: string;
  attachments: Attachment[];
  attachmentsBeforeEdit?: Attachment[];
};
export type PermissionMode = "ask" | "full";
export type FileChange = {
  revisionId?: string;
  source?: "git";
  path: string; operation: string; updatedAt: number;
  added: number | null; removed: number | null; diff: string;
  statsAvailable: boolean; truncated?: boolean; legacy?: boolean;
};
declare global {
  interface Window {
    xuloom: {
      edition?: "full" | "core";
      flushDrafts(drafts: { id: string; draft: string; draftEditId: string; draftAttachments: string[] }[]): boolean;
      reloadWindow?(): void;
      importFiles(session: string, files: File[], existing: string[], ids?: string[]): Promise<Attachment[]>;
      invoke<T = any>(
        method: string,
        params?: Record<string, unknown>,
      ): Promise<T>;
      onMobile?(callback: (event: import("./Mobile").MobileEvent) => void): () => void;
      onEvent(callback: (event: EngineEvent) => void): () => void;
    };
  }
}
