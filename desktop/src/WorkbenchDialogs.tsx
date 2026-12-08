import type { RefObject } from "react";
import { X } from "lucide-react";
import type { ModelConfig, SessionCatalog, SessionView } from "./types";
import { AttachmentPreview } from "./Attachments";
import CreateProjectDialog from "./CreateProjectDialog";
import { SettingsDialog } from "./Dialogs";
import ExecutionDialog from "./ExecutionDialog";
import GoalEditor from "./GoalEditor";
import McpDialog from "./McpDialog";
import RemoteReferences from "./RemoteReferences";
import ScalingWorkbench from "./ScalingWorkbench";
import SchedulePanel from "./SchedulePanel";
import { CORE } from "./edition";
import { t } from "./i18n";

interface WorkbenchDialogsProps {
  active?: SessionView;
  activeId: string;
  catalog: SessionCatalog;
  opening: boolean;
  runningWorkers: number;
  runningCommands: number;
  navigationRepair: boolean;
  setNavigationRepair: (open: boolean) => void;
  executionDialog: boolean;
  setExecutionDialog: (open: boolean) => void;
  createProjectOpen: boolean;
  setCreateProjectOpen: (open: boolean) => void;
  goalDialog: "goal" | "all" | null;
  setGoalDialog: (mode: "goal" | "all" | null) => void;
  settingsOpen: boolean;
  setSettingsOpen: (open: boolean) => void;
  settingsTab?: string;
  mcpOpen: boolean;
  setMcpOpen: (open: boolean) => void;
  scalingOpen: boolean;
  setScalingOpen: (open: boolean) => void;
  attachmentPreview?: { name: string; source: string };
  setAttachmentPreview: (value?: { name: string; source: string }) => void;
  inputRef: RefObject<HTMLTextAreaElement | null>;
  invoke: (method: string, params?: Record<string, unknown>) => Promise<any>;
  workspaceAction: (method: string, params: Record<string, unknown>) => Promise<any>;
  update: (patch: Partial<SessionView>, id?: string) => void;
  onError: (error: unknown) => void;
  applyModel: (config: ModelConfig, owner?: string) => void;
  saveModel: (value: ModelConfig & { apiKey: string }) => Promise<void>;
  refreshGlobalModel: () => Promise<void>;
  openSession: () => void;
}

