const windowsBar = (() => {
  let resumable = false;
  const canResume = () => resumable && !busy && !waiting && !input.value.trim();
  let expanded = sessionStorage.getItem("expanded") !== "false";
  const layout = () => {
    const active = busy && !waiting;
    const compose = expanded || waiting;
    panel.dataset.mode = active ? "activity" : compose ? "composer" : "compact";
    $("activity").hidden = !active;
    $("expand").hidden = busy || waiting;
    $("expand").setAttribute("aria-expanded", String(compose));
    $("runTask").hidden = $("targetRow").hidden = active || !compose;
    $("runTask").disabled = !input.value.trim() && !canResume();
    $("runTask").textContent = canResume()
      ? uiLanguage.startsWith("zh")
        ? "继续"
        : "Resume"
      : tr("Run");
    $("scope").disabled = voice || busy || waiting || resumable;
    $("endTask").hidden = !resumable || busy || waiting || voice;
    $("endTask").textContent = uiLanguage.startsWith("zh")
      ? "结束任务"
      : "End task";
    if (!expanded || busy || voice) closeList();
    resizeBar();
  };
  let generation = 0;
  function closeList() {
    generation++;
    $("windowsList").hidden = true;
    $("windowsChoices").replaceChildren();
    $("scope").setAttribute("aria-expanded", "false");
  }
  function toggle() {
    expanded = !expanded;
    sessionStorage.setItem("expanded", String(expanded));
    layout();
    input.focus();
  }
  async function choose() {
    const trigger = $("scope");
    const visible = trigger.getAttribute("aria-expanded") === "true";
    closeList();
    if (visible || resumable) return;
    const id = generation;
    try {
      const entries = await anydive.invoke("windows:list");
      if (
        id !== generation ||
        resumable ||
        busy ||
        voice ||
        !expanded ||
        !$("settings").hidden
      )
        return;
      const targets = [{ id: null, name: tr("Entire desktop") }, ...entries];
      const search = $("findWindow"),
        list = $("windowsChoices");
      search.value = "";
      search.oninput = () => {
        const query = search.value.trim().toLowerCase();
        list.replaceChildren();
        for (const item of targets) {
          if (!item.name.toLowerCase().includes(query)) continue;
          const entry = document.createElement("button");
          entry.textContent = entry.title = item.name;
          entry.onclick = async () => {
            closeList();
            try {
              setTarget(await anydive.invoke("windows:select", item.id));
            } catch (e) {
              fail(e);
            }
          };
          list.append(entry);
        }
      };
      search.onkeydown = (e) => {
        if (e.isComposing) return;
        if (e.key === "Enter" || e.key === "ArrowDown") {
          e.preventDefault();
          if (e.key === "Enter") list.firstElementChild?.click();
          else list.firstElementChild?.focus();
        }
      };
      search.oninput();
      $("windowsList").hidden = false;
      trigger.setAttribute("aria-expanded", "true");
      search.focus();
    } catch (e) {
      fail(e);
    }
  }
  function init() {
    if (panel.classList.contains("windows")) return;
    panel.classList.add("windows");
    $("vision").remove();
    $("modeBadge").remove();
    $("dryRun").closest("label").remove();
    $("dryHint").remove();
    // Keep the endpoint in place as its voice options appear.
    $("cloudVoice").before($("customBase"));
    $("model").after($("cloudVoice"));
    document.addEventListener(
      "keydown",
      (event) => {
        if (
          !event.isComposing &&
          event.key === "Escape" &&
          !$("windowsList").hidden
        ) {
          event.preventDefault();
          event.stopImmediatePropagation();
          closeList();
          input.focus();
        }
      },
      true,
    );
    $("expand").onclick = toggle;
    $("runTask").onclick = () => {
      if (canResume()) {
        resumable = false;
        layout();
        anydive.send("command", "continue");
      } else $("command").requestSubmit();
    };
    {
      const container = $("clarifyOptions");
      container.addEventListener("keydown", (e) => {
        if (e.key === "Enter") e.preventDefault();
      });
      container.addEventListener("keyup", (e) => {
        if (e.key === "Enter" && e.target.matches("button")) e.target.click();
      });
    }
    // The native takeover guard sees Enter as held until keyup. Keep the
    // keystroke in the composer, including repeats, before handing off focus.
    let submitting = false;
    input.addEventListener("keydown", (e) => {
      if (e.key !== "Enter" || e.isComposing || !input.value.trim()) return;
      e.preventDefault();
      if (!e.repeat) submitting = true;
    });
    input.addEventListener("keyup", (e) => {
      if (e.key !== "Enter" || !submitting) return;
      submitting = false;
      if (!e.isComposing && input.value.trim()) $("command").requestSubmit();
    });
    input.addEventListener("blur", () => (submitting = false));
    input.addEventListener("input", () => (submitting = false));
    $("endTask").onclick = () => anydive.send("stop");
    $("scope").onclick = choose;
    input.addEventListener("focus", closeList);
    $("gear").addEventListener("click", closeList);
  }
  function setTarget(name) {
    prefs.selectedWindow = name;
    refresh();
    $("scope").classList.toggle("bound", !!name);
    input.focus();
  }
  function update() {
    $("scope").firstElementChild.textContent =
      prefs.selectedWindow || tr("Entire desktop");
    if (!busy) {
      $("verb").textContent = tr("Working");
      $("progress").textContent = "";
    }
    layout();
  }
  function action(name) {
    $("verb").textContent = tr("Control");
    $("progress").textContent = tr(
      {
        click: "Click",
        double: "Double-click",
        double_click: "Double-click",
        right: "Right-click",
        right_click: "Right-click",
        type: "Type text",
        paste: "Type text",
        scroll: "Scroll",
        press: "Press keys",
        hotkey: "Press keys",
        move: "Move pointer",
        wait: "Wait",
        open: "Open",
      }[name] || "Working",
    );
  }
  function status(text) {
    if (!busy) return;
    $("verb").textContent = tr("Control");
    $("progress").textContent = text || tr("Working");
  }
  function setResumable(value) {
    resumable = value;
    layout();
  }
  return { init, update, action, status, setResumable };
})();
