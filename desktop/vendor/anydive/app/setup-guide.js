let guideTicket = 0;
let guideRoute;
let recommendation;
function showChoices() {
  guideTicket++;
  tabs("Guide");
  $("guideChoices").hidden = false;
  $("guideResult").hidden = true;
  $("guideTitle").textContent = tr("What would you like to use?");
  $("guideTitle").focus();
}
$("chooseSetup").onclick = showChoices;
$("guideBack").onclick = () => {
  if ($("guideChoices").hidden) return showChoices();
  tabs("Connection");
  $("chooseSetup").focus();
};
$("guideDocs").onclick = () => $("localGuide").click();
function keyAvailable(id) {
  const cred = prefs.credentials[id];
  if (selected() === id && !cred.env)
    return !!$("key").value.trim() || (cred.saved && !remove);
  return !!(cred.env || cred.saved);
}

async function suggest(route, choice) {
  const ticket = ++guideTicket;
  guideRoute = route;
  const live = route === "live";
  const chat = route === "chat";
  const list = $("guideProvider");
  const providers = live
    ? ["gemini", "routerlive"]
    : chat
      ? ["chatgpt"]
      : ["ollama", "studio"];
  recommendation = null;
  $("guideChoices").hidden = true;
  $("guideResult").hidden = false;
  $("guideTitle").textContent = tr("Suggested setup");
  list.replaceChildren(...providers.map((id) => new Option(names[id], id)));
  list.hidden = $("guideResult").querySelector("label").hidden = chat;
  list.value = choice || providers[0];
  list.disabled = $("useSetup").disabled = true;
  $("guideDocs").hidden = $("guideRefresh").hidden = live;
  $("guideModel").textContent = tr("Checking your setup…");
  $("guideInstall").hidden = true;
  $("guideStatus").textContent =
    $("guideSpeed").textContent =
    $("guidePrivacy").textContent =
      "";
  warning();
  if (!choice) $("guideTitle").focus();
  let id, model, speech, speed, privacy;
  const notes = [];
  try {
    if (live) {
      id = choice || providers.find(keyAvailable) || "gemini";
      model = prefs.liveModels[id][0];
      notes.push(
        keyAvailable(id)
          ? tr("API key found")
          : tr("Add your {provider} API key on the next screen.", {
              provider: names[id],
            }),
      );
      privacy = tr(descriptions[id]);
      speed =
        id === "gemini"
          ? tr("1.31 s to request a label in our changing-screen test.")
          : tr("1.16 s to request a label in our changing-screen test.");
    } else {
      if (chat) {
        id = "chatgpt";
        const [models, local] = await Promise.all([
          selected() === id && choices.length
            ? choices
            : anydive.invoke("account", false).catch(() => []),
          anydive.invoke("gatewayModels", id),
        ]);
        model = (
          models.find((m) => m.id === "gpt-6.1-terra") ||
          models.find((m) => m.preferred) ||
          models[0]
        )?.id;
        if (!model) notes.push(tr("Sign in to ChatGPT on the next screen."));
        speech = local.speech;
        privacy = tr(
          "Whisper keeps audio here. ChatGPT receives text and screenshots for requests that need a model. Plan limits apply.",
        );
      } else {
        const local = await anydive.invoke("localSetup");
        id = choice || providers.find((p) => local[p]) || "ollama";
        model = local[id];
        speech = local.speech;
        if (!model)
          notes.push(
            id === "ollama"
              ? tr(
                  "No verified vision model found. Try this in a terminal, then refresh.",
                )
              : tr(
                  "Load a vision model in Studio, enable its local API and refresh.",
                ),
          );
        privacy = tr(
          "Speech and screenshots stay on this computer. Turn off Ollama cloud features for local use.",
        );
      }
      if (languageEntry()?.whisper === false)
        notes.push(
          tr("Text only in this language. Change the language to use Whisper."),
        );
      else
        notes.push(
          speech
            ? tr("Whisper ready")
            : tr("Text only until you start local Whisper and refresh."),
        );
      speed =
        model === "qwen3-vl:2b-instruct"
          ? tr(
              "1.14 s to point at a control in our screenshot test. Built-in commands skip the vision model.",
            )
          : tr(
              "With Whisper, a local scroll took 266 ms in our Mac test. Visual tasks take longer.",
            );
    }
    if (ticket !== guideTicket || page !== "Guide" || $("settings").hidden)
      return;
    recommendation = { id, model };
    list.value = id;
    $("guideModel").textContent = model || names[id];
    $("guideStatus").textContent = notes.join(" ");
    $("guideInstall").hidden = !!model || id !== "ollama";
    $("guidePrivacy").textContent = privacy;
    $("guideSpeed").textContent = speed;
    $("useSetup").disabled = false;
  } catch (e) {
    if (ticket === guideTicket && page === "Guide") {
      $("guideModel").textContent = tr("Couldn’t check this connection.");
      warning(message(e));
    }
  } finally {
    if (ticket === guideTicket) list.disabled = false;
  }
}
for (const button of $("guideChoices").querySelectorAll("button")) {
  button.onclick = () => suggest(button.dataset.route);
}
$("guideProvider").onchange = $("guideRefresh").onclick = () =>
  suggest(guideRoute, $("guideProvider").value);
$("useSetup").onclick = async () => {
  if (!recommendation || page !== "Guide") return;
  const { id, model } = recommendation;
  const keepKey = id === selected() && !!prefs.liveModels[id];
  $("provider").value = id;
  $("localVoice").checked = id === "chatgpt";
  tabs("Connection");
  const loading = loadProvider(false, false, keepKey);
  const ticket = generation;
  $("autoListen").checked = false;
  try {
    await loading;
    if (ticket !== generation || page !== "Connection") return;
    if (model && choices.some((m) => m.id === model)) {
      $("modelList").value = model;
      $("modelList").onchange();
    } else if (id === "ollama") {
      $("modelList").value = "custom";
      $("model").value = "";
      $("modelList").onchange();
      warning(
        tr("Install a vision model, then refresh or enter its model ID."),
      );
      return;
    }
    if (prefs.liveModels[id] && !keyAvailable(id)) $("key").focus();
    else if (id === "chatgpt" && !choices.length) $("login").focus();
    else $("provider").focus();
  } catch (e) {
    if (ticket === generation) warning(message(e));
  }
};
