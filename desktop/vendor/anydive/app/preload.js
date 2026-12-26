const { contextBridge, ipcRenderer: ipc } = require("electron");
if (process.platform === "darwin") {
  window.addEventListener(
    "pointerdown",
    (e) => {
      if (
        e.isTrusted &&
        e.button === 0 &&
        e.target?.closest?.(
          "#settings input:not(:disabled), #settings textarea:not(:disabled)",
        )
      )
        ipc.send("settings-edit-focus");
    },
    true,
  );
}
contextBridge.exposeInMainWorld("anydive", {
  on: (name, fn) => {
    if (["ui", "mark", "clear"].includes(name))
      ipc.on(name, (_, ...args) => fn(...args));
  },
  send: (name, ...args) => {
    if (
      [
        "draftReceived",
        "narrationState",
        "resize",
        "stop",
        "hide",
        "result",
        "audio",
        "command",
        "warm",
      ].includes(name)
    )
      ipc.send(name, ...args);
  },
  invoke: (name, ...args) => {
    if (
      [
        "windows:list",
        "windows:select",
        "voice",
        "save",
        "settings",
        "history",
        "taskStatus",
        "replyAudio",
        ...(process.platform === "win32"
          ? []
          : [
              "dryRun",
              "vision",
              "account",
              "localModels",
              "localSetup",
              "localGuide",
            ]),
        "pointerMode",
        "interfaceLanguage",
        "routerModels",
        "gatewayModels",
        "pilotCatalog",
        "forgetPilotKey",
        "forgetAllKeys",
        "checkPilotVoice",
        "permissions",
        "testScreen",
        "getKey",
      ].includes(name)
    )
      return ipc.invoke(name, ...args);
  },
});
