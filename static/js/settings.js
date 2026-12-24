// Collapsible settings page. Each section renders its own form on first
// expansion and saves via PATCH; KV knobs have a "reset to default" button.
(function () {
  let data = null;

  async function load() {
    data = await king.fetchJSON("/api/settings");
    decorateSectionHeaders();
  }

  function decorateSectionHeaders() {
    // Show "(default)" chip on sections whose KV knobs are all still defaults.
    const knobsBySec = {
      timing: ["slot_kcal_split", "cook_time_budget_min", "planner_slots"],
      rotation: ["rotation_window_days", "favorites_bypass_mode", "planner_preserve_manual"],
      shopping: ["default_servings", "shopping_include_optional"],
      scanning: ["barcode_online_lookup"],
      translations: ["translation_mode"],
    };
    document.querySelectorAll(".settings-section").forEach((sec) => {
      const id = sec.dataset.section;
      const chip = sec.querySelector(".default-chip");
      if (!chip) return;
      const keys = knobsBySec[id];
      if (!keys) return;
      const allDefault = keys.every((k) => data.kv[k]?.is_default !== false);
      chip.hidden = !allDefault;
    });
  }

  // Renderers per section. Lazy — called on first expansion.
  const renderers = {
    profile: (body) => {
      const p = data.profile;
      const t = (k, label, type = "number") =>
        `<div class="kv-row"><span class="key">${label}</span>` +
        `<input type="${type}" id="prof_${k}" value="${king.escapeHTML(p[k] ?? "")}"></div>`;
      body.innerHTML = `
        ${t("weight_kg", "weight (kg)")}
        ${t("height_cm", "height (cm)")}
        ${t("age_years", "age")}
        <div class="kv-row"><span class="key">sex</span>
          <select id="prof_sex">
            <option value="">—</option>
            <option value="m"${p.sex==="m"?" selected":""}>male</option>
            <option value="f"${p.sex==="f"?" selected":""}>female</option>
          </select></div>
        <div class="kv-row"><span class="key">activity</span>
          <select id="prof_activity_level">
            ${["sedentary","light","moderate","active","very_active"].map(v =>
              `<option value="${v}"${p.activity_level===v?" selected":""}>${v}</option>`).join("")}
          </select></div>
        <div class="kv-row"><span class="key">goal</span>
          <select id="prof_goal">
            ${["cut","maintain","bulk"].map(v =>
              `<option value="${v}"${p.goal===v?" selected":""}>${v}</option>`).join("")}
          </select></div>
        ${t("training_kcal_delta", "training Δ kcal")}
        ${t("training_protein_delta", "training Δ protein g")}
        <div class="kv-row"><span class="key dim">computed targets</span>
          <span class="num">${p.rest_kcal_target||"?"} kcal · ${p.rest_protein_g||"?"}g P · ${p.rest_carbs_g||"?"}g C · ${p.rest_fat_g||"?"}g F</span></div>
        <div style="margin-top: var(--sp-3); display:flex; gap:var(--sp-2);">
          <button class="btn btn-primary" data-act="profile-save">Save</button>
          <button class="btn" data-act="recompute">Recompute targets</button>
        </div>
        <div class="result" id="profileResult"></div>`;
      body.querySelector('[data-act="profile-save"]').addEventListener("click", async () => {
        const payload = {};
        ["weight_kg","height_cm","age_years","training_kcal_delta","training_protein_delta"].forEach((k) => {
          const v = body.querySelector(`#prof_${k}`).value;
          if (v !== "") payload[k] = parseFloat(v);
        });
        ["sex","activity_level","goal"].forEach((k) => {
          const v = body.querySelector(`#prof_${k}`).value;
          if (v) payload[k] = v;
        });
        try {
          const r = await king.fetchJSON("/api/settings/profile", { method:"PATCH", body: JSON.stringify(payload) });
          data.profile = r.profile;
          king.toast("Saved.", "success");
          renderers.profile(body);  // re-render to show new targets
        } catch (e) { king.toast(e.message, "error"); }
      });
      body.querySelector('[data-act="recompute"]').addEventListener("click", async () => {
        try {
          await king.fetchJSON("/api/settings/recompute-targets", { method: "POST", body: "{}" });
          data = await king.fetchJSON("/api/settings");
          renderers.profile(body);
          king.toast("Targets recomputed.", "success");
        } catch (e) { king.toast(e.message, "error"); }
      });
    },

    equipment: (body) => renderTagSection(body, "equipment"),
    avoid:     (body) => {
      body.innerHTML = "";
      const warning = document.createElement("p");
      warning.className = "hint";
      warning.textContent = "This is a planning filter, not a medical safeguard.";
      body.appendChild(warning);
      const rule = document.createElement("p");
      rule.className = "hint";
      rule.textContent =
        "Allergies match any ingredient name containing the term (\"egg\" also matches \"eggs\" and \"eggplant\"). " +
        "Dislikes match whole words and simple plurals (\"pea\" matches \"peas\", not \"pear\"). " +
        "\"Allow this recipe\" lifts one allergy term for that recipe only; removing the term removes its exceptions.";
      body.appendChild(rule);
      const a = document.createElement("div"); body.appendChild(a);
      const allergyMatches = document.createElement("div");
      allergyMatches.className = "term-matches";
      const d = document.createElement("div");
      const dislikeMatches = document.createElement("div");
      dislikeMatches.className = "term-matches";
      const refresh = () => loadTermMatches(allergyMatches, dislikeMatches);
      renderTagSection(a, "allergies", refresh);
      a.appendChild(allergyMatches);
      body.appendChild(d);
      d.innerHTML = "<hr class=hr-dotted>";
      renderTagSection(d, "dislikes", refresh);
      d.appendChild(dislikeMatches);
      refresh();
    },
    favorites: (body) => {
      const count = (data.preferences.favorites || []).length;
      body.innerHTML = `<p>${count} favorite recipe${count === 1 ? "" : "s"}.</p>
        <a class="btn" href="/recipes">Manage in Recipes</a>`;
    },

    timing: (body) => {
      renderKVNumberMap(body, "slot_kcal_split", "Slot kcal split (%)",
        ["breakfast","lunch","dinner","snack"], (v)=>Math.round((v||0)*100), (n)=>n/100);
      const sep = document.createElement("hr"); sep.className = "hr-dotted"; body.appendChild(sep);
      renderKVNumberMap(body, "cook_time_budget_min", "Cook-time budget (minutes)",
        ["mon","tue","wed","thu","fri","sat","sun"], (v)=>v ?? 30, (n)=>Math.round(n));
      const sep2 = document.createElement("hr"); sep2.className = "hr-dotted"; body.appendChild(sep2);
      renderPlannerSlots(body);
      renderKVText(body, "timezone", "timezone");
    },
    rotation: (body) => {
      renderKVNumber(body, "rotation_window_days", "no-repeat days");
      renderKVSelect(body, "favorites_bypass_mode", "favorites bypass",
        [["always","always"],["max_once_per_week","max 1×/week"],["off","off"]]);
      renderKVBoolean(body, "planner_preserve_manual", "preserve manual assignments");
    },
    shopping: (body) => {
      renderKVNumber(body, "default_servings", "default servings");
      renderKVBoolean(body, "shopping_include_optional", "include optional ingredients");
    },
    scanning: (body) => {
      renderKVBoolean(
        body,
        "barcode_online_lookup",
        "look up unknown barcodes on Open Food Facts"
      );
    },
    translations: (body) => {
      renderKVSelect(body, "translation_mode", "italian display",
        [["hover","hover/tap"],["side_by_side","side-by-side"],["italian_only","italian only"]]);
      // AI is optional: say what happens to names the dictionary lacks.
      const hint = el("p", { className: "hint", dataset: { aiTranslations: "" },
        text: "Italian names come from the built-in dictionary first." });
      body.appendChild(hint);
      king.aiTask("translate_terms").then((task) => {
        if (!task) return;
        hint.textContent = task.state === "ready"
          ? "Italian names come from the built-in dictionary first; names it does not " +
            `know are translated by AI (Sent to: ${task.provider}).`
          : "Italian names come from the built-in dictionary. AI translation is off: " +
            `${task.message || "AI is not available."} Names the dictionary does not know stay in English.`;
      });
    },
    data: (body) => {
      body.innerHTML = `
        <div class="data-tools">
          <section class="data-tool">
            <div>
              <p class="section-eyebrow">Portable export</p>
              <p class="section-summary">Account secrets and stored images are excluded.</p>
            </div>
            <div class="page-head-actions">
              <button class="btn" data-export="json" type="button"><i data-lucide="braces"></i>JSON</button>
              <button class="btn" data-export="csv" type="button"><i data-lucide="table-2"></i>CSV bundle</button>
            </div>
          </section>
          <section class="data-tool">
            <div>
              <p class="section-eyebrow">Encrypted full backup</p>
              <p class="section-summary">Includes the database and stored photos. The app.env secrets are not included.</p>
            </div>
            <div class="field-row">
              <div class="field">
                <label for="backupPassphrase">Passphrase</label>
                <input id="backupPassphrase" type="password" minlength="12" maxlength="256" autocomplete="new-password">
              </div>
              <div class="field">
                <label for="backupPassphraseConfirm">Confirm passphrase</label>
                <input id="backupPassphraseConfirm" type="password" minlength="12" maxlength="256" autocomplete="new-password">
              </div>
            </div>
            <button class="btn btn-primary" data-act="backup-download" type="button">
              <i data-lucide="shield-check"></i>Create backup
            </button>
          </section>
          <section class="data-tool">
            <div>
              <p class="section-eyebrow">Validate backup</p>
              <p class="section-summary">Decrypts and checks integrity without changing live data.</p>
            </div>
            <div class="field-row">
              <div class="field">
                <label for="backupValidationFile">Backup file</label>
                <input id="backupValidationFile" type="file" accept=".kingbackup,application/octet-stream">
              </div>
              <div class="field">
                <label for="backupValidationPassphrase">Passphrase</label>
                <input id="backupValidationPassphrase" type="password" maxlength="256" autocomplete="current-password">
              </div>
            </div>
            <button class="btn" data-act="backup-validate" type="button">
              <i data-lucide="file-check-2"></i>Validate
            </button>
            <div class="result" data-result="backup"></div>
          </section>
        </div>`;

      body.querySelectorAll("[data-export]").forEach((button) => {
        button.addEventListener("click", async () => {
          button.disabled = true;
          try {
            const path = button.dataset.export === "json"
              ? "/api/data/export.json"
              : "/api/data/export.csv.zip";
            king.downloadBlob(await king.fetchBlob(path));
          } catch (error) {
            king.toast(error.message, "error");
          } finally {
            button.disabled = false;
          }
        });
      });

      body.querySelector('[data-act="backup-download"]').addEventListener("click", async (event) => {
        const passphrase = body.querySelector("#backupPassphrase").value;
        const confirmation = body.querySelector("#backupPassphraseConfirm").value;
        if (passphrase.length < 12) {
          king.toast("Use a passphrase of at least 12 characters.", "error");
          return;
        }
        if (passphrase !== confirmation) {
          king.toast("The backup passphrases do not match.", "error");
          return;
        }
        event.currentTarget.disabled = true;
        try {
          king.downloadBlob(await king.fetchBlob("/api/data/backup", {
            method: "POST",
            body: JSON.stringify({ passphrase }),
          }));
          body.querySelector("#backupPassphrase").value = "";
          body.querySelector("#backupPassphraseConfirm").value = "";
          king.toast("Encrypted backup created.", "success");
        } catch (error) {
          king.toast(error.message, "error");
        } finally {
          event.currentTarget.disabled = false;
        }
      });

      body.querySelector('[data-act="backup-validate"]').addEventListener("click", async (event) => {
        const file = body.querySelector("#backupValidationFile").files[0];
        const passphrase = body.querySelector("#backupValidationPassphrase").value;
        const result = body.querySelector('[data-result="backup"]');
        if (!file || !passphrase) {
          king.toast("Choose a backup and enter its passphrase.", "error");
          return;
        }
        event.currentTarget.disabled = true;
        result.className = "result";
        result.textContent = "Validating...";
        const form = new FormData();
        form.append("file", file);
        form.append("passphrase", passphrase);
        try {
          const report = await king.fetchMultipart("/api/data/backup/validate", form);
          result.className = "result ok";
          result.textContent =
            `Valid backup · schema v${report.schema_version} · ` +
            `${new Intl.NumberFormat().format(report.database_bytes)} database bytes`;
          body.querySelector("#backupValidationPassphrase").value = "";
        } catch (error) {
          result.className = "result err";
          result.textContent = error.message;
        } finally {
          event.currentTarget.disabled = false;
        }
      });
    },
    "ai-providers": (body) => renderAIProviders(body),
    "ai-activity": (body) => renderAIActivity(body),
  };

  // ---- AI providers and AI activity (plan §3.8, R1.8, R2.6) ----
  // Labels, models and addresses are owner data: drawn with textContent
  // only. Every message shown comes from the server's fixed sentences (or
  // app.js's, when the server could not answer).

  const AI_TASK_LABELS = {
    recipe_generate: "Recipe generation",
    recipe_generate_local: "Recipe generation (local AI only)",
    recipe_import_page: "URL import",
    translate_terms: "Translations",
    household_self_test: "Household data test",
    ingredient_normalize: "Ingredient matching",
    nutrition_estimate: "Nutrition estimates",
    nutrition_pick: "Food table matching",
  };
  const AI_ROLES = ["fast", "quality", "vision"];
  const AI_KIND_LABELS = {
    openai_compat: "OpenAI-compatible",
    gemini: "Gemini",
  };
  const AI_STATE_TEXT = {
    closed: "ready",
    half_open: "ready (retrying after failures)",
    open: "paused after failures",
    misconfigured: "key or model refused",
    no_key: "no key",
    disabled: "disabled",
    unsupported: "not supported in this version",
    boundary_violation: "blocked: its address changed",
  };
  // What the owner can do about a state; shown under the provider's name.
  const AI_STATE_HELP = {
    boundary_violation:
      "King stopped using this provider: its address now leads to a different kind of " +
      "network (your own network or the internet) than when it was saved. Check the " +
      "address, then press Test: a pass clears this. Saving a new address clears it too.",
    misconfigured:
      "The provider refused the key or a model. Change its settings, or press Test once " +
      "it is fixed.",
    open: "Paused after failures. King tries it again by itself in a few minutes; Test checks it now.",
    no_key: "This provider needs a key before King can use it.",
    unsupported: "This kind of provider cannot be used in this version of King.",
    disabled: "Disabled: King sends nothing to it.",
  };
  const AI_REASON_TEXT = {
    busy: "refused: busy",
    cap_reached: "refused: daily limit reached",
    local_ai_required: "refused: local AI required",
    context_truncated: "skipped: too long for its context",
  };
  const AI_BASE_URL_HINT =
    "An OpenAI-compatible address usually ends in /v1 (for example " +
    "http://10.0.0.1:11434/v1). Without it, Test answers that the server has no " +
    "model list at this address.";
  const AI_LOCAL_ONLY_HINT = "Disable every internet provider to use local AI only.";
  // R3.6 [owner H3]: the switch that keeps typed recipe requests on the
  // local AI (settings_kv ai_generate_local_only, off by default).
  const GENERATE_LOCAL_ONLY_KEY = "ai_generate_local_only";
  const GENERATE_LOCAL_ONLY_LABEL = "Typed recipe requests stay on your local AI";
  const GENERATE_LOCAL_ONLY_HINT =
    "When on, Generate with AI sends what you type only to a local AI server you " +
    "confirmed here, and is unavailable while there is none. When off, it may use " +
    "any provider above, internet ones included.";
  // R3.1: the text of the confirm-local dialog (confirmLocalDialog). The
  // one copy of this text in the page. R3.8a: it is the upstream caveat of
  // SECURITY.md "AI Provider Privacy", word for word (one sentence, no
  // quotes or backslashes); tests/test_z_ai_confirm_local.py compares them.
  const CONFIRM_LOCAL_SENTENCE =
    "Confirm only a server on machines you run that forwards requests only to " +
    "machines you run; King cannot see behind a gateway, so if where it forwards " +
    "requests changes, revoke the confirmation.";
  // R3.4: the household data test and the context preview.
  const SELF_TEST_HINT =
    "Test with household data sends your pantry list to this server and checks " +
    "that it counts the items. Only a sentence comes back.";
  const AI_BLOCK_LABELS = {
    pantry_snapshot: "Pantry",
    expiring_soon: "Expiring soon",
    targets: "Targets",
    preferences: "Preferences",
    recent_meals: "Recent meals (last 7 days)",
    plan_week: "This week's plan",
    receipt_text: "Receipt",
  };
  const AI_BLOCK_EMPTY = "Empty: nothing of this kind is sent.";
  const AI_NUTRITION_MODEL_HINT =
    "Optional: a larger model used only for AI nutrition (ingredient matching, " +
    "food table matching, nutrition estimates) instead of the fast model. " +
    "Empty: the fast model. Press Test after changing it: a name the server " +
    "does not have stops this provider's AI features until it is corrected.";
  const AI_GEMINI_KEY_NOTE =
    "Gemini's key is GEMINI_API_KEY in app.env. Adding Gemini without a key here " +
    "clears that line; deleting Gemini clears it too.";

  function el(tag, props = {}, children = []) {
    const node = document.createElement(tag);
    Object.entries(props).forEach(([k, v]) => {
      if (k === "text") node.textContent = v;
      else if (k === "className") node.className = v;
      else if (k === "dataset") Object.assign(node.dataset, v);
      else node.setAttribute(k, v);
    });
    children.forEach((c) => node.appendChild(c));
    return node;
  }

  function aiTaskLabel(name) { return AI_TASK_LABELS[name] || name; }

  function kvRow(label, input) {
    return el("div", { className: "kv-row" }, [el("span", { className: "key", text: label }), input]);
  }

  function textInput(value, props = {}) {
    const input = el("input", { type: "text", autocomplete: "off", ...props });
    input.value = value ?? "";
    return input;
  }

  // "fast model (Translations, URL import)": which features a role serves.
  function roleUsers(status, role) {
    const names = Object.entries(status.tasks || {})
      .filter(([, t]) => t.role === role).map(([name]) => aiTaskLabel(name));
    return names.length ? names.join(", ") : "not used yet";
  }

  // A number field's value for the API: "" -> null, a whole number -> it,
  // anything else as typed (the server answers with its fixed sentence).
  function wholeOrNull(input) {
    const raw = input.value.trim();
    if (raw === "") return null;
    const n = Number(raw);
    return Number.isInteger(n) ? n : raw;
  }

  function showResult(out, ok, text) {
    out.className = "result " + (ok ? "ok" : "err");
    out.textContent = text;
  }

  // A refused write names its field; anything else is a plain sentence.
  function writeError(e) {
    return e.data?.field ? `${e.data.field}: ${e.message}` : e.message;
  }

  async function renderAIProviders(body) {
    body.replaceChildren(el("p", { className: "dim", text: "Loading…" }));
    let listing, status;
    try {
      [listing, status] = await Promise.all([
        king.fetchJSON("/api/ai/providers"),
        king.fetchJSON("/api/ai/status"),
      ]);
    } catch (e) {
      body.replaceChildren(el("p", { className: "result err", text: e.message }));
      return;
    }
    const ctx = { body, listing, status, reload: () => renderAIProviders(body) };
    body.replaceChildren();
    body.appendChild(el("p", { className: "hint",
      text: "AI is optional: with no provider, everything else in King works. " +
            "Providers are tried in this order; the first one that can answer is used." }));
    const list = el("div", { dataset: { aiProviders: "" } });
    listing.providers.forEach((p, i) => list.appendChild(providerCard(p, i, ctx)));
    if (!listing.providers.length) {
      list.appendChild(el("p", { className: "dim", text: "No AI provider. AI features are off." }));
    }
    body.appendChild(list);
    // Owner H6: local AI only is the enabled flags; said under the list.
    body.appendChild(el("p", { className: "hint", dataset: { aiLocalOnly: "" },
                               text: AI_LOCAL_ONLY_HINT }));
    body.appendChild(generateLocalOnlySwitch());
    body.appendChild(contextPreviewControl());
    body.appendChild(addProviderForm(ctx));
    body.appendChild(el("p", { className: "eyebrow", text: "Status" }));
    const tasks = el("ul", { dataset: { aiStatus: "" } });
    Object.entries(status.tasks).forEach(([name, t]) => {
      const line = t.state === "ready"
        ? `ready · Sent to: ${t.provider}`
        : `${t.state} · ${t.message || ""}`;
      tasks.appendChild(el("li", { text: `${aiTaskLabel(name)}: ${line}` }));
    });
    body.appendChild(tasks);
    body.appendChild(el("p", { className: "hint",
      text: "Daily limits count UTC days. Keys are kept in app.env and never shown again." }));
  }

  // The "Typed recipe requests stay on your local AI" switch (R3.6). A
  // native checkbox with the switch attribute (Modern Web Guidance
  // forms/switch.md; role="switch" for browsers without it), a visible
  // label and the explanation as its description. Saved on change; never
  // disabled (it keeps focus), saves run one after another. The switch and
  // its status always show the server's value: the answer of a save, or
  // after a refused one the last value stored (review #62).
  function generateLocalOnlyState(on) {
    return on ? "On: typed recipe requests stay on your local AI."
              : "Off: typed recipe requests may use any provider.";
  }

  function generateLocalOnlySwitch() {
    const id = "ai-generate-local-only";
    const input = el("input", { type: "checkbox", id, switch: "", role: "switch",
                                "aria-describedby": `${id}-hint` });
    input.checked = data.kv[GENERATE_LOCAL_ONLY_KEY]?.value === true;
    const out = el("p", { className: "result", role: "status" });
    let saving = Promise.resolve();
    input.addEventListener("change", () => {
      const value = input.checked;
      saving = saving.then(async () => {
        try {
          const r = await king.fetchJSON(`/api/settings/kv/${GENERATE_LOCAL_ONLY_KEY}`, {
            method: "PATCH", body: JSON.stringify({ value }) });
          data.kv[GENERATE_LOCAL_ONLY_KEY] = { value: r.value, is_default: false };
          input.checked = r.value === true;
          showResult(out, true, generateLocalOnlyState(input.checked));
        } catch (e) {
          input.checked = data.kv[GENERATE_LOCAL_ONLY_KEY]?.value === true;
          showResult(out, false, `${e.message} ${generateLocalOnlyState(input.checked)}`);
        }
      });
    });
    const text = el("span", {}, [
      el("label", { for: id }, [el("strong", { text: GENERATE_LOCAL_ONLY_LABEL })]),
      el("small", { id: `${id}-hint`, text: GENERATE_LOCAL_ONLY_HINT }),
    ]);
    return el("div", { dataset: { aiGenerateLocalOnly: "" } }, [
      el("div", { className: "toggle-row" }, [text, input]), out]);
  }

  // The model, daily-limit and context fields of a provider form, filled
  // from `p` (null: a new provider).
  function providerFields(card, p, ctx) {
    const models = {}, caps = {};
    AI_ROLES.forEach((role) => {
      models[role] = textInput(p ? p.models[role] : "", { maxlength: "128", dataset: { model: role } });
      card.appendChild(kvRow(`${role} model (${roleUsers(ctx.status, role)})`, models[role]));
    });
    AI_ROLES.forEach((role) => {
      caps[role] = el("input", { type: "number", min: "0", step: "1",
                                 placeholder: "no limit", dataset: { cap: role } });
      caps[role].value = p ? (p.daily_caps[role] ?? "") : "";
      card.appendChild(kvRow(`${role} calls per day`, caps[role]));
    });
    const context = el("input", { type: "number", min: "512", step: "1",
                                  dataset: { field: "context_tokens" } });
    card.appendChild(kvRow("context (tokens)", context));
    return { models, caps, context };
  }

  function contextPlaceholder(p) {
    return p.context_tokens_default
      ? `default: ${p.context_tokens_default}` : "default: no limit";
  }

  function contextHint(ctx, kind) {
    const least = ctx.listing.context_tokens_min?.[kind];
    return "Context: the most text, in tokens, this provider takes in one request. " +
      "Empty is the default: 4096 for a server on your network, no limit for an " +
      "internet provider." + (least ? ` At least ${least}.` : "");
  }

  // A UTC stamp from the server ("2026-12-21T06:43:26.267823+00:00") as a
  // date in the app's time zone, e.g. "21 Dec 2026". Cut to the second
  // first: not every browser parses more than three fraction digits.
  function readableDate(stamp) {
    const d = new Date(`${String(stamp).slice(0, 19)}Z`);
    if (Number.isNaN(d.getTime())) return String(stamp).slice(0, 10);
    return d.toLocaleDateString("en-IE", {
      day: "numeric", month: "short", year: "numeric", timeZone: king.timezone });
  }

  // The confirm-local question (R3.1): a native modal <dialog>, which gives
  // the semantics, focus handling and Esc by itself (no role, no trap). The
  // owner's label and CONFIRM_LOCAL_SENTENCE are set as text. `onConfirm`
  // runs only when the Confirm button closed it (Esc leaves "").
  function confirmLocalDialog(label, onConfirm) {
    const title = el("h1", { id: "confirm-local-title", text: `Confirm ${label} as local?` });
    const dialog = el("dialog", { className: "modal-card confirm-dialog",
                                  "aria-labelledby": "confirm-local-title" }, [
      el("div", { className: "modal-head" }, [title]),
      el("p", { text: CONFIRM_LOCAL_SENTENCE }),
      el("form", { method: "dialog", className: "modal-actions" }, [
        el("button", { className: "btn", value: "cancel", autofocus: "", text: "Cancel" }),
        el("button", { className: "btn btn-primary", value: "confirm", text: "Confirm as local" }),
      ]),
    ]);
    dialog.addEventListener("close", () => {
      const choice = dialog.returnValue;
      dialog.returnValue = "";
      dialog.remove();
      if (choice === "confirm") onConfirm();
    });
    document.body.appendChild(dialog);
    dialog.showModal();
  }

  // R3.4: the household context a personal AI task sends, shown without
  // sending anything (GET /api/ai/context-preview), in a native modal
  // <dialog> as confirmLocalDialog: no role, no trap, Esc and focus return
  // by the browser. Each block is a scrollable <pre><code> region named by
  // its caption; every value is set as text. The button is never disabled
  // (that drops keyboard focus, and the dialog could not return it): an
  // in-memory flag ignores a second click while the preview loads.
  function contextPreviewControl() {
    const open = el("button", { className: "btn", type: "button",
                                dataset: { act: "context-preview" },
                                text: "Preview household context" });
    const out = el("span", { className: "result", role: "status" });
    let loading = false;
    open.addEventListener("click", async () => {
      if (loading) return;
      loading = true;
      out.textContent = "";
      try {
        contextPreviewDialog(await king.fetchJSON("/api/ai/context-preview"));
      } catch (e) {
        showResult(out, false, e.message);
      } finally {
        loading = false;
      }
    });
    return el("div", { dataset: { aiPreview: "" } }, [open, out]);
  }

  function contextPreviewDialog(preview) {
    const title = el("h1", { id: "context-preview-title", text: "Household context" });
    const blocks = preview.blocks.map((block, i) => {
      const id = `context-preview-block-${i}`;
      const shown = block.text
        ? el("pre", { role: "region", "aria-labelledby": id, tabindex: "0" },
             [el("code", { text: block.text })])
        : el("p", { className: "dim", text: AI_BLOCK_EMPTY });
      return el("figure", { className: "context-block" }, [
        el("figcaption", { id, text: AI_BLOCK_LABELS[block.need] || block.need }), shown]);
    });
    const dialog = el("dialog", { className: "modal-card confirm-dialog context-preview",
                                  "aria-labelledby": "context-preview-title" }, [
      el("div", { className: "modal-head" }, [title]),
      el("p", { className: "hint", text: preview.note }),
      ...blocks,
      el("form", { method: "dialog", className: "modal-actions" }, [
        el("button", { className: "btn btn-primary", value: "close", autofocus: "",
                       text: "Close" }),
      ]),
    ]);
    dialog.addEventListener("close", () => dialog.remove());
    document.body.appendChild(dialog);
    dialog.showModal();
  }

  function providerCard(p, index, ctx) {
    const card = el("div", { className: "data-tool", dataset: { providerId: String(p.id) } });
    const where = p.locality === "hosted" ? "internet"
      : p.local_confirmed ? "your network · confirmed as local" : "your network";
    const kind = AI_KIND_LABELS[p.kind] || p.kind;
    const head = el("p", {}, [el("strong", { text: p.label })]);
    head.appendChild(document.createTextNode(
      (kind === p.label ? "" : ` · ${kind}`) + ` · ${where}` +
      ` · ${AI_STATE_TEXT[p.state] || p.state}` +
      // "no key · key not set" would say it twice.
      (p.state === "no_key" ? "" : ` · key ${p.key.set ? `set (${p.key.length} characters)` : "not set"}`)));
    card.appendChild(head);
    if (AI_STATE_HELP[p.state]) {
      card.appendChild(el("p", { className: "hint", dataset: { stateHelp: p.state },
                                 text: AI_STATE_HELP[p.state] }));
    }
    if (p.rung) {
      card.appendChild(el("p", { className: "hint",
        text: `Reply format in use: ${p.rung} (King steps down by itself when a server does not support one).` }));
    }
    if (p.local_confirmed) {
      card.appendChild(el("p", { className: "hint", dataset: { localConfirmed: "" },
        text: `Confirmed as local on ${readableDate(p.local_confirmed_at)}. ` +
              "Saving a new address clears this." }));
      card.appendChild(el("p", { className: "hint", dataset: { selfTestHint: "" },
                                 text: SELF_TEST_HINT }));
    }

    const label = textInput(p.label, { maxlength: "60", dataset: { field: "label" } });
    card.appendChild(kvRow("name", label));
    let baseUrl = null;
    if (p.kind !== "gemini") {
      baseUrl = textInput(p.base_url, { maxlength: "2048", dataset: { field: "base_url" } });
      card.appendChild(kvRow("base URL", baseUrl));
      card.appendChild(el("p", { className: "hint", text: AI_BASE_URL_HINT }));
    }
    const enabled = el("input", { type: "checkbox", dataset: { field: "enabled" } });
    enabled.checked = !!p.enabled;
    card.appendChild(kvRow("enabled", enabled));
    const { models, caps, context } = providerFields(card, p, ctx);
    context.value = p.context_tokens_set ?? "";  // empty: the default
    context.placeholder = contextPlaceholder(p);
    card.appendChild(el("p", { className: "hint", text: contextHint(ctx, p.kind) }));
    let nutritionModel = null;
    if (p.kind !== "gemini" && p.locality !== "hosted") {
      nutritionModel = textInput(p.nutrition_model, { maxlength: "128",
                                                      dataset: { field: "nutrition_model" } });
      card.appendChild(kvRow("nutrition model (optional)", nutritionModel));
      card.appendChild(el("p", { className: "hint", text: AI_NUTRITION_MODEL_HINT }));
    }
    const key = el("input", { type: "password", autocomplete: "off", dataset: { field: "key" },
      placeholder: p.key.set ? "set · leave empty to keep" : "not set" });
    card.appendChild(kvRow(p.kind === "gemini" ? "key (GEMINI_API_KEY)" : "key (optional)", key));
    if (p.kind === "gemini") {
      card.appendChild(el("p", { className: "hint", text: AI_GEMINI_KEY_NOTE }));
    }

    const button = (act, text, cls = "btn") =>
      el("button", { className: cls, type: "button", dataset: { act }, text });
    const save = button("provider-save", "Save", "btn btn-primary");
    const test = button("provider-test", "Test");
    const actions = [save, test];
    if (p.key.set) actions.push(button("provider-remove-key", "Remove key"));
    // Only a server on your network can be confirmed, never Gemini; the
    // server refuses anything else with its own sentence.
    if (p.local_confirmed) {
      actions.push(button("provider-revoke-local", "Revoke"));
    } else if (p.kind !== "gemini" && p.locality === "private" &&
               p.state !== "boundary_violation") {
      actions.push(button("provider-confirm-local", "Confirm as local"));
    }
    // R3.4: it sends household data, so only for a provider confirmed as
    // local (the server refuses any other, with nothing sent).
    if (p.local_confirmed) actions.push(button("provider-self-test", "Test with household data"));
    const providers = ctx.listing.providers;
    const up = button("provider-up", "Move up");
    const down = button("provider-down", "Move down");
    up.disabled = index === 0;
    down.disabled = index === providers.length - 1;
    const del = button("provider-delete", "Delete");
    actions.push(up, down, del);
    const out = el("span", { className: "result", role: "status" });
    card.appendChild(el("div", { style: "display:flex; flex-wrap:wrap; gap:.5rem; align-items:center; margin-top: var(--sp-2);" },
                        [...actions, out]));

    const busy = async (btn, work) => {
      btn.disabled = true;
      try { await work(); } finally { btn.disabled = false; }
    };
    save.addEventListener("click", () => busy(save, async () => {
      const payload = { label: label.value, enabled: enabled.checked, models: {}, daily_caps: {},
                        context_tokens: wholeOrNull(context) };
      if (baseUrl) payload.base_url = baseUrl.value;
      if (nutritionModel) payload.nutrition_model = nutritionModel.value.trim() || null;
      AI_ROLES.forEach((role) => {
        payload.models[role] = models[role].value.trim() || null;
        payload.daily_caps[role] = wholeOrNull(caps[role]);
      });
      if (key.value.trim()) payload.key = key.value.trim();
      try {
        await king.fetchJSON(`/api/ai/providers/${p.id}`, {
          method: "PATCH", body: JSON.stringify(payload) });
        king.toast("Saved.", "success");
        ctx.reload();
      } catch (e) { showResult(out, false, writeError(e)); }
    }));
    test.addEventListener("click", () => busy(test, async () => {
      out.className = "result"; out.textContent = "Testing…";
      try {
        const r = await king.fetchJSON(`/api/ai/providers/${p.id}/test`, {
          method: "POST", body: "{}" });
        showResult(out, r.ok, r.message);
        if (r.ok && p.state !== "closed") ctx.reload();  // a pass may clear a state
      } catch (e) { showResult(out, false, e.message); }
    }));
    card.querySelector('[data-act="provider-remove-key"]')?.addEventListener("click", (ev) => {
      if (!confirm(`Remove the key of ${p.label}? Its line in app.env is emptied.`)) return;
      busy(ev.currentTarget, async () => {
        try {
          await king.fetchJSON(`/api/ai/providers/${p.id}`, {
            method: "PATCH", body: JSON.stringify({ key: null }) });
          king.toast("Key removed.", "success");
          ctx.reload();
        } catch (e) { showResult(out, false, writeError(e)); }
      });
    });
    card.querySelector('[data-act="provider-confirm-local"]')?.addEventListener("click", (ev) => {
      const btn = ev.currentTarget;
      confirmLocalDialog(p.label, () => busy(btn, async () => {
        try {
          await king.fetchJSON(`/api/ai/providers/${p.id}/confirm-local`, {
            method: "POST", body: "{}" });
          king.toast("Confirmed as local.", "success");
          ctx.reload();
        } catch (e) { showResult(out, false, writeError(e)); }
      }));
    });
    // The status line gets the result only; "Testing…" is on the button,
    // not in the live region (Modern Web Guidance: no interstitial states).
    // Never disabled (that drops keyboard focus): a flag ignores a second
    // click while the test runs.
    let selfTesting = false;
    card.querySelector('[data-act="provider-self-test"]')?.addEventListener("click", async (ev) => {
      if (selfTesting) return;
      selfTesting = true;
      const btn = ev.currentTarget;
      out.className = "result"; out.textContent = "";
      btn.textContent = "Testing…";
      try {
        const r = await king.fetchJSON(`/api/ai/providers/${p.id}/self-test`, {
          method: "POST", body: "{}" });
        showResult(out, r.ok, r.message);
      } catch (e) { showResult(out, false, e.message); }
      finally {
        btn.textContent = "Test with household data";
        selfTesting = false;
      }
    });
    card.querySelector('[data-act="provider-revoke-local"]')?.addEventListener("click", (ev) => {
      if (!confirm(`Revoke the local confirmation of ${p.label}?`)) return;
      busy(ev.currentTarget, async () => {
        try {
          await king.fetchJSON(`/api/ai/providers/${p.id}/confirm-local`, { method: "DELETE" });
          king.toast("Confirmation revoked.", "success");
          ctx.reload();
        } catch (e) { showResult(out, false, writeError(e)); }
      });
    });
    const move = (step) => async () => {
      const ids = providers.map((x) => x.id);
      const to = index + step;
      [ids[index], ids[to]] = [ids[to], ids[index]];
      try {
        await king.fetchJSON("/api/ai/providers/order", {
          method: "POST", body: JSON.stringify({ ids }) });
        ctx.reload();
      } catch (e) { showResult(out, false, e.message); }
    };
    up.addEventListener("click", () => busy(up, move(-1)));
    down.addEventListener("click", () => busy(down, move(1)));
    del.addEventListener("click", () => {
      const extra = p.kind === "gemini" ? " GEMINI_API_KEY is emptied." : " Its key is removed from app.env.";
      if (!confirm(`Delete ${p.label}?${extra} Its AI activity stays.`)) return;
      busy(del, async () => {
        try {
          await king.fetchJSON(`/api/ai/providers/${p.id}`, { method: "DELETE" });
          king.toast("Deleted.", "success");
          ctx.reload();
        } catch (e) { showResult(out, false, e.message); }
      });
    });
    return card;
  }

  function addProviderForm(ctx) {
    const wrap = el("div", { dataset: { aiAdd: "" } });
    const open = el("button", { className: "btn", type: "button", dataset: { act: "provider-add-open" },
                                text: "Add a provider" });
    wrap.appendChild(open);
    open.addEventListener("click", () => {
      open.hidden = true;
      const form = addForm(ctx, () => { form.remove(); open.hidden = false; });
      wrap.appendChild(form);
    });
    return wrap;
  }

  function addForm(ctx, close) {
    const { listing } = ctx;
    const hasGemini = listing.providers.some((p) => p.kind === "gemini");
    const kinds = listing.kinds.filter((k) => k !== "gemini" || !hasGemini);
    const card = el("div", { className: "data-tool", dataset: { aiAddForm: "" } });
    card.appendChild(el("p", { className: "eyebrow", text: "New AI provider" }));
    const kind = el("select", { dataset: { field: "kind" } });
    kinds.forEach((k) => kind.appendChild(el("option", { value: k, text: AI_KIND_LABELS[k] || k })));
    card.appendChild(kvRow("kind", kind));
    const label = textInput("", { maxlength: "60", dataset: { field: "label" } });
    card.appendChild(kvRow("name", label));
    const baseUrl = textInput("", { maxlength: "2048", placeholder: "http://10.0.0.1:11434/v1",
                                    dataset: { field: "base_url" } });
    const baseRow = kvRow("base URL", baseUrl);
    const baseHint = el("p", { className: "hint", text: AI_BASE_URL_HINT });
    card.append(baseRow, baseHint);
    const enabled = el("input", { type: "checkbox", dataset: { field: "enabled" } });
    enabled.checked = true;
    card.appendChild(kvRow("enabled", enabled));
    const { models, caps, context } = providerFields(card, null, ctx);
    const contextNote = el("p", { className: "hint" });
    card.appendChild(contextNote);
    const capsNote = el("p", { className: "hint",
      text: `An internet provider needs a daily limit for every role it has a model for: ` +
            `${listing.suggested_daily_cap} a day is suggested, filled in for an https address. ` +
            "Limits count UTC days." });
    card.appendChild(capsNote);
    const key = el("input", { type: "password", autocomplete: "off", dataset: { field: "key" } });
    card.appendChild(kvRow("key", key));
    const geminiNote = el("p", { className: "hint", text: AI_GEMINI_KEY_NOTE });
    card.appendChild(geminiNote);
    const add = el("button", { className: "btn btn-primary", type: "button",
                               dataset: { act: "provider-add" }, text: "Add" });
    const cancel = el("button", { className: "btn", type: "button", text: "Cancel" });
    const out = el("span", { className: "result", role: "status" });
    card.appendChild(el("div", { style: "display:flex; flex-wrap:wrap; gap:.5rem; align-items:center; margin-top: var(--sp-2);" },
                        [add, cancel, out]));

    // An https address may be an internet provider, which needs a daily
    // limit per role it has a model for: prefill the suggested one there.
    const suggestCaps = () => {
      AI_ROLES.forEach((role) => {
        if (models[role].value.trim() && caps[role].value === "") {
          caps[role].value = String(listing.suggested_daily_cap);
        }
      });
    };
    const maybeSuggest = () => {
      if (kind.value !== "gemini" && /^https:\/\//i.test(baseUrl.value.trim())) suggestCaps();
    };
    baseUrl.addEventListener("change", maybeSuggest);
    AI_ROLES.forEach((role) => models[role].addEventListener("change", maybeSuggest));
    const showKind = () => {
      const gemini = kind.value === "gemini";
      baseRow.hidden = baseHint.hidden = gemini;
      capsNote.hidden = gemini;
      geminiNote.hidden = !gemini;
      label.placeholder = gemini ? "Gemini" : "Home server";
      AI_ROLES.forEach((role) => {
        models[role].placeholder = gemini ? "default" : "";
        caps[role].placeholder = gemini ? "default" : "no limit";
      });
      context.placeholder = gemini ? "default: no limit" : "default";
      contextNote.textContent = contextHint(ctx, kind.value);
      key.placeholder = gemini ? "needed to use Gemini" : "optional (a local server has none)";
    };
    kind.addEventListener("change", showKind);
    showKind();

    cancel.addEventListener("click", close);
    add.addEventListener("click", async () => {
      const gemini = kind.value === "gemini";
      const payload = { kind: kind.value, enabled: enabled.checked };
      if (label.value.trim() || !gemini) payload.label = label.value;
      if (!gemini) payload.base_url = baseUrl.value;
      const chosen = {}, limits = {};
      AI_ROLES.forEach((role) => {
        const m = models[role].value.trim();
        if (m) chosen[role] = m;
        const c = wholeOrNull(caps[role]);
        if (c !== null) limits[role] = c;
      });
      // Gemini keeps its default models and limits unless some are typed.
      if (Object.keys(chosen).length) payload.models = chosen;
      if (Object.keys(limits).length) payload.daily_caps = limits;
      const figure = wholeOrNull(context);
      if (figure !== null) payload.context_tokens = figure;
      if (key.value.trim()) payload.key = key.value.trim();
      add.disabled = true;
      try {
        await king.fetchJSON("/api/ai/providers", { method: "POST", body: JSON.stringify(payload) });
        king.toast("Added. Press Test to check it.", "success");
        ctx.reload();
      } catch (e) {
        showResult(out, false, writeError(e));
        if (e.data?.field === "daily_caps") {
          suggestCaps();
          out.textContent += " The suggested limit is filled in: press Add again.";
        }
      } finally { add.disabled = false; }
    });
    return card;
  }

  function activityTable(rows) {
    if (!rows.length) return el("p", { className: "dim", text: "No calls." });
    const table = el("table", { style: "width:100%; border-collapse: collapse; font-size: var(--fs-sm);" });
    const cols = [["task", "left"], ["provider", "left"], ["where", "left"],
                  ["status", "left"], ["calls", "right"], ["in tok", "right"], ["out tok", "right"]];
    const headRow = el("tr");
    cols.forEach(([name, align]) => headRow.appendChild(
      el("th", { style: `text-align:${align}; padding: 4px;`, text: name })));
    table.appendChild(el("thead", {}, [headRow]));
    const tbody = el("tbody");
    rows.forEach((r) => {
      const where = r.locality === "hosted" ? "internet"
        : r.locality === "none" ? "—" : "your network";
      const status = r.status === "refused" && r.reason
        ? (AI_REASON_TEXT[r.reason] || `refused (${r.reason})`) : r.status;
      // A refused or skipped run reached no provider: it has no token counts.
      const refused = r.status === "refused";
      const provider = r.provider || (r.provider_deleted ? "deleted provider" : "—");
      const cells = [aiTaskLabel(r.task), provider, where, status, String(r.n),
                     refused ? "—" : String(r.in_t), refused ? "—" : String(r.out_t)];
      const tr = el("tr", { style: "border-top:1px dotted var(--hairline);" });
      cells.forEach((value, i) => tr.appendChild(el("td", {
        className: i >= 4 ? "num" : "",
        style: `padding:4px; text-align:${cols[i][1]};`, text: value })));
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    return table;
  }

  // R3.5: the privacy ledger, one row per group, one column per window.
  // Labels are the server's fixed sentences; every value is set as text.
  const AI_LEDGER_WINDOWS = [["today", "Today (UTC)"], ["week", "Last 7 days"],
                             ["month", "Last 30 days"]];
  function ledgerTable(ledger) {
    const key = (g) => `${g.privacy}|${g.locality}|${g.attempted}`;
    const groups = new Map();
    // The server orders each window (unexpected records first); the 30
    // days hold the other windows, the rest are added after them.
    ["month", "week", "today"].forEach((w) => (ledger[w] || []).forEach((g) => {
      if (!groups.has(key(g))) groups.set(key(g), g);
    }));
    if (!groups.size) {
      return el("p", { className: "dim", dataset: { aiLedger: "" },
                       text: "Where your data went: nothing in the last 30 days." });
    }
    const table = el("table", { dataset: { aiLedger: "" },
      style: "width:100%; border-collapse: collapse; font-size: var(--fs-sm);" });
    table.appendChild(el("caption", { className: "eyebrow",
      style: "text-align:left; caption-side: top;", text: "Where your data went" }));
    const headRow = el("tr");
    headRow.appendChild(el("th", { scope: "col", style: "text-align:left; padding: 4px;",
                                   text: "What was sent, and where" }));
    AI_LEDGER_WINDOWS.forEach(([, title]) => headRow.appendChild(
      el("th", { scope: "col", style: "text-align:right; padding: 4px;", text: title })));
    table.appendChild(el("thead", {}, [headRow]));
    const tbody = el("tbody");
    groups.forEach((g, k) => {
      const tr = el("tr", { style: "border-top:1px dotted var(--hairline);" });
      // An unexpected record says so in its label, and is drawn in bold red.
      const th = el("th", { scope: "row", text: g.label, style: g.expected
        ? "text-align:left; padding: 4px; font-weight: normal;"
        : "text-align:left; padding: 4px; color: var(--urgent);" });
      if (!g.expected) th.dataset.unexpected = "";
      tr.appendChild(th);
      AI_LEDGER_WINDOWS.forEach(([w]) => {
        const found = (ledger[w] || []).find((x) => key(x) === k);
        tr.appendChild(el("td", { className: "num", style: "padding:4px; text-align:right;",
                                  text: String(found ? found.n : 0) }));
      });
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    return table;
  }

  async function renderAIActivity(body) {
    body.replaceChildren(el("p", { className: "dim", text: "Loading…" }));
    let d;
    try { d = await king.fetchJSON("/api/ai/usage"); }
    catch (e) {
      body.replaceChildren(el("p", { className: "result err", text: e.message }));
      return;
    }
    body.replaceChildren();
    body.appendChild(ledgerTable(d.ledger || {}));
    body.appendChild(el("p", { className: "hint",
      text: "Each try at a provider counts once, even if it failed or is still running: " +
            "part of it may have arrived. Household data goes only to a local AI you " +
            "confirmed. Nothing sent: a request refused, or a provider skipped, before " +
            "anything left King." }));
    [["Today (UTC)", d.today], ["Last 7 days", d.week], ["Last 30 days", d.month]]
      .forEach(([title, rows]) => {
        body.appendChild(el("p", { className: "eyebrow",
          style: "margin-top: var(--sp-3);", text: title }));
        body.appendChild(activityTable(rows));
      });
    body.appendChild(el("p", { className: "eyebrow", style: "margin-top: var(--sp-3);",
                              text: "Daily limits" }));
    const limits = el("ul", { dataset: { aiLimits: "" } });
    d.tasks.forEach((t) => {
      const text = t.daily_cap === null
        ? `${aiTaskLabel(t.task)}: no limit of its own (each provider's ${t.role} limit applies)`
        : `${aiTaskLabel(t.task)}: ${t.runs_today} of ${t.daily_cap} runs today (${t.role} model)`;
      limits.appendChild(el("li", { text }));
    });
    d.providers.forEach((p) => {
      const text = p.daily_cap === null
        ? `${p.label} · ${p.role}: ${p.used_today} calls today, no limit`
        : `${p.label} · ${p.role}: ${p.used_today} of ${p.daily_cap} calls today`;
      limits.appendChild(el("li", { text }));
    });
    body.appendChild(limits);
    body.appendChild(el("p", { className: "hint",
      text: "Limits count UTC days. A run refused as busy or over a limit is listed as refused; " +
            "a provider skipped because the text was too long for its context is listed as skipped." }));
  }

  // ---- helpers used by multiple renderers ----

  // What each saved allergy/dislike term excludes, from the planner's own
  // matcher. Built with textContent only: names come from user data.
  // Saves can overlap; only the latest request may draw.
  let termMatchesRequest = 0;
  async function loadTermMatches(allergyHost, dislikeHost) {
    const request = ++termMatchesRequest;
    let result;
    try {
      result = await king.fetchJSON("/api/preferences/term-matches");
    } catch (e) {
      if (request !== termMatchesRequest) return;
      [allergyHost, dislikeHost].forEach((host) => {
        host.replaceChildren();
        const p = document.createElement("p");
        p.className = "hint";
        p.textContent = "Could not load which recipes these terms exclude: " + e.message;
        host.appendChild(p);
      });
      return;
    }
    if (request !== termMatchesRequest) return;
    // Every Allow/Remove builds the next value from this snapshot, so while
    // one write is in flight all such buttons stay disabled; the reload
    // after it re-renders them from fresh data.
    const ctx = {
      exceptions: result.allergy_exceptions || {},
      reload: () => loadTermMatches(allergyHost, dislikeHost),
      buttons: () => allergyHost.querySelectorAll("[data-exception-action]"),
    };
    renderTermMatches(allergyHost, result.allergies || [], "allergy", ctx);
    renderExceptionsInForce(allergyHost, result.exceptions_in_force || [], ctx);
    renderTermMatches(dislikeHost, result.dislikes || [], "dislike", ctx);
  }

  // Write the whole allergy_exceptions object with one term added to or
  // removed from one recipe. The server validates it (existing recipe,
  // current allergy term) and the planner reads it on the next plan.
  async function saveException(ctx, recipeId, term, allow) {
    ctx.buttons().forEach((button) => { button.disabled = true; });
    const next = {};
    Object.entries(ctx.exceptions).forEach(([id, terms]) => { next[id] = [...terms]; });
    const key = String(recipeId);
    const terms = new Set(next[key] || []);
    if (allow) terms.add(term); else terms.delete(term);
    if (terms.size) next[key] = [...terms]; else delete next[key];
    try {
      await king.fetchJSON("/api/settings/kv/allergy_exceptions", {
        method: "PATCH",
        body: JSON.stringify({ value: next }),
      });
    } catch (e) {
      king.toast(e.message, "error");
      // Redraw from fresh data: if the write committed but the response was
      // lost, the old snapshot would be stale.
      ctx.reload();
      return;
    }
    king.toast(allow ? "Recipe allowed for this term." : "Exception removed.", "success");
    ctx.reload();
  }

  function exceptionButton(ctx, recipe, term, allow) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "btn";
    button.dataset.exceptionAction = allow ? "allow" : "remove";
    button.textContent = allow ? "Allow this recipe" : "Remove";
    button.addEventListener("click", () => {
      const name = recipe.name || `Recipe ${recipe.id}`;
      if (allow && !confirm(
        `Allow ${name} despite the allergy term "${term}"? The planner will be able to pick it.`
      )) return;
      saveException(ctx, recipe.id, term, allow);
    });
    return button;
  }

  function recipeLink(recipe) {
    const link = document.createElement("a");
    link.href = `/recipes/${encodeURIComponent(recipe.id)}`;
    link.textContent = recipe.name || `Recipe ${recipe.id}`;
    return link;
  }

  function renderTermMatches(host, entries, label, ctx) {
    host.replaceChildren();
    if (!entries.length) return;
    const heading = document.createElement("p");
    heading.className = "key dim";
    heading.textContent = label === "allergy"
      ? "Recipes each allergy term matches: excluded from planning unless allowed by exception (saved terms only)"
      : "Recipes each dislike term excludes from planning (saved terms only)";
    host.appendChild(heading);
    const list = document.createElement("ul");
    entries.forEach((entry) => {
      const item = document.createElement("li");
      const term = document.createElement("strong");
      term.textContent = entry.term;
      item.appendChild(term);
      const recipes = entry.recipes || [];
      const allowedCount = recipes.filter((recipe) => recipe.allowed).length;
      const excludedCount = recipes.length - allowedCount;
      if (!recipes.length) {
        item.appendChild(document.createTextNode(" — matches no recipe"));
      } else {
        let summary = ` — excludes ${excludedCount} recipe${excludedCount === 1 ? "" : "s"}`;
        if (allowedCount) summary += `, ${allowedCount} allowed by exception`;
        item.appendChild(document.createTextNode(summary));
        const sub = document.createElement("ul");
        recipes.forEach((recipe) => {
          const row = document.createElement("li");
          row.appendChild(recipeLink(recipe));
          const matched = recipe.matched || [];
          if (matched.length) {
            row.appendChild(document.createTextNode(` (${matched.join(", ")})`));
          }
          if (label === "allergy") {
            row.appendChild(document.createTextNode(
              recipe.allowed ? " — allowed by exception " : " "
            ));
            row.appendChild(exceptionButton(ctx, recipe, entry.term, !recipe.allowed));
          }
          sub.appendChild(row);
        });
        item.appendChild(sub);
      }
      list.appendChild(item);
    });
    host.appendChild(list);
  }

  // All exceptions in force, including ones whose recipe no longer matches
  // the term (so none stays hidden and lifts the term again later).
  function renderExceptionsInForce(host, items, ctx) {
    if (!items.length) return;
    const heading = document.createElement("p");
    heading.className = "key dim";
    heading.textContent = "Exceptions in force";
    host.appendChild(heading);
    const list = document.createElement("ul");
    items.forEach((recipe) => {
      (recipe.terms || []).forEach((term) => {
        const row = document.createElement("li");
        row.appendChild(recipeLink(recipe));
        if (recipe.archived) row.appendChild(document.createTextNode(" (archived)"));
        row.appendChild(document.createTextNode(` — allowed despite "${term}" `));
        row.appendChild(exceptionButton(ctx, recipe, term, false));
        list.appendChild(row);
      });
    });
    host.appendChild(list);
  }

  function renderTagSection(host, key, onSaved) {
    const wrap = document.createElement("div");
    wrap.innerHTML = `
      <div class="kv-row"><span class="key">${key}</span>
        <div class="tag-input" data-tags="${key}"></div>
      </div>
      <div style="margin-top: var(--sp-2);">
        <button class="btn btn-primary" data-act="prefs-save">Save</button>
      </div>`;
    host.appendChild(wrap);
    const c = wrap.querySelector(`[data-tags="${key}"]`);
    const input = document.createElement("input");
    input.type = "text"; input.placeholder = "type and press Enter…";
    c.appendChild(input);
    function render() {
      [...c.querySelectorAll(".tag")].forEach((n) => n.remove());
      (data.preferences[key] || []).forEach((val) => {
        const tag = document.createElement("span");
        tag.className = "tag";
        tag.innerHTML = `${king.escapeHTML(val)}<button type="button" aria-label="remove">×</button>`;
        tag.querySelector("button").addEventListener("click", () => {
          data.preferences[key] = data.preferences[key].filter((x) => x !== val);
          render();
        });
        c.insertBefore(tag, input);
      });
    }
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === ",") {
        e.preventDefault();
        const v = input.value.trim().replace(/,/g, "");
        if (!v) return;
        const list = data.preferences[key] || (data.preferences[key] = []);
        if (!list.includes(v)) list.push(v);
        input.value = ""; render();
      }
    });
    render();
    wrap.querySelector('[data-act="prefs-save"]').addEventListener("click", async () => {
      try {
        await king.fetchJSON("/api/settings/preferences", {
          method: "PATCH",
          body: JSON.stringify({ [key]: data.preferences[key] }),
        });
        king.toast("Saved.", "success");
        if (onSaved) onSaved();
      } catch (e) { king.toast(e.message, "error"); }
    });
  }

  function appendKVHeader(host, kvKey, label) {
    const r = document.createElement("div");
    r.className = "kv-row";
    r.innerHTML = `
      <span class="key">${label}</span>
      <span data-kv-host="${kvKey}"></span>
      <button class="reset" data-reset="${kvKey}">reset</button>`;
    host.appendChild(r);
    return r;
  }

  function renderKVNumber(host, kvKey, label) {
    const r = appendKVHeader(host, kvKey, label);
    const slot = r.querySelector(`[data-kv-host="${kvKey}"]`);
    slot.innerHTML = `<input type="number" value="${king.escapeHTML(data.kv[kvKey]?.value ?? "")}">`;
    const input = slot.querySelector("input");
    input.addEventListener("change", async () => {
      const value = parseFloat(input.value);
      try {
        await king.fetchJSON(`/api/settings/kv/${kvKey}`, { method: "PATCH", body: JSON.stringify({ value }) });
        data.kv[kvKey] = { value, is_default: false };
        king.toast(`${label} saved.`, "success");
        decorateSectionHeaders();
      } catch (e) { king.toast(e.message, "error"); }
    });
    r.querySelector(".reset").addEventListener("click", async () => {
      try {
        const r2 = await king.fetchJSON(`/api/settings/kv/${kvKey}/reset`, { method: "POST", body: "{}" });
        data.kv[kvKey] = { value: r2.value, is_default: true };
        input.value = r2.value;
        king.toast("Reset to default.", "success");
        decorateSectionHeaders();
      } catch (e) { king.toast(e.message, "error"); }
    });
  }

  function renderKVSelect(host, kvKey, label, options) {
    const r = appendKVHeader(host, kvKey, label);
    const slot = r.querySelector(`[data-kv-host="${kvKey}"]`);
    const cur = data.kv[kvKey]?.value;
    slot.innerHTML = `<select>${options.map(([v,l]) =>
      `<option value="${v}"${cur===v?" selected":""}>${king.escapeHTML(l)}</option>`).join("")}</select>`;
    const sel = slot.querySelector("select");
    sel.addEventListener("change", async () => {
      const value = sel.value;
      try {
        await king.fetchJSON(`/api/settings/kv/${kvKey}`, { method: "PATCH", body: JSON.stringify({ value }) });
        data.kv[kvKey] = { value, is_default: false };
        king.toast(`${label} saved.`, "success");
        decorateSectionHeaders();
      } catch (e) { king.toast(e.message, "error"); }
    });
    r.querySelector(".reset").addEventListener("click", async () => {
      try {
        const r2 = await king.fetchJSON(`/api/settings/kv/${kvKey}/reset`, { method: "POST", body: "{}" });
        data.kv[kvKey] = { value: r2.value, is_default: true };
        sel.value = r2.value;
        king.toast("Reset to default.", "success");
        decorateSectionHeaders();
      } catch (e) { king.toast(e.message, "error"); }
    });
  }

  function renderKVBoolean(host, kvKey, label) {
    const row = appendKVHeader(host, kvKey, label);
    const slot = row.querySelector(`[data-kv-host="${kvKey}"]`);
    slot.innerHTML = `<input type="checkbox"${data.kv[kvKey]?.value ? " checked" : ""}>`;
    const input = slot.querySelector("input");
    input.addEventListener("change", async () => {
      try {
        await king.fetchJSON(`/api/settings/kv/${kvKey}`, {
          method: "PATCH", body: JSON.stringify({ value: input.checked }),
        });
        data.kv[kvKey] = { value: input.checked, is_default: false };
        decorateSectionHeaders();
      } catch (error) {
        input.checked = !input.checked;
        king.toast(error.message, "error");
      }
    });
    row.querySelector(".reset").addEventListener("click", async () => {
      const result = await king.fetchJSON(`/api/settings/kv/${kvKey}/reset`, {
        method: "POST", body: "{}",
      });
      data.kv[kvKey] = { value: result.value, is_default: true };
      input.checked = Boolean(result.value);
      decorateSectionHeaders();
    });
  }

  function renderKVText(host, kvKey, label) {
    const row = appendKVHeader(host, kvKey, label);
    const slot = row.querySelector(`[data-kv-host="${kvKey}"]`);
    slot.innerHTML = `<input type="text" value="${king.escapeHTML(data.kv[kvKey]?.value || "")}">`;
    const input = slot.querySelector("input");
    input.addEventListener("change", async () => {
      try {
        const result = await king.fetchJSON(`/api/settings/kv/${kvKey}`, {
          method: "PATCH", body: JSON.stringify({ value: input.value.trim() }),
        });
        data.kv[kvKey] = { value: result.value, is_default: false };
        king.toast(`${label} saved.`, "success");
      } catch (error) { king.toast(error.message, "error"); }
    });
    row.querySelector(".reset").addEventListener("click", async () => {
      const result = await king.fetchJSON(`/api/settings/kv/${kvKey}/reset`, {
        method: "POST", body: "{}",
      });
      data.kv[kvKey] = { value: result.value, is_default: true };
      input.value = result.value;
    });
  }

  // planner_slots: a 7 x 4 grid of checkboxes (weekday x meal slot). Each
  // change saves the whole map through the kv PATCH; a failed save puts the
  // box back. Built with DOM nodes and textContent only.
  const PLANNER_DAYS = [
    ["mon", "Mon"], ["tue", "Tue"], ["wed", "Wed"], ["thu", "Thu"],
    ["fri", "Fri"], ["sat", "Sat"], ["sun", "Sun"],
  ];
  const PLANNER_SLOTS = [
    ["breakfast", "Breakfast"], ["lunch", "Lunch"],
    ["dinner", "Dinner"], ["snack", "Snack"],
  ];

  function renderPlannerSlots(host) {
    const kvKey = "planner_slots";
    const wrap = document.createElement("div");
    const title = document.createElement("p");
    title.className = "eyebrow";
    title.textContent = "Meals to plan";
    wrap.appendChild(title);
    const hint = document.createElement("p");
    hint.className = "hint";
    hint.textContent =
      "Generate plan fills only the ticked meals. An unticked meal's share of calories and protein " +
      "moves to that day's ticked meals; a meal already saved there is kept as it is.";
    wrap.appendChild(hint);

    const table = document.createElement("table");
    table.style.borderCollapse = "collapse";
    table.style.fontSize = "var(--fs-sm)";
    const head = document.createElement("tr");
    head.appendChild(document.createElement("th"));
    PLANNER_SLOTS.forEach(([, label]) => {
      const th = document.createElement("th");
      th.scope = "col";
      th.style.padding = "4px 8px";
      th.textContent = label;
      head.appendChild(th);
    });
    const thead = document.createElement("thead");
    thead.appendChild(head);
    table.appendChild(thead);
    const tbody = document.createElement("tbody");
    const boxes = [];
    PLANNER_DAYS.forEach(([day, dayLabel]) => {
      const tr = document.createElement("tr");
      const th = document.createElement("th");
      th.scope = "row";
      th.style.textAlign = "left";
      th.style.padding = "4px 8px";
      th.textContent = dayLabel;
      tr.appendChild(th);
      PLANNER_SLOTS.forEach(([slot, slotLabel]) => {
        const td = document.createElement("td");
        td.style.textAlign = "center";
        td.style.padding = "4px 8px";
        const box = document.createElement("input");
        box.type = "checkbox";
        box.dataset.day = day;
        box.dataset.slot = slot;
        box.setAttribute("aria-label", `${dayLabel} ${slotLabel}`);
        td.appendChild(box);
        tr.appendChild(td);
        boxes.push(box);
      });
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    wrap.appendChild(table);

    const reset = document.createElement("button");
    reset.className = "btn";
    reset.type = "button";
    reset.textContent = "Reset";
    const actions = document.createElement("div");
    actions.style.marginTop = "var(--sp-2)";
    actions.appendChild(reset);
    wrap.appendChild(actions);
    host.appendChild(wrap);

    // A day missing from the stored value plans every slot, as the planner
    // reads it.
    const show = (value) => {
      boxes.forEach((box) => {
        const listed = value && Array.isArray(value[box.dataset.day])
          ? value[box.dataset.day] : null;
        box.checked = listed ? listed.includes(box.dataset.slot) : true;
      });
    };
    const current = () => {
      const out = {};
      PLANNER_DAYS.forEach(([day]) => { out[day] = []; });
      boxes.forEach((box) => {
        if (box.checked) out[box.dataset.day].push(box.dataset.slot);
      });
      return out;
    };
    show(data.kv[kvKey]?.value);

    boxes.forEach((box) => box.addEventListener("change", async () => {
      try {
        const result = await king.fetchJSON(`/api/settings/kv/${kvKey}`, {
          method: "PATCH", body: JSON.stringify({ value: current() }),
        });
        data.kv[kvKey] = { value: result.value, is_default: false };
        decorateSectionHeaders();
      } catch (error) {
        box.checked = !box.checked;
        king.toast(error.message, "error");
      }
    }));
    reset.addEventListener("click", async () => {
      try {
        const result = await king.fetchJSON(`/api/settings/kv/${kvKey}/reset`, {
          method: "POST", body: "{}",
        });
        data.kv[kvKey] = { value: result.value, is_default: true };
        show(result.value);
        king.toast("Reset to default.", "success");
        decorateSectionHeaders();
      } catch (error) { king.toast(error.message, "error"); }
    });
  }

  function renderKVNumberMap(host, kvKey, label, keys, toDisplay, fromDisplay) {
    const cur = data.kv[kvKey]?.value || {};
    const rows = keys.map((k) =>
      `<div class="kv-row"><span class="key">${k}</span>` +
      `<input type="number" data-mk="${k}" value="${toDisplay(cur[k])}">` +
      `</div>`).join("");
    const wrap = document.createElement("div");
    wrap.innerHTML = `<p class="eyebrow">${label}</p>${rows}` +
      `<div style="margin-top: var(--sp-2);"><button class="btn btn-primary" data-act="kvmap-save">Save</button>` +
      `<button class="btn" data-act="kvmap-reset">Reset</button></div>`;
    host.appendChild(wrap);
    wrap.querySelector('[data-act="kvmap-save"]').addEventListener("click", async () => {
      const out = {};
      wrap.querySelectorAll("input[data-mk]").forEach((el) => { out[el.dataset.mk] = fromDisplay(parseFloat(el.value) || 0); });
      try {
        await king.fetchJSON(`/api/settings/kv/${kvKey}`, { method: "PATCH", body: JSON.stringify({ value: out }) });
        data.kv[kvKey] = { value: out, is_default: false };
        king.toast(`${label} saved.`, "success");
        decorateSectionHeaders();
      } catch (e) { king.toast(e.message, "error"); }
    });
    wrap.querySelector('[data-act="kvmap-reset"]').addEventListener("click", async () => {
      try {
        const r = await king.fetchJSON(`/api/settings/kv/${kvKey}/reset`, { method: "POST", body: "{}" });
        data.kv[kvKey] = { value: r.value, is_default: true };
        wrap.remove();
        renderKVNumberMap(host, kvKey, label, keys, toDisplay, fromDisplay);
        king.toast("Reset to default.", "success");
        decorateSectionHeaders();
      } catch (e) { king.toast(e.message, "error"); }
    });
  }

  // ---- collapse / expand ----

  document.addEventListener("DOMContentLoaded", async () => {
    try { await load(); } catch (e) { king.toast(`Load failed: ${e.message}`, "error"); return; }

    document.querySelectorAll(".settings-section-head").forEach((head) => {
      head.addEventListener("click", () => {
        const sec = head.closest(".settings-section");
        const id = sec.dataset.section;
        const open = sec.classList.toggle("open");
        head.setAttribute("aria-expanded", String(open));
        if (open) {
          const body = sec.querySelector("[data-section-body]");
          if (!body.dataset.rendered) {
            body.innerHTML = "";
            (renderers[id] || ((b) => { b.textContent = "(empty)"; }))(body);
            body.dataset.rendered = "1";
          }
        }
      });
    });

    document.getElementById("openAllBtn").addEventListener("click", () => {
      document.querySelectorAll(".settings-section").forEach((sec) => {
        if (!sec.classList.contains("open")) sec.querySelector(".settings-section-head").click();
      });
    });
  });
})();