export default function WorkbenchDialogs({
  active,
  activeId,
  catalog,
  opening,
  runningWorkers,
  runningCommands,
  navigationRepair,
  setNavigationRepair,
  executionDialog,
  setExecutionDialog,
  createProjectOpen,
  setCreateProjectOpen,
  goalDialog,
  setGoalDialog,
  settingsOpen,
  setSettingsOpen,
  settingsTab,
  mcpOpen,
  setMcpOpen,
  scalingOpen,
  setScalingOpen,
  attachmentPreview,
  setAttachmentPreview,
  inputRef,
  invoke,
  workspaceAction,
  update,
  onError,
  applyModel,
  saveModel,
  refreshGlobalModel,
  openSession,
}: WorkbenchDialogsProps) {
  return (
    <>
      {navigationRepair && (
        <div
          className="overlay"
          onMouseDown={(event) => {
            if (event.target === event.currentTarget) setNavigationRepair(false);
          }}
        >
          <section
            className="dialog"
            role="dialog"
            aria-modal="true"
            aria-label={t("恢复 SSH 导航")}
            onKeyDown={(event) => {
              if (event.key === "Escape") {
                event.stopPropagation();
                setNavigationRepair(false);
              }
              if (event.key === "Tab") {
                const items = [...event.currentTarget.querySelectorAll<HTMLElement>("button:not(:disabled)")];
                if (event.shiftKey && document.activeElement === items[0]) {
                  event.preventDefault();
                  items.at(-1)?.focus();
                } else if (!event.shiftKey && document.activeElement === items.at(-1)) {
                  event.preventDefault();
                  items[0]?.focus();
                }
              }
            }}
          >
            <header>
              <h2>{t("恢复 SSH 导航")}</h2>
              <button autoFocus aria-label={t("关闭导航恢复")} onClick={() => setNavigationRepair(false)}>
                <X size={17} />
              </button>
            </header>
            <RemoteReferences action={workspaceAction} />
          </section>
        </div>
      )}
      {executionDialog && active && (
        <ExecutionDialog
          key={active.id}
          invoke={invoke}
          close={() => setExecutionDialog(false)}
          saved={(mode) => update({ executionMode: mode })}
          onError={onError}
        />
      )}
      {createProjectOpen && (
        <CreateProjectDialog
          create={(name, path) => workspaceAction("project.create", { name, path })}
          close={() => setCreateProjectOpen(false)}
        />
      )}
      {goalDialog && active && (
        <div
          className="overlay"
          onMouseDown={(event) => {
            if (event.target === event.currentTarget) setGoalDialog(null);
          }}
        >
          <section
            className="dialog composer-goal-dialog"
            role="dialog"
            aria-modal="true"
            aria-label={goalDialog === "goal" ? t("调整目标") : t("定时唤醒")}
            onKeyDown={(event) => {
              if (event.key === "Escape") {
                event.stopPropagation();
                setGoalDialog(null);
              }
              if (event.key === "Tab") {
                const items = [
                  ...event.currentTarget.querySelectorAll<HTMLElement>(
                    "button:not(:disabled), input:not(:disabled), textarea:not(:disabled), select:not(:disabled)",
                  ),
                ];
                if (event.shiftKey && document.activeElement === items[0]) {
                  event.preventDefault();
                  items.at(-1)?.focus();
                } else if (!event.shiftKey && document.activeElement === items.at(-1)) {
                  event.preventDefault();
                  items[0]?.focus();
                }
              }
            }}
          >
            <header>
              <strong>{goalDialog === "goal" ? t("调整目标") : t("定时唤醒")}</strong>
              <button aria-label={t("关闭目标设置")} onClick={() => setGoalDialog(null)} autoFocus>
                <X size={17} />
              </button>
            </header>
            {goalDialog === "goal" && active.goal ? (
              <GoalEditor key={activeId} objective={active.goal.objective} invoke={invoke} close={() => setGoalDialog(null)} />
            ) : (
              <SchedulePanel key={activeId} invoke={invoke} onError={onError} />
            )}
          </section>
        </div>
      )}
      {settingsOpen && (
        <SettingsDialog
          key={`${activeId}:${settingsTab || "model"}`}
          loadModel={() => invoke("config.get")}
          onModelLoaded={applyModel}
          targetLabel={active?.remote ? "SSH · " + active.remote.host : undefined}
          catalog={catalog}
          workspaceAction={workspaceAction}
          mediaControl={async (action, jobId) => {
            setSettingsOpen(false);
            try {
              await invoke("media.control", { action, jobId });
            } catch (error) {
              onError(error);
            }
          }}
          chooseDirectory={() => window.xuloom.invoke("workspace.choose")}
          saveDirectory={async (directory) => {
            const value = await window.xuloom.invoke("workspace.save", { defaultDirectory: directory });
            return value.defaultDirectory;
          }}
          close={() => setSettingsOpen(false)}
          save={saveModel}
          openMcp={() => {
            setSettingsOpen(false);
            setMcpOpen(true);
          }}
          initialTab={settingsTab}
          extensions={
            active
              ? {
                  busy: active.busy || !!runningWorkers || !!runningCommands,
                  invoke,
                  changed: (capabilities) => update({ capabilities }),
                  assign: active.controlledExecution
                    ? undefined
                    : (name) => {
                        setSettingsOpen(false);
                        const draft = t("请使用 {name} 子代理完成以下任务：\n", { name }) + active.draft;
                        update({ draft });
                        requestAnimationFrame(() => {
                          inputRef.current?.focus();
                          inputRef.current?.setSelectionRange(draft.length, draft.length);
                        });
                      },
                }
              : undefined
          }
          deleteConnection={async (connectionId) => {
            const config = await invoke("config.delete", { connectionId, confirm: true });
            applyModel(config);
            if (!active?.remote) await refreshGlobalModel();
            return config;
          }}
          discoverModels={(value) => invoke("config.models", value)}
        />
      )}
      {attachmentPreview && <AttachmentPreview image={attachmentPreview} close={() => setAttachmentPreview(undefined)} />}
      {!CORE && scalingOpen && <ScalingWorkbench close={() => setScalingOpen(false)} />}
      {mcpOpen && (
        <McpDialog
          key={active?.id || "browse"}
          sessionId={active?.id || ""}
          busy={!!active?.busy || !!runningCommands || !!runningWorkers}
          creatingSession={opening}
          createSession={openSession}
          invoke={invoke}
          close={() => setMcpOpen(false)}
        />
      )}
    </>
  );
}
